"""Keeps a person's X login from being read at machine speed.

Dec 28 2026: about forty scripted searches in a few minutes got the owner's
account temporarily locked.  ``api._send`` calls :func:`wait_turn` before every
read a CLI command makes and :func:`note_answer` after it, so that

- reads of one account, from any number of processes, stand in one queue with
  a pause between them;
- a script that searches in bulk is refused before X notices it;
- once X says the account is locked, nothing is sent until the user has
  checked it on x.com and run ``twitter account unlock <alias>``.

The notify daemon paces itself and only shares the last rule.
"""

import fcntl
import json
import os
import time

from src.write_guard import WritePaused, active_lockout, lock_account

PACE_ENV = "TWITTER_PACE_READS"  # set by bin/twitter for its reading commands
GAP_SECONDS = 3
WINDOW_SECONDS = 15 * 60
# Reads allowed per account and window: (searches, everything).
WINDOW_LIMITS = (12, 40)
# X answers after which reading on makes it worse.
LOCKED_CODES = frozenset({64, 226, 326})


class ReadPaused(WritePaused):
    """A read was refused before anything was sent."""


def _is_search(operation):
    return operation.startswith("Search")


def ensure_not_locked(alias, operation):
    marker = active_lockout(alias)
    if marker and LOCKED_CODES & set(marker.get("codes", [])):
        raise ReadPaused(
            f"X locked this account ({marker.get('message', '')}, {marker.get('since')}). "
            f"Nothing was sent ({operation}). Don't retry: only the user can lift it, by signing in at "
            f"x.com; afterwards run 'twitter account unlock {alias}'."
        )


def wait_turn(alias, operation):
    """Wait for this account's next read slot, or raise ReadPaused."""
    ensure_not_locked(alias, operation)
    if os.environ.get(PACE_ENV) != "1":
        return
    from src.accounts import account_dir, write_secure_json

    path = account_dir(alias) / "read-pace.json"
    path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    with open(path.with_suffix(".lock"), "w") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        try:
            past = json.loads(path.read_text())
        except (OSError, ValueError):
            past = []
        now = time.time()
        past = [(at, bool(search)) for at, search in past if now - WINDOW_SECONDS < at <= now]
        search = _is_search(operation)
        for kind, limit, times in (
            ("searches", WINDOW_LIMITS[0], [at for at, was_search in past if was_search] if search else []),
            ("reads", WINDOW_LIMITS[1], [at for at, _ in past]),
        ):
            if len(times) >= limit:
                again = int(times[-limit] + WINDOW_SECONDS - now) + 1
                raise ReadPaused(
                    f"{limit} {kind} in {WINDOW_SECONDS // 60} minutes is the most this tool makes with a "
                    f"person's login; X locks accounts that read at machine speed. Next one in {again} s. "
                    f"Nothing was sent ({operation}). For bulk research use public sources."
                )
        if past:
            time.sleep(max(0.0, past[-1][0] + GAP_SECONDS - now))
            ensure_not_locked(alias, operation)  # the read before this one may have been the last
        write_secure_json(path, [*past, (time.time(), search)])


def note_answer(alias, codes, message, operation):
    """Stop all use of an account X says is locked."""
    if LOCKED_CODES & set(codes):
        lock_account(alias, codes, message, operation)
