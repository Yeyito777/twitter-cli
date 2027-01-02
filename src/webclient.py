"""A snapshot of the live X web client, as a page load of x.com/home gives it.

X's web client signs every API call with an ``x-client-transaction-id``
derived from the page it was loaded from (the ``twitter-site-verification``
key and the loading-animation frames) and from key-byte indices in one of its
scripts.  It also sends each GraphQL operation under the query ID of the
deployed bundle.  This module loads ``x.com/home`` the way a browser tab does,
reads those values, and caches them per account.

Two client layouts exist; the snapshot's ``layout`` says which one was served:

- ``client-web`` (until Nov 2026): webpack ``responsive-web/client-web``
  bundles, GraphQL on ``x.com/i/api/graphql`` with feature switches, the
  indices in ``ondemand.s``.
- ``x-web`` (from Nov 18 2026): a Vite + Relay app.  The page loads
  ``x-web/x-web/entry-client-<hash>.js``; operations are Relay persisted
  queries (``params:{id,name,operationKind}``) sent to
  ``api.x.com/graphql/<id>/<name>`` with camelCase variables and no feature
  switches; the indices live in a small module the page loads directly.  The
  tool's reads keep the legacy endpoints (which X still serves); only the
  writes in ``XWEB_MUTATIONS`` / ``XWEB_REST_WRITES`` are sent the x-web way,
  and every other write stays paused on this layout.

Snapshots are cached:

- a working snapshot for SNAPSHOT_TTL (a tab's lifetime), then reloads;
- a failure for FAILURE_TTL, so a broken client is not re-fetched before
  every call (writes stay paused meanwhile, see ``write_guard``);
- the content-hashed scripts on disk forever (they never change).
"""

import base64
import hashlib
import json
import math
import os
import random
import re
import tempfile
import time
from pathlib import Path

from src import fingerprint, transport

