"""Posting commands — post, reply, delete."""

import argparse
import re
import sys
import time
import unicodedata

from src.api import graphql_get, graphql_post, upload_media
from src.agent_tweets import record_agent_tweet, unrecord_agent_tweet
from src.parse import parse_tweet
from src.format import format_tweet
from src.helpers import Q, require_tweet_ref
from src.payload import read_stdin_text, reject_inline_text


TWEET_LIMIT = 280          # weighted characters, any account
LONG_POST_LIMIT = 25000    # verified (Premium) accounts, sent as a long post
# twitter-text v3: these code points weigh 1, every other one 2; each link counts as 23.
_LIGHT_RANGES = ((0, 4351), (8192, 8205), (8208, 8223), (8242, 8247))
_URL_RE = re.compile(
    r"(?:https?://\S+|(?<![\w@])(?:[a-z0-9-]+\.)+(?:com|org|net|dev|io|co|ai|gg|me|app|edu|gov|ly|xyz)(?:/\S*)?)",
    re.IGNORECASE)


def weighted_length(text):
    """The length X counts against the limit (twitter-text v3, closely enough to pick the endpoint)."""
    text = unicodedata.normalize("NFC", text)
    length = 0
    for chunk in _URL_RE.split(text):
        for ch in chunk:
            code = ord(ch)
            length += 1 if any(lo <= code <= hi for lo, hi in _LIGHT_RANGES) else 2
    return length + 23 * len(_URL_RE.findall(text))


def account_is_verified():
    """Whether the selected account has a verified (Premium) badge, read from its own profile."""
    from src.accounts import account_meta

    handle = account_meta().get("screen_name")
    if not handle:
        return False
    data = graphql_get(Q["UserByScreenName"], "UserByScreenName",
                       {"screen_name": handle, "withSafetyModeUserFields": True})
    user = data.get("data", {}).get("user", {}).get("result", {}) or {}
    return bool(user.get("is_blue_verified") or user.get("verification", {}).get("verified_type")
                or user.get("legacy", {}).get("verified_type"))


def _pick_operation(text):
    """CreateTweet up to 280 weighted characters; a long post above that, only for a verified account."""
    length = weighted_length(text)
    if length <= TWEET_LIMIT:
        return "CreateTweet", "create_tweet"
    if length > LONG_POST_LIMIT:
        sys.exit(f"Error: the post is {length} characters; X allows at most {LONG_POST_LIMIT}. Nothing was sent.")
    if not account_is_verified():
        sys.exit(f"Error: the post is {length} characters (limit {TWEET_LIMIT}) and this account is not verified, "
                 "so X would refuse it. Nothing was sent.")
    return "CreateNoteTweet", "notetweet_create"


def post(argv):
    """Post a new tweet, optionally as a reply or quote."""
    p = argparse.ArgumentParser(
        allow_abbrev=False,
        prog="twitter post",
        description="Post a tweet using text read exactly from stdin.",
        epilog="Inline tweet text is not accepted; stdin is required.",
    )
    p.add_argument("inline_text", nargs="*", help=argparse.SUPPRESS)
    p.add_argument("-r", "--reply", type=str, help="Tweet ID/URL to reply to")
    p.add_argument("-q", "--quote", type=str, help="Tweet ID/URL to quote")
    p.add_argument("-m", "--media", action="append", default=[], metavar="FILE",
                   help="Image to attach (png/jpg/webp/gif); repeat for up to 4")
    args = p.parse_args(argv)

    reject_inline_text(p, args.inline_text, label="tweet text")
    _check_media(p, args.media)
    text = read_stdin_text(p, label="tweet text")
    _post_text(text, reply=args.reply, quote=args.quote, media=args.media)


def _check_media(parser, files):
    import os

    if len(files) > 4:
        parser.error("at most 4 images per tweet")
    for path in files:
        if not os.path.isfile(path):
            parser.error(f"no such file: {path}")


