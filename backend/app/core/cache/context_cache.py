"""
context_cache.py — Atomic versioned Redis cache for Mentor context snapshots.

Features:
- Single-RTT atomic Lua snapshot reads (version + snapshot payload).
- Monotonic Redis version synchronization (prevents out-of-order outbox regression).
- Owner-token stampede locks with Lua renewal and compare-and-delete.
- Atomic fencing Lua publication (lock token + expected revision + snapshot date).
- Transactional DB version bump + outbox enqueue + post-commit Redis sync.
"""
import json
import logging
import threading
import uuid
from datetime import date, datetime, timezone
from typing import Any, Optional, Tuple
from zoneinfo import ZoneInfo

from sqlalchemy import event, text
from sqlalchemy.orm import Session

from app.core import cache as core_cache
from app.core.config import settings
from app.models.user import User
from app.workers import event_types as ET

logger = logging.getLogger("placementos.mentor.context_cache")

# ---------------------------------------------------------------------------
# Timezone policy for time-dependent fields (snapshot_date)
# ---------------------------------------------------------------------------

def get_app_today(user: Any = None) -> date:
    """
    Determine calendar date in the user's configured timezone if present,
    else APP_CALENDAR_TIMEZONE (default Asia/Kolkata), falling back to UTC.
    """
    tz_name = getattr(user, "timezone", None) if user is not None else None
    tz_name = tz_name or settings.APP_CALENDAR_TIMEZONE
    try:
        tz = ZoneInfo(tz_name)
    except Exception:
        tz = timezone.utc
    return datetime.now(timezone.utc).astimezone(tz).date()


def get_app_today_str(user: Any = None) -> str:
    return get_app_today(user).isoformat()


# ---------------------------------------------------------------------------
# Redis keys & Lua scripts
# ---------------------------------------------------------------------------

def _version_key(user_id: int) -> str:
    return f"mentor:context_version:{user_id}"


def _snapshot_prefix(user_id: int) -> str:
    return f"mentor:context:{user_id}:v"


def _snapshot_key(user_id: int, version: int) -> str:
    return f"mentor:context:{user_id}:v{version}"


def _lock_key(user_id: int, version: int) -> str:
    return f"mentor:context_lock:{user_id}:v{version}"


_LUA_READ_SNAPSHOT = """
local version = redis.call("GET", KEYS[1])
if not version then
    return {false, false}
end
local snapshot = redis.call("GET", ARGV[1] .. version)
return {version, snapshot}
"""

_LUA_MONOTONIC_SET_VERSION = """
local current = redis.call("GET", KEYS[1])
local incoming = tonumber(ARGV[1])
if not current or incoming > tonumber(current) then
    redis.call("SET", KEYS[1], tostring(incoming))
    return tostring(incoming)
end
return current
"""

_LUA_RELEASE_LOCK = """
if redis.call("GET", KEYS[1]) == ARGV[1] then
    return redis.call("DEL", KEYS[1])
end
return 0
"""

# KEYS[1]=lock_key, KEYS[2]=version_key, KEYS[3]=snapshot_key
# ARGV[1]=lock_token, ARGV[2]=expected_version, ARGV[3]=snapshot_json, ARGV[4]=ttl_seconds
# Returns: 1=published, 0=lock_lost_or_expired, -1=version_obsolete
_LUA_FENCED_PUBLISH = """
if redis.call("GET", KEYS[1]) ~= ARGV[1] then
    return 0
end
local cur_v = redis.call("GET", KEYS[2])
if cur_v and tonumber(cur_v) ~= tonumber(ARGV[2]) then
    return -1
end
if not cur_v then
    redis.call("SET", KEYS[2], tostring(ARGV[2]))
end
redis.call("SET", KEYS[3], ARGV[3], "EX", tonumber(ARGV[4]))
redis.call("DEL", KEYS[1])
return 1
"""


# ---------------------------------------------------------------------------
# In-memory fallback (for dev / Redis-disabled tests)
# ---------------------------------------------------------------------------

_mem_lock = threading.Lock()
_mem_versions: dict[int, int] = {}
_mem_snapshots: dict[str, tuple[str, float]] = {}  # key -> (json_str, expiry_monotonic)
_mem_locks: dict[str, tuple[str, float]] = {}  # key -> (token, expiry_monotonic)


def _monotonic_now() -> float:
    import time
    return time.monotonic()


def reset_in_memory_context_cache() -> None:
    """Test helper to clear local fallback cache."""
    with _mem_lock:
        _mem_versions.clear()
        _mem_snapshots.clear()
        _mem_locks.clear()