SNAPSHOT_TTL = 45 * 60
FAILURE_TTL = 30 * 60
# Without a network (e.g. right after boot) nothing was asked of X: retry soon.
OFFLINE_FAILURE_TTL = 30
OFFLINE_ERRORS = ("DNSError", "Could not resolve host", "Network is unreachable")
HOME_URL = "https://x.com/home"
ASSET_BASE = "https://abs.twimg.com/responsive-web/client-web/"
XWEB_BASE = "https://abs.twimg.com/x-web/x-web/"
XWEB_ASSETS = XWEB_BASE + "assets/"
XWEB_GRAPHQL = "https://api.x.com/graphql"
XWEB_API_ORIGIN = "https://api.x.com"
# Lazy chunks fetched at most while looking for the write operations. The
# x-web client keeps growing: on Dec 15 2026 the composer's CreateTweet chunk
# sat past 150 lazy chunks (~430 scripts in all, 13 s with a warm asset cache),
# so 150 paused every post. Assets are content-hashed and cached on disk.
XWEB_MAX_CHUNKS = 800
# Tool write -> (x-web operation, {x-web variable: tool variable}, response field).
# A renames map of None sends the tool's variables unchanged (CreateTweet keeps
# its snake_case names on x-web).
XWEB_MUTATIONS = {
    "FavoriteTweet": ("FavoriteTweet", {"tweetId": "tweet_id"}, "favorite_tweet"),
    "UnfavoriteTweet": ("likeButtonControlUnfavoriteMutation", {"tweetId": "tweet_id"}, "unfavorite_tweet"),
    "CreateRetweet": ("CreateRetweet", {"tweetId": "tweet_id"}, "create_retweet"),
    "DeleteRetweet": ("retweetButtonUnretweetMutation", {"tweetId": "source_tweet_id"}, "unretweet"),
    "CreateBookmark": ("BookmarkAdd", {"tweetId": "tweet_id"}, "tweet_bookmark_put"),
    "DeleteBookmark": ("BookmarkDelete", {"tweetId": "tweet_id"}, "tweet_bookmark_delete"),
    "CreateTweet": ("CreateTweet", None, "create_tweet"),
    "CreateNoteTweet": ("createTweetNoteTweetMutation", None, "notetweet_create"),   # posts over 280
    "DeleteTweet": ("deleteTweetMutation", {"tweetId": "tweet_id"}, "delete_tweet"),
}
# Relay "provided variables": each x-web operation lists the ones it takes in
# ``params.providedVariables`` and the client fills them in from feature
# switches; the server rejects a request missing any of them (HTTP 422
# GRAPHQL_VALIDATION_FAILED "must be defined").  They only switch optional
# fields of the response on or off, so fixed values are safe: the viewer is
# logged in, every optional extra is left out.  The names come from the
# snapshot (``operations[name]["provided"]``); the table below is only for
# snapshots taken before the tool read them.
PROVIDED_TRUE = frozenset({"__relay_internal__pv__xclientsfeaturesappviewerisloggedinrelayprovider"})
_COMPOSER_PROVIDED = {
    "__relay_internal__pv__xclientsfeaturesappviewerisloggedinrelayprovider": True,
    "__relay_internal__pv__replydownvoteenabledrelayprovider": False,
    "__relay_internal__pv__xclientsfeaturestranslationgroktranslatedpostenabledrelayprovider": False,
    "__relay_internal__pv__xclientsfeaturestweetcomponentspostctapostctafetchenabledrelayprovider": False,
    "__relay_internal__pv__xclientsfeaturestweetcomponentsgrokanalyzepostrelayprovider": False,
    "__relay_internal__pv__xclientsfeaturestranslationnoteautotranslationenabledrelayprovider": False,
    "__relay_internal__pv__liveeventpostcontextenabledrelayprovider": False,
    "__relay_internal__pv__xclientsfeaturestweetsportspostcontextenabledrelayprovider": False,
}
FALLBACK_PROVIDED = {   # x-web operation -> provided variables
    "SearchByRawQuery": {
        **_COMPOSER_PROVIDED, "__relay_internal__pv__timelineuserbioautotranslationrelayprovider": False},
    "CreateTweet": _COMPOSER_PROVIDED,
    "createTweetNoteTweetMutation": _COMPOSER_PROVIDED,
}
# REST writes the x-web client sends to api.x.com (form body user_id=...), and the media upload.
XWEB_REST_WRITES = (
    "/1.1/friendships/create.json", "/1.1/friendships/destroy.json",
    "/1.1/mutes/users/create.json", "/1.1/mutes/users/destroy.json",
    "/1.1/blocks/create.json", "/1.1/blocks/destroy.json",
    "/i/media/upload.json",   # on upload.x.com (api.upload_media), not api.x.com
)
# "Not interested in this post": the timeline itself hands out the address (a
# feedback_url per post), so no script names it. The live client carries it as
# long as its feedback code, recognised by this mutation, is there.
FEEDBACK_PATH = "/2/timeline/feedback.json"
FEEDBACK_MARKER = "feedbackContextApplyMutation"
# Read queries the x-web client defines in a route's own chunk, not in a shared
# one: operation -> the route whose lazy loader (and its imports) carries it.
XWEB_ROUTE_QUERIES = {"SearchByRawQuery": "/search"}
XWEB_ROUTE_DEPTH = 2  # imports followed from the route chunk
# Pages whose bundles (and shared chunks) define GraphQL operations this tool
# uses outside main.js, e.g. HomeTimeline lives in a shared~…~bundle.HomeTimeline chunk.
OPERATION_PAGES = ("HomeTimeline", "Notifications", "Bookmarks")
# Constants of X's transaction-ID scheme (as in XClientTransaction).
TXID_EPOCH = 1682924400
TXID_KEYWORD = "obfiowerehiring"
TXID_EXTRA_BYTE = 3

_memory = {}
_last_asset_prune = {}


class WebClientError(RuntimeError):
    """The live web client could not be loaded or understood."""


# ─── Snapshot cache ────────────────────────────────────────


def _snapshot_file(alias):
    from src.accounts import account_dir

    return account_dir(alias) / "webclient.json"


def _asset_dir():
    root = os.environ.get("XDG_CACHE_HOME", "").strip() or str(Path.home() / ".cache")
    return Path(root) / "twitter-cli" / "assets"


def _read_json(path):
    try:
        return json.loads(path.read_text())
    except (OSError, ValueError):
        return None


def _write_cache(path, text):
    # The notifier and the CLI can refresh the same file concurrently.
    # Each writer must finish its own temporary file before publishing it.
    fd, tmp = tempfile.mkstemp(dir=path.parent, suffix=".tmp")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            f.write(text)
        os.replace(tmp, path)
    except BaseException:
        Path(tmp).unlink(missing_ok=True)
        raise


