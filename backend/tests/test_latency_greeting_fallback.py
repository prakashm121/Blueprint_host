import asyncio
import json
import sys
import time
from pathlib import Path
from types import SimpleNamespace

import httpx
import pytest
from fastapi import FastAPI
from google.genai import errors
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

from app.ai.errors import AIUnavailableError
from app.ai.gateway import AIGateway
from app.ai.health_registry import ModelHealth
from app.api import deps
from app.api import mentor as mentor_api
from app.core import cache as core_cache
from app.core import rate_limit
from app.core.config import settings
from app.core.request_context import RequestContext, RequestDeadlineMiddleware
from app.core.telemetry import telemetry
from app.db.session import Base
from app.models.assessment import Skill, UserSkillAssessment
from app.models.dashboard_stats import DashboardStatistics
from app.models.hub import InterviewQuestion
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
def clean_env(monkeypatch):
    monkeypatch.setattr(core_cache, "redis_client", None)
    rate_limit._windows.clear()
    telemetry.reset()
    yield
    rate_limit._windows.clear()
    telemetry.reset()


def _create_sqlite_tables_safely(engine, tables):
    # Exclude PostgreSQL GIN/to_tsvector indexes when creating schema in SQLite test DBs
    saved_indexes = {}
    for tbl in tables:
        pg_idxs = {
            idx
            for idx in tbl.indexes
            if idx.name == "ix_iq_fts" or any("to_tsvector" in str(e).lower() for e in idx.expressions)
        }
        if pg_idxs:
            saved_indexes[tbl] = pg_idxs
            tbl.indexes.difference_update(pg_idxs)
    try:
        Base.metadata.create_all(bind=engine, tables=tables)
    finally:
        for tbl, idxs in saved_indexes.items():
            tbl.indexes.update(idxs)


def _make_sqlite_session():
    engine = create_engine(
        "sqlite:///:memory:",
        connect_args={"check_same_thread": False},
        poolclass=StaticPool,
    )
    _create_sqlite_tables_safely(
        engine,
        [
            User.__table__,
            Profile.__table__,
            DashboardStatistics.__table__,
            WeeklyPlan.__table__,
            PlannerTask.__table__,
            RoleRoadmap.__table__,
            RoadmapMilestone.__table__,
            Skill.__table__,
            UserSkillAssessment.__table__,
            InterviewQuestion.__table__,
            UserCodingProgress.__table__,
            ResumeAnalysis.__table__,
            MentorConversation.__table__,
            MentorMessage.__table__,
            OutboxEvent.__table__,
        ],
    )
    return sessionmaker(autocommit=False, autoflush=False, bind=engine)


def _build_test_app():
    app = FastAPI()
    app.add_middleware(RequestDeadlineMiddleware)
    app.include_router(mentor_api.router, prefix="/api/v1/mentor")
    return app


