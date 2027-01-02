"""Reading commands — timeline, tweet, search, profile, etc."""

import argparse
import sys

from src.api import error_codes, graphql_get, rest_get, xweb_query_get
from src.parse import parse_feedback, parse_timeline_entries, parse_tweet
from src.format import format_timeline, format_tweet
from src.helpers import (
    Q, DM_PARAMS, require_tweet_ref, compact_num, resolve_user_id,
    format_dm_time,
)
from src.payload import read_stdin_text, reject_inline_text


def _positive_count(value):
    count = int(value)
    if count < 1:
        raise argparse.ArgumentTypeError("count must be at least 1")
    return count


def _fetch(request, *args):
    """Read commands only. Transport exceptions may contain private request URLs."""
    try:
        return request(*args)
    except OSError as e:
        if isinstance(e, TimeoutError) or "timed out" in str(e).lower() or "timeout" in str(e).lower():
            raise RuntimeError("Read from X timed out. Try again later.") from None
        raise RuntimeError(f"Could not read from X ({type(e).__name__}).") from None


def _field(data, *path):
    for key in path:
        if not isinstance(data, dict):
            return None
        data = data.get(key)
    return data


def _read_error(data, command, fallback):
    if _field(data, "errors"):
        codes = ", ".join(map(str, error_codes(data)))
        detail = f" (code {codes})" if codes else ""
        return RuntimeError(f"twitter {command}: X returned an error{detail}.")
    return RuntimeError(f"twitter {command}: {fallback}")


def _timeline(data, command, *path):
    instructions = _field(data, "data", *path, "instructions")
    if not isinstance(instructions, list):
        raise _read_error(data, command, "X did not return timeline instructions.")
    entries = []
    for inst in instructions:
        if not isinstance(inst, dict):
            raise _read_error(data, command, "Invalid timeline instruction.")
        # x-web uses __typename and legacy timelines use type. A cache
        # instruction can precede one or more batches of actual entries.
        if (inst.get("type") or inst.get("__typename")) == "TimelineAddEntries":
            if not isinstance(inst.get("entries"), list):
                raise _read_error(data, command, "Invalid timeline entries.")
            entries.extend(inst["entries"])
    items, cursors = parse_timeline_entries(entries)
    if data.get("errors"):
        error = _read_error(data, command, "")
        if not items:
            raise error
        print(f"Warning: {error} Results may be incomplete.", file=sys.stderr)
    return items, cursors


FEEDBACK_KEEP = 400  # posts; X's feedback addresses are only good for a recent timeline


def _feedback_file():
    from src.accounts import account_dir

    return account_dir() / "timeline-feedback.json"


def saved_feedback():
    """{tweet ID: {"handle", "choices"}} from the home timelines read lately."""
    import json

    try:
        data = json.loads(_feedback_file().read_text())
    except (OSError, ValueError):
        return {}
    return data if isinstance(data, dict) else {}


def remember_feedback(urt, tweets):
    """Keep each post's feedback addresses for ``twitter not-interested``."""
    from src.accounts import write_secure_json

    entries = [entry for inst in urt["instructions"] for entry in inst.get("entries") or ()]
    found = parse_feedback(urt, entries)
    if not found:
        return
    handles = {tweet["id"]: tweet["handle"] for tweet in tweets if tweet.get("id")}
    saved = saved_feedback()
    saved.update({post: {"handle": handles.get(post, ""), "choices": choices} for post, choices in found.items()})
    newest = sorted(saved, key=int, reverse=True)
    keep = set(found) | set(newest[:FEEDBACK_KEEP])
    try:
        write_secure_json(_feedback_file(), {post: saved[post] for post in saved if post in keep})
    except OSError:
        pass


