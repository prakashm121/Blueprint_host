import asyncio
import json
import os
import sys
import time
from pathlib import Path
from types import SimpleNamespace

import pytest
from fastapi import FastAPI
from google.genai import errors, types
from sqlalchemy import create_engine
from sqlalchemy.dialects.postgresql import ARRAY, JSONB
from sqlalchemy.ext.compiler import compiles
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool


@compiles(ARRAY, "sqlite")
def _compile_array_sqlite(type_, compiler, **kw):
    return "TEXT"


@compiles(JSONB, "sqlite")
def _compile_jsonb_sqlite(type_, compiler, **kw):
    return "JSON"


BACKEND_DIR = Path(__file__).resolve().parent.parent
if str(BACKEND_DIR) not in sys.path:
    sys.path.insert(0, str(BACKEND_DIR))

from app.ai.gateway import AIGateway, build_thinking_config
from app.api import deps
from app.api import mentor as mentor_api
from app.core import cache as core_cache
from app.core import rate_limit
from app.core.config import settings
from app.core.request_context import RequestContext, RequestDeadlineMiddleware
from app.db.session import Base
from app.models.assessment import Skill, UserSkillAssessment
from app.models.dashboard_stats import DashboardStatistics
from app.models.hub_progress import UserCodingProgress
from app.models.mentor import MentorConversation, MentorMessage
from app.models.outbox_event import OutboxEvent
from app.models.planner import PlannerTask, WeeklyPlan
from app.models.profile import Profile
from app.models.resume import ResumeAnalysis
from app.models.roadmap import RoadmapMilestone, RoleRoadmap
from app.models.user import User
from app.services.mentor import classifier as mentor_classifier
from app.services.mentor import service as mentor_service


@pytest.fixture
def anyio_backend():
    return "asyncio"


@pytest.fixture(autouse=True)
def reset_state(monkeypatch):
    monkeypatch.setattr(core_cache, "redis_client", None)
    rate_limit._windows.clear()
    yield
    rate_limit._windows.clear()


def _make_tracked_sqlite_db():
    engine = create_engine(
        "sqlite:///:memory:",
        connect_args={"check_same_thread": False},
        poolclass=StaticPool,
    )
    Base.metadata.create_all(
        bind=engine,
        tables=[
            User.__table__,
            Profile.__table__,
            DashboardStatistics.__table__,
            WeeklyPlan.__table__,
            PlannerTask.__table__,
            RoleRoadmap.__table__,
            RoadmapMilestone.__table__,
            Skill.__table__,
            UserSkillAssessment.__table__,
            UserCodingProgress.__table__,
            ResumeAnalysis.__table__,
            MentorConversation.__table__,
            MentorMessage.__table__,
            OutboxEvent.__table__,
        ],
    )
    RawSession = sessionmaker(autocommit=False, autoflush=False, bind=engine)
    state = {"open": 0}

    class TrackedSession:
        def __init__(self):
            state["open"] += 1
            self._s = RawSession()
            self._closed = False

        def __getattr__(self, name):
            return getattr(self._s, name)

        def close(self):
            if not self._closed:
                self._closed = True
                state["open"] -= 1
                self._s.close()

    return TrackedSession, state


def test_conservative_fast_paths_and_semantic_triggers():
    # Greetings & simple definitions -> 0ms fast path, low
    d_hi = mentor_classifier.resolve_route_deterministically("teacher", "OS", "Hi")
    assert d_hi.needs_semantic_classification is False
    assert d_hi.is_smalltalk is True
    assert d_hi.complexity == "low"
    assert d_hi.current_topic == "OS"

    d_ok = mentor_classifier.resolve_route_deterministically("teacher", "OS", "Ok makes sense")
    assert d_ok.is_smalltalk is True
    assert d_ok.complexity == "low"

    d_def = mentor_classifier.resolve_route_deterministically(None, None, "What is a pointer?")
    assert d_def.needs_semantic_classification is False
    assert d_def.conversation_mode == "teacher"
    assert d_def.complexity == "low"

    # Never classify segfault/concurrency questions as simple "what is"/"why" fast path!
    d_seg = mentor_classifier.resolve_route_deterministically("teacher", "Pointers", "What is causing a segmentation fault in this pointer code?")
    assert d_seg.needs_semantic_classification is True

    d_race = mentor_classifier.resolve_route_deterministically("teacher", "Concurrency", "Why does my multithreaded program produce inconsistent results?")
    assert d_race.needs_semantic_classification is True

    # Ambiguous follow-up preserves current mode & topic without false switching
    d_follow = mentor_classifier.resolve_route_deterministically("teacher", "Operating Systems", "Can you explain that further?")
    assert d_follow.action == "stay"
    assert d_follow.conversation_mode == "teacher"
    assert d_follow.current_topic == "Operating Systems"


