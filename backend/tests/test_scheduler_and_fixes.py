import json
import sys
from datetime import date, datetime, timedelta, timezone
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

from app.api.deps import get_current_user
from app.core import cache as core_cache
from app.core.config import settings
from app.db.session import Base, get_db
from app.models.hub import QuizQuestion
from app.models.hub_progress import UserQuizQuestionAttempt, UserQuizSession
from app.models.notification import Notification
from app.models.outbox_event import OutboxEvent
from app.models.planner import PlannerTask, WeeklyPlan
from app.models.user import User
from app.workers import scheduler_jobs
import main as backend_main


def _make_session_factory():
    engine = create_engine(
        "sqlite:///:memory:",
        connect_args={"check_same_thread": False},
        poolclass=StaticPool,
    )
    tables = [
        User.__table__,
        WeeklyPlan.__table__,
        PlannerTask.__table__,
        Notification.__table__,
        QuizQuestion.__table__,
        UserQuizSession.__table__,
        UserQuizQuestionAttempt.__table__,
        OutboxEvent.__table__,
    ]
    Base.metadata.create_all(bind=engine, tables=tables)
    return sessionmaker(autocommit=False, autoflush=False, bind=engine)


def test_scan_due_planner_tasks_joins_weekly_plan_and_notifies(monkeypatch):
    SessionLocal = _make_session_factory()
    monkeypatch.setattr(scheduler_jobs, "SessionLocal", SessionLocal)

    db = SessionLocal()
    user = User(email="sched@example.com", full_name="Sched User", mentor_context_version=1)
    db.add(user)
    db.flush()

    plan = WeeklyPlan(
        user_id=user.id,
        title="Week 1",
        week_number=1,
        start_date=date.today() - timedelta(days=7),
        end_date=date.today() - timedelta(days=1),
        status="active",
    )
    db.add(plan)
    db.flush()

    overdue_task = PlannerTask(
        weekly_plan_id=plan.id,
        title="Finish Graph Shortest Path",
        status="Pending",
        reminder_sent=False,
        due_date=datetime.now(timezone.utc) - timedelta(days=2),
    )
    future_task = PlannerTask(
        weekly_plan_id=plan.id,
        title="Future Task",
        status="Pending",
        reminder_sent=False,
        due_date=datetime.now(timezone.utc) + timedelta(days=3),
    )
    db.add_all([overdue_task, future_task])
    db.commit()
    user_id = user.id
    overdue_id = overdue_task.id
    db.close()

    sent = scheduler_jobs.scan_due_planner_tasks()
    assert sent == 1

    # Idempotent second pass sends 0
    assert scheduler_jobs.scan_due_planner_tasks() == 0

    db_chk = SessionLocal()
    notifs = db_chk.query(Notification).filter(Notification.user_id == user_id).all()
    assert len(notifs) == 1
    assert "Finish Graph Shortest Path" in notifs[0].body
    assert db_chk.query(PlannerTask).filter(PlannerTask.id == overdue_id).one().reminder_sent is True
    db_chk.close()


def test_submit_quiz_attempt_rejects_duplicate_quiz_ids_and_scores_valid(monkeypatch):
    SessionLocal = _make_session_factory()
    monkeypatch.setattr(settings, "CACHE_BACKEND", "memory")
    monkeypatch.setattr(core_cache, "redis_client", None)

    db = SessionLocal()
    user = User(email="quizuser@example.com", full_name="Quiz User", mentor_context_version=1)
    db.add(user)
    db.flush()
    q1 = QuizQuestion(
        section="Backend",
        topic="FastAPI",
        difficulty="Medium",
        question="What does Depends() do?",
        option_a="Dependency injection",
        option_b="ORM query",
        option_c="CSS loader",
        option_d="None",
        correct_ans="A",
    )
    db.add(q1)
    db.commit()
    q1_id = q1.id
    user_id = user.id
    db.close()

    def _override_db():
        s = SessionLocal()
        try:
            yield s
        finally:
            s.close()

    def _override_user():
        return User(id=user_id, email="quizuser@example.com", full_name="Quiz User")

    backend_main.app.dependency_overrides[get_db] = _override_db
    backend_main.app.dependency_overrides[get_current_user] = _override_user

    try:
        client = TestClient(backend_main.app)
        dup_resp = client.post(
            "/api/v1/hub/quiz/attempt",
            json={
                "answers": [
                    {"quiz_id": q1_id, "selected_option": "A"},
                    {"quiz_id": q1_id, "selected_option": "A"},
                ]
            },
        )
        assert dup_resp.status_code == 422
        assert "Duplicate quiz_id" in dup_resp.json()["detail"]

        ok_resp = client.post(
            "/api/v1/hub/quiz/attempt",
            json={"answers": [{"quiz_id": q1_id, "selected_option": "A"}]},
        )
        assert ok_resp.status_code == 200
        assert ok_resp.json()["correct"] == 1
        assert ok_resp.json()["score_pct"] == 100.0
    finally:
        backend_main.app.dependency_overrides.pop(get_db, None)
        backend_main.app.dependency_overrides.pop(get_current_user, None)


def test_ai_init_has_no_utf8_bom():
    raw = (BACKEND_DIR / "app" / "ai" / "__init__.py").read_bytes()
    assert not raw.startswith(b"\xef\xbb\xbf")