@pytest.mark.anyio
async def test_greetings_across_new_teacher_and_mentor_skip_context_and_gemini(monkeypatch):
    SessionFactory = _make_sqlite_session()
    db = SessionFactory()
    user = User(email="greet@example.com", full_name="Asha Rao", supabase_id="supa-g1", is_active=True)
    db.add(user)
    db.commit()
    db.refresh(user)
    c_new = MentorConversation(user_id=user.id, title="New", agent_mode=None, active_topic=None)
    c_teach = MentorConversation(user_id=user.id, title="OS", agent_mode="teacher", active_topic="Operating Systems")
    c_mentor = MentorConversation(user_id=user.id, title="Ment", agent_mode="mentor", active_topic="Graphs")
    db.add_all([c_new, c_teach, c_mentor])
    db.commit()
    for c in (c_new, c_teach, c_mentor):
        db.refresh(c)
    ids = (c_new.id, c_teach.id, c_mentor.id)
    db.close()

    monkeypatch.setattr(deps, "SessionLocal", SessionFactory)
    monkeypatch.setattr(deps, "verify_supabase_token_with_api", lambda t: {"id": "supa-g1", "email": "greet@example.com"})
    monkeypatch.setattr(mentor_api, "SessionLocal", SessionFactory)

    ctx_calls = []
    gemini_calls = []

    async def fail_if_mentor_ctx(*a, **kw):
        ctx_calls.append("mentor")
        raise AssertionError("Greeting must NOT build mentor context!")

    def fail_if_teacher_ctx(*a, **kw):
        ctx_calls.append("teacher")
        raise AssertionError("Greeting must NOT build teacher context!")

    async def fail_if_gemini(*a, **kw):
        gemini_calls.append(kw.get("task"))
        raise AssertionError("Deterministic greeting must NOT call Gemini!")

    monkeypatch.setattr(mentor_api, "get_mentor_context_async", fail_if_mentor_ctx)
    monkeypatch.setattr(mentor_api, "build_teacher_context", fail_if_teacher_ctx)
    monkeypatch.setattr(mentor_service.ai_gateway, "generate_stream", fail_if_gemini)
    monkeypatch.setattr(mentor_service.ai_gateway, "generate", fail_if_gemini)

    app = _build_test_app()
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
        for cid, msg in ((ids[0], "hello"), (ids[1], "hi"), (ids[2], "Thanks")):
            resp = await client.post(
                f"/api/v1/mentor/conversations/{cid}/stream",
                json={"content": msg},
                headers={"Authorization": "Bearer dummy"},
            )
            assert resp.status_code == 200
            assert '"chunk":' in resp.text
            assert '"done": true' in resp.text

    assert ctx_calls == []
    assert gemini_calls == []

    chk = SessionFactory()
    r_new = chk.query(MentorConversation).filter(MentorConversation.id == ids[0]).first()
    r_teach = chk.query(MentorConversation).filter(MentorConversation.id == ids[1]).first()
    r_mentor = chk.query(MentorConversation).filter(MentorConversation.id == ids[2]).first()
    assert r_new.agent_mode == "mentor" and r_new.active_topic is None
    assert r_teach.agent_mode == "teacher" and r_teach.active_topic == "Operating Systems"
    assert r_mentor.agent_mode == "mentor" and r_mentor.active_topic == "Graphs"
    for cid in ids:
        msgs = chk.query(MentorMessage).filter(MentorMessage.conversation_id == cid).order_by(MentorMessage.id.asc()).all()
        assert [m.role for m in msgs] == ["user", "assistant"]
        assert msgs[1].status == "completed"
    chk.close()

    telemetry.flush()
    summary = telemetry.get_summary(include_recent=5)
    assert len(summary["recent"]) == 3
    for row in summary["recent"]:
        assert row["context_ms"] == 0.0
        assert row["selected_model"] == "deterministic"
        assert "http_first_chunk_ms" in row
        assert "http_response_complete_ms" in row
        assert "unattributed_ms" in row


def test_mixed_greeting_and_ack_followup_route_normally():
    d1 = mentor_classifier.resolve_route_deterministically("mentor", None, "Hello, explain virtual memory")
    assert d1.is_smalltalk is False
    assert d1.conversation_mode == "teacher"
    assert "virtual memory" in (d1.current_topic or "").lower()

    d2 = mentor_classifier.resolve_route_deterministically("teacher", "Deadlocks", "Thanks, but why does this happen?")
    assert d2.is_smalltalk is False
    assert d2.conversation_mode == "teacher"
    assert d2.current_topic == "Deadlocks"


