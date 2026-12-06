"""
mentor_context_repository.py — Single-pass, REPEATABLE READ DB snapshot fetcher.

Opens and closes its own short-lived SessionLocal inside the bounded worker
thread, validates expected_version inside the snapshot transaction, and returns
plain serialized Python data (never live ORM objects).
"""
import json
from datetime import date, datetime, timedelta, timezone
from typing import Any, Callable, Optional
from zoneinfo import ZoneInfo

from sqlalchemy import text
from sqlalchemy.orm import Session, joinedload, selectinload

from app.core.config import settings
from app.db.session import SessionLocal
from app.models.assessment import Skill, UserSkillAssessment
from app.models.dashboard_stats import DashboardStatistics
from app.models.hub_progress import UserCodingProgress
from app.models.mentor import MentorConversation
from app.models.planner import WeeklyPlan
from app.models.resume import ResumeAnalysis
from app.models.roadmap import RoleRoadmap
from app.models.user import User
from app.services.mentor.context_snapshot import assemble_mentor_context_dict


class ContextVersionChanged(Exception):
    """Raised when DB mentor_context_version does not match expected_version."""

    def __init__(self, expected_version: int, actual_version: int):
        super().__init__(f"Context version changed: expected={expected_version}, actual={actual_version}")
        self.expected_version = expected_version
        self.actual_version = actual_version


def _to_app_date(dt: Optional[datetime], tz_name: str) -> Optional[date]:
    if dt is None:
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    try:
        tz = ZoneInfo(tz_name)
    except Exception:
        tz = timezone.utc
    return dt.astimezone(tz).date()


def extract_raw_context_on_session(
    db: Session,
    user: User,
    today_date: date,
) -> dict[str, Any]:
    """
    Execute deduplicated single-pass queries on `db` and return plain Python
    dicts/lists. No table is queried twice for the same user context build.
    """
    profile = user.profile
    tz_name = getattr(user, "timezone", None) or settings.APP_CALENDAR_TIMEZONE

    stats = (
        db.query(DashboardStatistics)
        .filter(DashboardStatistics.user_id == user.id)
        .first()
    )

    active_plan = (
        db.query(WeeklyPlan)
        .options(selectinload(WeeklyPlan.tasks))
        .filter(WeeklyPlan.user_id == user.id, WeeklyPlan.status == "active")
        .first()
    )

    roadmap = (
        db.query(RoleRoadmap)
        .options(selectinload(RoleRoadmap.milestones))
        .filter(RoleRoadmap.user_id == user.id)
        .order_by(RoleRoadmap.created_at.desc())
        .first()
    )

    # Single query for all user skill assessments + skill_key (serves both
    # role-filtered skill profile/weak/strong areas and cross-role momentum).
    assessment_rows = (
        db.query(
            UserSkillAssessment.role,
            UserSkillAssessment.self_rated_confidence,
            Skill.skill_key,
        )
        .join(Skill, UserSkillAssessment.skill_id == Skill.id)
        .filter(UserSkillAssessment.user_id == user.id)
        .all()
    )

    solve_dates_rows = (
        db.query(UserCodingProgress.created_at)
        .filter(
            UserCodingProgress.user_id == user.id,
            UserCodingProgress.status == "solved",
        )
        .order_by(UserCodingProgress.created_at.desc())
        .limit(120)
        .all()
    )

    resume = (
        db.query(ResumeAnalysis)
        .filter(ResumeAnalysis.user_id == user.id)
        .order_by(ResumeAnalysis.created_at.desc())
        .first()
    )

    cutoff = datetime.combine(
        today_date - timedelta(days=14), datetime.min.time(), tzinfo=timezone.utc
    )
    recent_convos = (
        db.query(MentorConversation.active_topic)
        .filter(
            MentorConversation.user_id == user.id,
            MentorConversation.agent_mode == "teacher",
            MentorConversation.active_topic.isnot(None),
            MentorConversation.updated_at >= cutoff,
        )
        .distinct()
        .limit(4)
        .all()
    )

    target_companies: list[str] = []
    if user.target_companies:
        try:
            target_companies = json.loads(user.target_companies)
        except json.JSONDecodeError:
            target_companies = []

    resume_context = None
    if resume and resume.feedback:
        resume_context = {
            "ats_score": float(resume.ats_score) if resume.ats_score else None,
            "summary": resume.feedback.get("summary"),
            "strengths": resume.feedback.get("strengths", []),
            "improvements": resume.feedback.get("improvements", []),
        }

    plain_plan = None
    if active_plan is not None:
        plain_plan = {
            "title": active_plan.title,
            "tasks": [
                {
                    "title": t.title,
                    "status": t.status,
                    "due_date": _to_app_date(t.due_date, tz_name),
                }
                for t in (active_plan.tasks or [])
            ],
        }

    plain_roadmap = None
    if roadmap is not None:
        plain_roadmap = {
            "role": roadmap.role,
            "milestones": [
                {
                    "title": m.title,
                    "category": m.category,
                    "status": m.status,
                    "priority_order": int(m.priority_order or 0),
                    "created_date": _to_app_date(m.created_at, tz_name),
                }
                for m in (roadmap.milestones or [])
            ],
        }

    return {
        "full_name": profile.full_name if profile else user.full_name,
        "target_role": user.target_role or "Software Engineer",
        "target_companies": target_companies,
        "stats": {
            "readiness_score": float(stats.readiness_score or 0) if stats else 0.0,
            "dsa_solved": int(stats.dsa_solved or 0) if stats else 0,
        },
        "active_plan": plain_plan,
        "roadmap": plain_roadmap,
        "all_assessments_any_role": [
            {
                "role": row.role,
                "confidence": int(row.self_rated_confidence),
                "skill_key": row.skill_key,
            }
            for row in assessment_rows
        ],
        "solve_dates": [_to_app_date(r[0], tz_name) for r in solve_dates_rows if r[0] is not None],
        "latest_resume": resume_context,
        "recent_teacher_topics": [r[0] for r in recent_convos if r[0]],
    }


