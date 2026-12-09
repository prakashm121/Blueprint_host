import asyncio
import contextlib
import sys
import time
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from fastapi import FastAPI, Request
from fastapi.testclient import TestClient
from google import genai
from google.genai import errors, types

BACKEND_DIR = Path(__file__).resolve().parent.parent
if str(BACKEND_DIR) not in sys.path:
    sys.path.insert(0, str(BACKEND_DIR))

from app.ai.errors import (
    AI_GENERATION_IDLE_TIMEOUT,
    AI_MODEL_UNAVAILABLE,
    AI_PRETOKEN_DEADLINE_EXCEEDED,
    AI_QUOTA_EXHAUSTED,
    AI_RATE_LIMITED,
    AI_REQUEST_DEADLINE_EXCEEDED,
    AI_STREAM_INTERRUPTED,
    AIProviderError,
    AIRateLimitError,
    AITimeoutError,
    AIUnavailableError,
)
from app.ai.gateway import AIGateway, CircuitState
from app.core import cache as core_cache
from app.core.config import settings
from app.core.request_context import (
    RequestContext,
    RequestDeadlineMiddleware,
    create_request_context_from_request,
)
from app.prompts.mentor.mentor import get_mentor_prompt
from app.prompts.mentor.teacher import get_teacher_prompt
from app.services.mentor import service as mentor_service



@pytest.fixture(autouse=True)
def isolated_cache(monkeypatch):
    monkeypatch.setattr(core_cache, "redis_client", None)
    yield


@pytest.fixture
def anyio_backend():
    return "asyncio"


def _make_api_error(code: int, message: str) -> errors.APIError:
    err = errors.APIError(code, {"error": {"code": code, "message": message}}, None)
    return err


def test_middleware_anchors_deadline_before_dependencies():
    app = FastAPI()
    app.add_middleware(RequestDeadlineMiddleware)

    captured = {}

    @app.get("/probe")
    async def probe(request: Request):
        t_dep_start = getattr(request.state, "http_started_at", None)
        await asyncio.sleep(0.06)
        ctx = create_request_context_from_request(request, mode="teacher")
        captured["started_at"] = ctx.started_at
        captured["t_dep_start"] = t_dep_start
        captured["request_id"] = ctx.request_id
        captured["total_timeout"] = ctx.total_timeout
        captured["generation_deadline"] = ctx.generation_deadline
        captured["total_deadline"] = ctx.total_deadline
        return {"ok": True}

    client = TestClient(app)
    resp = client.get("/probe", headers={"X-Request-ID": "req-abc-123"})
    assert resp.status_code == 200
    assert captured["request_id"] == "req-abc-123"
    assert captured["started_at"] == captured["t_dep_start"]
    assert captured["total_timeout"] == settings.TEACHER_TOTAL_TIMEOUT_SECONDS
    assert pytest.approx(captured["total_deadline"] - captured["generation_deadline"], abs=1e-6) == settings.AI_FINALIZATION_RESERVE_SECONDS


def test_request_context_split_budgets():
    mentor_ctx = RequestContext(mode="mentor", started_at=100.0)
    assert mentor_ctx.total_timeout == 45.0
    assert mentor_ctx.pre_token_timeout == 35.0
    assert mentor_ctx.generation_deadline == 141.0
    assert mentor_ctx.pre_token_deadline == 135.0

    teacher_ctx = RequestContext(mode="teacher", started_at=100.0)
    assert teacher_ctx.total_timeout == 90.0
    assert teacher_ctx.pre_token_timeout == 38.0
    assert teacher_ctx.generation_deadline == 186.0
    assert teacher_ctx.pre_token_deadline == 138.0


