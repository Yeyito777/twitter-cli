"""Paces reads of a person's X login by X's own limits.

``api._send`` calls :func:`wait_turn` before every read a CLI command makes and
:func:`note_answer` after it.

What is known: on Dec 28 2026 a script sent 31 searches in two bursts, about 1.5
a second and partly in parallel.  None got a 429 (X's own limit is 50 searches in
15 minutes); the next one said the account was locked (326) until its owner proved
to be human.  So staying under X's limit is needed but not enough: speed counts too.

- Every read of an account, from any number of processes, starts at least a
  second after the one before.
- Each kind of read, and all of them together, has a bucket: a handful at once
  costs no waiting, after that the pace evens out so that a script running for
  hours stays at SHARE of X's limit.  X states that limit in every answer; until
  the first one the DEFAULT_LIMIT applies.
- Commands wait for their turn.  One that would wait longer than MAX_WAIT is
  refused with the time to come back.
- When X's answer says little is left, or 429, that kind of read stops until X's
  reset; repeated 429s without a stated reset double the pause.
- Once X says the account is locked, nothing is sent until the user has checked
  it on x.com and run ``twitter account unlock <alias>``.

The notify daemon paces itself and only shares the last rule.
"""

import fcntl
import json
import os
import sys
import time

from src.write_guard import WritePaused, active_lockout, lock_account

PACE_ENV = "TWITTER_PACE_READS"  # set by bin/twitter for its reading commands
GAP_SECONDS = 1.0
WINDOW_SECONDS = 15 * 60
SHARE = 0.75  # of X's limit; the rest is left to the user's own browser and phone
RESERVE = 0.1  # with less than this left of X's limit, wait for its reset
DEFAULT_LIMIT = 50
ALL_READS_LIMIT = 300
MAX_WAIT = 60
MAX_PAUSE = 6 * 60 * 60
# X answers after which reading on makes it worse.
LOCKED_CODES = frozenset({64, 226, 326})
RATE_LIMIT_CODE = 88
ALL = "*"


class ReadPaused(WritePaused):
    """A read was refused before anything was sent."""


def ensure_not_locked(alias, operation):
    marker = active_lockout(alias)
    if marker and LOCKED_CODES & set(marker.get("codes", [])):
        raise ReadPaused(
            f"X locked this account ({marker.get('message', '')}, {marker.get('since')}). "
            f"Nothing was sent ({operation}). Don't retry: only the user can lift it, by signing in at "
            f"x.com; afterwards run 'twitter account unlock {alias}'."
        )


class _State:
    """The account's pace file, held under a lock shared by all processes."""

    def __init__(self, alias):
        from src.accounts import account_dir

        self.path = account_dir(alias) / "read-pace.json"

    def __enter__(self):
        self.path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        self._lock = open(self.path.with_suffix(".lock"), "w")
        fcntl.flock(self._lock, fcntl.LOCK_EX)
        try:
            data = json.loads(self.path.read_text())
        except (OSError, ValueError):
            data = None
        self.data = data if isinstance(data, dict) else {}
        return self.data

    def __exit__(self, failed, *_):
        from src.accounts import write_secure_json

        try:
            if not failed:
                write_secure_json(self.path, self.data)
        finally:
            self._lock.close()


def _bucket(limit):
    """(reads at once, seconds per further read) that keep within SHARE of ``limit``."""
    allowed = max(1.0, limit * SHARE)
    burst = max(1, min(20, int(allowed * 0.2)))
    return burst, WINDOW_SECONDS / max(1.0, allowed - burst)


def wait_turn(alias, operation):
    """Wait for this account's next read slot, or raise ReadPaused."""
    ensure_not_locked(alias, operation)
    if os.environ.get(PACE_ENV) != "1":
        return
    with _State(alias) as state:
        now = time.time()
        kinds = state.setdefault("kinds", {})
        start = now
        reason = "this tool's own pace"
        booked = []
        for name in (operation, ALL):
            kind = kinds.setdefault(name, {})
            limit = ALL_READS_LIMIT if name == ALL else kind.get("limit", DEFAULT_LIMIT)
            burst, interval = _bucket(limit)
            # "full" is when the bucket will be full again; each read moves it on.
            free = kind.get("full", 0) - (burst - 1) * interval
            if kind.get("until", 0) > max(start, free):
                free, reason = kind["until"], "X's limit resets then"
            start = max(start, free)
            booked.append((kind, interval))
        # The first moment a gap away from every read already booked.
        starts = sorted(at for at in state.get("starts", []) if at > now - GAP_SECONDS)
        for at in starts:
            if abs(start - at) < GAP_SECONDS:
                start = at + GAP_SECONDS
        wait = start - now
        if wait > MAX_WAIT:
            raise ReadPaused(
                f"Too many reads with this login; next one in {int(wait) + 1} s ({reason}). "
                f"Nothing was sent ({operation}). X locks accounts that read too fast; "
                "for bulk research use public sources."
            )
        for kind, interval in booked:
            kind["full"] = max(kind.get("full", 0), start) + interval
        state["starts"] = [*starts, start]
    if wait > 5:
        print(f"Waiting {wait:.0f} s for the next X read...", file=sys.stderr)
    if wait > 0:
        time.sleep(wait)
        ensure_not_locked(alias, operation)  # an earlier read may have been the last


def _number(headers, name):
    try:
        return int(headers.get(name))
    except (TypeError, ValueError):
        return None


def note_answer(alias, codes, message, operation, *, status=200, headers=None):
    """Learn X's limits from an answer; stop all use of an account X says is locked."""
    if LOCKED_CODES & set(codes):
        lock_account(alias, codes, message, operation)
        return
    limit, left, reset = (_number(headers or {}, f"x-rate-limit-{part}") for part in ("limit", "remaining", "reset"))
    limited = status == 429 or RATE_LIMIT_CODE in codes
    if not limited and not limit:
        return
    with _State(alias) as state:
        kind = state.setdefault("kinds", {}).setdefault(operation, {})
        now = time.time()
        if limit:
            kind["limit"] = limit
        until = min(reset, now + WINDOW_SECONDS * 2) if reset and reset > now else None
        if limited:
            kind["refusals"] = kind.get("refusals", 0) + 1
            pause = min(MAX_PAUSE, WINDOW_SECONDS * 2 ** (kind["refusals"] - 1))
            kind["until"] = until if until and kind["refusals"] == 1 else now + pause
        else:
            kind.pop("refusals", None)
            kind.pop("until", None)
            if until and left is not None and left < limit * RESERVE:
                kind["until"] = until