# ---------------------------------------------------------------------------
# Atomic Cache Operations
# ---------------------------------------------------------------------------

def read_snapshot_atomic(user_id: int) -> Tuple[Optional[int], Optional[dict]]:
    """
    Atomically read (version, envelope_dict) from Redis in one round-trip.
    Envelope shape: {"version": int, "snapshot_date": "YYYY-MM-DD", "data": dict}.
    """
    client = core_cache.redis_client
    if client is not None:
        try:
            res = client.eval(
                _LUA_READ_SNAPSHOT,
                1,
                _version_key(user_id),
                _snapshot_prefix(user_id),
            )
            if not res or not res[0]:
                return None, None
            ver = int(res[0])
            raw_snap = res[1]
            if not raw_snap:
                return ver, None
            if isinstance(raw_snap, bytes):
                raw_snap = raw_snap.decode("utf-8")
            return ver, json.loads(raw_snap)
        except Exception as exc:
            logger.warning("Redis atomic read_snapshot failed user_id=%s: %s", user_id, exc)
            return None, None

    with _mem_lock:
        ver = _mem_versions.get(user_id)
        if ver is None:
            return None, None
        entry = _mem_snapshots.get(_snapshot_key(user_id, ver))
        if not entry:
            return ver, None
        raw_snap, exp = entry
        if _monotonic_now() >= exp:
            del _mem_snapshots[_snapshot_key(user_id, ver)]
            return ver, None
        return ver, json.loads(raw_snap)


def read_snapshot_for_version(user_id: int, version: int) -> Optional[dict]:
    """Direct single-key read when expected version is known."""
    client = core_cache.redis_client
    key = _snapshot_key(user_id, version)
    if client is not None:
        try:
            raw = client.get(key)
            if not raw:
                return None
            if isinstance(raw, bytes):
                raw = raw.decode("utf-8")
            return json.loads(raw)
        except Exception as exc:
            logger.warning("Redis read_snapshot_for_version failed user_id=%s: %s", user_id, exc)
            return None

    with _mem_lock:
        entry = _mem_snapshots.get(key)
        if not entry:
            return None
        raw_snap, exp = entry
        if _monotonic_now() >= exp:
            del _mem_snapshots[key]
            return None
        return json.loads(raw_snap)


def sync_context_version_monotonic(
    user_id: int,
    incoming_version: int,
    *,
    strict: bool = False,
) -> Optional[int]:
    """
    Monotonically advance mentor:context_version:{user_id} in Redis.
    Out-of-order lower versions cannot regress a newer cached version.

    - Active Redis (or injected client): run Lua monotonic update; propagate errors.
    - Redis configured (CACHE_BACKEND != "memory" and REDIS_URL set) but unavailable
      when strict=True: raise RuntimeError so outbox retries rather than marking processed.
    - Redis intentionally unconfigured / memory backend: update local in-memory map.
    """
    client = core_cache.redis_client
    if client is None and strict and core_cache.is_redis_configured():
        client = core_cache.ensure_redis_client()
        if client is None:
            raise RuntimeError("Configured Redis cache is unavailable for monotonic version sync")

    if client is not None:
        res = client.eval(
            _LUA_MONOTONIC_SET_VERSION,
            1,
            _version_key(user_id),
            str(int(incoming_version)),
        )
        return int(res) if res is not None else None

    with _mem_lock:
        cur = _mem_versions.get(user_id)
        if cur is None or int(incoming_version) > cur:
            _mem_versions[user_id] = int(incoming_version)
        return _mem_versions[user_id]


def try_acquire_context_lock(
    user_id: int,
    version: int,
    ttl_seconds: int | None = None,
) -> Optional[str]:
    """Attempt to acquire owner-token lock NX. Returns token if acquired, else None."""
    ttl = int(ttl_seconds or settings.CONTEXT_LOCK_TTL_SECONDS)
    token = str(uuid.uuid4())
    key = _lock_key(user_id, version)
    client = core_cache.redis_client
    if client is not None:
        try:
            ok = client.set(key, token, nx=True, ex=ttl)
            return token if ok else None
        except Exception as exc:
            logger.warning("Redis lock acquire failed user_id=%s: %s", user_id, exc)
            return None

    now = _monotonic_now()
    with _mem_lock:
        existing = _mem_locks.get(key)
        if existing and existing[1] > now:
            return None
        _mem_locks[key] = (token, now + ttl)
        return token


