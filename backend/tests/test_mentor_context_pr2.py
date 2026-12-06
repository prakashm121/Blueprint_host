import asyncio
import json
import sys
import threading
import time
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import patch

import pytest
from sqlalchemy import create_engine, event
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.ext.compiler import compiles

@compiles(JSONB, "sqlite")
def _compile_jsonb_sqlite(type_, compiler, **kw):
    return "JSON"
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

BACKEND_DIR = Path(__file__).resolve().parent.parent
if str(BACKEND_DIR) not in sys.path:
    sys.path.insert(0, str(BACKEND_DIR))

from app.core import cache as core_cache
from app.core.cache import context_cache
from app.core.config import settings
from app.core.request_context import RequestContext
from app.models.assessment import Skill, UserSkillAssessment
from app.models.dashboard_stats import DashboardStatistics
from app.models.hub_progress import UserCodingProgress
from app.models.mentor import MentorConversation
from app.models.outbox_event import OutboxEvent
from app.models.planner import PlannerTask, WeeklyPlan
from app.models.profile import Profile
from app.models.resume import ResumeAnalysis
from app.models.roadmap import RoadmapMilestone, RoleRoadmap
from app.models.user import User
from app.repositories.mentor_context_repository import (
    ContextVersionChanged,
    build_context_snapshot,
)
from app.services.mentor import mentor_context as mc_svc
from app.workers import event_types as ET
from app.workers.handlers import handle_mentor_context_invalidate


@pytest.fixture
def anyio_backend():
    return "asyncio"


@pytest.fixture(autouse=True)
def isolated_cache(monkeypatch):
    monkeypatch.setattr(settings, "CACHE_BACKEND", "memory")
    monkeypatch.setattr(core_cache, "redis_client", None)
    context_cache.reset_in_memory_context_cache()
    yield
    context_cache.reset_in_memory_context_cache()


def _make_sqlite_session_factory():
    engine = create_engine(
        "sqlite:///:memory:",
        connect_args={"check_same_thread": False},
        poolclass=StaticPool,
    )
    tables = [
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
        OutboxEvent.__table__,
    ]
    from app.db.session import Base
    Base.metadata.create_all(bind=engine, tables=tables)
    return engine, sessionmaker(autocommit=False, autoflush=False, bind=engine)


def _seed_full_user(SessionFactory):
    db = SessionFactory()
    user = User(
        email="alex@example.com",
        full_name="Alex",
        target_role="Backend Engineer",
        target_companies=json.dumps(["Google", "Stripe"]),
        mentor_context_version=1,
    )
    db.add(user)
    db.flush()

    db.add(Profile(user_id=user.id, full_name="Alex Doe"))
    db.add(DashboardStatistics(user_id=user.id, readiness_score=72.5, dsa_solved=14))

    now_utc = datetime.now(timezone.utc)
    plan = WeeklyPlan(
        user_id=user.id,
        title="Week 1 Backend",
        week_number=1,
        start_date=date.today(),
        end_date=date.today() + timedelta(days=6),
        status="active",
    )
    db.add(plan)
    db.flush()
    db.add(PlannerTask(weekly_plan_id=plan.id, title="Read FastAPI docs", status="Completed", due_date=now_utc))
    db.add(PlannerTask(weekly_plan_id=plan.id, title="Implement Redis cache", status="Pending", due_date=now_utc - timedelta(days=2)))

    roadmap = RoleRoadmap(user_id=user.id, role="Backend Engineer")
    db.add(roadmap)
    db.flush()
    db.add(RoadmapMilestone(roadmap_id=roadmap.id, title="REST APIs", category="Backend", priority_order=1, status="completed"))
    db.add(RoadmapMilestone(roadmap_id=roadmap.id, title="Distributed Caching", category="Backend", priority_order=2, status="pending"))

    s1 = Skill(skill_key="python", skill_type="technical", category="Programming Languages")
    s2 = Skill(skill_key="sql", skill_type="technical", category="Database")
    db.add_all([s1, s2])
    db.flush()
    db.add(UserSkillAssessment(user_id=user.id, skill_id=s1.id, role="Backend Engineer", self_rated_confidence=85))
    db.add(UserSkillAssessment(user_id=user.id, skill_id=s2.id, role="Backend Engineer", self_rated_confidence=20))

    db.add(UserCodingProgress(user_id=user.id, dsa_id=101, status="solved"))
    db.add(ResumeAnalysis(user_id=user.id, file_hash="abc123", status="COMPLETED", ats_score=80, feedback={"summary": "Strong backend projects", "strengths": ["Python"], "improvements": ["System design"]}))
    db.add(MentorConversation(user_id=user.id, title="Learn LB", agent_mode="teacher", active_topic="Load Balancing"))
    db.commit()
    uid = user.id
    db.close()
    return uid