def timeline(argv):
    """Fetch and display the home timeline."""
    p = argparse.ArgumentParser(allow_abbrev=False, prog="twitter timeline")
    p.add_argument("-n", "--count", "--limit", type=_positive_count, default=20, help="Number of tweets")
    p.add_argument("-c", "--cursor", type=str, help="Pagination cursor")
    p.add_argument("-l", "--latest", action="store_true", help="Chronological instead of algorithmic")
    args = p.parse_args(argv)

    variables = {
        "count": args.count,
        "includePromotedContent": False,
        "requestContext": "launch",
        "withCommunity": True,
    }
    if args.cursor:
        variables["cursor"] = args.cursor

    op = "HomeLatestTimeline" if args.latest else "HomeTimeline"
    data = _fetch(graphql_get, Q[op], op, variables)

    tweets, cursors = _timeline(data, "timeline", "home", "home_timeline_urt")
    remember_feedback(_field(data, "data", "home", "home_timeline_urt"), tweets)

    print(format_timeline(tweets, cursors))


def tweet(argv):
    """View a single tweet by ID or URL."""
    p = argparse.ArgumentParser(allow_abbrev=False, prog="twitter tweet")
    p.add_argument("tweet", help="Tweet ID or URL")
    args = p.parse_args(argv)

    tweet_id = require_tweet_ref(args.tweet)

    variables = {
        "tweetId": tweet_id,
        "withCommunity": True,
        "includePromotedContent": False,
        "withVoice": True,
    }

    data = _fetch(graphql_get, Q["TweetResultByRestId"], "TweetResultByRestId", variables)
    result = _field(data, "data", "tweetResult", "result")
    parsed = parse_tweet(result)

    if parsed:
        print(format_tweet(parsed))
    else:
        raise _read_error(data, "tweet", "Tweet not found or could not be parsed.")


def search_data(query, count, cursor, latest):
    """Raw search response: X's new web client's query, else the legacy one."""
    product = "Latest" if latest else "Top"
    data = xweb_query_get("SearchByRawQuery", {
        "rawQuery": query, "product": product, "querySource": "typed_query",
        "count": count, "cursor": cursor, "withMediaGridTweet": False,
    })
    if data is not None:
        return data
    variables = {"rawQuery": query, "count": count, "querySource": "typed_query", "product": product}
    if cursor:
        variables["cursor"] = cursor
    return graphql_get(Q["SearchTimeline"], "SearchTimeline", variables)


def search(argv):
    """Search tweets by keyword, hashtag, or advanced query."""
    p = argparse.ArgumentParser(allow_abbrev=False, prog="twitter search")
    p.add_argument("query", nargs="+", help="Search query (use -- before terms starting with a dash)")
    p.add_argument("-n", "--count", "--limit", type=_positive_count, default=20, help="Number of results")
    p.add_argument("-c", "--cursor", type=str, help="Pagination cursor")
    p.add_argument("-l", "--latest", action="store_true", help="Sort by latest")
    # Older argparse versions lose the option terminator in intermixed mode.
    args = p.parse_args(argv) if "--" in argv else p.parse_intermixed_args(argv)
    query = " ".join(args.query)
    if not query.strip():
        p.error("provide a non-empty search query")

    data = _fetch(search_data, query, args.count, args.cursor, args.latest)

    tweets, cursors = _timeline(data, "search", "search_by_raw_query", "search_timeline", "timeline")

    if not tweets:
        print(f"No results for: {query}")
    else:
        print(format_timeline(tweets, cursors))


def _lookup_user(target, command):
    screen_name = target.lstrip("@")
    variables = {"screen_name": screen_name, "withSafetyModeUserFields": True}
    data = _fetch(graphql_get, Q["UserByScreenName"], "UserByScreenName", variables)
    result = _field(data, "data", "user", "result")
    if not isinstance(result, dict) or not result or (command == "tweets" and not result.get("rest_id")):
        raise _read_error(data, command, f"User @{screen_name} not found.")
    return result


