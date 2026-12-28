import io
import json
import os
import subprocess
import sys
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

from src import accounts, api, notify, read_guard, webclient, write_guard
from tests.helpers import SNAPSHOT, response
from tests.test_write_guard import TOKENS, _Account

LOCKED = {"errors": [{"code": 326, "message": "temporarily locked"}]}


def limits(limit, left, reset):
    return {"X-Rate-Limit-Limit": str(limit), "x-rate-limit-remaining": str(left), "x-rate-limit-reset": str(int(reset))}


class ReadGuardTests(_Account):
    def setUp(self):
        super().setUp()
        self.now = 1_800_000_000.0
        self.slept = []

        def sleep(seconds):
            self.slept.append(seconds)
            self.now += seconds

        for item in (
            patch.dict(os.environ, {read_guard.PACE_ENV: "1"}),
            patch.object(read_guard, "time", Mock(time=lambda: self.now, sleep=sleep)),
            patch.object(webclient, "load", return_value=SNAPSHOT),
            patch("sys.stderr", io.StringIO()),
        ):
            item.start()
            self.addCleanup(item.stop)
        self.root = accounts.account_dir("main")

    def search(self, operation="SearchTimeline"):
        return api.graphql_get("q", operation, {}, tokens=TOKENS)

    def answers(self, *args, **kwargs):
        return patch.object(api.transport, "request", return_value=response(*args, **kwargs))

    def test_a_few_reads_only_keep_the_gap(self):
        with self.answers({"data": {}}):
            for _ in range(6):
                self.search()
        self.assertEqual(self.slept, [read_guard.GAP_SECONDS] * 5)

    def test_a_long_script_is_slowed_down_not_refused(self):
        start, sent = self.now, []
        with self.answers({"data": {}}):
            while self.now < start + 4 * read_guard.WINDOW_SECONDS:
                self.search()
                sent.append(self.now)
        for at in sent:
            window = [t for t in sent if at <= t < at + read_guard.WINDOW_SECONDS]
            self.assertLessEqual(len(window), read_guard.DEFAULT_LIMIT * read_guard.SHARE + 1)
        self.assertGreater(len(sent), 100)
        self.assertLess(max(self.slept), read_guard.MAX_WAIT)

    def test_the_limit_x_states_sets_the_pace(self):
        with self.answers({"data": {}}, headers=limits(500, 400, self.now + 900)):
            for _ in range(60):
                self.search("HomeTimeline")
        self.assertLess(self.now - 1_800_000_000, 200)

    def test_many_waiting_processes_are_refused_with_the_time_to_come_back(self):
        send = Mock(return_value=response({"data": {}}))
        with patch.object(api.transport, "request", send), patch.object(read_guard.time, "sleep"):
            with self.assertRaisesRegex(read_guard.ReadPaused, r"next one in \d+ s"):
                for _ in range(20):
                    self.search()
            sent = send.call_count
            self.assertLess(sent, 12)
            self.search("UserByScreenName")  # other kinds of reads go on
        self.assertEqual(send.call_count, sent + 1)

    def test_nearly_used_up_waits_for_the_reset(self):
        with self.answers({"data": {}}, headers=limits(50, 3, self.now + 400)):
            self.search()
            with self.assertRaisesRegex(read_guard.ReadPaused, "next one in 40[01] s .X's limit"):
                self.search()
            self.now += 401
            self.search()

    def test_429_waits_for_the_reset_and_repeats_double_the_pause(self):
        def refused():
            with self.assertRaises(api.TwitterAPIError):
                self.search()
            with self.assertRaises(read_guard.ReadPaused):
                self.search()
            kinds = json.loads((self.root / "read-pace.json").read_text())["kinds"]
            pause = kinds["SearchTimeline"]["until"] - self.now
            self.now += pause + 1
            return pause

        with self.answers({"errors": [{"code": 88}]}, 429, limits(50, 0, self.now + 300)):
            self.assertEqual(refused(), 300)
        with self.answers({"errors": [{"code": 88}]}, 429):
            self.assertEqual([refused(), refused()], [1800, 3600])
        self.assertIsNone(write_guard.active_lockout("main"))
        with self.answers({"data": {}}, headers=limits(50, 49, self.now + 900)):
            self.search()
        with self.answers({}, 429):
            self.assertEqual(refused(), 900)

    def test_the_old_pace_file_is_replaced(self):
        (self.root / "read-pace.json").write_text(json.dumps([[self.now, True]] * 40))
        with self.answers({"data": {}}):
            self.search()
        self.assertEqual(self.slept, [])

    def test_a_locked_answer_stops_every_later_read_and_write_until_unlock(self):
        for status in (200, 403):
            with self.subTest(status=status):
                send = Mock(return_value=response(LOCKED, status))
                with patch.object(api.transport, "request", send):
                    try:
                        self.search()
                    except api.TwitterAPIError:
                        pass
                    with self.assertRaisesRegex(read_guard.ReadPaused, "only the user can lift it"):
                        api.rest_get("/1.1/dm/inbox_initial_state.json", tokens=TOKENS)
                    with self.assertRaises(write_guard.WritePaused):
                        api.graphql_post("q", "FavoriteTweet", {}, tokens=TOKENS)
                self.assertEqual(send.call_count, 1)
                self.assertTrue(write_guard.clear_lockout("main"))

    def test_credentials_that_are_not_an_account_yet_are_not_paced(self):
        tokens = {key: value for key, value in TOKENS.items() if key != "alias"}
        with patch.object(api.transport, "request", return_value=response({"data": {}})):
            for _ in range(3):
                api.graphql_get("q", "SearchTimeline", {}, tokens=tokens)
        self.assertEqual(self.slept, [])

    def test_the_notifier_is_not_paced(self):
        os.environ.pop(read_guard.PACE_ENV)
        with patch.object(api.transport, "request", return_value=response({"data": {}})):
            for _ in range(60):
                self.search()
        self.assertEqual(self.slept, [])

    def test_parallel_processes_share_one_queue(self):
        code = (
            "import sys, pathlib; from src import accounts, read_guard; "
            "accounts.CONFIG_ROOT = pathlib.Path(sys.argv[1]); read_guard.GAP_SECONDS = 0.3; "
            "read_guard.wait_turn('main', 'SearchTimeline'); import time; print(time.time())"
        )
        started = [subprocess.Popen([sys.executable, "-c", code, str(accounts.CONFIG_ROOT)],
                                    stdout=subprocess.PIPE, text=True, cwd=Path(__file__).resolve().parents[1]) for _ in range(4)]
        self.assertEqual([process.wait(timeout=30) for process in started], [0] * 4)
        lines = sorted(float(process.stdout.read()) for process in started)
        self.assertTrue(all(b - a >= 0.28 for a, b in zip(lines, lines[1:])), lines)


class NotifierTests(unittest.TestCase):
    def test_a_locked_account_stops_polling(self):
        self.assertEqual(notify.classify_poll_error(read_guard.ReadPaused("locked")), "dead")


if __name__ == "__main__":
    unittest.main()
