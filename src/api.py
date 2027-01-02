"""Twitter/X internal API client: requests exactly as the web client sends them.

Every request presents one browser identity (``fingerprint``) over Chrome's
TLS/HTTP2 (``transport``), signed with an x-client-transaction-id and using
the query IDs and feature switches of the live web client (``webclient``).
Reads are paced by ``read_guard``; writes pass ``write_guard`` before anything
is sent.
"""

import json
import time
import urllib.parse

from src import fingerprint, read_guard, transport, webclient
from src.auth import get_tokens
from src.write_guard import ensure_writes_allowed, record_write_error

API_ORIGIN = "https://x.com"
# Every request has a deadline: a stalled read must not hang a command, or the
# notify daemon's single polling loop, forever.
HTTP_TIMEOUT_SECONDS = transport.TIMEOUT_SECONDS


class TwitterAPIError(RuntimeError):
    """An error response from X, with its HTTP status and X error codes."""

    def __init__(self, status, codes=(), message=""):
        self.status = status
        self.codes = frozenset(int(code) for code in codes)
        super().__init__(f"HTTP {status}: {message}")


def error_codes(payload):
    """X error codes in a response body (GraphQL often returns them with HTTP 200)."""
    errors = payload.get("errors") if isinstance(payload, dict) else None
    codes = []
    for error in errors if isinstance(errors, list) else []:
        code = error.get("code") if isinstance(error, dict) else None
        if isinstance(code, int) or (isinstance(code, str) and code.isdigit()):
            codes.append(int(code))
    return codes


# Feature flags required by most GraphQL endpoints (captured 2026-03-01)
DEFAULT_FEATURES = {
    "rweb_video_screen_enabled": False,
    "profile_label_improvements_pcf_label_in_post_enabled": True,
    "responsive_web_profile_redirect_enabled": False,
    "rweb_tipjar_consumption_enabled": False,
    "verified_phone_label_enabled": False,
    "creator_subscriptions_tweet_preview_api_enabled": True,
    "responsive_web_graphql_timeline_navigation_enabled": True,
    "responsive_web_graphql_skip_user_profile_image_extensions_enabled": False,
    "premium_content_api_read_enabled": False,
    "communities_web_enable_tweet_community_results_fetch": True,
    "c9s_tweet_anatomy_moderator_badge_enabled": True,
    "responsive_web_grok_analyze_button_fetch_trends_enabled": False,
    "responsive_web_grok_analyze_post_followups_enabled": True,
    "responsive_web_jetfuel_frame": True,
    "responsive_web_grok_share_attachment_enabled": True,
    "responsive_web_grok_annotations_enabled": True,
    "articles_preview_enabled": True,
    "responsive_web_edit_tweet_api_enabled": True,
    "graphql_is_translatable_rweb_tweet_is_translatable_enabled": True,
    "view_counts_everywhere_api_enabled": True,
    "longform_notetweets_consumption_enabled": True,
    "responsive_web_twitter_article_tweet_consumption_enabled": True,
    "tweet_awards_web_tipping_enabled": False,
    "content_disclosure_indicator_enabled": True,
    "content_disclosure_ai_generated_indicator_enabled": True,
    "responsive_web_grok_show_grok_translated_post": False,
    "responsive_web_grok_analysis_button_from_backend": True,
    "post_ctas_fetch_enabled": True,
    "freedom_of_speech_not_reach_fetch_enabled": True,
    "standardized_nudges_misinfo": True,
    "tweet_with_visibility_results_prefer_gql_limited_actions_policy_enabled": True,
    "longform_notetweets_rich_text_read_enabled": True,
    "longform_notetweets_inline_media_enabled": True,
    "responsive_web_grok_image_annotation_enabled": True,
    "responsive_web_grok_imagine_annotation_enabled": True,
    "responsive_web_grok_community_note_auto_translation_is_enabled": False,
    "responsive_web_enhance_cards_enabled": False,
}


def _snapshot(tokens):
    """The live web-client snapshot for these tokens' account, or None."""
    if "alias" not in tokens:
        return None  # credentials being verified before they are saved
    try:
        return webclient.load(tokens, tokens["alias"])
    except webclient.WebClientError:
        return None