@pytest.mark.anyio
async def test_generated_greeting_all_light_models_unavailable_and_interrupted(monkeypatch):
    SessionFactory = _make_sqlite_session()
    db = SessionFactory()
    user = User(email="gerr@example.com", full_name="Gerr", supabase_id="supa-g2", is_active=True)
    db.add(user)
    db.commit()
    db.refresh(user)
    convo = MentorConversation(user_id=user.id, title="T", agent_mode="teacher", active_topic="Graphs")
    db.add(convo)
    db.commit()
    db.refresh(convo)
    cid = convo.id
    db.close()

    monkeypatch.setattr(deps, "SessionLocal", SessionFactory)
    monkeypatch.setattr(deps, "verify_supabase_token_with_api", lambda t: {"id": "supa-g2", "email": "gerr@example.com"})
    monkeypatch.setattr(mentor_api, "SessionLocal", SessionFactory)

    # Force nuanced smalltalk via hybrid classifier so it enters generated greeting_response path
    async def fake_hybrid(**kw):
        return mentor_classifier.ConversationRouteDecision(
            conversation_mode="teacher",
            current_topic="Graphs",
            mentor_task="general",
            teaching_intent="smalltalk",
            teaching_task="explain",
            complexity="low",
            action="stay",
            source="semantic",
            is_smalltalk=True,
        )

    monkeypatch.setattr(mentor_api, "resolve_turn_hybrid", fake_hybrid)

    gw = AIGateway()
    monkeypatch.setattr(mentor_service, "ai_gateway", gw)
    for m in gw.router.get_candidate_pool("greeting_response"):
        await gw.health.record_failure(m, "503", cooldown_override=60.0)

    app = _build_test_app()
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
        r = await client.post(
            f"/api/v1/mentor/conversations/{cid}/stream",
            json={"content": "Just checking in for a quick hello"},
            headers={"Authorization": "Bearer dummy"},
        )
        assert r.status_code == 200
        assert '"error": "The AI service is unavailable right now."' in r.text

    # Reset health and simulate interrupted mid-stream generated greeting
    gw2 = AIGateway()
    monkeypatch.setattr(mentor_service, "ai_gateway", gw2)
    monkeypatch.setattr(gw2, "_resolve_models", lambda task, model_override=None: ["gemini-3.1-flash-lite"])

    seen_max_tokens = []

    async def partial_drop(*, model, contents, config):
        seen_max_tokens.append(config.max_output_tokens)
        async def _gen():
            yield SimpleNamespace(text="Hello! ")
            raise errors.APIError(503, {"error": {"message": "mid-drop"}})
        return _gen()

    gw2.client.aio.models.generate_content_stream = partial_drop
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
        r2 = await client.post(
            f"/api/v1/mentor/conversations/{cid}/stream",
            json={"content": "Just checking in again"},
            headers={"Authorization": "Bearer dummy"},
        )
        assert r2.status_code == 200
        assert '"Hello! "' in r2.text
        assert '"error":' in r2.text
    assert seen_max_tokens == [200]  # Explicit greeting_response 200-token exception

    chk = SessionFactory()
    msgs = chk.query(MentorMessage).filter(MentorMessage.conversation_id == cid).order_by(MentorMessage.id.asc()).all()
    assert msgs[-1].content == "Hello! "
    assert msgs[-1].status == "interrupted"
    chk.close()


@pytest.mark.anyio
async def test_circuit_escalation_retry_after_and_success_reset(monkeypatch):
    gw = AIGateway()
    # 1 -> 60s, 2 -> 180s, 3 -> 600s
    await gw.health.record_failure("m1", "TIMEOUT")
    h1 = gw.health._get_health("m1")
    assert 50 <= (h1.cooldown_until - h1.last_failure) <= 65

    await gw.health.record_failure("m1", "TIMEOUT")
    h2 = gw.health._get_health("m1")
    assert 170 <= (h2.cooldown_until - h2.last_failure) <= 185

    await gw.health.record_failure("m1", "TIMEOUT")
    h3 = gw.health._get_health("m1")
    assert 590 <= (h3.cooldown_until - h3.last_failure) <= 605

    # Explicit Google Retry-After longer than 600s MUST be honored (not shortened!)
    await gw.health.record_failure("m2", "429", cooldown_override=900.0)
    h_ra = gw.health._get_health("m2")
    assert (h_ra.cooldown_until - h_ra.last_failure) >= 895.0

    # Recovery resets consecutive failure count & recent errors
    await gw.health.record_success("m1", ttft_ms=850.0)
    assert gw.health._get_health("m1").failure_count == 0
    assert gw.health._get_health("m1").recent_timeouts == 0