def _write_json(path, value):
    path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    _write_cache(path, json.dumps(value, separators=(",", ":")))


def load(tokens, alias, *, refresh=False):
    """The account's current web-client snapshot; raises WebClientError."""
    now = time.time()
    path = _snapshot_file(alias)
    cached = None if refresh else (_memory.get(path) or _read_json(path))
    if cached and isinstance(cached.get("fetched_at"), (int, float)):
        age = now - cached["fetched_at"]
        if cached.get("ok") and age < SNAPSHOT_TTL:
            _memory[path] = cached
            return cached
        error = str(cached.get("error"))
        ttl = OFFLINE_FAILURE_TTL if any(mark in error for mark in OFFLINE_ERRORS) else FAILURE_TTL
        if not cached.get("ok") and age < ttl:
            _memory[path] = cached
            raise WebClientError(f"{error} (cached; retried after {ttl} s)")
    try:
        snapshot = fetch(tokens)
    except Exception as e:
        failure = {"ok": False, "fetched_at": now, "error": f"{type(e).__name__}: {e}"[:500]}
        _memory[path] = failure
        try:
            _write_json(path, failure)
        except OSError:
            pass
        raise WebClientError(failure["error"]) from e
    _memory[path] = snapshot
    _write_json(path, snapshot)
    return snapshot


# ─── Fetching and parsing ──────────────────────────────────


def _asset(name, base=ASSET_BASE):
    """A content-hashed client script, from the disk cache or abs.twimg.com."""
    if not re.fullmatch(r"[\w.~-]+\.js", name):
        raise WebClientError(f"unexpected script name {name!r}")
    path = _asset_dir() / name
    try:
        text = path.read_text()
        os.utime(path)  # still in use: keep it past pruning
        return text
    except OSError:
        pass
    response = transport.request("GET", base + name, headers=fingerprint.script_headers())
    if response.status != 200:
        raise WebClientError(f"HTTP {response.status} loading {name}")
    text = response.text()
    path.parent.mkdir(parents=True, exist_ok=True)
    # One deployment can add hundreds of files. Avoid walking the whole
    # cache for each of them, while still pruning in long-lived notifiers.
    now = time.time()
    last = _last_asset_prune.get(path.parent)
    if last is None or not 0 <= now - last < SNAPSHOT_TTL:
        _prune_assets(path.parent)
        _last_asset_prune[path.parent] = now
    _write_cache(path, text)
    return text


ASSET_MAX_AGE = 30 * 24 * 60 * 60


def _prune_assets(directory):
    """Drop scripts of old client deployments; each new deploy adds ~2 MB."""
    cutoff = time.time() - ASSET_MAX_AGE
    for old in directory.glob("*.js"):
        try:
            if old.stat().st_mtime < cutoff:
                old.unlink()
        except OSError:
            pass


def _operation_chunks(html):
    names = re.findall(r'[,{]\d+:"((?:shared~)?bundle\.[\w.~-]+)"', html)
    wanted = {f"bundle.{page}" for page in OPERATION_PAGES}
    return sorted({name for name in names if wanted & set(name.split("~"))})


def _chunk_file(html, chunk_name):
    """Map a webpack chunk name to its file via the page's chunk tables."""
    index = re.search(r'[,{](\d+):"' + re.escape(chunk_name) + '"', html)
    if not index:
        raise WebClientError(f"the page does not reference {chunk_name}")
    digest = re.search(r'[,{]' + index.group(1) + r':"([0-9a-f]+)"', html)
    if not digest:
        raise WebClientError(f"no file hash for {chunk_name}")
    return f"{chunk_name}.{digest.group(1)}a.js"


_OPERATION_RE = re.compile(
    r'queryId:"([\w-]+)",operationName:"(\w+)",operationType:"(\w+)"'
    r'(?:,metadata:\{featureSwitches:\[([^\]]*)\](?:,fieldToggles:\[([^\]]*)\])?)?'
)


def parse_operations(script):
    operations = {}
    for query_id, name, kind, switches, toggles in _OPERATION_RE.findall(script):
        operations[name] = {
            "queryId": query_id,
            "type": kind,
            "features": re.findall(r'"([\w-]+)"', switches or ""),
            "fieldToggles": re.findall(r'"([\w-]+)"', toggles or ""),
        }
    return operations