def test_real_genai_sdk_retry_and_config_compatibility():
    gw = AIGateway()
    http_opts = gw.client._api_client._http_options
    assert http_opts.retry_options is not None
    assert http_opts.retry_options.attempts == 1

    # Verify GenerateContentConfig accepts existing mentor/teacher config untouched
    cfg = types.GenerateContentConfig(
        temperature=settings.GEMINI_TEMPERATURE,
        top_p=settings.GEMINI_TOP_P,
        top_k=settings.GEMINI_TOP_K,
        max_output_tokens=6000,
        thinking_config={"thinking_level": "low"},
    )
    assert cfg.max_output_tokens == 6000


@pytest.mark.anyio
async def test_ttft_timeout_closes_sdk_stream_and_falls_back(monkeypatch):
    gw = AIGateway()
    monkeypatch.setattr(settings, "AI_TTFT_TIMEOUT_SECONDS", 0.08)
    monkeypatch.setattr(settings, "AI_MAX_FALLBACK_ATTEMPTS", 4)
    monkeypatch.setattr(gw, "_resolve_models", lambda task, model_override=None: ["m-slow", "m-fast"])

    closed_flags = {"m-slow": False, "m-fast": False}

    async def fake_generate_content_stream(*, model, contents, config):
        async def _sdk_like_generator():
            # Mirrors google-genai's AsyncExitStack inside generate_content_stream
            stack = contextlib.AsyncExitStack()
            async with stack:
                stack.push_async_callback(lambda: _mark_closed(model))
                if model == "m-slow":
                    await asyncio.sleep(5.0)
                    yield SimpleNamespace(text="late")
                else:
                    yield SimpleNamespace(text="hello ")
                    yield SimpleNamespace(text="world")

        async def _mark_closed(m):
            closed_flags[m] = True

        return _sdk_like_generator()

    gw.client.aio.models.generate_content_stream = fake_generate_content_stream
    ctx = RequestContext(mode="mentor", total_timeout=5.0, pre_token_timeout=3.0, finalization_reserve=0.5)

    chunks = []
    async for ch in gw.generate_stream(task="mentor_response", prompt="hi", request_context=ctx):
        chunks.append(ch)

    assert "".join(chunks) == "hello world"
    assert closed_flags["m-slow"] is True
    assert closed_flags["m-fast"] is True
    assert gw.health._get_health("m-slow").state == CircuitState.OPEN
    assert gw.semaphore._value == settings.GEMINI_CONCURRENCY


@pytest.mark.anyio
async def test_503_fast_fallback_and_all_open_unavailable(monkeypatch):
    gw = AIGateway()
    monkeypatch.setattr(gw, "_resolve_models", lambda task, model_override=None: ["m1", "m2"])

    async def fake_stream(*, model, contents, config):
        if model == "m1":
            raise _make_api_error(503, "This model is currently experiencing high demand.")
        async def _gen():
            yield SimpleNamespace(text="ok")
        return _gen()

    gw.client.aio.models.generate_content_stream = fake_stream
    ctx = RequestContext(mode="mentor", total_timeout=5.0, pre_token_timeout=3.0, finalization_reserve=0.5)
    out = [c async for c in gw.generate_stream(task="mentor_response", prompt="hi", request_context=ctx)]
    assert out == ["ok"]
    assert gw.health._get_health("m1").state == CircuitState.OPEN

    # Now force m2 open too -> immediate AI_MODEL_UNAVAILABLE
    await gw.health.record_failure("m2", "503")
    with pytest.raises(AIUnavailableError) as exc_info:
        async for _ in gw.generate_stream(task="mentor_response", prompt="hi", request_context=ctx):
            pass
    assert exc_info.value.error_code == AI_MODEL_UNAVAILABLE