def test_single_pass_no_duplicate_queries_and_schema_preserved():
    engine, SessionFactory = _make_sqlite_session_factory()
    uid = _seed_full_user(SessionFactory)
    today_d = context_cache.get_app_today()

    executed_sql = []

    @event.listens_for(engine, "before_cursor_execute")
    def _track(conn, cursor, statement, parameters, context, executemany):
        executed_sql.append(statement)

    ver, ctx = build_context_snapshot(uid, expected_version=1, today_date=today_d, session_factory=SessionFactory)
    assert ver == 1

    # Verify zero duplicate queries on key context tables
    roadmap_selects = [s for s in executed_sql if "FROM role_roadmaps" in s]
    plan_selects = [s for s in executed_sql if "FROM weekly_plans" in s]
    skill_selects = [s for s in executed_sql if "FROM user_skill_assessments" in s]
    assert len(roadmap_selects) == 1
    assert len(plan_selects) == 1
    assert len(skill_selects) == 1

    # Verify exact context keys & contents
    assert set(ctx.keys()) == {"profile", "progress", "accountability", "roadmap", "latest_resume", "progress_snapshot"}
    assert ctx["profile"]["full_name"] == "Alex Doe"
    assert ctx["profile"]["target_role"] == "Backend Engineer"
    assert ctx["profile"]["target_companies"] == ["Google", "Stripe"]
    assert ctx["progress"]["planner_completion"] == 50
    assert ctx["progress"]["streak_days"] == 1
    assert "Implement Redis cache" in ctx["accountability"]["overdue_tasks"]
    assert ctx["roadmap"]["completed"] == 1 and ctx["roadmap"]["total"] == 2
    assert "Recently learned (Teacher): Load Balancing." in ctx["progress_snapshot"]


def test_expected_version_mismatch_raises_context_version_changed():
    _, SessionFactory = _make_sqlite_session_factory()
    uid = _seed_full_user(SessionFactory)
    today_d = context_cache.get_app_today()

    # Bump DB version to 2
    db = SessionFactory()
    new_ver = context_cache.bump_mentor_context_version(db, uid)
    db.commit()
    db.close()
    assert new_ver == 2

    with pytest.raises(ContextVersionChanged) as exc_info:
        build_context_snapshot(uid, expected_version=1, today_date=today_d, session_factory=SessionFactory)
    assert exc_info.value.expected_version == 1
    assert exc_info.value.actual_version == 2


def test_atomic_version_bump_rollback_vs_commit_and_monotonic_outbox():
    _, SessionFactory = _make_sqlite_session_factory()
    uid = _seed_full_user(SessionFactory)

    # 1. Rolled-back transaction must NOT increment Redis version
    db = SessionFactory()
    ver_pending = context_cache.bump_mentor_context_version(db, uid)
    assert ver_pending == 2
    db.rollback()
    db.close()
    assert context_cache.read_snapshot_atomic(uid) == (None, None)

    # 2. Committed transaction bumps DB atomically + creates outbox row + syncs Redis
    db2 = SessionFactory()
    v2 = context_cache.bump_mentor_context_version(db2, uid)
    v3 = context_cache.bump_mentor_context_version(db2, uid)
    db2.commit()
    rows = db2.query(OutboxEvent).order_by(OutboxEvent.id.asc()).all()
    db2.close()
    assert (v2, v3) == (2, 3)
    assert len(rows) == 2
    assert all(r.event_type == ET.MENTOR_CONTEXT_INVALIDATE for r in rows)
    assert context_cache.read_snapshot_atomic(uid)[0] == 3

    # 3. Out-of-order outbox delivery (v5 then v4) MUST NOT regress Redis
    handle_mentor_context_invalidate({"user_id": uid, "version": 5})
    assert context_cache.read_snapshot_atomic(uid)[0] == 5
    handle_mentor_context_invalidate({"user_id": uid, "version": 4})
    assert context_cache.read_snapshot_atomic(uid)[0] == 5


