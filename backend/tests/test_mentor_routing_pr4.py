import asyncio
import sys
import threading
import time
from pathlib import Path
from types import SimpleNamespace

import pytest

BACKEND_DIR = Path(__file__).resolve().parent.parent
if str(BACKEND_DIR) not in sys.path:
    sys.path.insert(0, str(BACKEND_DIR))

from app.ai import health_registry as hr_mod
from app.ai.errors import AI_MODEL_UNAVAILABLE, AI_PRETOKEN_DEADLINE_EXCEEDED, AITimeoutError, AIUnavailableError
from app.ai.gateway import AIGateway, CircuitState
from app.core import cache as core_cache
from app.core.config import settings
from app.core.request_context import RequestContext


@pytest.fixture
def anyio_backend():
    return "asyncio"


class FakeDistributedRedis:
    """Thread-safe in-memory Redis mock supporting hashes, SET NX EX, pipelines, and PR 4 Lua scripts."""

    def __init__(self):
        self.lock = threading.Lock()
        self.hashes: dict[str, dict[str, str]] = {}
        self.kv: dict[str, tuple[str, float | None]] = {}

    def _purge_if_expired(self, key: str):
        entry = self.kv.get(key)
        if entry and entry[1] is not None and time.time() >= entry[1]:
            del self.kv[key]

    def set(self, key: str, value: str, nx: bool = False, ex: int | None = None):
        with self.lock:
            self._purge_if_expired(key)
            if nx and key in self.kv:
                return False
            exp = (time.time() + ex) if ex is not None else None
            self.kv[key] = (str(value), exp)
            return True

    def get(self, key: str):
        with self.lock:
            self._purge_if_expired(key)
            entry = self.kv.get(key)
            return entry[0] if entry else None

    def exists(self, key: str) -> int:
        return 1 if self.get(key) is not None else 0

    def hgetall(self, key: str) -> dict[str, str]:
        with self.lock:
            return dict(self.hashes.get(key, {}))

    def hset(self, key: str, mapping: dict):
        with self.lock:
            h = self.hashes.setdefault(key, {})
            for k, v in mapping.items():
                h[str(k)] = str(v)

    def expire(self, key: str, ttl: int):
        return True

    def pipeline(self, transaction: bool = False):
        fake = self

        class _Pipe:
            def __init__(self):
                self.ops = []

            def hgetall(self, k):
                self.ops.append(("hgetall", (k,)))
                return self

            def exists(self, k):
                self.ops.append(("exists", (k,)))
                return self

            def hset(self, k, mapping):
                self.ops.append(("hset", (k, mapping)))
                return self

            def expire(self, k, ttl):
                self.ops.append(("expire", (k, ttl)))
                return self

            def execute(self):
                res = []
                for name, args in self.ops:
                    res.append(getattr(fake, name)(*args))
                return res

        return _Pipe()

    def eval(self, script: str, numkeys: int, *args):
        keys = args[:numkeys]
        argv = args[numkeys:]
        with self.lock:
            if script is hr_mod._LUA_ACQUIRE_MODEL:
                hkey, pkey = keys[0], keys[1]
                now_ep = float(argv[0])
                ptok = str(argv[1])
                pttl = int(argv[2])
                h = self.hashes.setdefault(hkey, {})
                state = h.get("state")
                if not state or state == "CLOSED":
                    return "CLOSED"
                if state == "OPEN":
                    cd = float(h.get("cooldown_until", "0"))
                    if now_ep < cd:
                        return "OPEN"
                    self._purge_if_expired(pkey)
                    if pkey not in self.kv:
                        self.kv[pkey] = (ptok, time.time() + pttl)
                        h["state"] = "HALF_OPEN"
                        return "HALF_OPEN_ACQUIRED"
                    h["state"] = "HALF_OPEN"
                    return "HALF_OPEN_BUSY"
                if state == "HALF_OPEN":
                    self._purge_if_expired(pkey)
                    if pkey in self.kv:
                        return "HALF_OPEN_BUSY"
                    self.kv[pkey] = (ptok, time.time() + pttl)
                    return "HALF_OPEN_ACQUIRED"
                return "OPEN"

            if script is hr_mod._LUA_RELEASE_PROBE:
                pkey = keys[0]
                ptok = str(argv[0])
                self._purge_if_expired(pkey)
                entry = self.kv.get(pkey)
                if entry and entry[0] == ptok:
                    del self.kv[pkey]
                    return 1
                return 0

        raise AssertionError("Unexpected Lua script in FakeDistributedRedis")