def profile(argv):
    """View a user's profile info."""
    p = argparse.ArgumentParser(allow_abbrev=False, prog="twitter profile")
    p.add_argument("user", help="Username (with or without @)")
    args = p.parse_args(argv)

    user_result = _lookup_user(args.user, "profile")
    user_core = user_result.get("core", {})
    user_legacy = user_result.get("legacy", {})
    bio = (
        user_result.get("profile_bio", {}).get("description", "")
        or user_legacy.get("description", "")
    )
    location = (
        user_result.get("location", {}).get("location", "")
        or user_legacy.get("location", "")
    )

    name = user_core.get("name") or user_legacy.get("name", "?")
    handle = user_core.get("screen_name") or user_legacy.get("screen_name", "?")
    verified = user_result.get("is_blue_verified", False)

    relationship_counts = user_result.get("relationship_counts", {})
    followers = relationship_counts.get("followers", user_legacy.get("followers_count", 0))
    following = relationship_counts.get("following", user_legacy.get("friends_count", 0))
    tweets_count = user_result.get("tweet_counts", {}).get("tweets", user_legacy.get("statuses_count", 0))
    created = user_core.get("created_at", "")

    v_mark = " ✓" if verified else ""
    print(f"@{handle} ({name}){v_mark}")
    if bio:
        print(f"  {bio}")
    if location:
        print(f"  📍 {location}")
    print(f"  Joined: {created}")
    print(
        f"  {compact_num(followers)} followers · "
        f"{compact_num(following)} following · "
        f"{compact_num(tweets_count)} tweets"
    )


def tweets(argv):
    """View a user's tweets."""
    p = argparse.ArgumentParser(allow_abbrev=False, prog="twitter tweets")
    p.add_argument("user", help="Username (with or without @)")
    p.add_argument("-n", "--count", "--limit", type=_positive_count, default=20, help="Number of tweets")
    p.add_argument("-c", "--cursor", type=str, help="Pagination cursor")
    p.add_argument("--replies", action="store_true", help="Include replies")
    args = p.parse_args(argv)

    user_id = _lookup_user(args.user, "tweets")["rest_id"]

    variables = {
        "userId": user_id,
        "count": args.count,
        "includePromotedContent": False,
        "withQuickPromoteEligibilityTweetFields": True,
        "withVoice": True,
        "withV2Timeline": True,
    }
    if args.cursor:
        variables["cursor"] = args.cursor

    op = "UserTweetsAndReplies" if args.replies else "UserTweets"
    data = _fetch(graphql_get, Q[op], op, variables)

    items, cursors = _timeline(data, "tweets", "user", "result", "timeline", "timeline")

    if not items:
        print(f"No tweets found for @{args.user.lstrip('@')}")
    else:
        print(format_timeline(items, cursors))


def thread(argv):
    """View a full thread/conversation around a tweet."""
    p = argparse.ArgumentParser(allow_abbrev=False, prog="twitter thread")
    p.add_argument("tweet", help="Tweet ID or URL (any tweet in the thread)")
    args = p.parse_args(argv)

    tweet_id = require_tweet_ref(args.tweet)

    variables = {
        "focalTweetId": tweet_id,
        "with_rux_injections": False,
        "includePromotedContent": False,
        "withCommunity": True,
        "withQuickPromoteEligibilityTweetFields": True,
        "withBirdwatchNotes": True,
        "withVoice": True,
        "withV2Timeline": True,
    }

    data = _fetch(graphql_get, Q["TweetDetail"], "TweetDetail", variables)

    items, cursors = _timeline(data, "thread", "threaded_conversation_with_injections_v2")

    if not items:
        raise _read_error(data, "thread", "Thread not found or could not be parsed.")
    else:
        print(format_timeline(items, cursors))


def notifications(argv):
    """View recent notifications."""
    p = argparse.ArgumentParser(allow_abbrev=False, prog="twitter notifications")
    p.add_argument("-n", "--count", "--limit", type=_positive_count, default=20, help="Number of notifications")
    p.add_argument("-c", "--cursor", type=str, help="Pagination cursor")
    args = p.parse_args(argv)

    variables = {
        "timeline_type": "All",
        "count": args.count,
    }
    if args.cursor:
        variables["cursor"] = args.cursor

    data = _fetch(
        graphql_get,
        Q["NotificationsTimeline"], "NotificationsTimeline", variables,
    )

    items, cursors = _timeline(
        data, "notifications", "viewer_v2", "user_results", "result", "notification_timeline", "timeline",
    )

    if not items:
        print("No notifications found.")
    else:
        print(format_timeline(items, cursors))


