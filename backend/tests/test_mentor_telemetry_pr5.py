import os
import sys
import time
from types import SimpleNamespace

BACKEND_ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))
if BACKEND_ROOT not in sys.path:
    sys.path.insert(0, BACKEND_ROOT)

import pytest

from app.core.request_context import RequestContext
from app.core.telemetry import TelemetryCollector, sanitize_telemetry_payload, telemetry


def test_sanitizer_strips_sensitive_fields():
    raw = {
        "request_id": "req-1",
        "mode": "teacher",
        "prompt": "Secret system prompt text",
        "message": "User private message",
        "history": [{"role": "user", "content": "hidden"}],
        "headers": {"authorization": "Bearer abc", "cookie": "sid=xyz", "x-ok": "yes"},
        "token": "jwt-token",
        "api_key": "AIza...",
        "exception_detail": "Traceback ...",
        "model_ttft_ms": 412.5,
    }
    clean = sanitize_telemetry_payload(raw)
    for forbidden in ("prompt", "message", "history", "token", "api_key", "exception_detail"):
        assert forbidden not in clean
    assert "authorization" not in clean["headers"]
    assert "cookie" not in clean["headers"]
    assert clean["headers"]["x-ok"] == "yes"
    assert clean["model_ttft_ms"] == 412.5


def test_bounded_queue_drops_cleanly_on_overflow():
    collector = TelemetryCollector(queue_max_size=3, history_size=10, start_worker=False)
    accepted = [
        collector.record_trace({"request_id": f"r-{i}", "mode": "mentor", "status": "completed", "total_ms": 100.0 + i})
        for i in range(6)
    ]
    assert accepted.count(True) == 3
    assert accepted.count(False) == 3

    collector.flush()
    summary = collector.get_summary()
    assert summary["recorded_total"] == 3
    assert summary["dropped_total"] == 3


def test_summary_computes_separate_p50_and_p95_per_stage():
    collector = TelemetryCollector(queue_max_size=50, history_size=50, start_worker=False)
    for i in range(1, 21):
        collector.record_trace(
            {
                "request_id": f"r-{i}",
                "mode": "teacher" if i % 2 == 0 else "mentor",
                "status": "completed",
                "selected_model": "gemini-3.5-flash-lite",
                "router_ms": float(i),
                "classifier_ms": float(i * 10),
                "context_ms": float(i * 5),
                "model_ttft_ms": float(i * 50),
                "end_to_end_ttft_ms": float(i * 60),
                "generation_ms": float(i * 100),
                "total_ms": float(i * 110),
            }
        )
    collector.flush()
    summary = collector.get_summary()
    assert summary["recorded_total"] == 20
    assert summary["by_status"] == {"completed": 20}
    assert summary["by_mode"] == {"mentor": 10, "teacher": 10}
    assert summary["latencies"]["model_ttft_ms"]["p50_ms"] == 525.0
    assert summary["latencies"]["model_ttft_ms"]["p95_ms"] == 952.5
    assert summary["latencies"]["classifier_ms"]["p50_ms"] == 105.0
    assert summary["latencies"]["total_ms"]["p95_ms"] == 2095.5


def test_request_context_recalculate_preserves_http_started_at():
    started = time.monotonic() - 1.5
    ctx = RequestContext(mode="teacher", started_at=started, request_id="req-switch")
    ctx.set_trace(router_ms=12.4)
    old_total_deadline = ctx.total_deadline

    ctx.recalculate_for_mode("mentor")
    assert ctx.started_at == started
    assert ctx.request_id == "req-switch"
    assert ctx.mode == "mentor"
    assert ctx.trace["mode"] == "mentor"
    assert ctx.trace["router_ms"] == 12.4
    assert ctx.total_deadline < old_total_deadline


@pytest.mark.anyio
async def test_gateway_stream_records_telemetry_fields(monkeypatch):
    from app.core import cache as core_cache
    from app.ai.gateway import AIGateway

    monkeypatch.setattr(core_cache, "redis_client", None)
    gw = AIGateway()
    monkeypatch.setattr(gw, "_resolve_models", lambda task, model_override=None: ["m1", "m2"])

    attempt = 0

    async def fake_stream(*, model, contents, config):
        nonlocal attempt
        attempt += 1
        if attempt == 1:
            raise TimeoutError("simulated slow first model")
        async def _gen():
            yield SimpleNamespace(text="hello ")
            yield SimpleNamespace(text="world")
        return _gen()

    gw.client.aio.models.generate_content_stream = fake_stream
    ctx = RequestContext(mode="teacher")
    chunks = [c async for c in gw.generate_stream(task="teacher_response", prompt="hi", request_context=ctx)]
    assert chunks == ["hello ", "world"]
    assert ctx.trace["selected_model"] == "m2"
    assert ctx.trace["fallback_count"] == 1
    assert isinstance(ctx.trace["model_ttft_ms"], float)
    assert isinstance(ctx.trace["end_to_end_ttft_ms"], float)
    assert isinstance(ctx.trace["generation_ms"], float)


def test_latency_telemetry_disabled_in_production(monkeypatch):
    from app.core.config import settings

    monkeypatch.setattr(settings, "APP_ENV", "production")
    collector = TelemetryCollector(queue_max_size=10, history_size=10, start_worker=False)
    accepted = collector.record_trace({"request_id": "req-prod", "mode": "mentor", "status": "completed"})
    collector.flush()
    assert accepted is False