@pytest.mark.anyio
async def test_two_workers_half_open_single_probe_lease(monkeypatch):
    redis_mock = FakeDistributedRedis()
    monkeypatch.setattr(core_cache, "redis_client", redis_mock)

    worker1 = AIGateway()
    worker2 = AIGateway()

    # Worker 1 fails m1 with an already-expired cooldown so m1 is HALF_OPEN (tier=1),
    # while m2 is CLOSED with a recent failure (tier=2) so m1 is tried first.
    await worker1.health.record_failure("m1", "503", cooldown_override=-1.0)
    redis_mock.hset(hr_mod._health_key("m2"), {"state": "CLOSED", "recent_503": 1})

    probe_started = asyncio.Event()
    allow_probe_finish = asyncio.Event()
    calls_per_model = {"m1": 0, "m2": 0}

    async def w1_stream(*, model, contents, config):
        calls_per_model[model] += 1
        async def _gen():
            if model == "m1":
                probe_started.set()
                await allow_probe_finish.wait()
                yield SimpleNamespace(text="recovered-m1")
            else:
                yield SimpleNamespace(text="ok-m2")
        return _gen()

    async def w2_stream(*, model, contents, config):
        calls_per_model[model] += 1
        async def _gen():
            yield SimpleNamespace(text="fast-m2")
        return _gen()

    monkeypatch.setattr(worker1, "_resolve_models", lambda task, model_override=None: ["m1", "m2"])
    monkeypatch.setattr(worker2, "_resolve_models", lambda task, model_override=None: ["m1", "m2"])
    worker1.client.aio.models.generate_content_stream = w1_stream
    worker2.client.aio.models.generate_content_stream = w2_stream

    ctx1 = RequestContext(mode="mentor", total_timeout=10.0, pre_token_timeout=8.0)
    ctx2 = RequestContext(mode="mentor", total_timeout=10.0, pre_token_timeout=8.0)

    async def run_w1():
        return "".join([c async for c in worker1.generate_stream(task="mentor_response", prompt="hi", request_context=ctx1)])

    async def run_w2():
        await probe_started.wait()
        out = "".join([c async for c in worker2.generate_stream(task="mentor_response", prompt="hi", request_context=ctx2)])
        allow_probe_finish.set()
        return out

    res1, res2 = await asyncio.gather(run_w1(), run_w2())
    assert res1 == "recovered-m1"
    assert res2 == "fast-m2"
    # Only Worker 1 probed m1; Worker 2 saw HALF_OPEN_BUSY and skipped directly to m2!
    assert calls_per_model["m1"] == 1
    assert calls_per_model["m2"] == 1

    # Now Redis circuit for m1 is CLOSED again across both workers
    snaps, coordinated = await worker2.health.get_snapshots(["m1", "m2"])
    assert coordinated is True
    assert snaps["m1"].state == CircuitState.CLOSED


@pytest.mark.anyio
async def test_router_prefers_healthy_models_and_protects_model_override(monkeypatch):
    redis_mock = FakeDistributedRedis()
    monkeypatch.setattr(core_cache, "redis_client", redis_mock)

    gw = AIGateway()
    monkeypatch.setattr(gw, "_resolve_models", lambda task, model_override=None: ["m1", "m2", "m3"])

    # Cold start preserves configured order
    initial = await gw.router.select_from_pool(["m1", "m2", "m3"])
    assert initial == ["m1", "m2", "m3"]

    # Record m1 OPEN -> excluded; m2 penalized -> ranked after healthy m3
    await gw.health.record_failure("m1", "503", cooldown_override=60.0)
    await gw.health.record_failure("m2", "TIMEOUT", cooldown_override=-1.0)
    # Force m2 back to CLOSED with recent_timeouts=1 by recording failure then directly closing state
    redis_mock.hset(hr_mod._health_key("m2"), {"state": "CLOSED", "recent_timeouts": 1})
    await gw.health.record_success("m3", ttft_ms=1200.0)

    ranked = await gw.router.select_from_pool(["m1", "m2", "m3"])
    assert ranked == ["m3", "m2"]

    # Manual model_override on OPEN model must NOT silently bypass circuit protection
    with pytest.raises(AIUnavailableError) as exc_info:
        await gw.router.select_from_pool(["m1"], model_override="m1")
    assert exc_info.value.error_code == AI_MODEL_UNAVAILABLE

    # Explicit force_model_override=True allows admin override
    forced = await gw.router.select_from_pool(["m1"], model_override="m1", force_model_override=True)
    assert forced == ["m1"]