def parse_feature_switches(html):
    """Feature-switch values the page boots with (defaults, then user overrides)."""
    marker = re.search(r"window\.__INITIAL_STATE__\s*=\s*", html)
    if not marker:
        raise WebClientError("the page has no __INITIAL_STATE__")
    state, _end = json.JSONDecoder().raw_decode(html, marker.end())
    switches = state.get("featureSwitch") or {}
    values = {}
    for config in ((switches.get("defaultConfig") or {}), ((switches.get("user") or {}).get("config") or {})):
        for name, entry in config.items():
            if isinstance(entry, dict) and "value" in entry:
                values[name] = entry["value"]
    if not values:
        raise WebClientError("the page has no feature-switch configuration")
    return values


def _load_page(tokens):
    page = transport.request(
        "GET", HOME_URL,
        headers=fingerprint.document_headers(cookie=fingerprint.cookie_header(tokens)),
    )
    if page.status != 200:
        raise WebClientError(f"HTTP {page.status} loading x.com/home")
    if "/login" in page.url or "/i/flow" in page.url or "/onboarding" in page.url:
        raise WebClientError(f"x.com/home redirected to {page.url}: the login is not accepted")
    return page.text()


def _transaction_inputs(html, script):
    """(key, animation_key) of the page, with the indices read from ``script``."""
    import bs4
    from x_client_transaction import ClientTransaction

    soup = bs4.BeautifulSoup(html, "html.parser")
    # The library takes the Nth element whose id starts with "loading-x-anim";
    # the page now also has a <style id="loading-x-anim-css"> and a wrapper
    # <div id="loading-x-anim-svgs"> in front of the four frames, so only the
    # real frames (loading-x-anim-0 … -3) may keep that id.
    for element in soup.select("[id^='loading-x-anim']"):
        if not re.fullmatch(r"loading-x-anim-\d+", element.get("id", "")):
            del element["id"]
    try:
        client = ClientTransaction(home_page_response=soup, ondemand_file_response=script)
    except Exception as e:
        raise WebClientError(f"transaction-ID inputs not found: {e}") from e
    return client.key, client.animation_key


def fetch(tokens):
    """Load x.com/home like a browser tab and extract what the client needs."""
    html = _load_page(tokens)
    if _XWEB_ENTRY_RE.search(html):
        return _fetch_xweb(html)
    return _fetch_client_web(html)


def _fetch_client_web(html):
    main = re.search(r"https://abs\.twimg\.com/responsive-web/client-web/(main\.[0-9a-f]+\.js)", html)
    if not main:
        raise WebClientError("the page loads neither client-web main.js nor x-web entry-client.js")
    key, animation_key = _transaction_inputs(html, _asset(_chunk_file(html, "ondemand.s")))
    operations = parse_operations(_asset(main.group(1)))
    for chunk in _operation_chunks(html):
        operations.update(parse_operations(_asset(_chunk_file(html, chunk))))
    if not operations:
        raise WebClientError("no GraphQL operations found in the client scripts")
    values = parse_feature_switches(html)
    used = {name for op in operations.values() for name in op["features"]}
    return {
        "ok": True,
        "fetched_at": time.time(),
        "layout": "client-web",
        "client": main.group(1),
        "key": key,
        "animation_key": animation_key,
        "operations": operations,
        "switches": {name: values[name] for name in sorted(used) if name in values},
    }


# ─── The x-web client (Vite + Relay) ───────────────────────

_XWEB_ENTRY_RE = re.compile(r"https://abs\.twimg\.com/x-web/x-web/(entry-client-[\w-]+\.js)")
# The page's inline loaders: ["a","b"].forEach(function(name){var href="…/assets/"+name+".js"…
_XWEB_LOADER_RE = re.compile(
    r'\[((?:"[\w-]+",?)+)\]\.forEach\(function\(name\)\{var href='
    r'"https://abs\.twimg\.com/x-web/x-web/assets/"\+name\+"\.js"'
)
_STATIC_IMPORT_RE = re.compile(r'(?:\bfrom\s*|\bimport\s*)"\./(?:assets/)?([\w-]+\.js)"')
_MAPDEPS_TABLE_RE = re.compile(r'm\.f\|\|\(m\.f=\[(.*?)\]\)')
_MAPDEPS_CALL_RE = re.compile(r'__vite__mapDeps\(\[([\d,]+)\]\)')
_RELAY_OPERATION_RE = re.compile(
    r'params:\{id:`([\w-]+)`,metadata:\{[^{}]*\},name:`(\w+)`,operationKind:`(\w+)`'
    r'(?:,text:null,providedVariables:\{([^{}]*)\})?'
)
_PROVIDED_NAME_RE = re.compile(r'(__relay_internal__pv__\w+)\s*:')
_TXID_INDEX_RE = re.compile(r"\(\w{1}\[(\d{1,2})\],\s*16\)")


