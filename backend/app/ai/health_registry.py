"""
health_registry.py — Redis-shared Model Health Registry & Circuit Breaker.

Coordinates circuit state (CLOSED / OPEN / HALF_OPEN), failure counters,
cooldown timestamps (wall-clock epoch for cross-worker safety), and single-winner
HALF_OPEN probe leases across FastAPI workers.

When Redis is unavailable, enters an explicit `degraded` mode using local
in-process state without claiming distributed HALF_OPEN coordination.
"""
import asyncio
import logging
import time
import uuid
from dataclasses import dataclass
from enum import Enum
from typing import Optional

from app.core import cache as core_cache
from app.core.config import settings

logger = logging.getLogger("placementos.ai.health")


class CircuitState(Enum):
    CLOSED = "CLOSED"
    OPEN = "OPEN"
    HALF_OPEN = "HALF_OPEN"


@dataclass
class ModelHealth:
    state: CircuitState = CircuitState.CLOSED
    failure_count: int = 0
    consecutive_failures: int = 0
    recent_503: int = 0
    recent_timeouts: int = 0
    recent_successes: int = 0
    sample_count: int = 0
    avg_ttft_ms: float = 0.0
    historical_avg_ttft_ms: float = 0.0
    recent_avg_ttft_ms: float = 0.0
    recent_recovered: bool = False
    opened_at: float = 0.0
    cooldown_until: float = 0.0
    last_success: float = 0.0
    last_failure: float = 0.0
    last_failure_at: float = 0.0
    probe_active: bool = False


def _health_key(model: str) -> str:
    return f"ai:health:model:{model}"


def _probe_key(model: str) -> str:
    return f"ai:health:probe:{model}"


# KEYS[1]=health_key, KEYS[2]=probe_key
# ARGV[1]=now_epoch, ARGV[2]=probe_token, ARGV[3]=probe_ttl
# Returns: "CLOSED" | "OPEN" | "HALF_OPEN_ACQUIRED" | "HALF_OPEN_BUSY"
_LUA_ACQUIRE_MODEL = """
local state = redis.call("HGET", KEYS[1], "state")
if not state or state == "CLOSED" then
    return "CLOSED"
end

local now_ep = tonumber(ARGV[1])
if state == "OPEN" then
    local cd = tonumber(redis.call("HGET", KEYS[1], "cooldown_until") or "0")
    if now_ep < cd then
        return "OPEN"
    end
    local acquired = redis.call("SET", KEYS[2], ARGV[2], "NX", "EX", tonumber(ARGV[3]))
    if acquired then
        redis.call("HSET", KEYS[1], "state", "HALF_OPEN")
        return "HALF_OPEN_ACQUIRED"
    end
    redis.call("HSET", KEYS[1], "state", "HALF_OPEN")
    return "HALF_OPEN_BUSY"
end

if state == "HALF_OPEN" then
    local existing = redis.call("GET", KEYS[2])
    if existing then
        return "HALF_OPEN_BUSY"
    end
    local acquired = redis.call("SET", KEYS[2], ARGV[2], "NX", "EX", tonumber(ARGV[3]))
    if acquired then
        return "HALF_OPEN_ACQUIRED"
    end
    return "HALF_OPEN_BUSY"
end

return "OPEN"
"""

# KEYS[1]=probe_key, ARGV[1]=probe_token
_LUA_RELEASE_PROBE = """
if redis.call("GET", KEYS[1]) == ARGV[1] then
    return redis.call("DEL", KEYS[1])
end
return 0
"""


