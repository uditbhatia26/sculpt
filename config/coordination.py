"""
Limits every worker shares: request rate limits and one-at-a-time leases.

Both live in Postgres, so they hold however many uvicorn workers or machines serve the API.
Each check is one statement on a short connection of its own (never the request's session).

    COORDINATION_STORE=database   (default) Postgres, tables rate_limit_hits and leases
    COORDINATION_STORE=memory     this process only: tests, or a single worker without a database

If the database can't be reached, a check falls back to this process's memory and logs it,
so an outage of these tables never takes the API down with it.
"""
import logging
import math
import os
import random
import threading
import time
import uuid
from collections import defaultdict, deque
from typing import Optional

from sqlalchemy import text

logger = logging.getLogger("Sculpt")

# Rows older than this are deleted now and then (no window is longer than an hour)
_KEEP_SECONDS = 86_400
_CLEANUP_CHANCE = 0.01


def _use_database() -> bool:
    return os.getenv("COORDINATION_STORE", "database").strip().lower() != "memory"


def _engine():
    from config.database import engine
    return engine


# ============================================================ rate limits

_hits: dict = defaultdict(deque)
_hits_lock = threading.Lock()


def _memory_hit(bucket: str, key: str, max_calls: int, window: int) -> Optional[int]:
    """Sliding window in this process. Returns seconds to wait, or None if allowed."""
    now = time.monotonic()
    with _hits_lock:
        q = _hits[(bucket, key)]
        while q and now - q[0] > window:
            q.popleft()
        if len(q) >= max_calls:
            return max(1, int(window - (now - q[0])))
        q.append(now)
    return None


_HIT_SQL = text("""
WITH cur AS (
    INSERT INTO rate_limit_hits (bucket, key, window_start, count)
    VALUES (:bucket, :key, :start, 1)
    ON CONFLICT (bucket, key, window_start) DO UPDATE SET count = rate_limit_hits.count + 1
    RETURNING count
)
SELECT (SELECT count FROM cur),
       COALESCE((SELECT count FROM rate_limit_hits
                 WHERE bucket = :bucket AND key = :key AND window_start = :prev), 0)
""")
_UNDO_SQL = text("""
UPDATE rate_limit_hits SET count = count - 1
WHERE bucket = :bucket AND key = :key AND window_start = :start AND count > 0
""")
_CLEANUP_SQL = text("DELETE FROM rate_limit_hits WHERE window_start < :cutoff")


def retry_after(current: int, previous: int, max_calls: int, window: int, elapsed: float) -> Optional[int]:
    """Sliding-window estimate from two fixed windows: the previous window's count is weighted
    by how much of it still overlaps the last `window` seconds. Returns seconds to wait, or None
    if this request (already counted in `current`) is within the limit."""
    fraction = elapsed / window
    if previous * (1 - fraction) + current <= max_calls:
        return None
    if current > max_calls:   # this window alone is over: wait for the next one
        wait = window - elapsed
    else:                     # wait until enough of the previous window has slid out
        wait = (1 - (max_calls - current) / previous) * window - elapsed
    return max(1, math.ceil(wait))


def _database_hit(bucket: str, key: str, max_calls: int, window: int) -> Optional[int]:
    now = time.time()
    start = int(now // window) * window
    params = {"bucket": bucket, "key": key[:128], "start": start, "prev": start - window}
    with _engine().begin() as conn:
        current, previous = conn.execute(_HIT_SQL, params).one()
        wait = retry_after(current, previous, max_calls, window, now - start)
        if wait is not None:
            conn.execute(_UNDO_SQL, params)   # a refused request doesn't count, as in memory
        if random.random() < _CLEANUP_CHANCE:
            conn.execute(_CLEANUP_SQL, {"cutoff": int(now) - _KEEP_SECONDS})
    return wait


def hit(bucket: str, key: str, max_calls: int, window: int) -> Optional[int]:
    """Count one request. Returns seconds to wait if it is over the limit, else None.
    Blocking (a database round trip): call it from a worker thread."""
    if _use_database():
        try:
            return _database_hit(bucket, key, max_calls, window)
        except Exception as e:
            logger.error(f"[RATE LIMIT] shared store unavailable, using this worker's memory: {e}")
    return _memory_hit(bucket, key, max_calls, window)


def reset_rate_limits() -> None:
    """Test helper: forget the in-memory counts."""
    with _hits_lock:
        _hits.clear()


# ============================================================ leases

_held: dict = {}            # (kind, key) -> (token, expires at, monotonic seconds)
_held_lock = threading.Lock()

_ACQUIRE_SQL = text("""
INSERT INTO leases (kind, key, token, expires_at)
VALUES (:kind, :key, :token, now() + (:ttl * INTERVAL '1 second'))
ON CONFLICT (kind, key) DO UPDATE SET token = EXCLUDED.token, expires_at = EXCLUDED.expires_at
WHERE leases.expires_at < now()
RETURNING token
""")
_RELEASE_SQL = text("DELETE FROM leases WHERE kind = :kind AND key = :key AND token = :token")


def _memory_acquire(kind: str, key: str, token: str, ttl: int) -> bool:
    now = time.monotonic()
    with _held_lock:
        held = _held.get((kind, key))
        if held and held[1] > now:
            return False
        _held[(kind, key)] = (token, now + ttl)
        return True


def _memory_release(kind: str, key: str, token: str) -> None:
    with _held_lock:
        held = _held.get((kind, key))
        if held and held[0] == token:
            del _held[(kind, key)]


def acquire_lease(kind: str, key: str, ttl: int) -> Optional[str]:
    """Take the lease (kind, key) for up to `ttl` seconds. Returns a token to release it with,
    or None if someone else holds it. Blocking: call from a worker thread."""
    token = uuid.uuid4().hex
    if _use_database():
        try:
            with _engine().begin() as conn:
                got = conn.execute(_ACQUIRE_SQL, {"kind": kind, "key": key, "token": token, "ttl": ttl}).scalar()
            return token if got == token else None
        except Exception as e:
            logger.error(f"[LEASE] shared store unavailable, using this worker's memory: {e}")
            token = "mem-" + token
    return token if _memory_acquire(kind, key, token, ttl) else None


def release_lease(kind: str, key: str, token: str) -> None:
    """Give a lease back. Best-effort: if this fails the lease simply expires."""
    if token.startswith("mem-") or not _use_database():
        _memory_release(kind, key, token)
        return
    try:
        with _engine().begin() as conn:
            conn.execute(_RELEASE_SQL, {"kind": kind, "key": key, "token": token})
    except Exception as e:
        logger.error(f"[LEASE] could not release {kind} lease for {key}; it will expire: {e}")


def lease_is_held(kind: str, key: str) -> bool:
    """Test helper: whether the in-memory lease is held."""
    with _held_lock:
        held = _held.get((kind, key))
        return bool(held and held[1] > time.monotonic())


def reset_leases() -> None:
    """Test helper: drop every in-memory lease."""
    with _held_lock:
        _held.clear()