@pytest.mark.anyio
async def test_redis_unavailable_degraded_mode_across_workers(monkeypatch, caplog):
    # Simulate Redis outage
    class BrokenRedis:
        def pipeline(self, **kw):
            raise ConnectionError("Redis unreachable")
        def eval(self, *a, **kw):
            raise ConnectionError("Redis unreachable")
        def hgetall(self, *a, **kw):
            raise ConnectionError("Redis unreachable")

    monkeypatch.setattr(core_cache, "redis_client", BrokenRedis())

    w1 = AIGateway()
    w2 = AIGateway()

    with caplog.at_level("WARNING", logger="placementos.ai.health"):
        snaps, coordinated = await w1.health.get_snapshots(["m1", "m2"])
    assert coordinated is False
    assert "health_coordination=degraded" in caplog.text
    assert snaps["m1"].state == CircuitState.CLOSED

    # Local failure on w1 trips w1 locally, preserves configured fallback order on w2
    await w1.health.record_failure("m1", "503", cooldown_override=60.0)
    assert await w1.router.select_from_pool(["m1", "m2"]) == ["m2"]
    assert await w2.router.select_from_pool(["m1", "m2"]) == ["m1", "m2"]


@pytest.mark.anyio
async def test_dual_level_bulkhead_acquisition_order_and_non_blocking_isolation(monkeypatch):
    monkeypatch.setattr(core_cache, "redis_client", None)
    monkeypatch.setattr(settings, "GEMINI_CONCURRENCY", 2)
    monkeypatch.setattr(settings, "AI_PER_MODEL_CONCURRENCY", 1)
    monkeypatch.setattr(settings, "AI_GLOBAL_SEMAPHORE_WAIT_CAP_SECONDS", 0.05)

    gw = AIGateway()

    # 1. Saturate global semaphore externally -> attempt on m1 must release m1's
    # per-model permit immediately when global acquisition times out!
    await gw.semaphore.acquire()
    await gw.semaphore.acquire()
    assert gw.semaphore._value == 0

    acq, model_sem = await gw._acquire_bulkhead("m1", timeout_s=0.2)
    assert acq is False and model_sem is None
    assert gw._get_model_semaphore("m1")._value == 1  # per-model permit was NOT trapped!

    gw.semaphore.release()
    gw.semaphore.release()

    # 2. Saturate m1's per-model permit (leaving 1 global permit free) -> m2 MUST succeed!
    acq_m1, sem_m1 = await gw._acquire_bulkhead("m1", timeout_s=0.5)
    assert acq_m1 is True
    assert gw.semaphore._value == 1
    assert gw._get_model_semaphore("m1")._value == 0

    # Concurrent request to m1 fails bulkhead wait, while m2 succeeds using remaining global permit
    acq_m1_second, _ = await gw._acquire_bulkhead("m1", timeout_s=0.04)
    assert acq_m1_second is False

    acq_m2, sem_m2 = await gw._acquire_bulkhead("m2", timeout_s=0.5)
    assert acq_m2 is True
    assert gw.semaphore._value == 0

    gw._release_bulkhead(acq_m1, sem_m1)
    gw._release_bulkhead(acq_m2, sem_m2)
    assert gw.semaphore._value == 2
    assert gw._get_model_semaphore("m1")._value == 1
    assert gw._get_model_semaphore("m2")._value == 1


@pytest.mark.anyio
async def test_half_open_probe_lease_released_on_cancellation(monkeypatch):
    redis_mock = FakeDistributedRedis()
    monkeypatch.setattr(core_cache, "redis_client", redis_mock)

    gw = AIGateway()
    await gw.health.record_failure("m1", "503", cooldown_override=-1.0)
    monkeypatch.setattr(gw, "_resolve_models", lambda task, model_override=None: ["m1"])

    entered = asyncio.Event()

    async def hanging_probe(*, model, contents, config):
        async def _gen():
            entered.set()
            await asyncio.sleep(5.0)
            yield SimpleNamespace(text="late")
        return _gen()

    gw.client.aio.models.generate_content_stream = hanging_probe
    ctx = RequestContext(mode="mentor", total_timeout=10.0, pre_token_timeout=8.0)

    async def consume():
        async for _ in gw.generate_stream(task="mentor_response", prompt="hi", request_context=ctx):
            pass

    task = asyncio.create_task(consume())
    await entered.wait()
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task

    # Probe lease in Redis MUST have been released cleanly on cancellation
    assert redis_mock.get(hr_mod._probe_key("m1")) is None
    assert gw.semaphore._value == settings.GEMINI_CONCURRENCY


def test_classifier_strips_about_colon_prefix():
    from app.services.mentor.classifier import resolve_conversation_state
    state = resolve_conversation_state(
        current_mode=None,
        current_topic=None,
        message="Teach me about: What is a stateless vs. stateful service?",
    )
    assert state["mode"] == "teacher"
    assert state["topic"] == "what is a stateless vs. stateful service?"