class ModelHealthRegistry:
    """Distributed (Redis) + degraded local (in-memory) model health tracker."""

    COOLDOWNS = {
        "503": 60.0,
        "429": 60.0,
        "TIMEOUT": 60.0,
        "CONNECTION": 60.0,
        "404": 300.0,
        "DEFAULT": 60.0,
    }

    def __init__(self):
        self._local: dict[str, ModelHealth] = {}
        self._local_lock = asyncio.Lock()
        self._degraded_logged_at: float = 0.0

    def _get_health(self, model: str) -> ModelHealth:
        """Return local health record (used by local mode and unit inspections)."""
        if model not in self._local:
            self._local[model] = ModelHealth()
        return self._local[model]

    def _note_degraded(self, reason: str) -> None:
        now = time.monotonic()
        if now - self._degraded_logged_at >= 30.0:
            self._degraded_logged_at = now
            logger.warning(
                "[HealthRegistry] health_coordination=degraded (local process circuit only): %s",
                reason,
            )

    def _snapshot_from_redis_sync(self, client, models: list[str]) -> Optional[dict[str, ModelHealth]]:
        try:
            pipe = client.pipeline(transaction=False)
            for m in models:
                pipe.hgetall(_health_key(m))
                pipe.exists(_probe_key(m))
            raw = pipe.execute()
        except Exception as exc:
            self._note_degraded(f"Redis pipeline read failed: {exc}")
            return None

        out: dict[str, ModelHealth] = {}
        now_ep = time.time()
        for idx, m in enumerate(models):
            h_raw = raw[idx * 2] or {}
            probe_exists = bool(raw[idx * 2 + 1])
            # Decode bytes if needed
            h = {
                (k.decode("utf-8") if isinstance(k, bytes) else k): (
                    v.decode("utf-8") if isinstance(v, bytes) else v
                )
                for k, v in h_raw.items()
            }
            state_str = h.get("state", "CLOSED")
            try:
                st = CircuitState(state_str)
            except ValueError:
                st = CircuitState.CLOSED
            cd = float(h.get("cooldown_until", 0.0) or 0.0)
            if st == CircuitState.OPEN and now_ep >= cd:
                st = CircuitState.HALF_OPEN
            hist_ttft = float(h.get("historical_avg_ttft_ms") or h.get("avg_ttft_ms") or 0.0)
            rec_ttft = float(h.get("recent_avg_ttft_ms", 0.0) or 0.0)
            last_fail = float(h.get("last_failure_at") or h.get("last_failure") or 0.0)
            out[m] = ModelHealth(
                state=st,
                failure_count=int(h.get("failure_count", 0) or 0),
                consecutive_failures=int(h.get("consecutive_failures") or h.get("failure_count") or 0),
                recent_503=int(h.get("recent_503", 0) or 0),
                recent_timeouts=int(h.get("recent_timeouts", 0) or 0),
                recent_successes=int(h.get("recent_successes", 0) or 0),
                sample_count=int(h.get("sample_count", 0) or 0),
                avg_ttft_ms=hist_ttft,
                historical_avg_ttft_ms=hist_ttft,
                recent_avg_ttft_ms=rec_ttft,
                recent_recovered=str(h.get("recent_recovered", "0")).lower() in ("1", "true", "yes"),
                cooldown_until=cd,
                last_success=float(h.get("last_success", 0.0) or 0.0),
                last_failure=last_fail,
                last_failure_at=last_fail,
                probe_active=probe_exists,
            )
        return out

    async def get_snapshots(self, models: list[str]) -> tuple[dict[str, ModelHealth], bool]:
        """
        Return (model -> ModelHealth, coordinated_via_redis).
        If Redis is unavailable, coordinated_via_redis=False (degraded mode).
        """
        client = core_cache.redis_client
        if client is not None:
            res = self._snapshot_from_redis_sync(client, models)
            if res is not None:
                return res, True
        else:
            self._note_degraded("redis_client is None")

        async with self._local_lock:
            now_ep = time.time()
            local_snaps: dict[str, ModelHealth] = {}
            for m in models:
                h = self._get_health(m)
                eff_state = h.state
                if eff_state == CircuitState.OPEN and now_ep >= h.cooldown_until:
                    eff_state = CircuitState.HALF_OPEN
                local_snaps[m] = ModelHealth(
                    state=eff_state,
                    failure_count=h.failure_count,
                    consecutive_failures=h.consecutive_failures,
                    recent_503=h.recent_503,
                    recent_timeouts=h.recent_timeouts,
                    recent_successes=h.recent_successes,
                    sample_count=h.sample_count,
                    avg_ttft_ms=h.historical_avg_ttft_ms or h.avg_ttft_ms,
                    historical_avg_ttft_ms=h.historical_avg_ttft_ms or h.avg_ttft_ms,
                    recent_avg_ttft_ms=h.recent_avg_ttft_ms,
                    recent_recovered=h.recent_recovered,
                    cooldown_until=h.cooldown_until,
                    last_success=h.last_success,
                    last_failure=h.last_failure,
                    last_failure_at=h.last_failure_at or h.last_failure,
                    probe_active=h.probe_active,
                )
            return local_snaps, False

    async def acquire_attempt(self, model: str) -> tuple[bool, Optional[str]]:
        """
        Check availability and acquire a HALF_OPEN probe lease if needed.
        Returns (allowed, probe_token_if_half_open).
        """
        client = core_cache.redis_client
        probe_token = str(uuid.uuid4())
        probe_ttl = int(settings.AI_HEALTH_PROBE_TTL_SECONDS)
        now_ep = time.time()

        if client is not None:
            try:
                status = client.eval(
                    _LUA_ACQUIRE_MODEL,
                    2,
                    _health_key(model),
                    _probe_key(model),
                    str(now_ep),
                    probe_token,
                    str(probe_ttl),
                )
                if isinstance(status, bytes):
                    status = status.decode("utf-8")
                if status == "CLOSED":
                    return True, None
                if status == "HALF_OPEN_ACQUIRED":
                    logger.info(
                        "[CircuitBreaker] %s cooldown expired. Acquired shared HALF_OPEN probe lease.",
                        model,
                    )
                    return True, probe_token
                return False, None
            except Exception as exc:
                self._note_degraded(f"Redis acquire_attempt failed: {exc}")

        # Degraded local mode
        async with self._local_lock:
            h = self._get_health(model)
            if h.state == CircuitState.CLOSED:
                return True, None
            if h.state == CircuitState.OPEN:
                if now_ep >= h.cooldown_until:
                    h.state = CircuitState.HALF_OPEN
                    h.probe_active = True
                    logger.info(
                        "[CircuitBreaker] %s local cooldown expired -> HALF_OPEN (degraded)",
                        model,
                    )
                    return True, probe_token
                return False, None
            if h.state == CircuitState.HALF_OPEN:
                if h.probe_active:
                    return False, None
                h.probe_active = True
                return True, probe_token
            return False, None

    async def release_probe(self, model: str, probe_token: Optional[str]) -> None:
        if not probe_token:
            return
        client = core_cache.redis_client
        if client is not None:
            try:
                client.eval(_LUA_RELEASE_PROBE, 1, _probe_key(model), probe_token)
            except Exception:
                pass
        async with self._local_lock:
            h = self._get_health(model)
            h.probe_active = False

    @staticmethod
    def _compute_success_update(
        *,
        prev_state: str,
        prev_failures: int,
        prev_samples: int,
        prev_recent_succ: int,
        prev_hist_avg: float,
        prev_recent_avg: float,
        prev_recent_recovered: bool,
        prev_last_failure: float,
        ttft_ms: Optional[float],
    ) -> dict[str, object]:
        recovery_threshold = max(2, int(getattr(settings, "AI_HEALTH_MIN_SAMPLES_FOR_LATENCY", 3)))
        came_from_recovery = (
            prev_state != "CLOSED"
            or prev_failures > 0
            or prev_recent_recovered
            or (prev_last_failure > 0 and prev_recent_succ == 0)
        )
        new_samples = prev_samples + 1
        if prev_state != "CLOSED" or prev_failures > 0:
            new_succ = 1
        else:
            new_succ = prev_recent_succ + 1

        if ttft_ms is not None:
            new_hist = ttft_ms if prev_hist_avg <= 0 else (0.7 * prev_hist_avg + 0.3 * ttft_ms)
            new_recent = ttft_ms if prev_recent_avg <= 0 else (0.7 * prev_recent_avg + 0.3 * ttft_ms)
        else:
            new_hist = prev_hist_avg
            new_recent = prev_recent_avg

        still_recovering = bool(came_from_recovery and new_succ < recovery_threshold)
        return {
            "samples": new_samples,
            "recent_successes": new_succ,
            "historical_avg_ttft_ms": round(new_hist, 2),
            "recent_avg_ttft_ms": round(new_recent, 2),
            "recent_recovered": still_recovering,
        }

    async def record_success(
        self,
        model: str,
        *,
        ttft_ms: Optional[float] = None,
        probe_token: Optional[str] = None,
    ) -> None:
        now_ep = time.time()
        client = core_cache.redis_client
        if client is not None:
            try:
                key = _health_key(model)
                prev = client.hgetall(key) or {}
                prev_decoded = {
                    (k.decode("utf-8") if isinstance(k, bytes) else k): (
                        v.decode("utf-8") if isinstance(v, bytes) else v
                    )
                    for k, v in prev.items()
                }
                prev_state = prev_decoded.get("state", "CLOSED")
                prev_failures = int(prev_decoded.get("consecutive_failures") or prev_decoded.get("failure_count") or 0)
                prev_hist = float(prev_decoded.get("historical_avg_ttft_ms") or prev_decoded.get("avg_ttft_ms") or 0.0)
                prev_recent = float(prev_decoded.get("recent_avg_ttft_ms", 0.0) or 0.0)
                prev_rec_flag = str(prev_decoded.get("recent_recovered", "0")).lower() in ("1", "true", "yes")
                prev_last_fail = float(prev_decoded.get("last_failure_at") or prev_decoded.get("last_failure") or 0.0)
                upd = self._compute_success_update(
                    prev_state=prev_state,
                    prev_failures=prev_failures,
                    prev_samples=int(prev_decoded.get("sample_count", 0) or 0),
                    prev_recent_succ=int(prev_decoded.get("recent_successes", 0) or 0),
                    prev_hist_avg=prev_hist,
                    prev_recent_avg=prev_recent,
                    prev_recent_recovered=prev_rec_flag,
                    prev_last_failure=prev_last_fail,
                    ttft_ms=ttft_ms,
                )
                pipe = client.pipeline(transaction=True)
                pipe.hset(
                    key,
                    mapping={
                        "state": "CLOSED",
                        "failure_count": 0,
                        "consecutive_failures": 0,
                        "recent_503": 0,
                        "recent_timeouts": 0,
                        "recent_successes": int(upd["recent_successes"]),
                        "sample_count": int(upd["samples"]),
                        "avg_ttft_ms": float(upd["historical_avg_ttft_ms"]),
                        "historical_avg_ttft_ms": float(upd["historical_avg_ttft_ms"]),
                        "recent_avg_ttft_ms": float(upd["recent_avg_ttft_ms"]),
                        "recent_recovered": 1 if upd["recent_recovered"] else 0,
                        "last_success": now_ep,
                    },
                )
                ttl_s = max(3600, int(getattr(settings, "AI_HEALTH_REDIS_TTL_SECONDS", 1800)))
                pipe.expire(key, ttl_s)
                pipe.execute()
                if probe_token:
                    client.eval(_LUA_RELEASE_PROBE, 1, _probe_key(model), probe_token)
                if prev_state != "CLOSED":
                    logger.info("[CircuitBreaker] %s probe SUCCEEDED. State -> CLOSED (recent_recovered=%s)", model, upd["recent_recovered"])
            except Exception as exc:
                self._note_degraded(f"Redis record_success failed: {exc}")

        async with self._local_lock:
            h = self._get_health(model)
            upd = self._compute_success_update(
                prev_state=h.state.value,
                prev_failures=h.failure_count,
                prev_samples=h.sample_count,
                prev_recent_succ=h.recent_successes,
                prev_hist_avg=h.historical_avg_ttft_ms or h.avg_ttft_ms,
                prev_recent_avg=h.recent_avg_ttft_ms,
                prev_recent_recovered=h.recent_recovered,
                prev_last_failure=h.last_failure_at or h.last_failure,
                ttft_ms=ttft_ms,
            )
            h.last_success = now_ep
            h.recent_successes = int(upd["recent_successes"])
            h.sample_count = int(upd["samples"])
            h.historical_avg_ttft_ms = float(upd["historical_avg_ttft_ms"])
            h.avg_ttft_ms = h.historical_avg_ttft_ms
            h.recent_avg_ttft_ms = float(upd["recent_avg_ttft_ms"])
            h.recent_recovered = bool(upd["recent_recovered"])
            h.probe_active = False
            if h.state != CircuitState.CLOSED or h.failure_count > 0:
                if h.state != CircuitState.CLOSED:
                    logger.info("[CircuitBreaker] %s local state -> CLOSED (recent_recovered=%s)", model, h.recent_recovered)
                h.state = CircuitState.CLOSED
                h.failure_count = 0
                h.consecutive_failures = 0
                h.recent_503 = 0
                h.recent_timeouts = 0

    def _escalated_cooldown(self, error_type: str, consecutive_failures: int) -> float:
        base = self.COOLDOWNS.get(error_type, self.COOLDOWNS["DEFAULT"])
        max_cd = float(getattr(settings, "AI_HEALTH_MAX_COOLDOWN_SECONDS", 600.0))
        if consecutive_failures <= 1:
            return base
        if consecutive_failures == 2:
            return min(max_cd, max(base, 180.0))
        return min(max_cd, max(base, 600.0))

    async def record_failure(
        self,
        model: str,
        error_type: str,
        cooldown_override: Optional[float] = None,
        *,
        probe_token: Optional[str] = None,
    ) -> None:
        now_ep = time.time()
        max_hist_ttl = int(getattr(settings, "AI_HEALTH_REDIS_TTL_SECONDS", 1800))
        f_count = 1
        cooldown_s = self._escalated_cooldown(error_type, f_count)
        if cooldown_override is not None:
            ov = float(cooldown_override)
            # Negative/zero override simulates an already-expired cooldown; positive overrides (e.g. Retry-After) are never shortened
            cooldown_s = ov if ov <= 0 else max(cooldown_s, ov)
        cooldown_until = now_ep + cooldown_s

        client = core_cache.redis_client
        if client is not None:
            try:
                key = _health_key(model)
                prev = client.hgetall(key) or {}
                prev_decoded = {
                    (k.decode("utf-8") if isinstance(k, bytes) else k): (
                        v.decode("utf-8") if isinstance(v, bytes) else v
                    )
                    for k, v in prev.items()
                }
                f_count = int(prev_decoded.get("consecutive_failures") or prev_decoded.get("failure_count") or 0) + 1
                escalated = self._escalated_cooldown(error_type, f_count)
                if cooldown_override is not None:
                    ov = float(cooldown_override)
                    cooldown_s = ov if ov <= 0 else max(escalated, ov)
                else:
                    cooldown_s = escalated
                cooldown_until = now_ep + cooldown_s
                r503 = int(prev_decoded.get("recent_503", 0) or 0) + (1 if error_type == "503" else 0)
                rto = int(prev_decoded.get("recent_timeouts", 0) or 0) + (1 if error_type == "TIMEOUT" else 0)
                # Penalize current reliability while preserving historical_avg_ttft_ms & sample_count
                mapping = {
                    "state": "OPEN",
                    "failure_count": f_count,
                    "consecutive_failures": f_count,
                    "recent_503": r503,
                    "recent_timeouts": rto,
                    "recent_successes": 0,
                    "recent_recovered": 0,
                    "cooldown_until": cooldown_until,
                    "last_failure": now_ep,
                    "last_failure_at": now_ep,
                }
                if f_count >= 2:
                    mapping["recent_avg_ttft_ms"] = 0.0
                pipe = client.pipeline(transaction=True)
                pipe.hset(key, mapping=mapping)
                pipe.expire(key, max(max_hist_ttl, int(cooldown_s) + 300))
                pipe.execute()
                if probe_token:
                    client.eval(_LUA_RELEASE_PROBE, 1, _probe_key(model), probe_token)
            except Exception as exc:
                self._note_degraded(f"Redis record_failure failed: {exc}")

        async with self._local_lock:
            h = self._get_health(model)
            h.last_failure = now_ep
            h.last_failure_at = now_ep
            h.failure_count += 1
            h.consecutive_failures = h.failure_count
            if client is None:
                escalated = self._escalated_cooldown(error_type, h.failure_count)
                if cooldown_override is not None:
                    ov = float(cooldown_override)
                    cooldown_s = ov if ov <= 0 else max(escalated, ov)
                else:
                    cooldown_s = escalated
                cooldown_until = now_ep + cooldown_s
            # Immediately penalize recent reliability without erasing historical_avg_ttft_ms / sample_count
            h.recent_successes = 0
            h.recent_recovered = False
            if h.failure_count >= 2:
                h.recent_avg_ttft_ms = 0.0
            if error_type == "503":
                h.recent_503 += 1
            elif error_type == "TIMEOUT":
                h.recent_timeouts += 1
            h.state = CircuitState.OPEN
            h.opened_at = time.monotonic()
            h.cooldown_until = cooldown_until
            h.probe_active = False

        logger.warning(
            "[CircuitBreaker] %s FAILED (%s, failures=%d). State -> OPEN for %.1fs",
            model,
            error_type,
            h.failure_count if client is None else f_count,
            cooldown_s,
        )
