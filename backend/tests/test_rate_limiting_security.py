import os
import sys
import threading
import time
from concurrent.futures import ThreadPoolExecutor

import pytest
from fastapi import HTTPException
from fastapi.responses import JSONResponse

BACKEND_ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))
if BACKEND_ROOT not in sys.path:
    sys.path.insert(0, BACKEND_ROOT)

from app.core import cache as core_cache
from app.core import rate_limit
from app.core.config import settings


class FakeLuaDailyRedis:
    """Thread-safe fake Redis implementing the atomic INCR+EXPIRE+TTL Lua contract."""

    def __init__(self, *, fail: bool = False):
        self.fail = fail
        self.lock = threading.Lock()
        self.counts: dict[str, int] = {}
        self.ttls: dict[str, int] = {}
        self.expire_calls: list[tuple[str, int]] = []

    def eval(self, script: str, numkeys: int, key: str, ttl_arg: str):
        if self.fail:
            raise ConnectionError("Redis connection dropped")
        assert numkeys == 1
        with self.lock:
            c = self.counts.get(key, 0) + 1
            self.counts[key] = c
            cur_ttl = self.ttls.get(key, -1)
            if c == 1 or cur_ttl < 0:
                cur_ttl = int(ttl_arg)
                self.ttls[key] = cur_ttl
                self.expire_calls.append((key, cur_ttl))
            return [c, cur_ttl]


@pytest.fixture(autouse=True)
def reset_windows():
    with rate_limit._lock:
        rate_limit._windows.clear()
    yield
    with rate_limit._lock:
        rate_limit._windows.clear()


def test_parse_trusted_proxy_networks_rejects_wildcard_and_bad_entries():
    nets = rate_limit.parse_trusted_proxy_networks("*, 10.220.0.0/16, bad_cidr, 192.0.2.5")
    assert len(nets) == 2
    assert any(str(n) == "10.220.0.0/16" for n in nets)
    assert any(str(n) == "192.0.2.5/32" for n in nets)


def test_proxy_resolution_blocks_spoofing_and_enforces_header_precedence():
    trusted = rate_limit.parse_trusted_proxy_networks("10.220.0.0/16")

    # 1. Untrusted direct peer spoofing CF-Connecting-IP, True-Client-IP, and XFF -> ignored!
    ip, port, src = rate_limit.resolve_client_ip(
        {
            "client": ("198.51.100.77", 44321),
            "headers": [
                (b"cf-connecting-ip", b"1.2.3.4"),
                (b"true-client-ip", b"5.6.7.8"),
                (b"x-forwarded-for", b"9.9.9.9"),
            ],
        },
        trust_enabled=True,
        trusted_nets=trusted,
        trust_enterprise_true_client_ip=True,
        trust_xff=True,
    )
    assert ip == "198.51.100.77"
    assert src == "peer"

    # 2. Trusted peer with spoofed True-Client-IP disabled by default -> CF-Connecting-IP wins
    ip, _, src = rate_limit.resolve_client_ip(
        {
            "client": ("10.220.1.9", 50000),
            "headers": [
                (b"true-client-ip", b"8.8.8.8"),
                (b"cf-connecting-ip", b"203.0.113.42"),
                (b"x-forwarded-for", b"1.2.3.4, 203.0.113.42, 10.220.1.9"),
            ],
        },
        trust_enabled=True,
        trusted_nets=trusted,
        trust_enterprise_true_client_ip=False,
        trust_xff=True,
    )
    assert ip == "203.0.113.42"
    assert src == "cf-connecting-ip"

    # 3. Trusted peer without CF-Connecting-IP and Enterprise True-Client-IP DISABLED -> spoofed True-Client-IP ignored!
    ip, _, src = rate_limit.resolve_client_ip(
        {
            "client": ("10.220.1.9", 50000),
            "headers": [
                (b"true-client-ip", b"8.8.8.8"),
            ],
        },
        trust_enabled=True,
        trusted_nets=trusted,
        trust_enterprise_true_client_ip=False,
        trust_xff=False,
    )
    assert ip == "10.220.1.9"
    assert src == "peer"

    # 4. Trusted peer with right-to-left XFF fallback + malformed hops ignored
    ip, _, src = rate_limit.resolve_client_ip(
        {
            "client": ("10.220.1.9", 50000),
            "headers": [
                (b"x-forwarded-for", b"1.2.3.4, 203.0.113.99, not-an-ip, 10.220.2.4"),
            ],
        },
        trust_enabled=True,
        trusted_nets=trusted,
        trust_enterprise_true_client_ip=False,
        trust_xff=True,
    )
    assert ip == "203.0.113.99"
    assert src == "xff"