@pytest.mark.anyio
async def test_router_quality_vs_ttft_three_groups_staleness_and_open_skip(monkeypatch):
    gw = AIGateway()
    now_ep = time.time()
    # Configure snapshots via local degraded registry? Use coordinated mock snapshots directly:
    snaps = {
        "m-open": ModelHealth(state=gw.health._get_health("x").state.__class__.OPEN, cooldown_until=now_ep + 300),
        "m-stale-fast": ModelHealth(recent_successes=10, sample_count=10, avg_ttft_ms=200.0, last_success=now_ep - 2000.0),
        "m-partial-lucky": ModelHealth(recent_successes=1, sample_count=1, avg_ttft_ms=300.0, last_success=now_ep - 5.0),
        "m-proven-slow": ModelHealth(recent_successes=6, sample_count=6, avg_ttft_ms=4200.0, last_success=now_ep - 5.0),
        "m-proven-fast": ModelHealth(recent_successes=6, sample_count=6, avg_ttft_ms=900.0, last_success=now_ep - 5.0),
        "gemini-3.1-flash-lite": ModelHealth(recent_successes=10, sample_count=10, avg_ttft_ms=400.0, last_success=now_ep - 5.0),
    }

    async def fake_snaps(models):
        return {m: snaps.get(m, ModelHealth()) for m in models}, True

    monkeypatch.setattr(gw.health, "get_snapshots", fake_snaps)

    ranked = await gw.router.select_from_pool(
        ["m-open", "m-stale-fast", "m-partial-lucky", "m-proven-slow", "m-proven-fast", "gemini-3.1-flash-lite"],
        task="teacher_response",
    )
    # m-open skipped completely; full-capability proven-fast > proven-slow > partial-lucky > stale-fast; -lite after full models
    assert "m-open" not in ranked
    assert ranked[:4] == ["m-proven-fast", "m-proven-slow", "m-partial-lucky", "m-stale-fast"]
    assert ranked[-1] == "gemini-3.1-flash-lite"


@pytest.mark.anyio
async def test_open_model_zero_provider_calls_and_fallback_respects_finalization_reserve(monkeypatch):
    gw = AIGateway()
    await gw.health.record_failure("m-open", "503", cooldown_override=120.0)
    monkeypatch.setattr(gw, "_resolve_models", lambda task, model_override=None: ["m-open", "m-slow1", "m-slow2"])
    monkeypatch.setattr(settings, "AI_TTFT_TIMEOUT_SECONDS", 0.08)
    monkeypatch.setattr(settings, "AI_RETRY_TTFT_TIMEOUT_SECONDS", 0.06)
    monkeypatch.setattr(settings, "AI_FALLBACK_BUDGET_SECONDS", 0.11)

    called_models = []

    async def fake_stream(*, model, contents, config):
        called_models.append(model)
        await asyncio.sleep(0.5)
        async def _gen():
            yield SimpleNamespace(text="never")
        return _gen()

    gw.client.aio.models.generate_content_stream = fake_stream
    ctx = RequestContext(mode="mentor", total_timeout=2.0, pre_token_timeout=1.5, finalization_reserve=0.5)
    with pytest.raises(Exception):
        async for _ in gw.generate_stream(task="mentor_response", prompt="hi", request_context=ctx):
            pass

    # OPEN model had ZERO provider calls; fallback stopped cleanly leaving finalization reserve untouched!
    assert "m-open" not in called_models
    assert ctx.remaining_finalization() >= 0.45
    assert ctx.trace.get("attempts")
    assert ctx.trace.get("fallback_wait_ms", 0) > 0


