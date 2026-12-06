import json
import sys
import threading
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import create_engine
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.ext.compiler import compiles
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool


@compiles(JSONB, "sqlite")
def _compile_jsonb_sqlite(type_, compiler, **kw):
    return "JSON"


BACKEND_DIR = Path(__file__).resolve().parent.parent
if str(BACKEND_DIR) not in sys.path:
    sys.path.insert(0, str(BACKEND_DIR))

from app.core import cache as core_cache
from app.core.cache import context_cache
from app.core.config import settings
from app.db.session import Base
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
from app.repositories.mentor_context_repository import extract_raw_context_on_session
from app.workers import event_types as ET
from app.workers import handlers as worker_handlers
from app.workers import outbox as outbox_mod
import main as backend_main


class FakeRedis:
    """Minimal synchronous Redis mock supporting EVAL for Lua scripts used in tests."""

    def __init__(self):
        self.store: dict[str, str] = {}
        self.eval_calls = 0

    def ping(self):
        return True

    def get(self, key: str):
        return self.store.get(key)

    def eval(self, script: str, numkeys: int, *keys_and_args):
        self.eval_calls += 1
        assert numkeys == 1
        key = keys_and_args[0]
        incoming = int(keys_and_args[1])
        cur = self.store.get(key)
        if cur is None or incoming > int(cur):
            self.store[key] = str(incoming)
            return str(incoming)
        return cur


def _make_outbox_db(monkeypatch):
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
    Base.metadata.create_all(bind=engine, tables=tables)
    SessionLocal = sessionmaker(autocommit=False, autoflush=False, bind=engine)
    monkeypatch.setattr(outbox_mod, "SessionLocal", SessionLocal)
    return SessionLocal


def test_outbox_lease_recovery_and_stale_claim_token_fencing(monkeypatch):
    SessionLocal = _make_outbox_db(monkeypatch)
    monkeypatch.setattr(settings, "CACHE_BACKEND", "memory")
    monkeypatch.setattr(core_cache, "redis_client", None)
    monkeypatch.setattr(settings, "OUTBOX_PROCESSING_TIMEOUT_SECONDS", 60)

    db = SessionLocal()
    evt = outbox_mod.enqueue_outbox(
        db,
        ET.MENTOR_CONTEXT_INVALIDATE,
        {"user_id": 11, "version": 2},
        idempotency_key="mentor_ctx:11:v2",
    )
    db.commit()
    evt_id = evt.id
    db.close()

    # Worker A claims at t0 -> attempt_count becomes 1
    t0 = datetime.now(timezone.utc) - timedelta(seconds=120)
    db_a = SessionLocal()
    claimed_a = outbox_mod._claim_pending_events(db_a, 10, t0)
    db_a.close()
    assert len(claimed_a) == 1
    assert claimed_a[0]["attempt_count"] == 1
    token_a = claimed_a[0]["claim_token"]

    # t1 > t0 + 60s -> lease expired; reclaim resets status='pending' WITHOUT incrementing attempt_count
    t1 = datetime.now(timezone.utc)
    db_rec = SessionLocal()
    reclaimed = outbox_mod._reclaim_stale_in_progress(db_rec, t1)
    assert reclaimed == 1
    row_mid = db_rec.query(OutboxEvent).filter(OutboxEvent.id == evt_id).one()
    assert row_mid.status == "pending"
    assert row_mid.attempt_count == 1
    assert row_mid.claim_token is None

    # Worker B reclaims -> new token_b, attempt_count becomes 2
    claimed_b = outbox_mod._claim_pending_events(db_rec, 10, t1)
    db_rec.close()
    assert len(claimed_b) == 1
    assert claimed_b[0]["attempt_count"] == 2
    token_b = claimed_b[0]["claim_token"]
    assert token_b != token_a

    # Stale Worker A tries to mark processed OR failed -> rejected
    db_stale = SessionLocal()
    assert outbox_mod._mark_processed(db_stale, evt_id, token_a, t1) is False
    _, applied_fail = outbox_mod._mark_failed(db_stale, claimed_a[0], "late error", t1)
    assert applied_fail is False
    db_stale.close()

    # Worker B completes -> accepted
    db_b = SessionLocal()
    assert outbox_mod._mark_processed(db_b, evt_id, token_b, t1) is True
    final_row = db_b.query(OutboxEvent).filter(OutboxEvent.id == evt_id).one()
    assert final_row.status == "processed"
    assert final_row.claim_token is None
    assert final_row.attempt_count == 2
    db_b.close()