@pytest.mark.anyio
async def test_single_hybrid_call_optional_schema_and_topic_retention(monkeypatch):
    calls = []

    async def fake_generate(*, task, prompt, schema=None, timeout=None, request_context=None, **kw):
        calls.append(task)
        if "ready am i for placements" in prompt.lower() or "headway on my readiness" in prompt.lower():
            return mentor_service.HybridClassificationResult(
                target_agent="mentor",
                mentor_task=mentor_service.MentorTask.PROGRESS_CHECK,
                complexity=mentor_service.ComplexityLevel.MEDIUM,
                confidence=0.92,
            )
        if "tcp and udp" in prompt.lower():
            return mentor_service.HybridClassificationResult(
                target_agent="teacher",
                teaching_intent=mentor_service.TeachingMode.SYSTEM_DESIGN,
                teaching_task=mentor_service.TeachingTask.COMPARE,
                extracted_topic="TCP vs UDP",
                complexity=mentor_service.ComplexityLevel.MEDIUM,
                confidence=0.95,
            )
        return mentor_service.HybridClassificationResult(
            target_agent="teacher",
            teaching_intent=mentor_service.TeachingMode.DSA,
            teaching_task=mentor_service.TeachingTask.DEEP_DIVE,
            extracted_topic="Kruskal Minimum Spanning Tree",
            complexity=mentor_service.ComplexityLevel.HIGH,
            confidence=0.91,
        )

    monkeypatch.setattr(mentor_service.ai_gateway, "generate", fake_generate)

    # 1. Teacher -> Mentor preserves Operating Systems active_topic
    ctx1 = RequestContext(mode="teacher")
    dec1 = await mentor_service.resolve_turn_hybrid(
        current_mode="teacher",
        current_topic="Operating Systems",
        message="Am I making enough headway on my readiness?",
        history=[],
        request_context=ctx1,
    )
    assert dec1.conversation_mode == "mentor"
    assert dec1.current_topic == "Operating Systems"
    assert dec1.complexity == "medium"
    assert len(calls) == 1

    # 2. Confidence below threshold preserves current mode/topic and uses safe medium fallback (never high)
    async def low_conf_generate(*, task, prompt, schema=None, timeout=None, request_context=None, **kw):
        return mentor_service.HybridClassificationResult(
            target_agent="mentor",
            mentor_task=mentor_service.MentorTask.ROADMAP,
            complexity=mentor_service.ComplexityLevel.HIGH,
            confidence=0.35,
        )

    monkeypatch.setattr(mentor_service.ai_gateway, "generate", low_conf_generate)
    dec_low = await mentor_service.resolve_turn_hybrid(
        current_mode="teacher",
        current_topic="Deadlocks",
        message="Explain deadlocks deeper",
        history=[],
        request_context=RequestContext(mode="teacher"),
    )
    assert dec_low.conversation_mode == "teacher"
    assert dec_low.current_topic == "Deadlocks"
    assert dec_low.complexity == "medium"

    # 3. Classifier timeout falls back safely without raising
    async def timeout_generate(*args, **kwargs):
        raise TimeoutError("classifier timeout")

    monkeypatch.setattr(mentor_service.ai_gateway, "generate", timeout_generate)
    dec_err = await mentor_service.resolve_turn_hybrid(
        current_mode="teacher",
        current_topic="Deadlocks",
        message="TCP and UDP seem similar, why do they behave differently?",
        history=[],
        request_context=RequestContext(mode="teacher"),
    )
    assert dec_err.conversation_mode == "teacher"
    assert dec_err.current_topic == "Deadlocks"
    assert dec_err.complexity == "medium"