@pytest.mark.anyio
async def test_project_wide_429_stops_cascade_while_model_429_falls_back(monkeypatch):
    gw = AIGateway()
    monkeypatch.setattr(gw, "_resolve_models", lambda task, model_override=None: ["m1", "m2"])
    called = []

    async def fake_stream_model_429(*, model, contents, config):
        called.append(model)
        if model == "m1":
            raise _make_api_error(429, "Rate limit exceeded for rpm on this model")
        async def _gen():
            yield SimpleNamespace(text="recovered")
        return _gen()

    gw.client.aio.models.generate_content_stream = fake_stream_model_429
    ctx = RequestContext(mode="mentor", total_timeout=5.0, pre_token_timeout=3.0, finalization_reserve=0.5)
    out = [c async for c in gw.generate_stream(task="mentor_response", prompt="hi", request_context=ctx)]
    assert out == ["recovered"]
    assert called == ["m1", "m2"]

    # Now project-wide billing/quota 429 on m2 -> must NOT cascade to m3
    gw2 = AIGateway()
    monkeypatch.setattr(gw2, "_resolve_models", lambda task, model_override=None: ["m1", "m2"])
    called2 = []

    async def fake_stream_project_429(*, model, contents, config):
        called2.append(model)
        raise _make_api_error(429, "Quota exceeded for project billing spending cap")

    gw2.client.aio.models.generate_content_stream = fake_stream_project_429
    with pytest.raises(AIRateLimitError) as exc_info:
        async for _ in gw2.generate_stream(task="mentor_response", prompt="hi", request_context=ctx):
            pass
    assert exc_info.value.error_code == AI_QUOTA_EXHAUSTED
    assert called2 == ["m1"]


@pytest.mark.anyio
async def test_pretoken_deadline_and_no_switch_after_first_token(monkeypatch):
    # 1. All models slow -> AI_PRETOKEN_DEADLINE_EXCEEDED
    gw = AIGateway()
    monkeypatch.setattr(settings, "AI_TTFT_TIMEOUT_SECONDS", 0.08)
    monkeypatch.setattr(gw, "_resolve_models", lambda task, model_override=None: ["m1", "m2", "m3"])

    async def always_slow(*, model, contents, config):
        async def _gen():
            await asyncio.sleep(5.0)
            yield SimpleNamespace(text="never")
        return _gen()

    gw.client.aio.models.generate_content_stream = always_slow
    ctx_slow = RequestContext(mode="mentor", total_timeout=1.0, pre_token_timeout=0.14, finalization_reserve=0.2)
    with pytest.raises(AITimeoutError) as exc_pre:
        async for _ in gw.generate_stream(task="mentor_response", prompt="hi", request_context=ctx_slow):
            pass
    assert exc_pre.value.error_code == AI_PRETOKEN_DEADLINE_EXCEEDED

    # 2. First token emitted, then stream errors -> AI_STREAM_INTERRUPTED, NO fallback to m2
    gw2 = AIGateway()
    monkeypatch.setattr(gw2, "_resolve_models", lambda task, model_override=None: ["m1", "m2"])
    tried = []

    async def fail_mid_stream(*, model, contents, config):
        tried.append(model)
        async def _gen():
            yield SimpleNamespace(text="partial-")
            raise _make_api_error(503, "Backend drop")
        return _gen()

    gw2.client.aio.models.generate_content_stream = fail_mid_stream
    ctx_mid = RequestContext(mode="mentor", total_timeout=5.0, pre_token_timeout=3.0, finalization_reserve=0.5)
    got = []
    with pytest.raises(AIProviderError) as exc_mid:
        async for c in gw2.generate_stream(task="mentor_response", prompt="hi", request_context=ctx_mid):
            got.append(c)
    assert got == ["partial-"]
    assert exc_mid.value.error_code == AI_STREAM_INTERRUPTED
    assert tried == ["m1"]


