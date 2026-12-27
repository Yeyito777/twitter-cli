"""Read command regressions using only the checked-in fake search timeline."""

import contextlib
import copy
import io
import unittest
from unittest.mock import patch

from src import reading
from tests.test_search_xweb import RESPONSE


def page(data):
    return data["data"]["search_by_raw_query"]["search_timeline"]["timeline"]


class ReadResponseTests(unittest.TestCase):
    def test_search_errors_do_not_masquerade_as_empty_pages(self):
        for data in ({}, {"data": None}, {"data": {"search_by_raw_query": None}},
                     {"errors": [{"code": 88, "message": "rate limited"}]}):
            with self.subTest(data=data), patch.object(reading, "search_data", return_value=data), \
                    contextlib.redirect_stdout(io.StringIO()), self.assertRaisesRegex(RuntimeError, "search"):
                reading.search(["alpha"])

    def test_valid_empty_search_stays_successful(self):
        data = copy.deepcopy(RESPONSE)
        page(data)["instructions"] = []
        out = io.StringIO()
        with patch.object(reading, "search_data", return_value=data), contextlib.redirect_stdout(out):
            reading.search(["alpha"])
        self.assertIn("No results", out.getvalue())

    def test_timeline_handles_cache_instruction_and_multiple_entry_batches(self):
        first = copy.deepcopy(page(RESPONSE)["instructions"][0])
        bottom = first["entries"].pop()
        data = {"data": {"home": {"home_timeline_urt": {"instructions": [
            {"type": "TimelineClearCache"}, first,
            {"type": "TimelineAddEntries", "entries": [bottom]},
        ]}}}}
        out = io.StringIO()
        with patch.object(reading, "graphql_get", return_value=data), contextlib.redirect_stdout(out):
            reading.timeline(["--latest", "-n", "1"])
        self.assertIn("the long text", out.getvalue())
        self.assertIn("--- cursor: BOTTOM-CURSOR ---", out.getvalue())

    def test_tweets_handles_relay_instruction_names(self):
        data = {"data": {"user": {"result": {"timeline": {"timeline": page(RESPONSE)}}}}}
        out = io.StringIO()
        lookup = {"data": {"user": {"result": {"rest_id": "1"}}}}
        with patch.object(reading, "graphql_get", side_effect=[lookup, data]), contextlib.redirect_stdout(out):
            reading.tweets(["@alice"])
        self.assertIn("the long text", out.getvalue())

    def test_tweets_timeout_at_user_lookup_has_no_request_details(self):
        for err in (TimeoutError("PRIVATE"), OSError("Timeout: operation timed out PRIVATE")):
            with self.subTest(err=err), patch.object(reading, "graphql_get", side_effect=err), \
                    self.assertRaisesRegex(RuntimeError, "timed out") as caught:
                reading.tweets(["@alice"])
            self.assertNotIn("PRIVATE", str(caught.exception))

    def test_unavailable_tweet_or_profile_fails(self):
        for command, arg in ((reading.tweet, "123"), (reading.profile, "alice")):
            with self.subTest(command=command), patch.object(reading, "graphql_get", return_value={"data": {}}), \
                    contextlib.redirect_stdout(io.StringIO()), self.assertRaises(RuntimeError):
                command([arg])

    def test_lookup_and_explore_failures_keep_the_x_error_code(self):
        for command, args in ((reading.tweets, ["@fixture"]), (reading.trending, [])):
            response = {"data": None, "errors": [{"code": 88, "message": "PRIVATE"}]}
            with self.subTest(command=command), \
                    patch.object(reading, "graphql_get", return_value=response), \
                    self.assertRaisesRegex(RuntimeError, "88") as caught:
                command(args)
            self.assertNotIn("PRIVATE", str(caught.exception))

    def test_partial_response_keeps_tweets_and_warns(self):
        data = {**RESPONSE, "errors": [{"code": "88"}]}
        out, err = io.StringIO(), io.StringIO()
        with patch.object(reading, "search_data", return_value=data), \
                contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            reading.search(["alpha"])
        self.assertIn("the long text", out.getvalue())
        self.assertIn("88", err.getvalue())
        self.assertIn("incomplete", err.getvalue())
