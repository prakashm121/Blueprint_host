import sys
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import AsyncMock, patch

import pytest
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

from app.ai.health_registry import ModelHealthRegistry
from app.ai.router import ModelRouter
from app.api.planner import PlanCreate, create_plan
from app.core.config import settings
from app.db.session import Base
from app.models.assessment import Skill, UserSkillAssessment
from app.models.dashboard_stats import DashboardStatistics
from app.models.planner import PlannerTask, WeeklyPlan
from app.models.profile import Profile
from app.models.resume import ResumeAnalysis
from app.models.roadmap import RoadmapMilestone, RoleRoadmap
from app.models.user import User
from app.prompts.roadmap.roadmap_prompts import build_weekly_prompt
from app.services.context_builder import build_weekly_plan_context
from app.services.mentor.context_snapshot import assemble_mentor_context_dict
from app.services.roadmap.schemas import WeeklyPlanOutput, WeeklyTask
from app.services.roadmap.service import generate_weekly_tasks_async


def _make_session():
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
        ResumeAnalysis.__table__,
    ]
    Base.metadata.create_all(bind=engine, tables=tables)
    SessionLocal = sessionmaker(autocommit=False, autoflush=False, bind=engine)
    return SessionLocal()


def test_weekly_context_prioritizes_in_progress_milestones_and_latest_roadmap():
    db = _make_session()
    user = User(
        email="planner@example.com",
        full_name="Sam",
        target_role="Backend Engineer",
        mentor_context_version=1,
    )
    db.add(user)
    db.flush()
    db.add(Profile(user_id=user.id, full_name="Sam"))

    old_roadmap = RoleRoadmap(
        user_id=user.id,
        role="Old Role",
        created_at=datetime(2025, 1, 1, tzinfo=timezone.utc),
    )
    new_roadmap = RoleRoadmap(
        user_id=user.id,
        role="Backend Engineer",
        created_at=datetime(2026, 1, 1, tzinfo=timezone.utc),
    )
    db.add_all([old_roadmap, new_roadmap])
    db.flush()

    db.add(
        RoadmapMilestone(
            roadmap_id=old_roadmap.id,
            title="Stale Old Milestone",
            category="DSA",
            priority_order=0,
            status="in_progress",
        )
    )

    # 6 pending milestones with lower priority_order than the in_progress milestone
    for i in range(6):
        db.add(
            RoadmapMilestone(
                roadmap_id=new_roadmap.id,
                title=f"Pending Milestone {i}",
                description=f"- Pending step {i}",
                category="DSA",
                priority_order=i,
                status="pending",
            )
        )

    db.add(
        RoadmapMilestone(
            roadmap_id=new_roadmap.id,
            title="Build Distributed Rate Limiter",
            description="- Design token bucket\n- Implement Redis Lua script",
            category="Projects",
            priority_order=10,
            status="in_progress",
        )
    )
    db.commit()

    ctx = build_weekly_plan_context(db, user)

    assert len(ctx["in_progress_milestones"]) == 1
    assert ctx["in_progress_milestones"][0]["title"] == "Build Distributed Rate Limiter"
    assert ctx["in_progress_milestones"][0]["status"] == "in_progress"
    assert "token bucket" in ctx["in_progress_milestones"][0]["description"]

    # First item in next_roadmap_milestones must be the in_progress milestone, followed by earliest pending
    assert ctx["next_roadmap_milestones"][0]["title"] == "Build Distributed Rate Limiter"
    assert ctx["next_roadmap_milestones"][1]["title"] == "Pending Milestone 0"
    titles = [m["title"] for m in ctx["next_roadmap_milestones"]]
    assert "Stale Old Milestone" not in titles


def test_build_weekly_prompt_highlights_in_progress_and_avoids_raw_bugs():
    ctx = {
        "profile": {
            "target_role": "Backend Engineer",
            "preparation_status": "active",
            "months_to_graduation": 6,
            "target_companies": ["Stripe"],
        },
        "progress": {"readiness_score": 55, "dsa_solved": 20},
        "weak_areas": ["Operating Systems"],
        "completed_task_titles": ["Implement binary search"],
        "in_progress_milestones": [
            {
                "title": "Async FastAPI Microservice",
                "category": "Projects",
                "status": "in_progress",
                "description": "- Add SQLAlchemy async pool\n- Write integration tests",
            }
        ],
        "next_roadmap_milestones": [
            {
                "title": "Async FastAPI Microservice",
                "category": "Projects",
                "status": "in_progress",
                "description": "- Add SQLAlchemy async pool\n- Write integration tests",
            },
            {
                "title": "Graph Algorithms",
                "category": "DSA",
                "status": "pending",
                "description": "- BFS and DFS practice",
            },
        ],
        "latest_resume": {"improvements": ["Quantify backend latency wins"]},
    }

    prompt = build_weekly_prompt(ctx, ["Finish Redis Caching Lab"], 5)

    assert "In-Progress Roadmap Milestones (HIGHEST PRIORITY):" in prompt
    assert "Async FastAPI Microservice [Projects]" in prompt
    assert "Add SQLAlchemy async pool" in prompt
    assert "Finish Redis Caching Lab" in prompt
    assert "Implement binary search" in prompt
    assert "[] hours" not in prompt
    assert "{'profile':" not in prompt