def _post_text(text, *, reply=None, quote=None, media=()):
    """Post already-decoded exact text with optional reply/quote metadata and images."""

    operation, field = _pick_operation(text)
    media_ids = [upload_media(path) for path in media]
    variables = {
        "tweet_text": text,
        "dark_request": False,
        "media": {
            "media_entities": [{"media_id": media_id, "tagged_users": []} for media_id in media_ids],
            "possibly_sensitive": False,
        },
        "semantic_annotation_ids": [],
    }

    reply_to_id = None
    quote_id = None

    if reply:
        tweet_id = require_tweet_ref(reply)
        reply_to_id = tweet_id
        variables["reply"] = {
            "in_reply_to_tweet_id": tweet_id,
            "exclude_reply_user_ids": [],
        }

    if quote:
        tweet_id = require_tweet_ref(quote)
        quote_id = tweet_id
        variables["attachment_url"] = f"https://x.com/i/status/{tweet_id}"

    data = graphql_post(Q.get(operation, ""), operation, variables)

    tweet_results = data.get("data", {}).get(field, {}).get("tweet_results", {}) or {}
    result = tweet_results.get("result", {})
    parsed = parse_tweet(result)

    if parsed:
        record_agent_tweet(
            parsed.get("id"),
            text=parsed.get("text", text),
            command="reply" if reply_to_id else "post",
            reply_to_id=reply_to_id,
            quote_id=quote_id,
            url=parsed.get("url", ""),
        )
        print("Posted:")
        print(format_tweet(parsed))
        _confirm_visible(parsed.get("id"))
    else:
        # x-web's CreateTweet selects rest_id on tweet_results itself; the old client nested it in result
        fallback_id = tweet_results.get("rest_id") or (tweet_results.get("result") or {}).get("rest_id")
        if fallback_id:
            record_agent_tweet(
                fallback_id,
                text=text,
                command="reply" if reply_to_id else "post",
                reply_to_id=reply_to_id,
                quote_id=quote_id,
            )
            print(f"Posted. Tweet ID: {fallback_id}")
            _confirm_visible(fallback_id)
        else:
            print("Posted.")


def _confirm_visible(tweet_id, attempts=6, wait=3.0):
    """X sometimes accepts a post (it answers with an ID) and then never shows it.

    Read the tweet back; if it does not appear, say so and exit non-zero so a
    caller does not build a thread on a post nobody can see.
    """
    if not tweet_id:
        return
    variables = {"tweetId": tweet_id, "withCommunity": True, "includePromotedContent": False, "withVoice": True}
    for _ in range(attempts):
        time.sleep(wait)
        try:
            data = graphql_get(Q["TweetResultByRestId"], "TweetResultByRestId", variables)
        except Exception:
            continue
        if parse_tweet(data.get("data", {}).get("tweetResult", {}).get("result")):
            print("Visible: yes")
            return
    print(f"WARNING: X accepted tweet {tweet_id} but it is not visible after {int(attempts * wait)} s: "
          "X may have filtered it. Check before posting more.", file=sys.stderr)
    sys.exit(3)


def reply(argv):
    """Reply to a tweet using exact text from stdin."""
    p = argparse.ArgumentParser(
        allow_abbrev=False,
        prog="twitter reply",
        description="Reply to a tweet using text read exactly from stdin.",
        epilog="Inline reply text is not accepted; stdin is required.",
    )
    p.add_argument("tweet", help="Tweet ID or URL to reply to")
    p.add_argument("inline_text", nargs="*", help=argparse.SUPPRESS)
    p.add_argument("-m", "--media", action="append", default=[], metavar="FILE",
                   help="Image to attach (png/jpg/webp/gif); repeat for up to 4")
    args = p.parse_args(argv)

    reject_inline_text(p, args.inline_text, label="reply text")
    _check_media(p, args.media)
    text = read_stdin_text(p, label="reply text")
    _post_text(text, reply=args.tweet, media=args.media)


def delete(argv):
    """Delete one of your own tweets."""
    p = argparse.ArgumentParser(allow_abbrev=False, prog="twitter delete")
    p.add_argument("tweet", help="Tweet ID or URL")
    args = p.parse_args(argv)

    tweet_id = require_tweet_ref(args.tweet)
    graphql_post(
        Q["DeleteTweet"], "DeleteTweet",
        {"tweet_id": tweet_id, "dark_request": False},
    )
    unrecord_agent_tweet(tweet_id)
    print("Deleted.")
