import json
import os
import subprocess
import sys
import time
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

from src import accounts, api, notify, read_guard, webclient, write_guard
from tests.helpers import SNAPSHOT, response
from tests.test_write_guard import TOKENS, _Account

LOCKED = {"errors": [{"code": 326, "message": "temporarily locked"}]}


class ReadGuardTests(_Account):
    def setUp(self):
        super().setUp()
        self.slept = []
        for item in (
            patch.dict(os.environ, {read_guard.PACE_ENV: "1"}),
            patch.object(read_guard.time, "sleep", self.slept.append),
            patch.object(webclient, "load", return_value=SNAPSHOT),
        ):
            item.start()
            self.addCleanup(item.stop)
        self.root = accounts.account_dir("main")

    def search(self):
        return api.graphql_get("q", "SearchTimeline", {}, tokens=TOKENS)

    def test_reads_keep_a_gap(self):
        with patch.object(api.transport, "request", return_value=response({"data": {}})):
            self.search()
            self.search()
        self.assertEqual(len(self.slept), 1)
        self.assertTrue(0 < self.slept[0] <= read_guard.GAP_SECONDS)

    def test_bulk_search_is_refused_before_anything_is_sent(self):
        send = Mock(return_value=response({"data": {}}))
        with patch.object(api.transport, "request", send):
            for _ in range(read_guard.WINDOW_LIMITS[0]):
                self.search()
            with self.assertRaisesRegex(read_guard.ReadPaused, "12 searches in 15 minutes"):
                self.search()
            api.graphql_get("q", "UserByScreenName", {}, tokens=TOKENS)  # other reads go on
        self.assertEqual(send.call_count, read_guard.WINDOW_LIMITS[0] + 1)

    def test_all_reads_have_a_limit_and_the_window_moves_on(self):
        old, now = time.time() - read_guard.WINDOW_SECONDS - 1, time.time()
        past = [(old, True)] * 50 + [(now - 60, False)] * read_guard.WINDOW_LIMITS[1]
        (self.root / "read-pace.json").write_text(json.dumps(past))
        with self.assertRaisesRegex(read_guard.ReadPaused, "40 reads in 15 minutes"):
            self.search()
        (self.root / "read-pace.json").write_text(json.dumps(past[:50]))
        with patch.object(api.transport, "request", return_value=response({"data": {}})):
            self.search()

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

    def test_other_errors_dont_lock(self):
        with patch.object(api.transport, "request", return_value=response({"errors": [{"code": 88}]}, 429)):
            with self.assertRaises(api.TwitterAPIError):
                self.search()
        self.assertIsNone(write_guard.active_lockout("main"))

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
            "read_guard.wait_turn('main', 'SearchTimeline')"
        )
        started = [subprocess.Popen([sys.executable, "-c", code, str(accounts.CONFIG_ROOT)],
                                    cwd=Path(__file__).resolve().parents[1]) for _ in range(4)]
        self.assertEqual([process.wait(timeout=30) for process in started], [0] * 4)
        times = [at for at, _ in json.loads((self.root / "read-pace.json").read_text())]
        self.assertEqual(len(times), 4)
        self.assertTrue(all(b - a >= 0.29 for a, b in zip(times, times[1:])), times)


class NotifierTests(unittest.TestCase):
    def test_a_locked_account_stops_polling(self):
        self.assertEqual(notify.classify_poll_error(read_guard.ReadPaused("locked")), "dead")


if __name__ == "__main__":
    unittest.main()