def parse_relay_operations(script):
    """Relay persisted operations: name -> {queryId, type, provided} (no feature switches)."""
    return {
        name: {"queryId": query_id, "type": kind, "features": [], "fieldToggles": [],
               "provided": _PROVIDED_NAME_RE.findall(provided)}
        for query_id, name, kind, provided in _RELAY_OPERATION_RE.findall(script)
    }


def parse_initial_switches(html):
    """Feature switches the x-web page boots with (window.__INITIAL_DATA__)."""
    marker = re.search(r"window\.__INITIAL_DATA__\s*=\s*", html)
    if not marker:
        raise WebClientError("the page has no __INITIAL_DATA__")
    data, _end = json.JSONDecoder().raw_decode(html, marker.end())
    features = ((data.get("featureSwitchPayload") or {}).get("features")) or {}
    if not isinstance(features, dict) or not features:
        raise WebClientError("the page has no feature-switch payload")
    return features


def _xweb_imports(html):
    """Resolve x-web's hashed JS aliases, only inside its own asset directory.

    The HTML's modulepreload links and script tags already use the final URLs.
    Static and dynamic imports in the bundles still refer to the build names,
    which may not exist on the CDN.
    """
    import bs4

    aliases = {}
    page = bs4.BeautifulSoup(html, "html.parser")
    for script in page.find_all("script", type="importmap"):
        try:
            data = json.loads(script.string or "{}")
        except ValueError as exc:
            raise WebClientError("invalid x-web import map") from exc
        imports = data.get("imports", {}) if isinstance(data, dict) else None
        if not isinstance(imports, dict):
            raise WebClientError("invalid x-web import map")
        for source, target in imports.items():
            if not source.startswith(XWEB_ASSETS) or not source.endswith(".js"):
                continue
            if not isinstance(target, str) or not target.startswith(XWEB_ASSETS):
                raise WebClientError(f"unexpected import map target for {source}")
            aliases.setdefault(source[len(XWEB_ASSETS):], target[len(XWEB_ASSETS):])
    return aliases


def _count_dependencies(text, counts, aliases):
    """Score the lazily loaded chunks a script's Vite preload table lists.

    Each lazy import adds 1/len(table) to the chunks it preloads, so chunks
    shared by many nearby features rank before the router's long tail.
    """
    table = _MAPDEPS_TABLE_RE.search(text)
    if not table:
        return
    names = re.findall(r'"assets/([\w-]+\.js)"', table.group(1))
    names = [aliases.get(name, name) for name in names]
    for call in _MAPDEPS_CALL_RE.findall(text):
        for index in call.split(","):
            if int(index) < len(names):
                counts[names[int(index)]] = counts.get(names[int(index)], 0) + 1 / len(names)


def route_loader_chunk(text, route):
    """The chunk a router script lazily loads for ``route``, or None.

    The route table reads ``q(`/search`)({… loader:V(sF,`loader`) …})`` and
    ``sF=()=>T(()=>import(`./CLVWEsOR.js`)…``; the minified names change with
    every build, the shape does not.
    """
    start = text.find(f"(`{route}`)(" + "{")
    if start < 0:
        return None
    loader = re.search(r"loader:\w+\((\w+),`loader`\)", text[start:start + 4000])
    if not loader:
        return None
    lazy = re.search(
        r"[,;{]" + re.escape(loader.group(1)) + r"=\(\)=>\w+\(\(\)=>import\(`\./([\w-]+\.js)`\)", text)
    return lazy.group(1) if lazy else None


