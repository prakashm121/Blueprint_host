"""
context_builder.py — Builds context dicts passed to AI prompts and planner endpoints.
"""
import json
import hashlib
from datetime import date, datetime, timedelta, timezone
from sqlalchemy import case, func
from sqlalchemy.orm import Session

from app.models.user import User
from app.models.dashboard_stats import DashboardStatistics
from app.models.assessment import UserSkillAssessment, Skill
from app.models.planner import WeeklyPlan, PlannerTask
from app.models.roadmap import RoleRoadmap, RoadmapMilestone
from app.models.resume import ResumeAnalysis
from app.core.cache import get_cache, set_cache
from app.core.role_skills import (
    ROLE_ASSESSMENT_SKILLS,
    get_key_to_label,
    get_skills_in_category,
)


def _decode_companies(user: User) -> list[str]:
    """Parse the JSON-encoded target_companies field safely."""
    try:
        return json.loads(user.target_companies) if user.target_companies else []
    except json.JSONDecodeError:
        return []


# ---------------------------------------------------------------------------
# Weekly plan generation context
# Used by: planner.py (create_plan) and initial_plan_service.py
# ---------------------------------------------------------------------------

def build_weekly_plan_context(db: Session, user: User) -> dict:
    """
    Returns everything the AI needs to generate a personalized weekly plan.
    Fetches from the caller's existing DB session — no extra connections opened.
    """
    profile = user.profile

    stats = (
        db.query(DashboardStatistics)
        .filter(DashboardStatistics.user_id == user.id)
        .first()
    )

    role = user.target_role or "Software Engineer"
    key_to_label = get_key_to_label(role)

    from app.models.assessment import Skill
    assessments = (
        db.query(Skill.skill_key, UserSkillAssessment.self_rated_confidence)
        .join(UserSkillAssessment, UserSkillAssessment.skill_id == Skill.id)
        .filter(
            UserSkillAssessment.user_id == user.id,
            UserSkillAssessment.role == role,
        )
        .all()
    )
    weak_areas = [
        key_to_label.get(a[0], a[0].replace("_", " ").title())
        for a in assessments if a[1] < 50
    ]

    # Last 20 completed/archived tasks so AI won't repeat them.
    # "Archived" tasks are ones the user deleted from the dashboard after completing them.
    from app.models.planner import WeeklyPlan
    completed_tasks = (
        db.query(PlannerTask)
        .join(WeeklyPlan, WeeklyPlan.id == PlannerTask.weekly_plan_id)
        .filter(
            WeeklyPlan.user_id == user.id,
            PlannerTask.status.in_(["Completed", "Archived"])
        )
        .order_by(PlannerTask.due_date.desc())
        .limit(20)
        .all()
    )

    roadmap = (
        db.query(RoleRoadmap)
        .filter(RoleRoadmap.user_id == user.id)
        .order_by(RoleRoadmap.created_at.desc())
        .first()
    )
    active_milestones = []
    if roadmap:
        active_milestones = (
            db.query(RoadmapMilestone)
            .filter(
                RoadmapMilestone.roadmap_id == roadmap.id,
                RoadmapMilestone.status.in_(["in_progress", "pending"]),
            )
            .order_by(
                case((RoadmapMilestone.status == "in_progress", 0), else_=1),
                RoadmapMilestone.priority_order.asc(),
            )
            .limit(5)
            .all()
        )

    grad_year = getattr(profile, "graduation_year", None)
    months_to_graduation = None
    if grad_year and str(grad_year).isdigit():
        target_date = date(int(grad_year), 6, 1) # Assume June graduation
        months_to_graduation = max(0, (target_date.year - date.today().year) * 12 + target_date.month - date.today().month)

    resume = (
        db.query(ResumeAnalysis)
        .filter(ResumeAnalysis.user_id == user.id)
        .order_by(ResumeAnalysis.created_at.desc())
        .first()
    )
    resume_context = None
    if resume and resume.feedback:
        resume_context = {
            "ats_score": float(resume.ats_score) if resume.ats_score else None,
            "summary": resume.feedback.get("summary"),
            "strengths": resume.feedback.get("strengths", []),
            "improvements": resume.feedback.get("improvements", []),
        }

    milestone_dicts = [
        {
            "title": m.title,
            "category": m.category,
            "status": m.status,
            "description": m.description,
        }
        for m in active_milestones
    ]

    return {
        "profile": {
            "full_name": profile.full_name if profile else user.full_name,
            "college": getattr(profile, "college_name", None) or "Unknown",
            "specialization": getattr(profile, "specialization", None) or "Unknown",
            "graduation_year": grad_year or "Unknown",
            "target_role": user.target_role or "Software Engineer",
            "target_companies": _decode_companies(user),
            "months_to_graduation": months_to_graduation,
            "preparation_status": getattr(user, "preparation_status", "early"),
        },
        "progress": {
            "readiness_score": float(stats.readiness_score or 0) if stats else 0,
            "planner_completion": float(stats.planner_completion or 0) if stats else 0,
            "dsa_solved": int(stats.dsa_solved or 0) if stats else 0,
        },
        "weak_areas": weak_areas,
        "completed_task_titles": [t.title for t in completed_tasks],
        "in_progress_milestones": [
            m for m in milestone_dicts if m["status"] == "in_progress"
        ],
        "next_roadmap_milestones": milestone_dicts,
        "latest_resume": resume_context,
    }