def test_fencing_blocks_expired_lock_owner_and_obsolete_revision():
    uid = 42
    today_str = context_cache.get_app_today_str()
    context_cache.sync_context_version_monotonic(uid, 1)

    tok_a = context_cache.try_acquire_context_lock(uid, 1, ttl_seconds=30)
    assert tok_a is not None

    # Simulate lock expiry / release and Worker B acquiring a new token
    assert context_cache.release_context_lock(uid, 1, "wrong-token") is False
    assert context_cache.release_context_lock(uid, 1, tok_a) is True
    tok_b = context_cache.try_acquire_context_lock(uid, 1, ttl_seconds=30)
    assert tok_b is not None and tok_b != tok_a

    # Worker A (stale owner) attempts to publish -> fenced out (returns 0)!
    res_a = context_cache.fenced_publish_snapshot(
        uid,
        1,
        tok_a,
        {"version": 1, "snapshot_date": today_str, "data": {"stale": True}},
        today_str,
    )
    assert res_a == 0

    # Advance version to 2 while Worker B holds lock for v1 -> obsolete revision (returns -1)!
    context_cache.sync_context_version_monotonic(uid, 2)
    res_b = context_cache.fenced_publish_snapshot(
        uid,
        1,
        tok_b,
        {"version": 1, "snapshot_date": today_str, "data": {"old_ver": True}},
        today_str,
    )
    assert res_b == -1


@pytest.mark.anyio
async def test_five_simultaneous_cache_misses_run_single_builder(monkeypatch):
    _, SessionFactory = _make_sqlite_session_factory()
    uid = _seed_full_user(SessionFactory)

    build_calls = 0
    call_lock = threading.Lock()
    real_builder = build_context_snapshot

    def counted_builder(user_id, expected_version, today_date, session_factory=None):
        nonlocal build_calls
        with call_lock:
            build_calls += 1
        time.sleep(0.08)
        return real_builder(user_id, expected_version, today_date, session_factory=SessionFactory)

    monkeypatch.setattr(mc_svc, "build_context_snapshot", counted_builder)

    ctx = RequestContext(mode="mentor", total_timeout=10.0, pre_token_timeout=8.0)
    results = await asyncio.gather(
        *[
            mc_svc.get_mentor_context_async(
                uid, expected_version=1, request_context=ctx, session_factory=SessionFactory
            )
            for _ in range(5)
        ]
    )

    assert build_calls == 1
    assert all(r["profile"]["full_name"] == "Alex Doe" for r in results)