def bookmarks(argv):
    """List bookmarked tweets."""
    p = argparse.ArgumentParser(allow_abbrev=False, prog="twitter bookmarks")
    p.add_argument("-n", "--count", "--limit", type=_positive_count, default=20, help="Number of bookmarks")
    p.add_argument("-c", "--cursor", type=str, help="Pagination cursor")
    args = p.parse_args(argv)

    variables = {
        "count": args.count,
        "includePromotedContent": False,
    }
    if args.cursor:
        variables["cursor"] = args.cursor

    data = _fetch(graphql_get, Q["Bookmarks"], "Bookmarks", variables)

    items, cursors = _timeline(data, "bookmarks", "bookmark_timeline_v2", "timeline")

    if not items:
        print("No bookmarks found.")
    else:
        print(format_timeline(items, cursors))


def trending(argv):
    """View trending topics."""
    p = argparse.ArgumentParser(allow_abbrev=False, prog="twitter trending")
    p.add_argument("-n", "--count", "--limit", type=_positive_count, default=20, help="Number of trends")
    args = p.parse_args(argv)

    # Step 1: fetch ExplorePage to get the trending timeline ID
    data = _fetch(
        graphql_get,
        Q["ExplorePage"], "ExplorePage",
        {"count": 20, "includePromotedContent": False},
    )

    timelines = _field(data, "data", "explore_page", "body", "timelines") or []

    trending_id = None
    for t in timelines:
        if _field(t, "id") == "trending":
            trending_id = _field(t, "timeline", "id")
            break

    if not trending_id:
        raise _read_error(data, "trending", "Could not find trending timeline.")

    # Step 2: fetch the trending timeline
    data = _fetch(
        graphql_get,
        Q["GenericTimelineById"], "GenericTimelineById",
        {
            "timelineId": trending_id,
            "count": args.count,
            "withQuickPromoteEligibilityTweetFields": True,
        },
    )

    items, cursors = _timeline(data, "trending", "timeline", "timeline")

    if not items:
        print("No trending topics found.")
    else:
        print(format_timeline(items, cursors))


def dms(argv):
    """List DM conversations."""
    p = argparse.ArgumentParser(allow_abbrev=False, prog="twitter dms")
    args = p.parse_args(argv)

    data = rest_get("/1.1/dm/inbox_initial_state.json", DM_PARAMS)
    inbox = data.get("inbox_initial_state", {})
    users = inbox.get("users", {})
    convos = inbox.get("conversations", {})
    entries = inbox.get("entries", [])

    # Build user map
    user_map = {}
    for uid, u in users.items():
        user_map[uid] = {
            "name": u.get("name", uid),
            "handle": u.get("screen_name", uid),
        }

    # Build last message per conversation
    last_msg = {}
    for entry in entries:
        msg = entry.get("message", {})
        conv_id = msg.get("conversation_id", "")
        md = msg.get("message_data", {})
        time_ms = msg.get("time", "0")
        if conv_id not in last_msg or int(time_ms) > int(last_msg[conv_id]["time"]):
            last_msg[conv_id] = {
                "sender": md.get("sender_id", ""),
                "text": md.get("text", ""),
                "time": time_ms,
            }

    results = []
    for conv_id, conv in convos.items():
        participants = conv.get("participants", [])
        others = []
        for pt in participants:
            uid = pt["user_id"]
            if uid in user_map:
                others.append(user_map[uid])
        lm = last_msg.get(conv_id, {})
        results.append({
            "conversation_id": conv_id,
            "participants": others,
            "last_message": lm.get("text", ""),
            "last_sender": user_map.get(lm.get("sender", ""), {}).get("handle", "?"),
            "last_time": format_dm_time(lm.get("time", "")),
            "type": conv.get("type", ""),
        })

    if not results:
        print("No conversations found.")
    else:
        for r in results:
            names = " & ".join(
                f"@{pt['handle']} ({pt['name']})" for pt in r["participants"]
            )
            print(f"💬 {names}")
            print(f"   ID: {r['conversation_id']}")
            if r["last_message"]:
                preview = r["last_message"][:100]
                if len(r["last_message"]) > 100:
                    preview += "..."
                print(f"   [{r['last_time']}] @{r['last_sender']}: {preview}")
            print()