def build_daily_planner_context(
    db: Session,
    user: User,
    available_minutes: int,
    custom_tasks: list,
) -> dict:
    today = date.today()
    # Compare using UTC-aware noon of today — avoids timezone edge cases where
    # tasks stored at midnight UTC look like they're in the future on UTC+5:30.
    today_utc_end = datetime.combine(today, datetime.max.time(), tzinfo=timezone.utc)

    active_plan = (
        db.query(WeeklyPlan)
        .filter(WeeklyPlan.user_id == user.id, WeeklyPlan.status == "active")
        .first()
    )

    all_pending = []
    if active_plan:
        all_pending = (
            db.query(PlannerTask)
            .filter(
                PlannerTask.weekly_plan_id == active_plan.id,
                PlannerTask.status == "Pending",
            )
            .order_by(PlannerTask.display_order)
            .all()
        )

    # Include tasks due today OR overdue (due_date <= end of today UTC)
    # A task with no due_date is always included.
    todays_tasks = [
        t for t in all_pending
        if t.due_date is None or t.due_date <= today_utc_end
    ]

    # Fallback: if nothing is due yet, show today's task by display_order position.
    # Use the weekday index (0=Mon…6=Sun) to pick the right task for today.
    if not todays_tasks and all_pending:
        weekday = today.weekday()  # 0=Monday, 4=Friday
        idx = min(weekday, len(all_pending) - 1)
        todays_tasks = [all_pending[idx]]

    # Recent completion rate over the last 7 days
    week_ago_dt = datetime.combine(today - timedelta(days=7), datetime.min.time(), tzinfo=timezone.utc)
    from app.models.planner import WeeklyPlan as _WP
    recent_tasks = (
        db.query(PlannerTask)
        .join(_WP, _WP.id == PlannerTask.weekly_plan_id)
        .filter(
            _WP.user_id == user.id,
            PlannerTask.due_date >= week_ago_dt,
        )
        .all()
    )
    total_recent = len(recent_tasks)
    done_recent = sum(1 for t in recent_tasks if t.status == "Completed")
    completion_pct = round((done_recent / total_recent * 100), 1) if total_recent else 0

    return {
        "available_minutes": available_minutes,
        "todays_pending_tasks": [
            {
                "id": t.id,
                "title": t.title,
                "category": t.category,
                "priority": t.priority,
                "estimated_minutes": t.estimated_minutes or 45,
            }
            for t in todays_tasks
        ],
        "custom_tasks": custom_tasks,
        "recent_completion_rate": completion_pct,
        "target_role": user.target_role or "Software Engineer",
    }


# ---------------------------------------------------------------------------
# Teacher context
# ---------------------------------------------------------------------------