def _send(method, path, tokens, *, query=None, body=None, content_type="application/json",
          referer=None, snapshot=None, allow_fallback=True, url=None, site="same-origin"):
    """One API request; returns parsed JSON or raises TwitterAPIError.

    ``path`` is signed into the transaction ID; ``url`` defaults to x.com + path.
    """
    reading = tokens.get("alias") if method == "GET" else None
    operation = path.rsplit("/", 1)[-1]
    if reading:
        read_guard.wait_turn(reading, operation)
    txid = webclient.transaction_id(snapshot, method, path) if snapshot else None
    url = (url or API_ORIGIN + path) + (f"?{urllib.parse.urlencode(query)}" if query else "")
    headers = fingerprint.api_headers(
        tokens, method=method, txid=txid, referer=referer, content_type=content_type, site=site,
    )
    if site != "same-origin":
        _preflight(method, url, headers, tokens)
    response = transport.request(method, url, headers=headers, data=body, allow_fallback=allow_fallback)
    text = response.text()
    try:
        data = json.loads(text) if text else {}
    except ValueError:
        data = None
    if reading:
        read_guard.note_answer(reading, error_codes(data), f"X's answer to {operation}", operation,
                               status=response.status, headers=response.headers)
    if response.status >= 400:
        raise TwitterAPIError(response.status, error_codes(data), text[:500])
    if data is None:
        raise TwitterAPIError(response.status, (), f"non-JSON response: {text[:200]}")
    return data


def _graphql(operation_name, query_hash, features, snapshot):
    live = webclient.operation(snapshot, operation_name) if snapshot else None
    if live:
        return live
    return query_hash, features or DEFAULT_FEATURES


def graphql_get(query_hash, operation_name, variables, features=None, *, tokens=None):
    """Make an authenticated GET request to a Twitter GraphQL endpoint.

    Uses the selected account unless explicit tokens are given.  The live
    client's query ID and features win over the hardcoded fallbacks.
    """
    tokens = tokens or get_tokens()
    snapshot = _snapshot(tokens)
    query_id, features = _graphql(operation_name, query_hash, features, snapshot)
    query = {
        "variables": json.dumps(variables, separators=(",", ":")),
        "features": json.dumps(features, separators=(",", ":")),
    }
    return _send(
        "GET", f"/i/api/graphql/{query_id}/{operation_name}", tokens, query=query,
        referer=fingerprint.REFERERS.get(operation_name), snapshot=snapshot,
    )


def xweb_query_get(operation_name, variables, *, tokens=None):
    """Run an x-web read query the way the live client sends it, or None.

    None means the live client is not x-web or does not carry this query: the
    caller then falls back to the legacy x.com/i/api endpoint.  The x-web client
    sends Relay queries to api.x.com/graphql/<id>/<name> with every variable
    (including its Relay provided ones, filled in here) in ``variables`` and
    no feature flags.
    """
    tokens = tokens or get_tokens()
    snapshot = _snapshot(tokens)
    if snapshot is None or webclient.layout(snapshot) != "x-web":
        return None
    query_id = webclient.read_query_id(snapshot, operation_name)
    if not query_id and not snapshot.get("routes_scanned"):
        # A snapshot taken before this tool looked in route chunks: refresh it once.
        try:
            snapshot = webclient.load(tokens, tokens["alias"], refresh=True)
        except webclient.WebClientError:
            return None
        query_id = webclient.read_query_id(snapshot, operation_name)
    if not query_id:
        return None
    path = f"/graphql/{query_id}/{operation_name}"
    variables = {**webclient.provided_variables(snapshot, operation_name), **variables}
    return _send(
        "GET", path, tokens, query={"variables": json.dumps(variables, separators=(",", ":"))},
        snapshot=snapshot, url=webclient.XWEB_API_ORIGIN + path, site="same-site",
    )


# Chrome caches a CORS preflight for at most two hours (api.x.com allows 20 days).
PREFLIGHT_TTL = 2 * 60 * 60


def _preflight_file(tokens):
    from src.accounts import account_dir

    return account_dir(tokens.get("alias")) / "preflight.json"


def _preflight(method, url, headers, tokens):
    """Send the CORS preflight a browser would, unless one is still cached."""
    path = _preflight_file(tokens)
    try:
        cache = json.loads(path.read_text())
    except (OSError, ValueError):
        cache = {}
    now = time.time()
    cache = {key: until for key, until in cache.items() if isinstance(until, (int, float)) and until > now}
    key = f"{method.upper()} {url}"
    if key in cache:
        return
    try:
        response = transport.request(
            "OPTIONS", url, headers=fingerprint.preflight_headers(method=method, headers=headers),
            allow_fallback=False,
        )
    except OSError as error:
        raise TwitterAPIError(0, (), f"CORS preflight failed ({error}); nothing was sent") from error
    if not 200 <= response.status < 300:
        raise TwitterAPIError(response.status, (), "CORS preflight refused; nothing was sent")
    cache[key] = now + PREFLIGHT_TTL
    try:
        from src.accounts import write_secure_json

        write_secure_json(path, cache)
    except OSError:
        pass