@pytest.mark.anyio
async def test_event_loop_nonblocking_and_cancelled_coroutine_retains_admission_permit(monkeypatch):
    monkeypatch.setattr(settings, "CONTEXT_BUILD_MAX_ADMISSION", 1)
    # Reset per-loop semaphore for clean limit=1 test
    mc_svc._ADMISSION_SEMS.clear()

    started = threading.Event()
    release_worker = threading.Event()
    finished = threading.Event()

    def slow_builder(user_id, expected_version, today_date, session_factory=None):
        started.set()
        release_worker.wait(timeout=2.0)
        finished.set()
        return expected_version, {"profile": {"full_name": "Alex"}, "accountability": {}, "roadmap": {}, "progress": {}, "latest_resume": None, "progress_snapshot": ""}

    monkeypatch.setattr(mc_svc, "build_context_snapshot", slow_builder)
    today_d = context_cache.get_app_today()

    # Start task 1 holding the single admission permit
    t1 = asyncio.create_task(
        mc_svc.run_bounded_context_build(1, 1, today_d, timeout_s=2.0)
    )
    while not started.is_set():
        await asyncio.sleep(0.005)

    # Event loop stays responsive while worker thread blocks!
    t_ping0 = time.monotonic()
    await asyncio.sleep(0.01)
    assert (time.monotonic() - t_ping0) < 0.05

    # Cancel task 1 while worker thread is STILL running
    t1.cancel()
    with pytest.raises(asyncio.CancelledError):
        await t1

    # Permit MUST STILL BE HELD because thread has not finished yet!
    with pytest.raises(asyncio.TimeoutError):
        await mc_svc.run_bounded_context_build(2, 1, today_d, timeout_s=0.05)

    # Now let worker 1 finish -> permit releases -> task 2 succeeds
    release_worker.set()
    while not finished.is_set():
        await asyncio.sleep(0.005)
    await asyncio.sleep(0.02)

    ver, data = await mc_svc.run_bounded_context_build(2, 1, today_d, timeout_s=1.0)
    assert ver == 1 and data["profile"]["full_name"] == "Alex"


@pytest.mark.anyio
async def test_midnight_rollover_invalidates_stale_snapshot_date(monkeypatch):
    _, SessionFactory = _make_sqlite_session_factory()
    uid = _seed_full_user(SessionFactory)

    yesterday = context_cache.get_app_today() - timedelta(days=1)
    context_cache.sync_context_version_monotonic(uid, 1)
    tok = context_cache.try_acquire_context_lock(uid, 1)
    context_cache.fenced_publish_snapshot(
        uid,
        1,
        tok,
        {"version": 1, "snapshot_date": yesterday.isoformat(), "data": {"stale_day": True}},
        yesterday.isoformat(),
    )

    ctx = RequestContext(mode="mentor", total_timeout=5.0, pre_token_timeout=4.0)
    fresh = await mc_svc.get_mentor_context_async(
        uid, expected_version=1, request_context=ctx, session_factory=SessionFactory
    )
    assert "stale_day" not in fresh
    assert fresh["profile"]["full_name"] == "Alex Doe"


def test_write_paths_bump_version_and_enqueue_outbox():
    from app.api import assessments as assessments_api
    from app.api import hub as hub_api
    from app.api import planner as planner_api
    from app.api import profile as profile_api
    from app.api import roadmap as roadmap_api

    _, SessionFactory = _make_sqlite_session_factory()
    uid = _seed_full_user(SessionFactory)
    db = SessionFactory()
    user = db.query(User).filter(User.id == uid).first()
    assert user.mentor_context_version == 1

    # 1. Roadmap milestone update -> bumps to v2
    ms = db.query(RoadmapMilestone).first()
    roadmap_api.update_milestone_status(
        milestone_id=ms.id,
        body=roadmap_api.MilestoneStatusUpdate(status="completed"),
        db=db,
        current_user=user,
    )
    assert user.mentor_context_version == 2

    # 2. Planner add task -> bumps to v3
    plan = db.query(WeeklyPlan).first()
    planner_api.add_task(
        plan_id=plan.id,
        task_in=planner_api.TaskCreate(title="New Task", category="Backend", priority="High", estimated_minutes=30),
        db=db,
        current_user=user,
    )
    assert user.mentor_context_version == 3

    # 3. Assessments PATCH -> bumps to v4
    assessments_api.update_subjects(
        body=assessments_api.SubjectBatchRequest(
            role="Backend Engineer",
            updates=[assessments_api.SubjectBatchItem(skill_key="python", confidence=90)],
        ),
        db=db,
        current_user=user,
    )
    assert user.mentor_context_version == 4

    # 4. Profile PATCH -> bumps to v5
    profile_api.update_profile(
        body=profile_api.ProfileUpdateRequest(bio="Updated bio"),
        db=db,
        current_user=user,
    )
    assert user.mentor_context_version == 5

    # 5. Hub coding progress -> bumps to v6
    hub_api.update_coding_progress(
        problem_id=202,
        body=hub_api.ProgressUpdate(status="solved"),
        db=db,
        current_user=user,
    )
    assert user.mentor_context_version == 6

    outbox_count = db.query(OutboxEvent).filter(OutboxEvent.event_type == ET.MENTOR_CONTEXT_INVALIDATE).count()
    assert outbox_count == 5
    assert context_cache.read_snapshot_atomic(uid)[0] == 6
    db.close()