@pytest.mark.anyio
async def test_teacher_greeting_skips_classifier_and_does_not_repeat_lesson(monkeypatch):
    from app.services.mentor import service as mentor_service

    classify_called = False
    captured = {}

    async def fake_classify(*args, **kwargs):
        nonlocal classify_called
        classify_called = True
        return "theory"

    async def fake_stream(*, task, prompt, model_override=None, request_context=None):
        captured["prompt"] = prompt
        yield "Hi! What would you like to ask next?"

    monkeypatch.setattr(mentor_service, "classify_teaching_intent", fake_classify)
    monkeypatch.setattr(mentor_service.ai_gateway, "generate_stream", fake_stream)

    out = [
        c async for c in mentor_service.generate_teacher_response_stream(
            context={"student_proficiency": "beginner", "student_confidence": 25},
            topic="what is a stateless vs. stateful service?",
            message="Hi",
            history=[],
        )
    ]
    assert classify_called is False
    assert out == ["Hi! What would you like to ask next?"]
    assert "Please provide a complete and detailed answer." not in captured["prompt"]
    assert "NOT a technical question" in captured["prompt"]

    for msg in ("How are you?", "Hi, how are you?", "Are you ok?", "Hey bro, are you alright?", "How are things?"):
        out2 = [c async for c in mentor_service.generate_teacher_response_stream(context={"student_proficiency": "beginner", "student_confidence": 25}, topic="stateless vs stateful", message=msg, history=[])]
        assert out2 == ["Hi! What would you like to ask next?"]
        assert classify_called is False
        assert "Please provide a complete and detailed answer." not in captured["prompt"]

    # Novel smalltalk not matched locally can still be flagged by LLM classifier as "smalltalk"
    async def fake_classify_smalltalk(*args, **kwargs):
        return "smalltalk"

    monkeypatch.setattr(mentor_service, "classify_teaching_intent", fake_classify_smalltalk)
    out3 = [
        c async for c in mentor_service.generate_teacher_response_stream(
            context={"student_proficiency": "beginner", "student_confidence": 25},
            topic="deadlock",
            message="Just checking in for a second",
            history=[],
        )
    ]
    assert out3 == ["Hi! What would you like to ask next?"]
    assert "Please provide a complete and detailed answer." not in captured["prompt"]
    assert "NOT a technical question" in captured["prompt"]


@pytest.mark.anyio
async def test_teaching_intent_uses_light_models_first_and_does_not_open_circuit_on_timeout(monkeypatch):
    monkeypatch.setattr(core_cache, "redis_client", None)
    gw = AIGateway()
    pool = gw._resolve_models("teaching_intent")
    assert pool[:len(settings.GEMINI_LIGHT_MODELS)] == settings.GEMINI_LIGHT_MODELS

    monkeypatch.setattr(gw, "_resolve_models", lambda task, model_override=None: ["gemini-3.5-flash-lite"])

    async def slow_classify(*, model, contents, config):
        async def _gen():
            await asyncio.sleep(5.0)
            yield SimpleNamespace(text='{"mode": "theory"}')
        return _gen()

    gw.client.aio.models.generate_content_stream = slow_classify
    ctx = RequestContext(mode="teacher", total_timeout=30.0, pre_token_timeout=20.0)
    with pytest.raises(AITimeoutError):
        await gw.generate(task="teaching_intent", prompt="test", timeout=0.05, request_context=ctx)

    # Tight classification timeout must NOT trip circuit breaker to OPEN for main streams!
    assert gw.health._get_health("gemini-3.5-flash-lite").state == CircuitState.CLOSED


def test_teacher_switches_to_mentor_for_placement_and_progress_questions():
    from app.services.mentor.classifier import resolve_conversation_state

    for msg in (
        "How is my placement preparation going on?",
        "How am I doing?",
        "How is my progress?",
        "What are my weak areas?",
        "Am I ready for interviews?",
    ):
        state = resolve_conversation_state(
            current_mode="teacher",
            current_topic="what is a stateless vs. stateful service?",
            message=msg,
        )
        assert state["mode"] == "mentor", f"Expected mentor switch for: {msg}"
        assert state["action"] == "switch_to_mentor"
        assert state["topic"] == "what is a stateless vs. stateful service?"

    for technical_msg in (
        "Where is the placement of the pivot in quicksort?",
        "What is the next pointer in a linked list?",
        "Why does data preparation matter in ML?",
    ):
        state = resolve_conversation_state(
            current_mode="teacher",
            current_topic="quicksort",
            message=technical_msg,
        )
        assert state["mode"] == "teacher", f"Expected stay in teacher for: {technical_msg}"