def test_outbox_strict_redis_unavailability_triggers_backoff_without_rapid_burn(monkeypatch):
    SessionLocal = _make_outbox_db(monkeypatch)
    monkeypatch.setattr(settings, "CACHE_BACKEND", "redis")
    monkeypatch.setattr(settings, "REDIS_URL", "redis://localhost:6379/0")
    monkeypatch.setattr(core_cache, "redis_client", None)
    monkeypatch.setattr(core_cache, "ensure_redis_client", lambda: None)
    monkeypatch.setattr(settings, "OUTBOX_MAX_ATTEMPTS", 4)
    monkeypatch.setattr(settings, "OUTBOX_RETRY_BASE_SECONDS", 30)
    monkeypatch.setattr(settings, "OUTBOX_RETRY_MAX_SECONDS", 300)

    db = SessionLocal()
    evt = outbox_mod.enqueue_outbox(
        db,
        ET.MENTOR_CONTEXT_INVALIDATE,
        {"user_id": 22, "version": 5},
        idempotency_key="mentor_ctx:22:v5",
    )
    db.commit()
    evt_id = evt.id
    db.close()

    # Drain across up to 10 batches: failure schedules next_attempt_at=+30s, so only 1 attempt runs!
    summary = outbox_mod.drain_pending_outbox(max_batches=10, batch_size=10)
    assert summary["claimed"] == 1
    assert summary["processed"] == 0
    assert summary["retried"] == 1

    db_chk = SessionLocal()
    row = db_chk.query(OutboxEvent).filter(OutboxEvent.id == evt_id).one()
    assert row.status == "pending"
    assert row.attempt_count == 1
    assert row.next_attempt_at is not None
    next_at = row.next_attempt_at
    if next_at.tzinfo is None:
        next_at = next_at.replace(tzinfo=timezone.utc)
    assert next_at > datetime.now(timezone.utc) + timedelta(seconds=15)
    assert "Redis" in (row.last_error or "")
    db_chk.close()


def test_outbox_monotonic_redis_drain_and_idempotency(monkeypatch):
    SessionLocal = _make_outbox_db(monkeypatch)
    fake_redis = FakeRedis()
    monkeypatch.setattr(settings, "CACHE_BACKEND", "redis")
    monkeypatch.setattr(settings, "REDIS_URL", "redis://localhost:6379/0")
    monkeypatch.setattr(core_cache, "redis_client", fake_redis)

    db = SessionLocal()
    # Out-of-order higher version first, then lower version
    outbox_mod.enqueue_outbox(
        db, ET.MENTOR_CONTEXT_INVALIDATE, {"user_id": 33, "version": 10}, idempotency_key="mentor_ctx:33:v10"
    )
    outbox_mod.enqueue_outbox(
        db, ET.MENTOR_CONTEXT_INVALIDATE, {"user_id": 33, "version": 7}, idempotency_key="mentor_ctx:33:v7"
    )
    db.commit()
    db.close()

    summary = outbox_mod.drain_pending_outbox(batch_size=1)
    assert summary["batches"] == 2
    assert summary["processed"] == 2
    assert fake_redis.get("mentor:context_version:33") == "10"

    # Re-running drain has nothing left to claim (idempotent)
    summary2 = outbox_mod.drain_pending_outbox()
    assert summary2["claimed"] == 0


def test_outbox_dead_letter_uses_dead_lettered_at_and_batched_cleanup(monkeypatch):
    SessionLocal = _make_outbox_db(monkeypatch)
    monkeypatch.setattr(settings, "OUTBOX_PROCESSED_RETENTION_HOURS", 24)
    monkeypatch.setattr(settings, "OUTBOX_DEAD_LETTER_RETENTION_DAYS", 7)

    now = datetime.now(timezone.utc)
    db = SessionLocal()

    # Old created_at (20d ago), but dead_lettered_at only 1d ago -> MUST BE KEPT
    recent_dl = OutboxEvent(
        event_type=ET.MENTOR_CONTEXT_INVALIDATE,
        payload=json.dumps({"user_id": 1, "version": 1}),
        status="dead_letter",
        attempt_count=5,
        max_attempts=5,
        created_at=now - timedelta(days=20),
        dead_lettered_at=now - timedelta(days=1),
        idempotency_key="dl_recent",
    )
    # Expired dead_lettered_at (8d ago) -> MUST BE DELETED
    old_dl = OutboxEvent(
        event_type=ET.MENTOR_CONTEXT_INVALIDATE,
        payload=json.dumps({"user_id": 1, "version": 2}),
        status="dead_letter",
        attempt_count=5,
        max_attempts=5,
        created_at=now - timedelta(days=10),
        dead_lettered_at=now - timedelta(days=8),
        idempotency_key="dl_old",
    )
    # Recent processed (2h ago) -> MUST BE KEPT
    recent_proc = OutboxEvent(
        event_type=ET.MENTOR_CONTEXT_INVALIDATE,
        payload=json.dumps({"user_id": 1, "version": 3}),
        status="processed",
        processed_at=now - timedelta(hours=2),
        idempotency_key="proc_recent",
    )
    # 5 expired processed rows (25h ago) -> MUST ALL BE DELETED across batches (batch_size=2)
    old_procs = [
        OutboxEvent(
            event_type=ET.MENTOR_CONTEXT_INVALIDATE,
            payload=json.dumps({"user_id": 1, "version": 10 + i}),
            status="processed",
            processed_at=now - timedelta(hours=25 + i),
            idempotency_key=f"proc_old_{i}",
        )
        for i in range(5)
    ]
    # Pending row -> MUST NEVER BE DELETED
    pending_evt = OutboxEvent(
        event_type=ET.MENTOR_CONTEXT_INVALIDATE,
        payload=json.dumps({"user_id": 1, "version": 99}),
        status="pending",
        created_at=now - timedelta(days=30),
        idempotency_key="pending_keep",
    )

    db.add_all([recent_dl, old_dl, recent_proc, pending_evt, *old_procs])
    db.commit()
    db.close()

    res = outbox_mod.cleanup_outbox_events(batch_size=2, max_batches=10, now_utc=now)
    assert res["deleted_processed"] == 5
    assert res["deleted_dead_letter"] == 1

    db_chk = SessionLocal()
    remaining_keys = {r.idempotency_key for r in db_chk.query(OutboxEvent).all()}
    assert remaining_keys == {"dl_recent", "proc_recent", "pending_keep"}
    db_chk.close()