def fetch_authoritative_db_version(
    user_id: int,
    session_factory: Optional[Callable[[], Session]] = None,
) -> int:
    factory = session_factory or SessionLocal
    db = factory()
    try:
        if db.bind and db.bind.dialect.name == "postgresql":
            db.execute(
                text(f"SET LOCAL statement_timeout = {int(settings.CONTEXT_BUILD_DB_STATEMENT_TIMEOUT_MS)}")
            )
        ver = db.query(User.mentor_context_version).filter(User.id == user_id).scalar()
        if ver is None:
            raise ValueError(f"User {user_id} not found")
        return int(ver)
    finally:
        db.close()


def build_context_snapshot(
    user_id: int,
    expected_version: int,
    today_date: date,
    session_factory: Optional[Callable[[], Session]] = None,
) -> tuple[int, dict[str, Any]]:
    """
    Build a consistent Mentor context snapshot inside a REPEATABLE READ transaction.
    Validates expected_version before returning plain serialized data.
    """
    factory = session_factory or SessionLocal
    db = factory()
    try:
        if db.bind and db.bind.dialect.name == "postgresql":
            db.connection(execution_options={"isolation_level": "REPEATABLE READ"})
            db.execute(
                text(f"SET LOCAL statement_timeout = {int(settings.CONTEXT_BUILD_DB_STATEMENT_TIMEOUT_MS)}")
            )

        user = (
            db.query(User)
            .options(joinedload(User.profile))
            .filter(User.id == user_id)
            .first()
        )
        if user is None:
            raise ValueError(f"User {user_id} not found")

        db_version = int(getattr(user, "mentor_context_version", 1) or 1)
        if db_version != int(expected_version):
            raise ContextVersionChanged(int(expected_version), db_version)

        raw = extract_raw_context_on_session(db, user, today_date)

        # Optimistic re-check at end of read transaction (important for non-REPEATABLE READ dialects).
        recheck_ver = db.query(User.mentor_context_version).filter(User.id == user_id).scalar()
        if recheck_ver is not None and int(recheck_ver) != int(expected_version):
            raise ContextVersionChanged(int(expected_version), int(recheck_ver))

        ctx = assemble_mentor_context_dict(raw, today_date)
        return db_version, ctx
    finally:
        db.close()