@pytest.mark.anyio
async def test_explicit_teacher_zero_classifier_llm_and_ambiguous_semantic_and_mentor_priority(monkeypatch):
    """
    PR 7:
    - Explicit Teacher commands run with ZERO classifier LLM calls across the ENTIRE pipeline
      (neither hybrid_routing nor classify_teaching_intent).
    - Strong Mentor intent ("Compare the career opportunities...") beats generic "compare".
    - Context-sensitive complexity: "What is a deadlock?" -> low; "Explain deadlocks and how they occur" -> high.
    - Genuinely ambiguous messages STILL invoke semantic classification.
    """
    SessionFactory = _make_sqlite_session()
    db = SessionFactory()
    user = User(email="pr7_route@example.com", full_name="PR7 Student", supabase_id="supa-pr7-r", is_active=True)
    db.add(user)
    db.commit()
    db.refresh(user)
    db.close()

    monkeypatch.setattr(deps, "SessionLocal", SessionFactory)
    monkeypatch.setattr(deps, "verify_supabase_token_with_api", lambda t: {"id": "supa-pr7-r", "email": "pr7_route@example.com"})
    monkeypatch.setattr(mentor_api, "SessionLocal", SessionFactory)
    monkeypatch.setattr(settings, "MENTOR_MAX_PER_MINUTE", 100)

    gw = AIGateway()
    monkeypatch.setattr(gw, "_resolve_models", lambda task, model_override=None: ["gemini-3.5-flash"])
    monkeypatch.setattr(mentor_service, "ai_gateway", gw)

    cls_calls = []

    async def track_generate(*, task, prompt, schema=None, timeout=None, request_context=None, **kw):
        cls_calls.append(task)
        return mentor_service.HybridClassificationResult(
            target_agent="teacher",
            teaching_intent=mentor_service.TeachingMode.THEORY,
            teaching_task=mentor_service.TeachingTask.COMPARE,
            extracted_topic="TCP vs UDP",
            complexity=mentor_service.ComplexityLevel.MEDIUM,
            confidence=0.92,
        )

    async def fake_stream(*, model, contents, config):
        async def _gen():
            yield SimpleNamespace(text="Deterministic route stream answer.")
        return _gen()

    gw.generate = track_generate
    gw.client.aio.models.generate_content_stream = fake_stream
    monkeypatch.setattr(
        mentor_api,
        "build_teacher_context",
        lambda db, u, topic: {
            "student_proficiency": "intermediate",
            "student_confidence": 55,
            "skill_category": "Core Subjects",
            "current_skill": topic or "Operating Systems",
            "related_skills_in_category": {},
            "target_role": "Backend Engineer",
        },
    )
    monkeypatch.setattr(
        mentor_api,
        "get_mentor_context_async",
        lambda *a, **kw: _async_val({
            "profile": {"full_name": "PR7 Student", "target_role": "Backend Engineer"},
            "accountability": {"tone_instruction": "Supportive.", "weak_areas": [], "strong_areas": []},
            "roadmap": {"role": "Backend Engineer", "total": 2, "completed": 1},
            "progress_snapshot": "1/2",
        }),
    )

    app = _build_test_app()
    transport = httpx.ASGITransport(app=app)

    explicit_cases = [
        ("Compare TCP and UDP", "teacher", "medium"),
        ("Explain virtual memory", "teacher", "low"),
        ("Give me a coding example of recursion", "teacher", "medium"),
        ("Quiz me on operating systems", "teacher", "medium"),
        ("Explain deadlocks and how they occur", "teacher", "high"),
        ("What is a deadlock?", "teacher", "low"),
        ("Compare the career opportunities in backend and frontend engineering.", "mentor", "medium"),
    ]

    async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
        for idx, (msg, exp_mode, exp_cmp) in enumerate(explicit_cases):
            cls_calls.clear()
            telemetry.reset()
            d_c = SessionFactory()
            c = MentorConversation(
                user_id=user.id,
                title=f"Case-{idx}",
                agent_mode="teacher" if exp_mode == "mentor" else "mentor",
                active_topic="Operating Systems" if exp_mode == "mentor" else None,
            )
            d_c.add(c)
            d_c.commit()
            d_c.refresh(c)
            cid = c.id
            d_c.close()

            resp = await client.post(
                f"/api/v1/mentor/conversations/{cid}/stream",
                json={"content": msg},
                headers={"Authorization": "Bearer dummy"},
            )
            assert resp.status_code == 200
            assert cls_calls == [], f"Expected zero classifier LLM calls for {msg!r}, got {cls_calls}"

            d_chk = SessionFactory()
            row = d_chk.query(MentorConversation).filter(MentorConversation.id == cid).first()
            assert row.agent_mode == exp_mode
            if exp_mode == "mentor":
                assert row.active_topic == "Operating Systems"
            d_chk.close()

            telemetry.flush()
            tr = telemetry.get_summary(include_recent=1)["recent"][-1]
            assert tr["complexity"] == exp_cmp, f"Expected complexity {exp_cmp} for {msg!r}, got {tr['complexity']}"

        # Ambiguous messages MUST still hit semantic classifier!
        ambiguous_cases = [
            "TCP and UDP seem similar on the surface. What makes their behavior different?",
            "Check whether I have understood this topic correctly.",
            "Why does my multithreaded program produce inconsistent results?",
        ]
        for msg in ambiguous_cases:
            cls_calls.clear()
            d_c = SessionFactory()
            c = MentorConversation(user_id=user.id, title="Ambig", agent_mode="teacher", active_topic="Networking")
            d_c.add(c)
            d_c.commit()
            d_c.refresh(c)
            cid = c.id
            d_c.close()

            resp = await client.post(
                f"/api/v1/mentor/conversations/{cid}/stream",
                json={"content": msg},
                headers={"Authorization": "Bearer dummy"},
            )
            assert resp.status_code == 200
            assert cls_calls == ["hybrid_routing"], f"Expected semantic hybrid_routing for {msg!r}, got {cls_calls}"