def test_outbox_drain_respects_advisory_lock_and_monotonic_deadline(monkeypatch):
    SessionLocal = _make_outbox_db(monkeypatch)
    monkeypatch.setattr(settings, "CACHE_BACKEND", "memory")
    monkeypatch.setattr(core_cache, "redis_client", None)

    # 1. Concurrency lock active -> skip cleanly
    assert outbox_mod._LOCAL_DRAIN_LOCK.acquire(blocking=False) is True
    try:
        skipped = outbox_mod.drain_pending_outbox()
        assert skipped["skipped_locked"] is True
        assert skipped["claimed"] == 0
    finally:
        outbox_mod._LOCAL_DRAIN_LOCK.release()

    # 2. Slow handler trips monotonic deadline mid-batch -> remaining claims released cleanly
    db = SessionLocal()
    for i in range(3):
        outbox_mod.enqueue_outbox(
            db,
            ET.MENTOR_CONTEXT_INVALIDATE,
            {"user_id": 44, "version": i + 1},
            idempotency_key=f"mentor_ctx:44:v{i+1}",
        )
    db.commit()
    db.close()

    def slow_handler(payload):
        time.sleep(0.08)

    monkeypatch.setitem(worker_handlers.HANDLERS, ET.MENTOR_CONTEXT_INVALIDATE, slow_handler)
    res = outbox_mod.drain_pending_outbox(max_batches=5, max_runtime_seconds=0.04, batch_size=3)
    assert res["processed"] == 1
    assert res["released"] == 2
    assert res["deadline_reached"] is True

    db_chk = SessionLocal()
    pending_left = db_chk.query(OutboxEvent).filter(OutboxEvent.status == "pending").all()
    assert len(pending_left) == 2
    # Released unstarted claims must NOT have burned an attempt
    assert all(p.attempt_count == 0 and p.claim_token is None for p in pending_left)
    db_chk.close()


def test_internal_quiz_restock_fails_closed_without_secret(monkeypatch):
    client = TestClient(backend_main.app)

    monkeypatch.setattr(settings, "INTERNAL_TRIGGER_SECRET", "")
    r_empty = client.post("/api/v1/internal/quiz-restock", headers={"X-Internal-Secret": ""})
    assert r_empty.status_code == 503

    monkeypatch.setattr(settings, "INTERNAL_TRIGGER_SECRET", "super-secret-value")
    r_bad = client.post("/api/v1/internal/quiz-restock", headers={"X-Internal-Secret": "wrong"})
    assert r_bad.status_code == 401


def test_mentor_context_repository_picks_latest_roadmap(monkeypatch):
    SessionLocal = _make_outbox_db(monkeypatch)
    db = SessionLocal()
    user = User(
        email="repo@example.com",
        full_name="Morgan",
        target_role="Backend Engineer",
        mentor_context_version=1,
    )
    db.add(user)
    db.flush()
    db.add(Profile(user_id=user.id, full_name="Morgan"))

    old_rm = RoleRoadmap(
        user_id=user.id,
        role="Legacy Role",
        created_at=datetime(2025, 1, 1, tzinfo=timezone.utc),
    )
    new_rm = RoleRoadmap(
        user_id=user.id,
        role="Backend Engineer",
        created_at=datetime(2026, 6, 1, tzinfo=timezone.utc),
    )
    db.add_all([old_rm, new_rm])
    db.flush()
    db.add(RoadmapMilestone(roadmap_id=old_rm.id, title="Old MS", category="DSA", priority_order=0, status="pending"))
    db.add(RoadmapMilestone(roadmap_id=new_rm.id, title="New Active MS", category="Projects", priority_order=0, status="in_progress"))
    db.commit()

    raw = extract_raw_context_on_session(db, user, datetime(2026, 12, 6, tzinfo=timezone.utc).date())
    assert raw["roadmap"]["role"] == "Backend Engineer"
    assert raw["roadmap"]["milestones"][0]["title"] == "New Active MS"
    db.close()
