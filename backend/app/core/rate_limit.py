"""
rate_limit.py — Rate limiting and trusted-proxy IP resolution helpers.

Three tools, chosen to keep Redis usage (Upstash free tier: 500K commands/month) near zero:

* hit_window()   — in-memory fixed window. For short burst limits and the global per-IP flood guard.
                   Per-process (assumes single-process Uvicorn deployment).
* hit_daily()    — per-day counter (resets at IST midnight) via atomic Redis Lua INCR+EXPIRE.
                   Strict Gemini endpoints fail closed (HTTP 503) if configured Redis is unavailable;
                   explicit memory mode uses local fixed-window fallback.
* DB counts      — mentor messages and resume analyses are already stored, so their daily/session
                   quotas are counted straight from the tables (authoritative, survives restarts).
"""
import ipaddress
import json
import logging
import threading
import time
from datetime import datetime, timedelta, timezone
from typing import Optional
from zoneinfo import ZoneInfo

from fastapi import HTTPException

from app.core import cache
from app.core.config import settings

logger = logging.getLogger("placementos.rate_limit")

IST = ZoneInfo("Asia/Kolkata")

_lock = threading.Lock()
_windows: dict[str, tuple[int, float]] = {}   # key -> (count, window_end_monotonic)
_MAX_TRACKED_KEYS = 20_000

_LUA_DAILY_INCR = """
local count = redis.call("INCR", KEYS[1])
if count == 1 or tonumber(redis.call("TTL", KEYS[1])) < 0 then
    redis.call("EXPIRE", KEYS[1], tonumber(ARGV[1]))
end
local ttl = redis.call("TTL", KEYS[1])
return {count, ttl}
"""


def ist_day_start_utc() -> datetime:
    """Start of the current IST calendar day, as an aware UTC datetime (for DB comparisons)."""
    now_ist = datetime.now(IST)
    return now_ist.replace(hour=0, minute=0, second=0, microsecond=0).astimezone(timezone.utc)


def seconds_until_ist_midnight() -> int:
    now_ist = datetime.now(IST)
    midnight = (now_ist + timedelta(days=1)).replace(hour=0, minute=0, second=0, microsecond=0)
    return max(int((midnight - now_ist).total_seconds()), 1)


def too_many_requests(detail: str, retry_after: int) -> HTTPException:
    return HTTPException(
        status_code=429,
        detail=detail,
        headers={"Retry-After": str(max(int(retry_after), 1))},
    )


def hit_window(key: str, limit: int, window_seconds: int) -> tuple[bool, int]:
    """
    Count one hit in an in-memory fixed window. Returns (allowed, retry_after_seconds).

    Overflow policy: only prune expired keys when inserting a brand-new key at capacity;
    if still at capacity after pruning, preserve all existing active windows and reject
    new untracked keys conservatively rather than wiping active rate-limit state.
    """
    now = time.monotonic()
    with _lock:
        if key not in _windows and len(_windows) >= _MAX_TRACKED_KEYS:
            stale = [k for k, (_, end) in _windows.items() if end <= now]
            for k in stale:
                del _windows[k]
            if len(_windows) >= _MAX_TRACKED_KEYS:
                return False, max(int(window_seconds), 1)

        count, end = _windows.get(key, (0, 0.0))
        if end <= now:
            count, end = 0, now + window_seconds
        count += 1
        _windows[key] = (count, end)
        return count <= limit, max(int(end - now) + 1, 1)


def enforce_window(bucket: str, subject, limit: int, window_seconds: int, message: str) -> None:
    """Raise 429 if `subject` exceeded `limit` hits per `window_seconds` for `bucket`."""
    allowed, retry_after = hit_window(f"{bucket}:{subject}", limit, window_seconds)
    if not allowed:
        raise too_many_requests(message, retry_after)