@pytest.mark.anyio
async def test_recovered_model_does_not_outrank_consistently_healthy_model(monkeypatch):
    """
    PR 7:
    Model A: 900ms historicalavg_ttft_ms, recently failed twice -> recovered on 1 HALF_OPEN probe.
    Model B: 1300ms TTFT, consistently healthy (0 failures).
    Expected: Model B ranks FIRST until Model A accumulates sustained healthy probes,
    and Model A retains its historical statistics without erasure.
    """
    gw = AIGateway()
    # Model A starts with fast 900ms historical baseline, then fails twice and recovers on 1 probe
    for _ in range(4):
        await gw.health.record_success("model-a", ttft_ms=900.0)
    await gw.health.record_failure("model-a", "TIMEOUT", cooldown_override=-1.0)
    await gw.health.record_failure("model-a", "TIMEOUT", cooldown_override=-1.0)
    ha_failed = gw.health._get_health("model-a")
    assert ha_failed.historical_avg_ttft_ms == 900.0
    assert ha_failed.sample_count == 4
    assert ha_failed.recent_avg_ttft_ms == 0.0

    # Acquire HALF_OPEN probe and succeed once
    allowed, tok = await gw.health.acquire_attempt("model-a")
    assert allowed is True and tok is not None
    await gw.health.record_success("model-a", ttft_ms=900.0, probe_token=tok)
    ha_rec = gw.health._get_health("model-a")
    assert ha_rec.recent_recovered is True
    assert ha_rec.recent_successes == 1

    # Model B is consistently healthy at 1300ms (with >= min_samples=5 healthy observations)
    for _ in range(int(settings.AI_HEALTH_MIN_SAMPLES_FOR_LATENCY)):
        await gw.health.record_success("model-b", ttft_ms=1300.0)

    orig_get_snapshots = gw.health.get_snapshots
    snaps, _ = await orig_get_snapshots(["model-a", "model-b"])

    async def fake_snaps(models):
        return {m: snaps[m] for m in models}, True

    monkeypatch.setattr(gw.health, "get_snapshots", fake_snaps)
    ranked = await gw.router.select_from_pool(["model-a", "model-b"], task="teacher_response")
    assert ranked[0] == "model-b", f"Expected consistently healthy model-b first, got {ranked}"

    # After 3 total clean successes (< AI_HEALTH_MIN_SAMPLES_FOR_LATENCY=5), model-a is still recovering;
    # after reaching AI_HEALTH_MIN_SAMPLES_FOR_LATENCY sustained successes, model-a restores its ranking.
    await gw.health.record_success("model-a", ttft_ms=900.0)
    await gw.health.record_success("model-a", ttft_ms=900.0)
    assert gw.health._get_health("model-a").recent_recovered is True

    needed = max(0, int(settings.AI_HEALTH_MIN_SAMPLES_FOR_LATENCY) - 3)
    for _ in range(needed):
        await gw.health.record_success("model-a", ttft_ms=900.0)
    assert gw.health._get_health("model-a").recent_recovered is False
    snaps2, _ = await orig_get_snapshots(["model-a", "model-b"])

    async def fake_snaps2(models):
        return {m: snaps2[m] for m in models}, True

    monkeypatch.setattr(gw.health, "get_snapshots", fake_snaps2)
    ranked2 = await gw.router.select_from_pool(["model-a", "model-b"], task="teacher_response")
    assert ranked2[0] == "model-a"


