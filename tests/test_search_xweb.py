"""`twitter search` on X's x-web client: query, request and response shape."""

import io
import contextlib
import json
import unittest
import urllib.parse
from pathlib import Path
from unittest.mock import patch

from src import api, parse, reading, transport, webclient
from tests.test_webclient_xweb import FIXTURES, TOKENS, _Account, fake_x

RESPONSE = json.loads((Path(__file__).resolve().parent / "fixtures" / "search_xweb.json").read_text())


class SearchResponse(unittest.TestCase):
    def test_x_web_tweets_parse_like_legacy_ones(self):
        instructions = RESPONSE["data"]["search_by_raw_query"]["search_timeline"]["timeline"]["instructions"]
        tweets, cursors = parse.parse_timeline_entries(instructions[0]["entries"])
        self.assertEqual(cursors, {"top": "TOP-CURSOR", "bottom": "BOTTOM-CURSOR"})
        (tweet,) = tweets
        self.assertEqual((tweet["id"], tweet["handle"], tweet["name"], tweet["author_id"]), ("300", "alice", "Alice", "7"))
        self.assertEqual(tweet["text"], "the long text of the tweet")
        self.assertEqual(tweet["created_at"], "2026-11-26 21:55")
        self.assertEqual((tweet["likes"], tweet["retweets"], tweet["replies"], tweet["quotes"], tweet["bookmarks"]),
                         (12, 3, 2, 1, 4))
        self.assertEqual(tweet["views"], "900")
        self.assertEqual((tweet["is_reply"], tweet["in_reply_to"], tweet["in_reply_to_id"]), (True, "bob", "299"))
        self.assertEqual([m["url"] for m in tweet["media"]], ["https://pbs.twimg.com/media/x.jpg"])
        self.assertTrue(tweet["is_quote"])
        self.assertEqual((tweet["quoted"]["handle"], tweet["quoted"]["text"]), ("carol", "quoted tweet text"))

    def test_legacy_tweets_are_untouched(self):
        legacy = {"__typename": "Tweet", "rest_id": "1", "legacy": {"full_text": "hi"}}
        self.assertIs(parse.xweb_tweet(legacy), legacy)