def hit_daily(bucket: str, subject, limit: int, *, strict: bool = False) -> tuple[bool, int]:
    """
    Count one hit against a per-day quota (resets at IST midnight) using an atomic
    Redis Lua INCR+EXPIRE script. Returns (allowed, retry_after).

    When strict=True and Redis is configured (CACHE_BACKEND != "memory" and REDIS_URL set),
    raises HTTP 503 (Retry-After: 30) if Redis is unavailable instead of downgrading daily
    Gemini quotas to process-local windows.
    """
    day = datetime.now(IST).strftime("%Y%m%d")
    key = f"rl:{bucket}:{subject}:{day}"
    retry_after = seconds_until_ist_midnight()

    client = cache.redis_client
    redis_configured = cache.is_redis_configured()

    if client is None and redis_configured and strict:
        client = cache.ensure_redis_client()

    if client is not None:
        try:
            res = client.eval(_LUA_DAILY_INCR, 1, key, str(retry_after + 60))
            count = int(res[0])
            ttl_val = int(res[1]) if len(res) > 1 else retry_after
            effective_retry = ttl_val if ttl_val > 0 else retry_after
            return count <= limit, effective_retry
        except Exception as exc:
            if strict and redis_configured:
                logger.error("Redis unavailable for strict daily quota bucket=%s: %s", bucket, exc)
                raise HTTPException(
                    status_code=503,
                    detail="Quota service temporarily unavailable. Please try again shortly.",
                    headers={"Retry-After": "30"},
                ) from exc
            logger.warning("Redis unavailable for daily quota, using in-memory fallback: %s", exc)
    elif redis_configured and strict:
        logger.error("Redis unavailable for strict daily quota bucket=%s (no client)", bucket)
        raise HTTPException(
            status_code=503,
            detail="Quota service temporarily unavailable. Please try again shortly.",
            headers={"Retry-After": "30"},
        )

    return hit_window(key, limit, retry_after)


def enforce_daily(
    bucket: str,
    subject,
    limit: int,
    message: str,
    *,
    strict: bool = False,
) -> None:
    """Raise 429 if `subject` exceeded `limit` uses per IST day for `bucket`."""
    allowed, retry_after = hit_daily(bucket, subject, limit, strict=strict)
    if not allowed:
        raise too_many_requests(message, retry_after)


# ---------------------------------------------------------------------------
# Trusted proxy IP resolution & pure-ASGI middlewares
# ---------------------------------------------------------------------------

def parse_trusted_proxy_networks(raw_hosts: str) -> list[ipaddress.IPv4Network | ipaddress.IPv6Network]:
    """Parse comma-separated proxy IPs/CIDRs cleanly. Wildcards are rejected."""
    nets: list[ipaddress.IPv4Network | ipaddress.IPv6Network] = []
    for item in (raw_hosts or "").split(","):
        token = item.strip()
        if not token or token == "*":
            if token == "*":
                logger.warning("Ignoring unsafe wildcard '*' in TRUSTED_PROXY_HOSTS")
            continue
        try:
            nets.append(ipaddress.ip_network(token, strict=False))
        except ValueError:
            logger.warning("Ignoring invalid CIDR/IP in TRUSTED_PROXY_HOSTS: %r", token)
    return nets


def _parse_ip_address(raw_value: str | None) -> Optional[str]:
    """Validate and normalize an IPv4/IPv6 address (with optional port)."""
    if not raw_value:
        return None
    val = raw_value.strip()
    if not val:
        return None
    if val.startswith("["):
        end = val.find("]")
        if end == -1:
            return None
        val = val[1:end]
    elif val.count(":") == 1 and "." in val:
        # IPv4 host:port
        val = val.rsplit(":", 1)[0]

    try:
        return str(ipaddress.ip_address(val))
    except ValueError:
        return None


def _is_trusted_proxy(
    ip_str: Optional[str],
    trusted_nets: list[ipaddress.IPv4Network | ipaddress.IPv6Network],
) -> bool:
    if not ip_str or not trusted_nets:
        return False
    try:
        ip_obj = ipaddress.ip_address(ip_str)
    except ValueError:
        return False
    return any(ip_obj in net for net in trusted_nets)


def resolve_client_ip(
    scope: dict,
    *,
    trust_enabled: bool,
    trusted_nets: list[ipaddress.IPv4Network | ipaddress.IPv6Network],
    trust_enterprise_true_client_ip: bool = False,
    trust_xff: bool = False,
) -> tuple[str, int, str]:
    """
    Resolve client IP safely with a strict trusted-proxy trust boundary:
      1. Validate immediate TCP peer against trusted_nets.
      2. Primary: CF-Connecting-IP (overwritten by Cloudflare).
      3. Optional: True-Client-IP only when Cloudflare Enterprise Managed Transform is enabled.
      4. Optional fallback: right-to-left X-Forwarded-For skipping trusted_nets.
      5. Fallback: immediate peer IP.
    """
    client = scope.get("client")
    peer_raw = client[0] if client else None
    peer_port = int(client[1]) if client and len(client) > 1 and client[1] is not None else 0
    peer_ip = _parse_ip_address(peer_raw) or (peer_raw or "unknown")

    if not trust_enabled or not _is_trusted_proxy(peer_ip, trusted_nets):
        return peer_ip, peer_port, "peer"

    headers: dict[bytes, bytes] = {}
    for name, value in scope.get("headers") or ():
        lname = name.lower()
        if lname in (b"cf-connecting-ip", b"true-client-ip", b"x-forwarded-for"):
            if lname == b"x-forwarded-for" and lname in headers:
                headers[lname] = headers[lname] + b", " + value
            else:
                headers[lname] = value

    cf_ip = _parse_ip_address(headers.get(b"cf-connecting-ip", b"").decode("latin1", errors="ignore"))
    if cf_ip:
        return cf_ip, peer_port, "cf-connecting-ip"

    if trust_enterprise_true_client_ip:
        tc_ip = _parse_ip_address(headers.get(b"true-client-ip", b"").decode("latin1", errors="ignore"))
        if tc_ip:
            return tc_ip, peer_port, "true-client-ip"

    if trust_xff and b"x-forwarded-for" in headers:
        xff_raw = headers[b"x-forwarded-for"].decode("latin1", errors="ignore")
        for hop in reversed(xff_raw.split(",")):
            parsed = _parse_ip_address(hop)
            if not parsed:
                continue
            if not _is_trusted_proxy(parsed, trusted_nets):
                return parsed, peer_port, "xff"

    return peer_ip, peer_port, "peer"