def _fetch_xweb(html):
    entry = _XWEB_ENTRY_RE.search(html).group(1)
    aliases = _xweb_imports(html)
    loaded = {}

    def static_imports(text):
        return (aliases.get(dep, dep) for dep in _STATIC_IMPORT_RE.findall(text))

    def load_chunk(name, base=XWEB_ASSETS):
        if name not in loaded:
            loaded[name] = _asset(name, base)
        return loaded[name]

    # The entry and its static imports: what every x-web page runs.
    pending = [entry]
    while pending:
        name = pending.pop()
        if name in loaded:
            continue
        text = load_chunk(name, XWEB_BASE if name == entry else XWEB_ASSETS)
        pending += [dep for dep in static_imports(text) if dep not in loaded]

    # The transaction-ID module is one of the scripts the page itself loads.
    page_scripts = sorted({name + ".js" for group in _XWEB_LOADER_RE.findall(html)
                           for name in re.findall(r'"([\w-]+)"', group)})
    txid_modules = [name for name in page_scripts if len(_TXID_INDEX_RE.findall(load_chunk(name))) >= 2]
    if len(txid_modules) != 1:
        raise WebClientError(
            f"expected one transaction-ID module among the page's scripts, found {len(txid_modules)}")
    key, animation_key = _transaction_inputs(html, loaded[txid_modules[0]])

    operations, rest, counts = {}, set(), {}

    def scan(text):
        operations.update(parse_relay_operations(text))
        rest.update(path for path in XWEB_REST_WRITES if path in text)
        _count_dependencies(text, counts, aliases)

    for text in loaded.values():
        scan(text)

    def route_chunks():
        found = {}
        for route in XWEB_ROUTE_QUERIES.values():
            for text in loaded.values():
                chunk = route_loader_chunk(text, route)
                if chunk:
                    found[route] = aliases.get(chunk, chunk)
                    break
        return found

    def load_route_queries():
        """The routes' own chunks, and what they import: where their queries live.

        Other chunks may define a query of the same name for another screen
        (SearchByRawQuery appears twice); the route's own definition wins.
        """
        for chunk in route_chunks().values():
            seen, pending = set(), [(chunk, 0)]
            while pending:
                name, depth = pending.pop()
                if name in seen:
                    continue
                seen.add(name)
                text = load_chunk(name)
                for query, op in parse_relay_operations(text).items():
                    if query in XWEB_ROUTE_QUERIES:
                        operations[query] = op
                if depth < XWEB_ROUTE_DEPTH:
                    pending += [(dep, depth + 1) for dep in static_imports(text)]

    # Then the lazily loaded chunks, most widely shared first, until every
    # write this tool can send is found.
    wanted = {op for op, _variables, _field in XWEB_MUTATIONS.values()} | {FEEDBACK_MARKER}
    scan_capped = True
    for _ in range(XWEB_MAX_CHUNKS):
        candidates = [name for name in counts if name not in loaded]
        if not candidates or (
                wanted <= operations.keys() and len(rest) == len(XWEB_REST_WRITES)
                and len(route_chunks()) == len(set(XWEB_ROUTE_QUERIES.values()))):
            scan_capped = False
            break
        name = min(candidates, key=lambda name: (-counts[name], name))
        scan(load_chunk(name))
    load_route_queries()
    if not operations:
        raise WebClientError("no Relay operations found in the x-web scripts")
    if XWEB_GRAPHQL not in "".join(loaded.values()):
        raise WebClientError(f"the x-web scripts no longer send GraphQL to {XWEB_GRAPHQL}")
    return {
        "ok": True,
        "fetched_at": time.time(),
        "layout": "x-web",
        "client": entry,
        "txid_module": txid_modules[0],
        "key": key,
        "animation_key": animation_key,
        "operations": operations,
        "routes_scanned": True,
        "scripts_scanned": len(loaded),
        "scan_capped": scan_capped,   # stopped at XWEB_MAX_CHUNKS with chunks left unread
        "rest_writes": sorted(rest),
        "switches": parse_initial_switches(html),
    }


# ─── Using a snapshot ──────────────────────────────────────


def transaction_id(snapshot, method, path, *, now=None, random_byte=None):
    """The x-client-transaction-id the web client sends for ``method path``."""
    time_now = math.floor((time.time() if now is None else now) - TXID_EPOCH)
    time_bytes = [(time_now >> (8 * i)) & 0xFF for i in range(4)]
    key_bytes = list(base64.b64decode(snapshot["key"]))
    digest = hashlib.sha256(
        f"{method}!{path}!{time_now}{TXID_KEYWORD}{snapshot['animation_key']}".encode()
    ).digest()
    salt = random.randint(0, 255) if random_byte is None else random_byte
    payload = [*key_bytes, *time_bytes, *digest[:16], TXID_EXTRA_BYTE]
    return base64.b64encode(bytes([salt, *(b ^ salt for b in payload)])).decode().strip("=")