@pytest.mark.anyio
async def test_stream_chunk_gaps_and_applied_sdk_thinking_config_and_asgi_harness(monkeypatch):
    """
    PR 7:
    - Provider chunk gaps vs ASGI delivery gaps are recorded separately.
    - output_chunks, output_chars, chars_per_sec, stream_tail_ms, finalization_ms,
      http_first_chunk_ms, http_response_complete_ms, unattributed_ms are captured.
    - applied_thinking_config reflects actual SDK thinking_config after fallback (3.6 -> 2.5).
    - Custom ASGI streaming harness (bench_latency.invoke_asgi_stream) yields non-zero timings.
    """
    import bench_latency

    SessionFactory = _make_sqlite_session()
    db = SessionFactory()
    user = User(email="pr7_gap@example.com", full_name="Gap Tester", supabase_id="supa-pr7-g", is_active=True)
    db.add(user)
    db.commit()
    db.refresh(user)
    convo_new = MentorConversation(user_id=user.id, title="NewGreet", agent_mode=None, active_topic=None)
    convo_teach = MentorConversation(user_id=user.id, title="Teach", agent_mode="teacher", active_topic="Deadlocks")
    db.add_all([convo_new, convo_teach])
    db.commit()
    db.refresh(convo_new)
    db.refresh(convo_teach)
    c_new_id, c_teach_id = convo_new.id, convo_teach.id
    db.close()

    monkeypatch.setattr(deps, "SessionLocal", SessionFactory)
    monkeypatch.setattr(deps, "verify_supabase_token_with_api", lambda t: {"id": "supa-pr7-g", "email": "pr7_gap@example.com"})
    monkeypatch.setattr(mentor_api, "SessionLocal", SessionFactory)

    gw = AIGateway()
    monkeypatch.setattr(gw, "_resolve_models", lambda task, model_override=None: ["gemini-3.6-flash", "gemini-2.5-flash"])
    monkeypatch.setattr(mentor_service, "ai_gateway", gw)

    async def slow_gap_stream(*, model, contents, config):
        if model == "gemini-3.6-flash":
            raise errors.APIError(503, {"error": {"message": "temporary 503"}})
        async def _gen():
            yield SimpleNamespace(text="First chunk. ")
            await asyncio.sleep(0.06)  # ~60ms provider gap
            yield SimpleNamespace(text="Second chunk finished.")
        return _gen()

    gw.client.aio.models.generate_content_stream = slow_gap_stream

    app = _build_test_app()

    # 1. Greeting via custom ASGI streaming harness -> non-zero HTTP timing, zero Gemini calls, default mentor mode
    req_greet = "test-pr7-greet-1"
    greet_res = await bench_latency.invoke_asgi_stream(
        app, convo_id=c_new_id, payload={"content": "Hi"}, token="dummy", request_id=req_greet
    )
    assert greet_res["status_code"] == 200
    assert greet_res["harness_first_chunk_ms"] is not None and greet_res["harness_first_chunk_ms"] > 0
    assert greet_res["harness_asgi_complete_ms"] >= greet_res["harness_first_chunk_ms"]
    assert greet_res["done_event"] is not None

    # 2. High-complexity explain with fallback 3.6 -> 2.5 -> verifies applied_thinking_config & provider gap
    req_teach = "test-pr7-teach-1"
    teach_res = await bench_latency.invoke_asgi_stream(
        app,
        convo_id=c_teach_id,
        payload={"content": "Explain deadlocks and how they occur"},
        token="dummy",
        request_id=req_teach,
    )
    assert teach_res["status_code"] == 200
    assert teach_res["done_event"] is not None

    telemetry.flush()
    recent = {r["request_id"]: r for r in telemetry.get_summary(include_recent=10)["recent"]}
    t_row = recent[req_teach]
    assert t_row["selected_model"] == "gemini-2.5-flash"
    assert t_row["applied_thinking_config"] == {"thinking_budget": 8192}
    assert str(t_row["attempts"][0]["thinking_config"].get("thinking_level", "")).lower() == "high"
    assert t_row["attempts"][1]["thinking_config"] == {"thinking_budget": 8192}
    assert t_row["output_chunks"] == 2
    assert t_row["output_chars"] == len("First chunk. Second chunk finished.")
    assert t_row["provider_max_chunk_gap_ms"] >= 45.0
    assert "asgi_max_chunk_gap_ms" in t_row
    assert t_row["chars_per_sec"] > 0
    assert t_row["stream_tail_ms"] >= 45.0
    assert t_row["finalization_ms"] >= 0.0
    assert t_row["http_response_complete_ms"] >= t_row["http_first_chunk_ms"] > 0
    assert "unattributed_ms" in t_row