class TrustedProxyMiddleware:
    """
    Pure-ASGI middleware updating scope["client"] when traffic arrives from
    explicitly verified trusted proxy CIDRs. Register OUTSIDE RateLimitMiddleware.
    """

    def __init__(
        self,
        app,
        *,
        trust_enabled: Optional[bool] = None,
        trusted_hosts: Optional[str] = None,
        trust_enterprise_true_client_ip: Optional[bool] = None,
        trust_xff: Optional[bool] = None,
    ):
        self.app = app
        self.trust_enabled = (
            settings.TRUST_PROXY_HEADERS if trust_enabled is None else bool(trust_enabled)
        )
        raw_hosts = settings.TRUSTED_PROXY_HOSTS if trusted_hosts is None else trusted_hosts
        self.trusted_nets = parse_trusted_proxy_networks(raw_hosts)
        self.trust_enterprise_true_client_ip = (
            settings.TRUST_CF_ENTERPRISE_TRUE_CLIENT_IP
            if trust_enterprise_true_client_ip is None
            else bool(trust_enterprise_true_client_ip)
        )
        self.trust_xff = settings.TRUST_X_FORWARDED_FOR if trust_xff is None else bool(trust_xff)
        if self.trust_enabled and not self.trusted_nets:
            logger.warning(
                "TRUST_PROXY_HEADERS is enabled with empty/invalid TRUSTED_PROXY_HOSTS; "
                "forwarded headers will be ignored."
            )

    async def __call__(self, scope, receive, send):
        if scope["type"] in ("http", "websocket"):
            orig_client = scope.get("client")
            orig_peer = orig_client[0] if orig_client else None
            resolved_ip, port, source = resolve_client_ip(
                scope,
                trust_enabled=self.trust_enabled,
                trusted_nets=self.trusted_nets,
                trust_enterprise_true_client_ip=self.trust_enterprise_true_client_ip,
                trust_xff=self.trust_xff,
            )
            scope["client"] = (resolved_ip, port)
            scope.setdefault("state", {})["client_ip_source"] = source
            logger.debug("client_ip_resolved ip=%s source=%s peer=%s", resolved_ip, source, orig_peer)
        await self.app(scope, receive, send)


class RateLimitMiddleware:
    """
    Pure-ASGI flood guard: at most `limit` requests per `window_seconds` per client IP.
    Pure ASGI (not BaseHTTPMiddleware) so SSE streaming responses are untouched.
    Register it BEFORE CORSMiddleware so its 429 responses still get CORS headers.
    """

    def __init__(self, app, limit: int, window_seconds: int = 60, exempt_paths: tuple[str, ...] = ()):
        self.app = app
        self.limit = limit
        self.window_seconds = window_seconds
        self.exempt_paths = exempt_paths

    async def __call__(self, scope, receive, send):
        if (
            self.limit <= 0
            or scope["type"] != "http"
            or scope["method"] == "OPTIONS"
            or scope["path"] in self.exempt_paths
        ):
            await self.app(scope, receive, send)
            return

        client = scope.get("client")
        ip = client[0] if client else "unknown"
        allowed, retry_after = hit_window(f"ip:{ip}", self.limit, self.window_seconds)
        if allowed:
            await self.app(scope, receive, send)
            return

        body = json.dumps({"detail": "Too many requests. Please slow down."}).encode()
        await send({
            "type": "http.response.start",
            "status": 429,
            "headers": [
                (b"content-type", b"application/json"),
                (b"retry-after", str(retry_after).encode()),
                (b"content-length", str(len(body)).encode()),
            ],
        })
        await send({"type": "http.response.body", "body": body})