@pytest.mark.anyio
async def test_generate_weekly_tasks_async_uses_schema_and_limits_count():
    fake_output = WeeklyPlanOutput(
        tasks=[
            WeeklyTask(
                title="Write integration tests for Async FastAPI Microservice",
                category="Projects",
                priority="High",
                estimated_minutes=90,
            ),
            WeeklyTask(
                title="Practice OS deadlock scenarios",
                category="Subjects",
                priority="Medium",
                estimated_minutes=60,
            ),
            WeeklyTask(
                title="Extra task beyond count",
                category="DSA",
                priority="Low",
                estimated_minutes=45,
            ),
        ]
    )

    with patch("app.services.roadmap.service.ai_gateway.generate", new_callable=AsyncMock) as mock_gen:
        mock_gen.return_value = fake_output
        tasks = await generate_weekly_tasks_async(
            {
                "profile": {"target_role": "Backend Engineer"},
                "in_progress_milestones": [{"title": "Async FastAPI Microservice", "category": "Projects", "status": "in_progress"}],
                "next_roadmap_milestones": [],
            },
            ["Carried task"],
            2,
        )

    assert len(tasks) == 2
    assert tasks[0].title == "Write integration tests for Async FastAPI Microservice"
    assert tasks[0].estimated_minutes == 90
    assert mock_gen.call_args.kwargs["task"] == "weekly_planner"
    assert mock_gen.call_args.kwargs["schema"] is WeeklyPlanOutput


@pytest.mark.anyio
async def test_create_plan_passes_carry_over_and_in_progress_milestone(monkeypatch):
    db = _make_session()
    user = User(
        email="createplan@example.com",
        full_name="Taylor",
        target_role="Backend Engineer",
        mentor_context_version=1,
    )
    db.add(user)
    db.flush()
    db.add(Profile(user_id=user.id, full_name="Taylor"))

    roadmap = RoleRoadmap(user_id=user.id, role="Backend Engineer")
    db.add(roadmap)
    db.flush()
    db.add(
        RoadmapMilestone(
            roadmap_id=roadmap.id,
            title="Master PostgreSQL Indexing",
            description="- B-Tree vs GIN\n- EXPLAIN ANALYZE lab",
            category="Subjects",
            priority_order=1,
            status="in_progress",
        )
    )

    old_plan = WeeklyPlan(
        user_id=user.id,
        title="Week 1",
        week_number=1,
        start_date=date.today() - timedelta(days=7),
        end_date=date.today() - timedelta(days=1),
        status="active",
    )
    db.add(old_plan)
    db.flush()
    db.add(
        PlannerTask(
            weekly_plan_id=old_plan.id,
            title="Unfinished DSA Tree Problem",
            category="DSA",
            priority="High",
            status="Pending",
            estimated_minutes=60,
        )
    )
    db.commit()

    captured = {}

    async def fake_generate(ctx, carry_over_titles, new_count):
        captured["ctx"] = ctx
        captured["carry_over_titles"] = carry_over_titles
        captured["new_count"] = new_count
        return [
            WeeklyTask(
                title=f"EXPLAIN ANALYZE lab #{i}",
                category="Subjects",
                priority="High",
                estimated_minutes=60,
            )
            for i in range(new_count)
        ]

    monkeypatch.setattr("app.api.planner.enforce_daily", lambda *args, **kwargs: None)
    monkeypatch.setattr("app.api.planner._invalidate_planner_cache", lambda *args, **kwargs: None)
    monkeypatch.setattr("app.api.planner.bump_mentor_context_version", lambda *args, **kwargs: 2)
    monkeypatch.setattr("app.api.planner.generate_weekly_tasks_async", fake_generate)

    plan = await create_plan(PlanCreate(title=""), db=db, current_user=user)

    assert captured["carry_over_titles"] == ["Unfinished DSA Tree Problem"]
    assert captured["new_count"] == 6
    assert captured["ctx"]["in_progress_milestones"][0]["title"] == "Master PostgreSQL Indexing"
    assert len(plan.tasks) == 7
    assert any(t.title == "EXPLAIN ANALYZE lab #0" and t.priority == "High" and t.estimated_minutes == 60 for t in plan.tasks)


def test_router_uses_roadmap_pool_for_weekly_and_daily_planner():
    router = ModelRouter(ModelHealthRegistry())
    assert router.get_candidate_pool("weekly_planner") == list(settings.GEMINI_ROADMAP_MODELS)
    assert router.get_candidate_pool("daily_breakdown") == list(settings.GEMINI_ROADMAP_MODELS)


def test_mentor_snapshot_prefers_in_progress_milestone_for_next_milestone():
    raw = {
        "target_role": "Backend Engineer",
        "target_companies": [],
        "full_name": "Alex",
        "all_assessments_any_role": [],
        "solve_dates": [],
        "active_plan": None,
        "stats": {},
        "roadmap": {
            "role": "Backend Engineer",
            "milestones": [
                {"title": "Pending Early", "category": "DSA", "priority_order": 0, "status": "pending"},
                {"title": "Active Current", "category": "Projects", "priority_order": 2, "status": "in_progress"},
            ],
        },
    }
    snap = assemble_mentor_context_dict(raw, date(2026, 12, 5))
    assert snap["roadmap"]["next_milestone"]["title"] == "Active Current"