def layout(snapshot):
    return snapshot.get("layout") or "client-web"


def operation(snapshot, name):
    """(queryId, features) of a legacy GraphQL operation in the live client, or None.

    Only client-web snapshots have them: x-web operations take other variables
    (see ``write_request``), so reads fall back to the built-in query IDs.
    """
    if layout(snapshot) != "client-web":
        return None
    op = (snapshot.get("operations") or {}).get(name)
    if not op:
        return None
    switches = snapshot.get("switches") or {}
    features = {feature: bool(switches.get(feature, False)) for feature in op["features"]}
    return op["queryId"], features


def read_query_id(snapshot, name):
    """queryId of an x-web read query, or None (client-web snapshots have none)."""
    if layout(snapshot) != "x-web":
        return None
    op = (snapshot.get("operations") or {}).get(name)
    return op["queryId"] if op and op.get("type") == "query" else None


def provided_variables(snapshot, name):
    """The Relay provided variables x-web operation ``name`` must be sent with."""
    op = (snapshot.get("operations") or {}).get(name) or {}
    names = op.get("provided")
    if names is None:   # a snapshot from before the tool read them
        return dict(FALLBACK_PROVIDED.get(name, {}))
    return {provided: provided in PROVIDED_TRUE for provided in names}


def write_problem(snapshot, operation_name):
    """Why the live client cannot carry this write (None when it can)."""
    if layout(snapshot) == "client-web":
        if operation_name.startswith("/") or operation(snapshot, operation_name):
            return None
        return f"{operation_name} is not an operation of the live web client"
    if operation_name == FEEDBACK_PATH:
        if FEEDBACK_MARKER in (snapshot.get("operations") or {}):
            return None
        return "the live web client's post feedback code was not found"
    if operation_name.startswith("/"):
        if operation_name not in XWEB_REST_WRITES:
            return f"{operation_name} is not ported to X's new web client yet"
        if operation_name not in (snapshot.get("rest_writes") or ()):
            if snapshot.get("scan_capped"):
                return (f"{operation_name} was not found in the first {XWEB_MAX_CHUNKS} lazy chunks"
                        " (scan cap reached; raise XWEB_MAX_CHUNKS in src/webclient.py)")
            return f"{operation_name} was not found in the live web client"
        return None
    mapping = XWEB_MUTATIONS.get(operation_name)
    if not mapping:
        return f"{operation_name} is not ported to X's new web client yet"
    if mapping[0] not in (snapshot.get("operations") or {}):
        if snapshot.get("scan_capped"):
            return (f"{operation_name} ({mapping[0]}) was not found in the first {XWEB_MAX_CHUNKS} lazy chunks"
                    " (scan cap reached; raise XWEB_MAX_CHUNKS in src/webclient.py)")
        return f"{operation_name} ({mapping[0]}) is not an operation of the live web client"
    return None


def write_request(snapshot, operation_name, variables):
    """How the live client sends a GraphQL write: dict(url, path, body, field)."""
    if layout(snapshot) == "client-web":
        query_id, features = operation(snapshot, operation_name)
        path = f"/i/api/graphql/{query_id}/{operation_name}"
        body = {"variables": variables, "features": features, "queryId": query_id}
        return {"url": "https://x.com" + path, "path": path, "body": body, "field": None, "site": "same-origin"}
    name, renames, field = XWEB_MUTATIONS[operation_name]
    query_id = snapshot["operations"][name]["queryId"]
    path = f"/graphql/{query_id}/{name}"
    sent = dict(variables) if renames is None else {new: variables[old] for new, old in renames.items()}
    sent = {**provided_variables(snapshot, name), **sent}
    body = {"queryId": query_id, "variables": sent}
    return {"url": XWEB_API_ORIGIN + path, "path": path, "body": body, "field": field, "site": "same-site"}


def rest_write_request(snapshot, endpoint):
    """How the live client sends a REST write: dict(url, path, site)."""
    if layout(snapshot) == "client-web":
        path = "/i/api" + endpoint
        return {"url": "https://x.com" + path, "path": path, "site": "same-origin"}
    return {"url": XWEB_API_ORIGIN + endpoint, "path": endpoint, "site": "same-site"}