@pytest.mark.anyio
async def test_generation_idle_timeout_and_finalization_reserve(monkeypatch):
    # 1. Idle timeout mid-stream
    gw = AIGateway()
    monkeypatch.setattr(settings, "AI_STREAM_IDLE_TIMEOUT_SECONDS", 0.08)
    monkeypatch.setattr(gw, "_resolve_models", lambda task, model_override=None: ["m1"])

    async def idle_mid_stream(*, model, contents, config):
        async def _gen():
            yield SimpleNamespace(text="part1 ")
            await asyncio.sleep(1.0)
            yield SimpleNamespace(text="part2")
        return _gen()

    gw.client.aio.models.generate_content_stream = idle_mid_stream
    ctx_idle = RequestContext(mode="teacher", total_timeout=5.0, pre_token_timeout=2.0, finalization_reserve=0.5)
    got = []
    with pytest.raises(AITimeoutError) as exc_idle:
        async for c in gw.generate_stream(task="teacher_response", prompt="explain", request_context=ctx_idle):
            got.append(c)
    assert got == ["part1 "]
    assert exc_idle.value.error_code == AI_GENERATION_IDLE_TIMEOUT

    # 2. Finalization reserve enforced (stops at generation_deadline, leaving finalization reserve)
    gw2 = AIGateway()
    monkeypatch.setattr(settings, "AI_STREAM_IDLE_TIMEOUT_SECONDS", 5.0)
    monkeypatch.setattr(gw2, "_resolve_models", lambda task, model_override=None: ["m1"])

    async def long_stream(*, model, contents, config):
        async def _gen():
            yield SimpleNamespace(text="chunk1 ")
            await asyncio.sleep(0.35)
            yield SimpleNamespace(text="chunk2")
        return _gen()

    gw2.client.aio.models.generate_content_stream = long_stream
    ctx_res = RequestContext(mode="mentor", total_timeout=0.50, pre_token_timeout=0.20, finalization_reserve=0.30)
    # generation_deadline is 0.20s after start, leaving 0.30s finalization reserve
    with pytest.raises(AITimeoutError) as exc_res:
        async for _ in gw2.generate_stream(task="mentor_response", prompt="hi", request_context=ctx_res):
            pass
    assert exc_res.value.error_code == AI_REQUEST_DEADLINE_EXCEEDED
    assert ctx_res.remaining_finalization() > 0.15


@pytest.mark.anyio
async def test_clamped_teaching_intent_budget_and_theory_fallback(monkeypatch):
    called = False

    async def fake_generate(*args, **kwargs):
        nonlocal called
        called = True
        raise RuntimeError("boom")

    monkeypatch.setattr(mentor_service.ai_gateway, "generate", fake_generate)

    # Remaining pre-token is 10s -> 10 - 12 = -2 -> clamped to 0.0 -> skips LLM call
    tight_ctx = RequestContext(mode="teacher", total_timeout=20.0, pre_token_timeout=10.0, finalization_reserve=4.0)
    mode = await mentor_service.classify_teaching_intent("what about edge cases", request_context=tight_ctx)
    assert mode == "theory"
    assert called is False

    # Normal budget but LLM fails -> preserves TeachingMode.THEORY.value fallback
    roomy_ctx = RequestContext(mode="teacher", total_timeout=90.0, pre_token_timeout=38.0, finalization_reserve=4.0)
    mode2 = await mentor_service.classify_teaching_intent("what about edge cases", request_context=roomy_ctx)
    assert mode2 == "theory"
    assert called is True