def graphql_post(query_hash, operation_name, variables, features=None, *, tokens=None):
    """Make an authenticated GraphQL mutation (a write), as the live client sends it.

    Returns parsed JSON response.
    """
    tokens = tokens or get_tokens()
    snapshot = ensure_writes_allowed(operation_name, tokens)
    request = webclient.write_request(snapshot, operation_name, variables)
    body = json.dumps(request["body"], separators=(",", ":")).encode("utf-8")
    data = _send_write(
        "POST", request["path"], tokens, operation_name,
        body=body, snapshot=snapshot, url=request["url"], site=request["site"],
    )
    field = request["field"]
    if field and ((data.get("data") if isinstance(data, dict) else None) or {}).get(field) is None:
        raise TwitterAPIError(
            200, (), f"Outcome unclear: X's answer to {operation_name} has no {field} "
                     f"({json.dumps(data)[:200]}); check before retrying."
        )
    return data


def _send_write(method, path, tokens, operation, **kwargs):
    """Send one write; X errors (even with HTTP 200) raise, and may pause writes."""
    try:
        data = _send(method, path, tokens, allow_fallback=False, **kwargs)
    except TwitterAPIError as error:
        record_write_error(error.codes, str(error), operation)
        raise
    except OSError as error:
        raise TwitterAPIError(
            0, (), f"Outcome unknown: the connection failed during {operation} ({error}); "
                   "X may have applied it. Check before retrying."
        ) from error
    if isinstance(data, dict) and data.get("errors"):
        codes = error_codes(data)
        messages = "; ".join(
            str(err.get("message") or err) for err in data["errors"] if isinstance(err, dict)
        ) or json.dumps(data["errors"])[:300]
        record_write_error(codes, messages, operation)
        raise TwitterAPIError(200, codes, messages)
    return data


def rest_get(endpoint, params=None, *, tokens=None):
    """Make an authenticated GET request to a Twitter REST endpoint.

    endpoint should start with / (e.g. /1.1/account/settings.json)
    Returns parsed JSON response.
    """
    tokens = tokens or get_tokens()
    return _send("GET", f"/i/api{endpoint}", tokens, query=params, snapshot=_snapshot(tokens))


def rest_post(endpoint, body=None, form=False, *, tokens=None):
    """Make an authenticated POST request to a Twitter REST endpoint (a write).

    If form=True, sends body as x-www-form-urlencoded instead of JSON.
    This is required for legacy v1.1 endpoints like friendships/create.
    """
    tokens = tokens or get_tokens()
    snapshot = ensure_writes_allowed(endpoint, tokens)
    content_type = "application/json"
    if form and body:
        data = urllib.parse.urlencode(body).encode("utf-8")
        content_type = "application/x-www-form-urlencoded"
    elif body:
        data = json.dumps(body, separators=(",", ":")).encode("utf-8")
    else:
        data = None
    request = webclient.rest_write_request(snapshot, endpoint)
    answer = _send_write(
        "POST", request["path"], tokens, endpoint, body=data,
        content_type=content_type, snapshot=snapshot, url=request["url"], site=request["site"],
    )
    if request["site"] != "same-origin" and not (isinstance(answer, dict) and answer.get("id_str")):
        raise TwitterAPIError(
            200, (), f"Outcome unclear: X's answer to {endpoint} has no id_str "
                     f"({json.dumps(answer)[:200]}); check before retrying."
        )
    return answer


def send_feedback(feedback_url, undo=False, *, tokens=None):
    """Press one of the feedback choices a timeline attached to a post (a write).

    ``feedback_url`` is X's own, e.g. /2/timeline/feedback.json?feedback_type=DontLike&action_metadata=…
    The x-web client posts to it on api.x.com with the type repeated in the body.
    """
    endpoint, _, query = feedback_url.partition("?")
    query = urllib.parse.parse_qsl(query, keep_blank_values=True)
    kind = dict(query).get("feedback_type")
    if endpoint != webclient.FEEDBACK_PATH or not kind:
        raise ValueError("not a timeline feedback address")
    tokens = tokens or get_tokens()
    snapshot = ensure_writes_allowed(endpoint, tokens)
    request = webclient.rest_write_request(snapshot, endpoint)
    body = urllib.parse.urlencode({"feedback_type": kind, "undo": "true" if undo else "false"}).encode()
    return _send_write(
        "POST", request["path"], tokens, endpoint, query=query, body=body,
        content_type="application/x-www-form-urlencoded;charset=UTF-8", snapshot=snapshot,
        url=request["url"], site=request["site"],
    )