def test_model_aware_thinking_config_compatibility_across_all_configured_models():
    all_models = list(dict.fromkeys(settings.GEMINI_MENTOR_MODELS + settings.GEMINI_LIGHT_MODELS))
    for model in all_models:
        for level in ("low", "medium", "high"):
            tcfg = build_thinking_config(model, level)
            if "2.5" in model:
                assert "thinking_budget" in tcfg and "thinking_level" not in tcfg
            else:
                assert tcfg == {"thinking_level": level}
            # Validate against real installed google-genai types.GenerateContentConfig
            cfg = types.GenerateContentConfig(
                temperature=settings.GEMINI_TEMPERATURE,
                top_p=settings.GEMINI_TOP_P,
                top_k=settings.GEMINI_TOP_K,
                max_output_tokens=6000,
                thinking_config=tcfg,
            )
            assert cfg.max_output_tokens == 6000


@pytest.mark.anyio
async def test_gateway_fallback_switches_thinking_config_per_candidate_model(monkeypatch):
    gw = AIGateway()
    monkeypatch.setattr(gw, "_resolve_models", lambda task, model_override=None: ["gemini-3.6-flash", "gemini-2.5-flash"])

    seen_configs = []

    async def fake_stream(*, model, contents, config):
        seen_configs.append((model, config.thinking_config.model_dump(exclude_none=True)))
        if model == "gemini-3.6-flash":
            raise errors.APIError(503, {"error": {"message": "overloaded"}})
        async def _gen():
            yield SimpleNamespace(text="Done")
        return _gen()

    gw.client.aio.models.generate_content_stream = fake_stream
    ctx = RequestContext(mode="teacher")
    out = [c async for c in gw.generate_stream(task="teacher_response", prompt="Prove Kruskal", request_context=ctx, thinking_level="high")]
    assert out == ["Done"]
    assert seen_configs[0][0] == "gemini-3.6-flash"
    assert str(seen_configs[0][1].get("thinking_level")).lower().endswith("high")
    assert seen_configs[1][0] == "gemini-2.5-flash"
    assert seen_configs[1][1] == {"thinking_budget": 8192}

    # When adaptive thinking is disabled -> always low, still model-compatible
    monkeypatch.setattr(settings, "AI_ENABLE_ADAPTIVE_THINKING", False)
    gw2 = AIGateway()
    monkeypatch.setattr(gw2, "_resolve_models", lambda task, model_override=None: ["gemini-3.6-flash", "gemini-2.5-flash"])
    gw2.client.aio.models.generate_content_stream = fake_stream
    seen_configs.clear()
    out2 = [c async for c in gw2.generate_stream(task="teacher_response", prompt="Prove Kruskal", request_context=RequestContext(mode="teacher"), thinking_level="high")]
    assert out2 == ["Done"]
    assert str(seen_configs[0][1].get("thinking_level")).lower().endswith("low")
    assert seen_configs[1][1] == {"thinking_budget": 1024}