@pytest.mark.anyio
async def test_prompt_and_history_invariance(monkeypatch):
    captured = {}

    async def fake_stream(*, task, prompt, model_override=None, request_context=None):
        captured["task"] = task
        captured["prompt"] = prompt
        captured["model_override"] = model_override
        captured["request_context"] = request_context
        yield "ok"

    monkeypatch.setattr(mentor_service.ai_gateway, "generate_stream", fake_stream)

    mentor_ctx_data = {
        "profile": {"full_name": "Alex", "target_role": "Backend Engineer"},
        "accountability": {
            "tone_instruction": "Be supportive.",
            "weak_areas": ["Graphs", "SQL"],
            "strong_areas": ["Python"],
        },
        "roadmap": {"role": "Backend Engineer", "total": 5, "completed": 2, "next_milestone": {"title": "Caching", "category": "Backend"}},
        "progress_snapshot": "- Roadmap: 2/5 milestones done.",
    }
    history = [{"role": "user" if i % 2 == 0 else "assistant", "content": f"turn-{i}"} for i in range(10)]
    expected_mentor = get_mentor_prompt(mentor_ctx_data)
    for t in history[-6:]:
        expected_mentor += f"\n{t['role'].capitalize()}: {t['content']}"
    expected_mentor += "\n\nUser:\nHi\n\nPlease provide a complete and detailed answer."

    ctx = RequestContext(mode="mentor")
    out = [c async for c in mentor_service.generate_mentor_response_stream(mentor_ctx_data, "Hi", history, request_context=ctx)]
    assert out == ["ok"]
    assert captured["task"] == "mentor_response"
    assert captured["prompt"] == expected_mentor
    assert captured["request_context"] is ctx

    teacher_ctx_data = {
        "student_proficiency": "intermediate",
        "student_confidence": 55,
        "skill_category": "Backend",
        "related_skills_in_category": {"SQL": 70},
        "target_role": "Backend Engineer",
    }
    expected_teacher = get_teacher_prompt(teacher_ctx_data, "Load Balancing", "backend", complexity="low")
    for t in history[-6:]:
        expected_teacher += f"\n{t['role'].capitalize()}: {t['content']}"
    expected_teacher += "\n\nUser:\nExplain round robin\n\nProvide a clear, direct, and concise explanation."

    out2 = [c async for c in mentor_service.generate_teacher_response_stream(teacher_ctx_data, "Load Balancing", "Explain round robin", history, request_context=ctx)]
    assert out2 == ["ok"]
    assert captured["task"] == "teacher_response"
    assert captured["prompt"] == expected_teacher


@pytest.mark.anyio
async def test_max_fallback_attempts_cap(monkeypatch):
    gw = AIGateway()
    monkeypatch.setattr(settings, "AI_MAX_FALLBACK_ATTEMPTS", 4)
    monkeypatch.setattr(gw, "_resolve_models", lambda task, model_override=None: ["m1", "m2", "m3", "m4", "m5", "m6"])
    attempted = []

    async def fail_503(*, model, contents, config):
        attempted.append(model)
        raise _make_api_error(503, "High demand")

    gw.client.aio.models.generate_content_stream = fail_503
    ctx = RequestContext(mode="mentor", total_timeout=30.0, pre_token_timeout=25.0, finalization_reserve=4.0)
    with pytest.raises(AIUnavailableError) as exc_info:
        async for _ in gw.generate_stream(task="mentor_response", prompt="hi", request_context=ctx):
            pass
    assert exc_info.value.error_code == AI_MODEL_UNAVAILABLE
    assert attempted == ["m1", "m2", "m3", "m4"]