@pytest.mark.anyio
async def test_get_mentor_context_retries_on_context_version_changed(monkeypatch):
    _, SessionFactory = _make_sqlite_session_factory()
    uid = _seed_full_user(SessionFactory)
    calls = []
    real_builder = build_context_snapshot

    def racing_builder(user_id, expected_version, today_date, session_factory=None):
        calls.append(expected_version)
        if expected_version == 1:
            # Simulate concurrent write committed during build
            d = SessionFactory()
            context_cache.bump_mentor_context_version(d, user_id)
            d.commit()
            d.close()
        return real_builder(user_id, expected_version, today_date, session_factory=SessionFactory)

    monkeypatch.setattr(mc_svc, "build_context_snapshot", racing_builder)
    ctx = RequestContext(mode="mentor", total_timeout=10.0, pre_token_timeout=8.0)
    res = await mc_svc.get_mentor_context_async(
        uid, expected_version=1, request_context=ctx, session_factory=SessionFactory
    )
    assert calls == [1, 2]
    assert res["profile"]["full_name"] == "Alex Doe"
    assert context_cache.read_snapshot_atomic(uid)[0] == 2


def test_redis_lua_eval_dispatch_and_monotonic_fencing(monkeypatch):
    class FakeLuaRedis:
        def __init__(self):
            self.kv = {}

        def set(self, key, val, nx=False, ex=None):
            if nx and key in self.kv:
                return False
            self.kv[key] = val
            return True

        def get(self, key):
            return self.kv.get(key)

        def eval(self, script, numkeys, *args):
            keys = args[:numkeys]
            argv = args[numkeys:]
            if script is context_cache._LUA_READ_SNAPSHOT:
                v = self.kv.get(keys[0])
                if not v:
                    return [None, None]
                return [v, self.kv.get(argv[0] + v)]
            if script is context_cache._LUA_MONOTONIC_SET_VERSION:
                cur = self.kv.get(keys[0])
                inc = int(argv[0])
                if cur is None or inc > int(cur):
                    self.kv[keys[0]] = str(inc)
                return self.kv[keys[0]]
            if script is context_cache._LUA_RELEASE_LOCK:
                if self.kv.get(keys[0]) == argv[0]:
                    del self.kv[keys[0]]
                    return 1
                return 0
            if script is context_cache._LUA_FENCED_PUBLISH:
                if self.kv.get(keys[0]) != argv[0]:
                    return 0
                cur_v = self.kv.get(keys[1])
                if cur_v is not None and int(cur_v) != int(argv[1]):
                    return -1
                if cur_v is None:
                    self.kv[keys[1]] = str(argv[1])
                self.kv[keys[2]] = argv[2]
                del self.kv[keys[0]]
                return 1
            raise AssertionError("Unexpected Lua script")

    fake = FakeLuaRedis()
    monkeypatch.setattr(core_cache, "redis_client", fake)

    today_str = context_cache.get_app_today_str()
    assert context_cache.sync_context_version_monotonic(7, 3) == 3
    assert context_cache.sync_context_version_monotonic(7, 2) == 3

    tok = context_cache.try_acquire_context_lock(7, 3, ttl_seconds=30)
    assert tok is not None
    pub = context_cache.fenced_publish_snapshot(
        7, 3, tok, {"version": 3, "snapshot_date": today_str, "data": {"ok": 1}}, today_str
    )
    assert pub == 1
    ver, env = context_cache.read_snapshot_atomic(7)
    assert ver == 3 and env["data"] == {"ok": 1}
