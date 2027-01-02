"""`twitter not-interested`: the choices a home timeline offers, and sending one."""

import contextlib
import io
import unittest
from unittest.mock import patch

from src import api, engagement, parse, reading, transport, webclient
from tests.test_webclient_xweb import TOKENS, _Account, fake_x

URL = "/2/timeline/feedback.json?feedback_type={}&action_metadata=SRw%2Bx%3D"


def timeline(camel=True):
    def key(name):
        if camel:
            return name
        return "".join("_" + c.lower() if c.isupper() else c for c in name)

    def action(ident, kind, children=()):
        return {"key": ident, "value": {key("feedbackType"): kind, key("feedbackUrl"): URL.format(kind),
                                        key("childKeys"): list(children)}}

    entries = [
        {key("entryId"): "tweet-10", "content": {key("feedbackInfo"): {key("feedbackKeys"): ["1"]}}},
        {key("entryId"): "promoted-tweet-11-ab", "content": {}},
    ]
    return {"instructions": [{"entries": entries}], key("responseObjects"): {key("feedbackActions"): [
        action("1", "DontLike", ["2", "3"]), action("2", "SeeFewer"), action("3", "NotRelevant")]}}


class Choices(unittest.TestCase):
    def test_both_spellings_give_each_post_its_choices(self):
        for camel in (True, False):
            urt = timeline(camel)
            self.assertEqual(parse.parse_feedback(urt, urt["instructions"][0]["entries"]),
                             {"10": {kind: URL.format(kind) for kind in ("DontLike", "SeeFewer", "NotRelevant")}})


class Sending(_Account):
    def setUp(self):
        super().setUp()
        self.live, _ = self.snapshot()
        reading.remember_feedback(timeline(), [{"id": "10", "handle": "bob"}])

    def press(self, *argv):
        x = fake_x(answers={"https://api.x.com/2/timeline/feedback.json": {}})
        out = io.StringIO()
        with patch.object(webclient, "load", return_value=self.live), patch.object(transport, "request", x), \
                patch("time.sleep"), contextlib.redirect_stdout(out):
            engagement.not_interested(list(argv))
        return out.getvalue(), [c for c in x.call_args_list if c.args[0] == "POST"]

    def test_sent_as_the_live_client_does(self):
        out, (call,) = self.press("10")
        self.assertEqual(call.args[1], "https://api.x.com" + URL.format("DontLike"))
        self.assertEqual(call.kwargs["data"], b"feedback_type=DontLike&undo=false")
        self.assertEqual(out, "Not interested.\n")

    def test_author_is_the_menus_second_choice(self):
        out, calls = self.press("https://x.com/bob/status/10", "--author")
        self.assertEqual([c.args[1] for c in calls],
                         ["https://api.x.com" + URL.format(kind) for kind in ("DontLike", "SeeFewer")])
        self.assertIn("@bob", out)

    def test_a_post_not_seen_on_the_home_feed_sends_nothing(self):
        with self.assertRaisesRegex(RuntimeError, "twitter timeline"):
            self.press("11")

    def test_paused_without_the_clients_feedback_code(self):
        del self.live["operations"][webclient.FEEDBACK_MARKER]
        self.assertIn("feedback", webclient.write_problem(self.live, webclient.FEEDBACK_PATH))

    def test_only_feedback_addresses_are_accepted(self):
        with self.assertRaises(ValueError):
            api.send_feedback("/1.1/blocks/create.json?feedback_type=x", tokens=TOKENS)


if __name__ == "__main__":
    unittest.main()