def test_stream_endpoint_authoritative_mode_and_error_handling(monkeypatch):
    from sqlalchemy import create_engine
    from sqlalchemy.orm import sessionmaker
    from sqlalchemy.pool import StaticPool
    from app.db.session import Base, get_db
    from app.api import deps
    from app.api import mentor as mentor_api
    from app.models.user import User
    from app.models.mentor import MentorConversation, MentorMessage

    engine = create_engine(
        "sqlite:///:memory:",
        connect_args={"check_same_thread": False},
        poolclass=StaticPool,
    )
    TestingSessionLocal = sessionmaker(autocommit=False, autoflush=False, bind=engine)
    from app.models.profile import Profile
    from app.models.assessment import Skill, UserSkillAssessment
    from app.models.outbox_event import OutboxEvent
    Base.metadata.create_all(
        bind=engine,
        tables=[
            User.__table__,
            Profile.__table__,
            Skill.__table__,
            UserSkillAssessment.__table__,
            MentorConversation.__table__,
            MentorMessage.__table__,
            OutboxEvent.__table__,
        ],
    )

    db = TestingSessionLocal()
    user = User(email="student@example.com", full_name="Student", target_role="Backend Engineer")
    db.add(user)
    db.commit()
    db.refresh(user)
    convo = MentorConversation(user_id=user.id, title="Test", agent_mode=None)
    db.add(convo)
    db.commit()
    db.refresh(convo)

    app = FastAPI()
    app.add_middleware(RequestDeadlineMiddleware)
    app.include_router(mentor_api.router, prefix="/api/v1/mentor")

    def override_get_db():
        try:
            yield db
        finally:
            pass

    app.dependency_overrides[get_db] = override_get_db
    app.dependency_overrides[deps.get_current_active_user] = lambda: user
    app.dependency_overrides[deps.get_current_active_user_short_session] = lambda: user
    monkeypatch.setattr(mentor_api, "SessionLocal", TestingSessionLocal)

    observed_contexts = []

    async def fake_teacher_stream(*, context, topic, message, history, model_override=None, request_context=None):
        observed_contexts.append(request_context)
        yield "Part 1 "
        yield "Part 2"

    monkeypatch.setattr(mentor_api, "build_teacher_context", lambda d, u, t: {"student_proficiency": "beginner", "student_confidence": 25})
    monkeypatch.setattr(mentor_api, "generate_teacher_response_stream", fake_teacher_stream)

    client = TestClient(app)
    resp = client.post(
        f"/api/v1/mentor/conversations/{convo.id}/stream",
        json={"content": "teach me load balancing"},
        headers={"X-Request-ID": "req-teacher-1"},
    )
    assert resp.status_code == 200
    assert len(observed_contexts) == 1
    assert observed_contexts[0].mode == "teacher"
    assert observed_contexts[0].total_timeout == settings.TEACHER_TOTAL_TIMEOUT_SECONDS
    assert observed_contexts[0].request_id == "req-teacher-1"
    assert '"done": true' in resp.text

    # Now simulate mid-stream interruption -> saves partial reply, emits error, NO done event
    async def fake_interrupted_stream(*, context, topic, message, history, model_override=None, request_context=None):
        yield "Partial answer"
        raise AIProviderError("Dropped", error_code=AI_STREAM_INTERRUPTED)

    monkeypatch.setattr(mentor_api, "generate_teacher_response_stream", fake_interrupted_stream)
    resp2 = client.post(
        f"/api/v1/mentor/conversations/{convo.id}/stream",
        json={"content": "explain more"},
    )
    assert resp2.status_code == 200
    assert '"Partial answer"' in resp2.text
    assert '"error": "The AI service is unavailable right now."' in resp2.text
    assert '"done": true' not in resp2.text

    msgs = db.query(MentorMessage).filter(MentorMessage.conversation_id == convo.id).order_by(MentorMessage.id.asc()).all()
    assert msgs[-1].content == "Partial answer"

    # Zero-chunk AIError -> unanswered user_msg is deleted cleanly
    count_before_fail = db.query(MentorMessage).filter(MentorMessage.conversation_id == convo.id).count()

    async def fake_zero_chunk_fail(*, context, topic, message, history, model_override=None, request_context=None):
        if False:
            yield ""
        raise AIUnavailableError("All models down", error_code=AI_MODEL_UNAVAILABLE)

    monkeypatch.setattr(mentor_api, "generate_teacher_response_stream", fake_zero_chunk_fail)
    resp3 = client.post(
        f"/api/v1/mentor/conversations/{convo.id}/stream",
        json={"content": "another question"},
    )
    assert resp3.status_code == 200
    assert '"error": "The AI service is unavailable right now."' in resp3.text
    count_after_fail = db.query(MentorMessage).filter(MentorMessage.conversation_id == convo.id).count()
    assert count_after_fail == count_before_fail

    # Real FastAPI route + real AIGateway integration smoke check (monkeypatching SDK stream only)
    db.close()