@pytest.mark.anyio
async def test_trusted_proxy_middleware_isolates_real_client_buckets():
    seen_ips: list[str] = []

    async def inner_app(scope, receive, send):
        seen_ips.append(scope["client"][0])
        resp = JSONResponse({"ok": True})
        await resp(scope, receive, send)

    limited = rate_limit.RateLimitMiddleware(inner_app, limit=2, window_seconds=60)
    app_mw = rate_limit.TrustedProxyMiddleware(
        limited,
        trust_enabled=True,
        trusted_hosts="10.220.0.0/16",
    )

    async def _send_noop(msg):
        pass

    async def _recv_noop():
        return {"type": "http.request"}

    # Client A hits 2 times -> allowed; 3rd -> 429
    for _ in range(2):
        await app_mw(
            {"type": "http", "method": "GET", "path": "/api/v1/hub/coding", "client": ("10.220.1.1", 1000), "headers": [(b"cf-connecting-ip", b"198.51.100.1")]},
            _recv_noop,
            _send_noop,
        )
    statuses_a = []
    await app_mw(
        {"type": "http", "method": "GET", "path": "/api/v1/hub/coding", "client": ("10.220.1.1", 1000), "headers": [(b"cf-connecting-ip", b"198.51.100.1")]},
        _recv_noop,
        lambda m: _async_append(statuses_a, m),
    )
    assert statuses_a[0]["status"] == 429

    # Client B via the SAME Render proxy gets a fresh independent bucket
    statuses_b = []
    await app_mw(
        {"type": "http", "method": "GET", "path": "/api/v1/hub/coding", "client": ("10.220.1.1", 1001), "headers": [(b"cf-connecting-ip", b"198.51.100.2")]},
        _recv_noop,
        lambda m: _async_append(statuses_b, m),
    )
    assert statuses_b[0]["status"] == 200
    assert seen_ips == ["198.51.100.1", "198.51.100.1", "198.51.100.2"]


async def _async_append(lst, msg):
    if msg["type"] == "http.response.start":
        lst.append(msg)


def test_atomic_redis_daily_counter_ttl_repair_concurrency_and_strict_503(monkeypatch):
    fake_redis = FakeLuaDailyRedis()
    monkeypatch.setattr(settings, "CACHE_BACKEND", "redis")
    monkeypatch.setattr(settings, "REDIS_URL", "redis://localhost:6379/0")
    monkeypatch.setattr(core_cache, "redis_client", fake_redis)

    # Concurrent increments across threads -> exact count=10, EXPIRE called only once
    def _hit(_i):
        return rate_limit.hit_daily("quiz_gen", 99, 5, strict=True)

    with ThreadPoolExecutor(max_workers=8) as pool:
        results = list(pool.map(_hit, range(10)))

    allowed_count = sum(1 for allowed, _ in results if allowed)
    assert allowed_count == 5
    assert len(fake_redis.expire_calls) == 1

    # Existing key without TTL (TTL == -1) gets repaired automatically on next increment
    repair_key = f"rl:quiz_gen:777:{rate_limit.datetime.now(rate_limit.IST).strftime('%Y%m%d')}"
    fake_redis.counts[repair_key] = 2
    fake_redis.ttls[repair_key] = -1
    allowed, ttl = rate_limit.hit_daily("quiz_gen", 777, 5, strict=True)
    assert allowed is True
    assert ttl > 0
    assert any(k == repair_key for k, _ in fake_redis.expire_calls)

    # Strict daily quota raises HTTP 503 Retry-After: 30 when configured Redis fails
    fake_redis.fail = True
    with pytest.raises(HTTPException) as exc_info:
        rate_limit.enforce_daily("quiz_gen", 99, 5, "limit", strict=True)
    assert exc_info.value.status_code == 503
    assert exc_info.value.headers["Retry-After"] == "30"


def test_hit_window_overflow_preserves_active_keys_and_rejects_untracked(monkeypatch):
    monkeypatch.setattr(rate_limit, "_MAX_TRACKED_KEYS", 3)

    # Populate 3 active keys (1 already near limit)
    assert rate_limit.hit_window("active_1", 2, 60)[0] is True
    assert rate_limit.hit_window("active_1", 2, 60)[0] is True
    assert rate_limit.hit_window("active_2", 2, 60)[0] is True
    assert rate_limit.hit_window("active_3", 2, 60)[0] is True

    # 4th untracked key arrives at full active capacity -> rejected, NOT wiped!
    allowed_new, _ = rate_limit.hit_window("attacker_4", 2, 60)
    assert allowed_new is False
    # Existing active_1 counter MUST still be intact (3rd hit still blocked!)
    assert rate_limit.hit_window("active_1", 2, 60)[0] is False

    # Force active_2 expired -> pruning makes room for 1 new untracked key cleanly
    with rate_limit._lock:
        rate_limit._windows["active_2"] = (1, time.monotonic() - 1.0)
    allowed_after_prune, _ = rate_limit.hit_window("new_legit", 2, 60)
    assert allowed_after_prune is True