class SearchRequest(_Account):
    def setUp(self):
        super().setUp()
        self.live, _ = self.snapshot()

    def test_snapshot_takes_the_search_query_from_the_route_chunk_not_a_decoy(self):
        self.assertEqual(self.live["operations"]["SearchByRawQuery"]["queryId"], "search-q-id")
        self.assertTrue(self.live["routes_scanned"])
        self.assertEqual(webclient.read_query_id(self.live, "SearchByRawQuery"), "search-q-id")

    def test_route_loader_chunk_ignores_minified_names(self):
        text = "x=1,a=q(`/search`)({loader:V(zz,`loader`)});y=2,zz=()=>T(()=>import(`./Abc_1.js`),m([1]))"
        self.assertEqual(webclient.route_loader_chunk(text, "/search"), "Abc_1.js")
        self.assertIsNone(webclient.route_loader_chunk(text, "/explore"))

    def run_search(self, snapshot, *argv):
        x = fake_x(answers={"https://api.x.com/graphql/search-q-id/": RESPONSE})
        out = io.StringIO()
        with patch.object(webclient, "load", return_value=snapshot), patch.object(transport, "request", x), \
                contextlib.redirect_stdout(out):
            reading.search(["polymarket liquidity", *argv])
        return out.getvalue(), x

    def test_search_goes_to_api_x_com_with_the_relay_variables(self):
        text, x = self.run_search(self.live, "-n", "7", "-l")
        (call,) = [c for c in x.call_args_list if c.args[0] == "GET" and c.args[1].startswith("https://api.x.com/graphql/")]
        self.assertEqual(call.args[0], "GET")
        url, query = call.args[1].split("?", 1)
        self.assertEqual(url, "https://api.x.com/graphql/search-q-id/SearchByRawQuery")
        variables = json.loads(urllib.parse.parse_qs(query)["variables"][0])
        self.assertEqual((variables["rawQuery"], variables["product"], variables["count"], variables["cursor"]),
                         ("polymarket liquidity", "Latest", 7, None))
        self.assertEqual(variables["querySource"], "typed_query")
        provided = {k: v for k, v in variables.items() if k.startswith("__relay_internal__pv__")}
        self.assertEqual(provided, {
            "__relay_internal__pv__xclientsfeaturesappviewerisloggedinrelayprovider": True,
            "__relay_internal__pv__xclientsfeaturestweetcomponentspostctapostctafetchenabledrelayprovider": False,
            "__relay_internal__pv__somebrandnewswitchrelayprovider": False,
        })
        self.assertIn("the long text of the tweet", text)
        self.assertIn("quoted tweet text", text)

    def test_provided_variable_names_come_from_the_operation(self):
        script = ("params:{id:`q1`,metadata:{},name:`SearchByRawQuery`,operationKind:`query`,text:null,"
                  "providedVariables:{__relay_internal__pv__appviewerisloggedinrelayprovider:T,"
                  "__relay_internal__pv__newctarelayprovider:y}}};"
                  "params:{id:`q2`,metadata:{},name:`UserByScreenName`,operationKind:`query`,text:null}}")
        ops = webclient.parse_relay_operations(script)
        self.assertEqual(ops["SearchByRawQuery"]["provided"], [
            "__relay_internal__pv__appviewerisloggedinrelayprovider", "__relay_internal__pv__newctarelayprovider"])
        self.assertEqual(ops["UserByScreenName"]["provided"], [])

    def test_snapshot_without_provided_names_uses_the_fallback_table(self):
        old = dict(self.live, operations={"SearchByRawQuery": {"queryId": "search-q-id", "type": "query"}})
        self.assertEqual(webclient.provided_variables(old, "SearchByRawQuery"),
                         webclient.FALLBACK_PROVIDED["SearchByRawQuery"])
        self.assertEqual(webclient.provided_variables(old, "UserByScreenName"), {})

    def test_callers_variables_win_over_provided_defaults(self):
        x = fake_x(answers={"https://api.x.com/graphql/search-q-id/": RESPONSE})
        name = "__relay_internal__pv__somebrandnewswitchrelayprovider"
        with patch.object(webclient, "load", return_value=self.live), patch.object(transport, "request", x):
            api.xweb_query_get("SearchByRawQuery", {"rawQuery": "q", name: True}, tokens=TOKENS)
        (call,) = [c for c in x.call_args_list
                   if c.args[0] == "GET" and c.args[1].startswith("https://api.x.com/graphql/")]
        variables = json.loads(urllib.parse.parse_qs(call.args[1].split("?", 1)[1])["variables"][0])
        self.assertIs(variables[name], True)

    def test_stale_snapshot_triggers_a_refresh_and_uses_the_new_id(self):
        old = {k: v for k, v in self.live.items() if k != "routes_scanned"}
        old["operations"] = {k: v for k, v in old["operations"].items() if k != "SearchByRawQuery"}
        x = fake_x(answers={"https://api.x.com/graphql/search-q-id/": RESPONSE})
        calls = []

        def load(tokens, alias, *, refresh=False):
            calls.append(refresh)
            return self.live if refresh else old

        with patch.object(webclient, "load", load), patch.object(transport, "request", x):
            data = api.xweb_query_get("SearchByRawQuery", {"rawQuery": "q"}, tokens=TOKENS)
        self.assertEqual(calls, [False, True])
        self.assertEqual(data, RESPONSE)

    def test_without_the_query_the_legacy_endpoint_is_the_fallback(self):
        legacy = {k: v for k, v in self.live.items()}
        legacy["operations"] = {k: v for k, v in legacy["operations"].items() if k != "SearchByRawQuery"}
        x = fake_x()
        with patch.object(webclient, "load", return_value=legacy), patch.object(transport, "request", x):
            with self.assertRaises(api.TwitterAPIError):
                reading.search_data("q", 5, None, False)
        urls = [c.args[1] for c in x.call_args_list]
        self.assertTrue(any(u.startswith("https://x.com/i/api/graphql/") and "/SearchTimeline?" in u for u in urls))