def build_teacher_context(
    db: Session,
    user: User,
    topic: str | None,
    seed_context: dict | None = None,
) -> dict:
    """Fetches context for a teaching session (direct PK lookup for Hub items, cached fast-path otherwise)."""
    from app.models.hub import InterviewQuestion, DSAProblem

    seed = seed_context if isinstance(seed_context, dict) else {}
    hub_source = seed.get("source")
    hub_item: dict | None = None

    item_type = seed.get("item_type")
    item_id = seed.get("item_id")
    if item_type == "interview" and item_id is not None:
        try:
            iq = db.query(InterviewQuestion).filter(InterviewQuestion.id == int(item_id)).first()
            if iq:
                hub_item = {
                    "type": "interview",
                    "id": iq.id,
                    "title": iq.title,
                    "body": (iq.body or "")[:1200],
                    "category": iq.category,
                    "skill": iq.skill,
                    "difficulty": iq.difficulty,
                }
                topic = iq.skill or iq.category or seed.get("skill") or seed.get("category") or topic
        except (TypeError, ValueError):
            pass
    elif item_type == "dsa" and item_id is not None:
        try:
            dp = db.query(DSAProblem).filter(DSAProblem.id == int(item_id)).first()
            if dp:
                dp_topics = list(dp.topic_tags or [])[:5]
                hub_item = {
                    "type": "dsa",
                    "id": dp.id,
                    "frontend_id": dp.frontend_id,
                    "title": dp.title,
                    "difficulty": dp.difficulty,
                    "topics": dp_topics,
                    "content": (dp.content or "")[:1200],
                }
                topic = (dp_topics[0] if dp_topics else None) or seed.get("topic") or topic or "DSA"
        except (TypeError, ValueError):
            pass
    elif seed.get("skill") or seed.get("topic"):
        topic = seed.get("skill") or seed.get("topic") or topic

    topic = (topic or "General").strip()
    topic_hash = hashlib.md5(topic.lower().encode()).hexdigest()

    interview_qs: list[dict] = []
    if hub_item is not None:
        interview_qs = []
    elif len(topic) <= 50:
        q_cache_key = f"teacher:questions:{topic_hash}"
        cached_qs = get_cache(q_cache_key)
        if cached_qs is not None:
            interview_qs = cached_qs
        else:
            topic_lower_q = topic.lower()
            iq_rows = (
                db.query(InterviewQuestion.title, InterviewQuestion.body, InterviewQuestion.difficulty)
                .filter(func.lower(InterviewQuestion.skill) == topic_lower_q)
                .order_by(InterviewQuestion.difficulty.asc())
                .limit(3)
                .all()
            )
            if not iq_rows:
                iq_rows = (
                    db.query(InterviewQuestion.title, InterviewQuestion.body, InterviewQuestion.difficulty)
                    .filter(InterviewQuestion.skill.ilike(f"{topic}%"))
                    .order_by(InterviewQuestion.difficulty.asc())
                    .limit(3)
                    .all()
                )
            interview_qs = [
                {"title": r.title, "body": r.body, "difficulty": r.difficulty}
                for r in iq_rows
            ]
            set_cache(q_cache_key, interview_qs, 43200)  # 12 hr (caches empty hits too)

    role = user.target_role or "Software Engineer"

    # Find exact skill key and category from taxonomy (more reliable than ilike fuzzy match)
    topic_lower = topic.lower().strip()
    matched_key: str | None = None
    matched_category: str | None = seed.get("category") if isinstance(seed.get("category"), str) else None
    for category_name, skills in ROLE_ASSESSMENT_SKILLS.get(role, {}).items():
        for s in skills:
            if s["label"].lower() == topic_lower or s["key"] == topic_lower.replace(" ", "_"):
                matched_key = s["key"]
                matched_category = category_name
                break
        if matched_key:
            break

    # Get the student's confidence for this exact skill
    if matched_key:
        assessment = (
            db.query(UserSkillAssessment).join(Skill, UserSkillAssessment.skill_id == Skill.id).filter(UserSkillAssessment.user_id == user.id, UserSkillAssessment.role == role, Skill.skill_key == matched_key).first()
        )
    elif len(topic_lower) <= 50:
        assessment = (
            db.query(UserSkillAssessment)
            .join(Skill, UserSkillAssessment.skill_id == Skill.id)
            .filter(
                UserSkillAssessment.user_id == user.id,
                Skill.skill_key.ilike(f"{topic_lower.replace(' ', '_')}%"),
            )
            .first()
        )
    else:
        assessment = None

    if assessment:
        confidence = assessment.self_rated_confidence
        proficiency = "beginner" if confidence < 40 else "intermediate" if confidence < 70 else "advanced"
    else:
        proficiency = "beginner"
        confidence = 25

    # Related skills in the same category with their confidence
    related_skills: dict[str, int] = {}
    if matched_category:
        category_skills = get_skills_in_category(role, matched_category)
        if category_skills:
            confidence_map_rows = (
                db.query(Skill.skill_key, UserSkillAssessment.self_rated_confidence)
                .join(Skill, UserSkillAssessment.skill_id == Skill.id)
                .filter(
                    UserSkillAssessment.user_id == user.id,
                    UserSkillAssessment.role == role,
                    Skill.category == matched_category,
                )
                .all()
            )
            cat_confidence_map = {row.skill_key: int(row.self_rated_confidence) for row in confidence_map_rows}
            for s in category_skills:
                if s["key"] != matched_key:  # exclude the topic itself
                    related_skills[s["label"]] = cat_confidence_map.get(s["key"], 25)

    dsa_problems = []
    algorithmic_keywords = {
        "array", "tree", "graph", "dp", "dynamic programming",
        "sorting", "searching", "recursion", "backtracking",
        "linked list", "stack", "queue", "heap", "hash",
    }
    if hub_item and hub_item.get("type") == "dsa":
        dsa_problems = []
    elif any(kw in topic_lower for kw in algorithmic_keywords):
        dsa_rows = (
            db.query(DSAProblem.title, DSAProblem.difficulty, DSAProblem.frontend_id)
            .filter(DSAProblem.topic_tags.contains([topic]))
            .order_by(DSAProblem.acRate.desc())
            .limit(2)
            .all()
        )
        dsa_problems = [
            {"title": r.title, "difficulty": r.difficulty, "id": r.frontend_id}
            for r in dsa_rows
        ]

    return {
        "topic": topic,
        "student_proficiency": proficiency,
        "student_confidence": confidence,
        "target_role": role,
        "skill_category": matched_category,
        "related_skills_in_category": related_skills,
        "example_interview_questions": interview_qs,
        "related_dsa_problems": dsa_problems,
        "hub_source": hub_source,
        "hub_item": hub_item,
    }