def dm(argv):
    """Read or send a DM in a conversation."""
    p = argparse.ArgumentParser(
        allow_abbrev=False,
        prog="twitter dm",
        description="Read a DM conversation, or send exact stdin text with --send.",
        epilog="Inline DM text is not accepted. Stdin is read only when --send is present.",
    )
    p.add_argument("conversation", help="Conversation ID or @username")
    p.add_argument("inline_text", nargs="*", help=argparse.SUPPRESS)
    p.add_argument(
        "-s",
        "--send",
        action="store_true",
        help="Send a DM using text read exactly from stdin",
    )
    # Python 3.12 can leave text after --send unparsed. Don't let
    # argparse echo the rejected DM in an "unrecognized arguments" error.
    args, extra = p.parse_known_args(argv)
    if extra:
        if args.send:
            reject_inline_text(p, extra, label="DM text")
        p.error("unrecognized arguments: " + " ".join(extra))

    if args.inline_text:
        if args.send:
            reject_inline_text(p, args.inline_text, label="DM text")
        p.error("to send DM text, use --send and provide the text via stdin")

    if args.send:
        text = read_stdin_text(p, label="DM text")
        _dm_send(args.conversation, text)
        return

    # Otherwise, read the conversation
    conv_id = _resolve_dm_conv_id(args.conversation)

    data = rest_get(f"/1.1/dm/conversation/{conv_id}.json", DM_PARAMS)
    conv = data.get("conversation_timeline", {})
    entries = conv.get("entries", [])
    users = conv.get("users", {})

    user_map = {}
    for uid, u in users.items():
        user_map[uid] = u.get("screen_name", uid)

    messages = []
    for entry in entries:
        msg = entry.get("message", {})
        md = msg.get("message_data", {})
        if not md:
            continue
        sender_id = md.get("sender_id", "")
        messages.append({
            "sender": user_map.get(sender_id, sender_id),
            "text": md.get("text", ""),
            "time": format_dm_time(msg.get("time", "")),
            "id": entry.get("message", {}).get("id", ""),
        })

    if not messages:
        print("No messages in this conversation.")
    else:
        for m in messages:
            print(f"[{m['time']}] @{m['sender']}: {m['text']}")


def _one_to_one_conversation(user_id):
    """The existing 1:1 conversation with user_id, never a group that includes them."""
    data = rest_get("/1.1/dm/inbox_initial_state.json", DM_PARAMS)
    convos = data.get("inbox_initial_state", {}).get("conversations", {})
    for cid, conv in convos.items():
        if conv.get("type") != "ONE_TO_ONE":
            continue
        pids = [str(pt.get("user_id")) for pt in conv.get("participants", [])]
        if str(user_id) in pids:
            return cid
    return None


def _resolve_dm_conv_id(ref):
    """Resolve a @username or conversation ID to a conversation ID."""
    if ref.replace("-", "").isdigit():
        return ref

    user_id, _ = resolve_user_id(ref)
    conv_id = _one_to_one_conversation(user_id)
    if conv_id:
        return conv_id

    print(f"No 1:1 conversation found with @{ref.lstrip('@')}", file=sys.stderr)
    sys.exit(1)


def _dm_send(conversation, text):
    """Send a DM to @user (their 1:1 conversation) or to an explicit conversation ID."""
    import uuid

    from src.api import rest_post

    payload = {
        "text": text,
        "cards_platform": "Web-12",
        "include_cards": 1,
        "include_quote_count": True,
        "dm_users": False,
        "request_id": str(uuid.uuid4()),
    }
    if conversation.replace("-", "").isdigit():
        payload["conversation_id"] = conversation
        destination = f"conversation {conversation}"
    else:
        handle = conversation.lstrip("@")
        user_id, _ = resolve_user_id(handle)
        conv_id = _one_to_one_conversation(user_id)
        if conv_id:
            payload["conversation_id"] = conv_id
            destination = f"@{handle} (1:1 conversation {conv_id})"
        else:
            payload["recipient_ids"] = [user_id]
            destination = f"@{handle} (user {user_id}, new 1:1 conversation)"

    rest_post("/1.1/dm/new2.json", payload)
    print(f"DM sent to {destination}.")