@pytest.mark.anyio
async def test_stream_endpoint_non_duplicate_single_call_recalculates_deadlines_and_guards_state_version(monkeypatch):
    TrackedSession, db_state = _make_tracked_sqlite_db()
    db = TrackedSession()
    user = User(email="pr6@example.com", full_name="PR6 Student", supabase_id="supa-pr6", is_active=True, mentor_context_version=1)
    db.add(user)
    db.commit()
    db.refresh(user)
    convo = MentorConversation(
        user_id=user.id,
        title="OS",
        agent_mode="teacher",
        active_topic="Operating Systems",
        current_task="explain",
        state_version=1,
    )
    db.add(convo)
    db.commit()
    db.refresh(convo)
    uid, cid = user.id, convo.id
    db.close()

    monkeypatch.setattr(deps, "SessionLocal", TrackedSession)
    monkeypatch.setattr(deps, "verify_supabase_token_with_api", lambda tok: {"id": "supa-pr6", "email": "pr6@example.com"})
    monkeypatch.setattr(mentor_api, "SessionLocal", TrackedSession)

    gw = AIGateway()
    monkeypatch.setattr(gw, "_resolve_models", lambda task, model_override=None: ["gemini-3.6-flash"])
    monkeypatch.setattr(mentor_service, "ai_gateway", gw)

    cls_calls = []
    open_db_during_ai = []
    observed_stream_reqs = []

    async def fake_hybrid_generate(*, task, prompt, schema=None, timeout=None, request_context=None, **kw):
        cls_calls.append(task)
        open_db_during_ai.append(("classify", db_state["open"]))
        # Simulate another concurrent turn updating state_version on ONE specific test
        if "SIMULATE_CONCURRENT_WRITE" in prompt:
            s2 = TrackedSession()
            s2.query(MentorConversation).filter(MentorConversation.id == cid).update(
                {"agent_mode": "teacher", "active_topic": "Concurrent Newer Topic", "state_version": 2}
            )
            s2.commit()
            s2.close()
        return mentor_service.HybridClassificationResult(
            target_agent="mentor",
            mentor_task=mentor_service.MentorTask.PROGRESS_CHECK,
            complexity=mentor_service.ComplexityLevel.MEDIUM,
            confidence=0.95,
        )

    async def fake_stream(*, model, contents, config):
        open_db_during_ai.append(("stream", db_state["open"]))
        observed_stream_reqs.append((model, contents, config.thinking_config.model_dump(exclude_none=True)))
        async def _gen():
            yield SimpleNamespace(text="Grounded mentor progress answer.")
        return _gen()

    monkeypatch.setattr(gw, "generate", fake_hybrid_generate)
    gw.client.aio.models.generate_content_stream = fake_stream
    monkeypatch.setattr(
        mentor_api,
        "get_mentor_context_async",
        lambda *a, **kw: _async_val({
            "profile": {"full_name": "PR6 Student", "target_role": "Backend Engineer"},
            "accountability": {"tone_instruction": "Supportive.", "weak_areas": ["OS"], "strong_areas": ["SQL"]},
            "roadmap": {"role": "Backend Engineer", "total": 4, "completed": 2},
            "progress_snapshot": "2/4 done",
        }),
    )

    app = FastAPI()
    app.add_middleware(RequestDeadlineMiddleware)
    app.include_router(mentor_api.router, prefix="/api/v1/mentor")

    import httpx
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
        # 1. Switch Teacher -> Mentor semantically, preserve OS active_topic, keep mentor_context_version=1, NO duplicate classify call
        r1 = await client.post(
            f"/api/v1/mentor/conversations/{cid}/stream",
            json={"content": "Do recruiters value OSS more than competitive programming for SDE hiring?"},
            headers={"Authorization": "Bearer dummy"},
        )
        assert r1.status_code == 200
        assert "Grounded mentor progress answer." in r1.text
        assert cls_calls == ["hybrid_routing"]  # strictly ONE classification call!
        assert all(cnt == 0 for _, cnt in open_db_during_ai)
        assert str(observed_stream_reqs[-1][2].get("thinking_level")).lower().endswith("medium")

        # Verify active_topic retained & state_version incremented to 2, mentor_context_version untouched (=1)
        chk = TrackedSession()
        c_row = chk.query(MentorConversation).filter(MentorConversation.id == cid).first()
        u_row = chk.query(User).filter(User.id == uid).first()
        assert c_row.agent_mode == "mentor"
        assert c_row.active_topic == "Operating Systems"
        assert c_row.state_version == 2
        assert u_row.mentor_context_version == 1
        # Reset state_version to 1 for concurrent overwrite test
        c_row.agent_mode = "teacher"
        c_row.state_version = 1
        chk.commit()
        chk.close()

        # 2. Concurrent stale request does NOT overwrite newer state_version=2!
        r2 = await client.post(
            f"/api/v1/mentor/conversations/{cid}/stream",
            json={"content": "Could you check if I am progressing okay? SIMULATE_CONCURRENT_WRITE"},
            headers={"Authorization": "Bearer dummy"},
        )
        assert r2.status_code == 200
        chk2 = TrackedSession()
        c_row2 = chk2.query(MentorConversation).filter(MentorConversation.id == cid).first()
        assert c_row2.active_topic == "Concurrent Newer Topic"
        assert c_row2.state_version == 2
        chk2.close()


async def _async_val(val):
    return val
