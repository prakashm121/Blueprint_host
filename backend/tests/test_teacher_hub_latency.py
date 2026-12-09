import json
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest
from fastapi import FastAPI
from httpx import ASGITransport, AsyncClient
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

from app.ai.gateway import AIGateway
from app.ai.health_registry import CircuitState, ModelHealth, ModelHealthRegistry
from app.ai.router import ModelRouter
from app.api import deps
from app.api import mentor as mentor_api
from app.core import cache as core_cache
from app.core import rate_limit
from app.core.config import settings
from app.core.request_context import RequestContext, RequestDeadlineMiddleware
from app.db.session import Base
from app.models.assessment import Skill, UserSkillAssessment
from app.models.dashboard_stats import DashboardStatistics
from app.models.hub import DSAProblem, InterviewQuestion
from app.models.hub_progress import UserCodingProgress
from app.models.mentor import MentorConversation, MentorMessage
from app.models.outbox_event import OutboxEvent
from app.models.planner import PlannerTask, WeeklyPlan
from app.models.profile import Profile
from app.models.resume import ResumeAnalysis
from app.models.roadmap import RoadmapMilestone, RoleRoadmap
from app.models.user import User
from app.prompts.mentor.teacher import get_teacher_prompt
from app.services import context_builder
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


def _create_sqlite_tables_safely(engine, tables):
    saved_indexes = {}
    for tbl in tables:
        pg_idxs = {
            idx
            for idx in tbl.indexes
            if idx.name in {"ix_iq_fts", "idx_dsa_topic_tags", "idx_dsa_companies", "idx_dsa_search", "ix_iq_roles_gin"}
            or bool(idx.dialect_options.get("postgresql"))
            or any("to_tsvector" in str(e).lower() for e in idx.expressions)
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
            DSAProblem.__table__,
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


def test_build_teacher_context_hub_interview_and_dsa_pk_lookup(monkeypatch):
    orig_bind = ARRAY.bind_processor
    orig_res = ARRAY.result_processor
    monkeypatch.setattr(
        ARRAY,
        "bind_processor",
        lambda self, dialect: (lambda v: json.dumps(v) if v is not None else None) if dialect.name == "sqlite" else orig_bind(self, dialect),
    )
    monkeypatch.setattr(
        ARRAY,
        "result_processor",
        lambda self, dialect, coltype: (lambda v: json.loads(v) if isinstance(v, str) else v) if dialect.name == "sqlite" else orig_res(self, dialect, coltype),
    )
    Session = _make_sqlite_session()

    db = Session()
    user = User(email="hub@example.com", full_name="Hub Student", supabase_id="supa-hub", is_active=True)
    db.add(user)
    iq = InterviewQuestion(
        title="Explain Python GIL and multiprocessing trade-offs",
        body="Discuss CPU-bound vs I/O-bound workloads in CPython.",
        category="Backend",
        skill="Python",
        difficulty="Medium",
        roles=["Backend Engineer"],
        source="curated",
    )
    dsa = DSAProblem(
        frontend_id=1,
        title="Two Sum",
        titleSlug="two-sum",
        difficulty="Easy",
        content="<p>Given an array of integers nums and an integer target...</p>",
        topic_tags=["Array", "Hash Table"],
        companies=[],
    )
    db.add(iq)
    db.add(dsa)
    db.commit()
    db.refresh(user)
    db.refresh(iq)
    db.refresh(dsa)
    user_id_val, iq_id_val, dsa_id_val = user.id, iq.id, dsa.id
    db.expunge_all()
    user = db.get(User, user_id_val)

    monkeypatch.setattr(context_builder, "get_cache", lambda key: None)
    monkeypatch.setattr(context_builder, "set_cache", lambda key, val, ttl_seconds=600: None)

    iq_ctx = context_builder.build_teacher_context(
        db,
        user,
        "Explain Python GIL and multiprocessing trade-offs",
        seed_context={"source": "interview_hub", "item_type": "interview", "item_id": iq_id_val},
    )
    assert iq_ctx["hub_source"] == "interview_hub"
    assert iq_ctx["hub_item"]["id"] == iq_id_val
    assert iq_ctx["hub_item"]["title"] == "Explain Python GIL and multiprocessing trade-offs"
    assert iq_ctx["hub_item"]["skill"] == "Python"
    assert iq_ctx["example_interview_questions"] == []

    dsa_ctx = context_builder.build_teacher_context(
        db,
        user,
        "Two Sum",
        seed_context={"source": "dsa_hub", "item_type": "dsa", "item_id": dsa_id_val},
    )
    assert dsa_ctx["hub_source"] == "dsa_hub"
    assert dsa_ctx["hub_item"]["id"] == dsa_id_val
    assert dsa_ctx["hub_item"]["title"] == "Two Sum"
    assert dsa_ctx["hub_item"]["difficulty"] == "Easy"
    assert "Array" in dsa_ctx["hub_item"]["topics"]
    db.close()


def test_build_teacher_context_caches_empty_results_and_skips_long_topic(monkeypatch):
    Session = _make_sqlite_session()

    db = Session()
    user = User(email="cache@example.com", full_name="Cache Student", supabase_id="supa-cache", is_active=True)
    db.add(user)
    db.commit()
    db.refresh(user)

    mem_cache = {}
    monkeypatch.setattr(context_builder, "get_cache", lambda key: mem_cache.get(key))
    monkeypatch.setattr(context_builder, "set_cache", lambda key, val, ttl_seconds=600: mem_cache.__setitem__(key, val))

    query_calls = {"count": 0}
    real_query = db.query

    def tracked_query(*entities, **kwargs):
        if any(e is InterviewQuestion or getattr(e, "class_", None) is InterviewQuestion for e in entities):
            query_calls["count"] += 1
        return real_query(*entities, **kwargs)

    monkeypatch.setattr(db, "query", tracked_query)

    ctx1 = context_builder.build_teacher_context(db, user, "UnmatchedTopic")
    assert ctx1["example_interview_questions"] == []
    # 1 exact func.lower() query + 1 prefix ilike fallback on cold miss
    assert query_calls["count"] == 2
    assert any(v == [] for v in mem_cache.values())

    # Second call with same topic must use cached [] and skip InterviewQuestion query
    ctx2 = context_builder.build_teacher_context(db, user, "UnmatchedTopic")
    assert ctx2["example_interview_questions"] == []
    assert query_calls["count"] == 2

    # >50 char topic must skip InterviewQuestion lookup altogether
    ctx3 = context_builder.build_teacher_context(db, user, "x" * 60)
    assert ctx3["example_interview_questions"] == []
    assert query_calls["count"] == 2
    db.close()


@pytest.mark.anyio
async def test_stream_hub_direct_route_skips_semantic_classifier_and_uses_pk_lookup(monkeypatch):
    orig_bind = ARRAY.bind_processor
    orig_res = ARRAY.result_processor
    monkeypatch.setattr(
        ARRAY,
        "bind_processor",
        lambda self, dialect: (lambda v: json.dumps(v) if v is not None else None) if dialect.name == "sqlite" else orig_bind(self, dialect),
    )
    monkeypatch.setattr(
        ARRAY,
        "result_processor",
        lambda self, dialect, coltype: (lambda v: json.loads(v) if isinstance(v, str) else v) if dialect.name == "sqlite" else orig_res(self, dialect, coltype),
    )
    Session = _make_sqlite_session()

    db = Session()
    user = User(email="streamhub@example.com", full_name="Hub Stream Student", supabase_id="supa-sh", is_active=True, mentor_context_version=1)
    iq = InterviewQuestion(
        title="What is eventual consistency in distributed databases?",
        body="Explain CAP trade-offs and Dynamo-style quorums.",
        category="System Design",
        skill="Distributed Systems",
        difficulty="Hard",
        roles=["Backend Engineer"],
        source="curated",
    )
    db.add(user)
    db.add(iq)
    db.commit()
    db.refresh(user)
    db.refresh(iq)

    convo = MentorConversation(
        user_id=user.id,
        title="New Chat",
        agent_mode="mentor",
        state_version=1,
    )
    db.add(convo)
    db.commit()
    db.refresh(convo)
    cid, iq_id = convo.id, iq.id
    db.close()

    monkeypatch.setattr(deps, "SessionLocal", Session)
    monkeypatch.setattr(deps, "verify_supabase_token_with_api", lambda tok: {"id": "supa-sh", "email": "streamhub@example.com"})
    monkeypatch.setattr(mentor_api, "SessionLocal", Session)

    async def forbid_semantic(*a, **kw):
        raise AssertionError("Semantic classifier must NOT run on hub_direct route")

    monkeypatch.setattr(mentor_api, "resolve_turn_hybrid", forbid_semantic)

    gw = AIGateway()
    monkeypatch.setattr(gw, "_resolve_models", lambda task, model_override=None, complexity=None: ["gemini-3.6-flash"])
    monkeypatch.setattr(mentor_service, "ai_gateway", gw)

    seen_prompts = []

    async def fake_stream(*, model, contents, config):
        seen_prompts.append(contents)

        async def _gen():
            yield SimpleNamespace(text="Eventual consistency ensures replicas converge.")

        return _gen()

    gw.client.aio.models.generate_content_stream = fake_stream

    app = _build_test_app()
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        resp = await client.post(
            f"/api/v1/mentor/conversations/{cid}/stream",
            headers={"Authorization": "Bearer fake-token"},
            json={
                "content": "Teach me this interview question step-by-step with real-world examples:\n\n\"What is eventual consistency in distributed databases?\"",
                "seed_context": {
                    "source": "interview_hub",
                    "item_type": "interview",
                    "item_id": iq_id,
                    "category": "Security & Networking",
                    "skill": "Distributed Systems",
                    "difficulty": "Hard",
                },
            },
        )
    assert resp.status_code == 200
    events = [json.loads(line[6:]) for line in resp.text.splitlines() if line.startswith("data: ")]
    done_ev = next(e for e in events if e.get("done"))
    assert done_ev["done"] is True
    assert seen_prompts and "ACTIVE INTERVIEW HUB QUESTION" in seen_prompts[0]
    assert "What is eventual consistency in distributed databases?" in seen_prompts[0]

    db_check = Session()
    updated_convo = db_check.query(MentorConversation).filter(MentorConversation.id == cid).first()
    assert updated_convo.agent_mode == "teacher"
    assert updated_convo.active_topic == "Distributed Systems"
    db_check.close()


@pytest.mark.anyio
async def test_router_low_complexity_prioritizes_light_models(monkeypatch):
    monkeypatch.setattr(settings, "GEMINI_MODEL", "gemini-3.5-flash")
    monkeypatch.setattr(settings, "GEMINI_MENTOR_MODELS", ["gemini-3.5-flash", "gemini-3.1-flash-lite", "gemini-2.5-flash"])
    monkeypatch.setattr(settings, "GEMINI_LIGHT_MODELS", ["gemini-3.1-flash-lite", "gemini-3.5-flash-lite", "gemini-3.5-flash"])

    reg = ModelHealthRegistry()
    router = ModelRouter(reg)

    low_pool = router.get_candidate_pool("teacher_response", complexity="low")
    assert low_pool[0] in {"gemini-3.1-flash-lite", "gemini-3.5-flash-lite"}
    assert "gemini-3.5-flash" in low_pool

    med_pool = router.get_candidate_pool("teacher_response", complexity="medium")
    assert med_pool[0] == "gemini-3.5-flash"

    # Simulated coordinated Redis snapshots with healthy primary & light models
    snaps = {
        m: ModelHealth(state=CircuitState.CLOSED, recent_successes=3, sample_count=6, avg_ttft_ms=900.0)
        for m in low_pool
    }

    async def fake_snapshots(models):
        return ({m: snaps[m] for m in models}, True)

    monkeypatch.setattr(reg, "get_snapshots", fake_snapshots)

    ordered_low = await router.select_from_pool(low_pool, task="teacher_response", complexity="low")
    assert ordered_low[0] == "gemini-3.1-flash-lite"

    ordered_med = await router.select_from_pool(med_pool, task="teacher_response", complexity="medium")
    assert ordered_med[0] == "gemini-3.5-flash"


@pytest.mark.anyio
async def test_gateway_minimal_thinking_and_teacher_prompt_scaling(monkeypatch):
    monkeypatch.setattr(settings, "AI_ENABLE_ADAPTIVE_THINKING", True)
    gw = AIGateway()
    monkeypatch.setattr(gw, "_resolve_models", lambda task, model_override=None, complexity=None: ["gemini-3.6-flash", "gemini-2.5-flash"])

    seen_configs = []

    async def fake_stream(*, model, contents, config):
        seen_configs.append((model, config.thinking_config.model_dump(exclude_none=True)))

        async def _gen():
            yield SimpleNamespace(text="Concise answer")

        return _gen()

    gw.client.aio.models.generate_content_stream = fake_stream
    out = [c async for c in gw.generate_stream(task="teacher_response", prompt="What is GIL?", thinking_level="minimal")]
    assert out == ["Concise answer"]
    assert str(seen_configs[0][1].get("thinking_level")).lower().endswith("minimal")

    monkeypatch.setattr(settings, "AI_ENABLE_ADAPTIVE_THINKING", False)
    gw2 = AIGateway()
    monkeypatch.setattr(gw2, "_resolve_models", lambda task, model_override=None, complexity=None: ["gemini-2.5-flash"])
    gw2.client.aio.models.generate_content_stream = fake_stream
    seen_configs.clear()
    _ = [c async for c in gw2.generate_stream(task="teacher_response", prompt="What is GIL?", thinking_level="minimal")]
    assert seen_configs[0][1] == {"thinking_budget": 1024}

    base_ctx = {
        "user": {"target_role": "Backend Engineer", "skills": ["Python"]},
        "topic": "GIL",
        "current_task": "explain",
        "teaching_style": "intuitive",
        "interview_qs": [],
    }
    low_prompt = get_teacher_prompt(base_ctx, "GIL", "theory", complexity="low")
    assert "CONCISE FAST-PATH" in low_prompt
    assert "FINAL QUALITY CHECK" not in low_prompt

    med_prompt = get_teacher_prompt(base_ctx, "GIL", "theory", complexity="medium")
    assert "FINAL QUALITY CHECK" in med_prompt
    assert "CONCISE FAST-PATH" not in med_prompt

    hub_ctx = {
        **base_ctx,
        "hub_source": "interview_hub",
        "hub_item": {"type": "interview", "title": "Explain GIL", "category": "Backend", "skill": "Python", "difficulty": "Medium", "body": "..."},
    }
    hub_low_prompt = get_teacher_prompt(hub_ctx, "GIL", "theory", complexity="low")
    assert "ACTIVE INTERVIEW HUB QUESTION" in hub_low_prompt
    assert "FINAL QUALITY CHECK" in hub_low_prompt


def test_build_teacher_context_related_skills_joins_skill_category(monkeypatch):
    Session = _make_sqlite_session()
    db = Session()
    user = User(
        email="cat@example.com",
        full_name="Cat Student",
        supabase_id="supa-cat",
        is_active=True,
        target_role="Backend Engineer",
    )
    sk_fast = Skill(skill_key="fastapi", skill_type="technical", category="Backend")
    sk_django = Skill(skill_key="django", skill_type="technical", category="Backend")
    db.add_all([user, sk_fast, sk_django])
    db.flush()
    db.add_all([
        UserSkillAssessment(user_id=user.id, skill_id=sk_fast.id, role="Backend Engineer", self_rated_confidence=70),
        UserSkillAssessment(user_id=user.id, skill_id=sk_django.id, role="Backend Engineer", self_rated_confidence=82),
    ])
    db.commit()
    db.refresh(user)

    monkeypatch.setattr(context_builder, "get_cache", lambda key: [])
    monkeypatch.setattr(context_builder, "set_cache", lambda key, val, ttl_seconds=600: None)

    ctx = context_builder.build_teacher_context(db, user, "FastAPI")
    assert ctx["student_confidence"] == 70
    assert ctx["skill_category"] == "Backend"
    assert ctx["related_skills_in_category"]["Django"] == 82
    db.close()