def release_context_lock(user_id: int, version: int, token: str) -> bool:
    """Owner-token compare-and-delete lock release."""
    key = _lock_key(user_id, version)
    client = core_cache.redis_client
    if client is not None:
        try:
            res = client.eval(_LUA_RELEASE_LOCK, 1, key, token)
            return int(res or 0) == 1
        except Exception:
            return False

    with _mem_lock:
        existing = _mem_locks.get(key)
        if existing and existing[0] == token:
            del _mem_locks[key]
            return True
        return False


def fenced_publish_snapshot(
    user_id: int,
    expected_version: int,
    lock_token: str,
    envelope: dict,
    expected_date: str,
    ttl_seconds: int | None = None,
) -> int:
    """
    Atomically publish context snapshot ONLY if:
    1. Caller still owns lock_token.
    2. Current cached version is missing or equals expected_version.
    3. Envelope snapshot_date matches expected_date.
    Returns: 1 (published), 0 (lock lost/expired), -1 (revision/date obsolete).
    """
    if envelope.get("snapshot_date") != expected_date or int(envelope.get("version", -1)) != int(expected_version):
        return -1

    ttl = int(ttl_seconds or settings.CONTEXT_SNAPSHOT_TTL_SECONDS)
    payload = json.dumps(envelope)
    l_key = _lock_key(user_id, expected_version)
    v_key = _version_key(user_id)
    s_key = _snapshot_key(user_id, expected_version)

    client = core_cache.redis_client
    if client is not None:
        try:
            res = client.eval(
                _LUA_FENCED_PUBLISH,
                3,
                l_key,
                v_key,
                s_key,
                lock_token,
                str(int(expected_version)),
                payload,
                str(ttl),
            )
            return int(res)
        except Exception as exc:
            logger.warning("Redis fenced_publish failed user_id=%s: %s", user_id, exc)
            return 0

    now = _monotonic_now()
    with _mem_lock:
        existing_lock = _mem_locks.get(l_key)
        if not existing_lock or existing_lock[0] != lock_token or existing_lock[1] <= now:
            return 0
        cur_v = _mem_versions.get(user_id)
        if cur_v is not None and int(cur_v) != int(expected_version):
            return -1
        if cur_v is None:
            _mem_versions[user_id] = int(expected_version)
        _mem_snapshots[s_key] = (payload, now + ttl)
        del _mem_locks[l_key]
        return 1


# ---------------------------------------------------------------------------
# Transactional DB version bump + outbox invalidation + post-commit hook
# ---------------------------------------------------------------------------

_PENDING_BUMPS_KEY = "_pending_mentor_ctx_bumps"


def bump_mentor_context_version(db: Session, user_id: int) -> int:
    """
    Atomically increment users.mentor_context_version inside the caller's DB
    transaction and enqueue a MENTOR_CONTEXT_INVALIDATE outbox event.

    Post-commit Redis monotonic sync runs automatically via SQLAlchemy's
    after_commit listener so rolled-back transactions never touch Redis.
    """
    db.flush()
    new_version = db.execute(
        text(
            "UPDATE users "
            "SET mentor_context_version = COALESCE(mentor_context_version, 1) + 1 "
            "WHERE id = :user_id "
            "RETURNING mentor_context_version"
        ),
        {"user_id": int(user_id)},
    ).scalar()

    if new_version is None:
        raise ValueError(f"Cannot bump mentor_context_version: user {user_id} not found")

    new_version = int(new_version)

    # Keep any loaded User instance in this session synchronized with DB state.
    loaded_user = db.get(User, int(user_id))
    if loaded_user is not None:
        db.expire(loaded_user, ["mentor_context_version"])

    from app.workers.outbox import enqueue_outbox

    enqueue_outbox(
        db,
        ET.MENTOR_CONTEXT_INVALIDATE,
        {"user_id": int(user_id), "version": new_version},
        idempotency_key=f"mentor_ctx:{int(user_id)}:v{new_version}",
    )

    pending: dict[int, int] = db.info.setdefault(_PENDING_BUMPS_KEY, {})
    prev = pending.get(int(user_id), 0)
    if new_version > prev:
        pending[int(user_id)] = new_version

    return new_version


@event.listens_for(Session, "after_commit")
def _on_session_after_commit(session: Session) -> None:
    pending = session.info.pop(_PENDING_BUMPS_KEY, None)
    if not pending:
        return
    for uid, ver in pending.items():
        try:
            sync_context_version_monotonic(uid, ver)
        except Exception as exc:
            # Outbox worker will retry idempotently.
            logger.warning(
                "Post-commit Redis version sync failed user_id=%s ver=%s (outbox will retry): %s",
                uid,
                ver,
                exc,
            )


@event.listens_for(Session, "after_rollback")
def _on_session_after_rollback(session: Session) -> None:
    session.info.pop(_PENDING_BUMPS_KEY, None)
