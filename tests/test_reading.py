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


class SearchFlagsTests(unittest.TestCase):
    def test_latest_and_count_between_query_terms(self):
        with patch.object(reading, "search_data", return_value=RESPONSE) as fetch, \
                contextlib.redirect_stdout(io.StringIO()):
            reading.search(["alpha", "--latest", "-n", "2", "beta"])
        fetch.assert_called_once_with("alpha beta", 2, None, True)

    def test_search_exclusions_after_double_dash_are_literal(self):
        with patch.object(reading, "search_data", return_value=RESPONSE) as fetch, \
                contextlib.redirect_stdout(io.StringIO()):
            reading.search(["--latest", "-n", "4", "--", "-filter:replies", "--latest"])
        fetch.assert_called_once_with("-filter:replies --latest", 4, None, True)

    def test_limit_alias_and_round_trip_cursor(self):
        cursor = "ABCD" * 21 + "=="
        response = copy.deepcopy(RESPONSE)
        page(response)["instructions"][0]["entries"][-1]["content"]["value"] = cursor
        out = io.StringIO()
        with patch.object(reading, "search_data", return_value=response) as fetch, \
                contextlib.redirect_stdout(out):
            reading.search(["alpha", "--limit", "4", "--latest"])
        fetch.assert_called_once_with("alpha", 4, None, True)
        self.assertIn(f"--- cursor: {cursor} ---", out.getvalue())

    def test_empty_search_and_invalid_counts_fail_locally(self):
        for args in ([" "], ["alpha", "-n", "0"], ["alpha", "--count", "-1"]):
            with self.subTest(args=args), patch.object(reading, "search_data") as fetch, \
                    contextlib.redirect_stderr(io.StringIO()):
                with self.assertRaises(SystemExit):
                    reading.search(args)
                fetch.assert_not_called()