@pytest.mark.anyio
async def test_adaptive_teacher_mode_task_and_visible_output_headroom(monkeypatch):
    """
    - Backend/architecture questions ("stateless vs. stateful service") select backend mode with concrete code guidance.
    - Teaching task directives (EXAMPLE / COMPARE / QUIZ) flow into get_teacher_prompt according to how user asks.
    - AIGateway adds thinking headroom above 6000 visible tokens so thinking_budget never starves visible output.
    """
    d_stateless = mentor_classifier.resolve_route_deterministically(
        None, None, "Teach me about: What is a stateless vs. stateful service?"
    )
    assert d_stateless.conversation_mode == "teacher"
    assert d_stateless.teaching_intent == "backend"
    assert d_stateless.needs_semantic_classification is False

    captured_prompts = []
    seen_max_tokens = []
    gw = AIGateway()
    monkeypatch.setattr(gw, "_resolve_models", lambda task, model_override=None: ["gemini-3.5-flash", "gemini-2.5-flash"])
    monkeypatch.setattr(mentor_service, "ai_gateway", gw)

    async def capture_stream(*, model, contents, config):
        captured_prompts.append(contents)
        seen_max_tokens.append((model, config.max_output_tokens, config.thinking_config.model_dump(mode="json", exclude_none=True)))
        if model == "gemini-3.5-flash" and len(seen_max_tokens) == 1:
            raise errors.APIError(503, {"error": {"message": "temporary"}})
        async def _gen():
            yield SimpleNamespace(text="Code + explanation")
        return _gen()

    gw.client.aio.models.generate_content_stream = capture_stream

    tctx = {
        "student_proficiency": "intermediate",
        "student_confidence": 55,
        "skill_category": "Backend",
        "current_skill": "Stateless Services",
        "target_role": "Backend Engineer",
    }

    # 1. Backend stateless vs stateful + high thinking on fallback 3.5 -> 2.5
    d_high = mentor_classifier.resolve_route_deterministically("teacher", None, "Explain deadlocks and how they occur")
    out = [
        c async for c in mentor_service.generate_teacher_response_stream(
            context=tctx,
            topic="deadlocks",
            message="Explain deadlocks and how they occur",
            history=[],
            request_context=RequestContext(mode="teacher"),
            route_decision=d_high,
        )
    ]
    assert out == ["Code + explanation"]
    # 3.5 high -> 6000 + 6144 = 12144; 2.5 high (budget 8192) -> 6000 + 8192 = 14192
    assert seen_max_tokens[0][1] == 12144
    assert seen_max_tokens[1][1] == 14192
    assert seen_max_tokens[1][2] == {"thinking_budget": 8192}

    # 2. Example & Quiz tasks flow into prompt dynamically
    d_ex = mentor_classifier.resolve_route_deterministically("teacher", None, "Give me a coding example of recursion")
    _ = [
        c async for c in mentor_service.generate_teacher_response_stream(
            context=tctx,
            topic="recursion",
            message="Give me a coding example of recursion",
            history=[],
            request_context=RequestContext(mode="teacher"),
            route_decision=d_ex,
        )
    ]
    assert "TASK DIRECTIVE (EXAMPLE)" in captured_prompts[-1]

    d_quiz = mentor_classifier.resolve_route_deterministically("teacher", None, "Quiz me on operating systems")
    _ = [
        c async for c in mentor_service.generate_teacher_response_stream(
            context=tctx,
            topic="operating systems",
            message="Quiz me on operating systems",
            history=[],
            request_context=RequestContext(mode="teacher"),
            route_decision=d_quiz,
        )
    ]
    assert "TASK DIRECTIVE (QUIZ)" in captured_prompts[-1]


async def _async_val(val):
    return val