# ---- media upload (x-web: upload.x.com, INIT / APPEND / FINALIZE, parameters in the query string)

UPLOAD_PATH = "/i/media/upload.json"
UPLOAD_URL = "https://upload.x.com" + UPLOAD_PATH
UPLOAD_SEGMENT = 4 * 1024 * 1024            # the web client's segment size for images
UPLOAD_TYPES = {".png": "image/png", ".jpg": "image/jpeg", ".jpeg": "image/jpeg", ".webp": "image/webp",
                ".gif": "image/gif"}
UPLOAD_MAX_IMAGE = 5 * 1024 * 1024


def _multipart(field, payload):
    """A browser-style multipart/form-data body with one file field: (body, content type)."""
    import secrets
    import string

    alphabet = string.ascii_letters + string.digits
    boundary = "----WebKitFormBoundary" + "".join(secrets.choice(alphabet) for _ in range(16))
    head = (f"--{boundary}\r\nContent-Disposition: form-data; name=\"{field}\"; filename=\"blob\"\r\n"
            f"Content-Type: application/octet-stream\r\n\r\n").encode()
    return head + payload + f"\r\n--{boundary}--\r\n".encode(), f"multipart/form-data; boundary={boundary}"


def upload_media(path, *, tokens=None):
    """Upload one image the way the x-web composer does; returns its media_id string.

    Every request is a write: it passes the write guard first, and X's errors
    record lockouts like any other write.
    """
    import os

    ext = os.path.splitext(path)[1].lower()
    media_type = UPLOAD_TYPES.get(ext)
    if not media_type:
        raise ValueError(f"unsupported media type {ext or '(none)'}: use one of {', '.join(sorted(UPLOAD_TYPES))}")
    with open(path, "rb") as f:
        data = f.read()
    if not data:
        raise ValueError(f"{path} is empty")
    if media_type != "image/gif" and len(data) > UPLOAD_MAX_IMAGE:
        raise ValueError(f"{path} is {len(data)} bytes; X takes images up to {UPLOAD_MAX_IMAGE} bytes")
    tokens = tokens or get_tokens()
    snapshot = ensure_writes_allowed(UPLOAD_PATH, tokens)
    category = "tweet_gif" if media_type == "image/gif" else "tweet_image"

    def call(query, body=None, content_type="application/x-www-form-urlencoded"):
        return _send_write(
            "POST", UPLOAD_PATH, tokens, f"media upload {query['command']}", query=query, body=body,
            content_type=content_type, snapshot=snapshot, url=UPLOAD_URL, site="same-site",
        )

    init = call({"command": "INIT", "total_bytes": str(len(data)), "media_type": media_type,
                 "media_category": category})
    media_id = init.get("media_id_string") if isinstance(init, dict) else None
    if not media_id:
        raise TwitterAPIError(200, (), f"media upload INIT gave no media_id ({json.dumps(init)[:200]})")
    for index, start in enumerate(range(0, len(data), UPLOAD_SEGMENT)):
        body, content_type = _multipart("media", data[start:start + UPLOAD_SEGMENT])
        call({"command": "APPEND", "media_id": media_id, "segment_index": str(index)}, body, content_type)
    final = call({"command": "FINALIZE", "media_id": media_id})
    info = final.get("processing_info") if isinstance(final, dict) else None
    for _ in range(30):                        # images rarely need this; GIFs do
        if not info or info.get("state") in ("succeeded", None):
            break
        if info.get("state") == "failed":
            raise TwitterAPIError(200, (), f"media processing failed: {json.dumps(info)[:200]}")
        time.sleep(max(1, int(info.get("check_after_secs") or 1)))
        status = _send("GET", UPLOAD_PATH, tokens, query={"command": "STATUS", "media_id": media_id},
                       snapshot=snapshot, url=UPLOAD_URL, site="same-site")
        info = status.get("processing_info") if isinstance(status, dict) else None
    return media_id
