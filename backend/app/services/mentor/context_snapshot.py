"""
context_snapshot.py — Pure Python Mentor context & progress snapshot assembly.

Consumes plain pre-fetched records from mentor_context_repository without
executing any additional database or Redis operations. Preserves the exact
dictionary schema consumed by get_mentor_prompt().
"""
from datetime import date, timedelta
from app.core.role_skills import ROLE_ASSESSMENT_SKILLS, get_key_to_label

TONE_INSTRUCTIONS = {
    "firm_accountability": (
        "The student is slightly behind on their plan. Be encouraging and supportive. "
        "Acknowledge the situation gently, but focus entirely on helping them learn and catch up. "
        "Act as a patient teacher who provides clear, easy-to-understand explanations and actionable advice."
    ),
    "encouraging": (
        "The student is on track. Be warm, celebrate their progress, "
        "and act as an inspiring teacher who helps them push toward the next milestone with clear explanations."
    ),
    "balanced": (
        "Give balanced, constructive guidance. Act as a patient teacher, acknowledging progress "
        "while providing clear, easy-to-understand explanations for any concepts they ask about."
    ),
}


def build_progress_snapshot_from_raw(raw: dict, today_date: date) -> str:
    """Pre-compute the compact progress summary from already-fetched records."""
    lines: list[str] = []

    roadmap = raw.get("roadmap")
    if roadmap and roadmap.get("milestones"):
        milestones = roadmap["milestones"]
        total = len(milestones)
        done = sum(1 for m in milestones if m["status"] == "completed")
        sorted_ms = sorted(milestones, key=lambda x: x["priority_order"])
        in_prog = next((m for m in sorted_ms if m["status"] == "in_progress"), None)
        line = f"Roadmap: {done}/{total} milestones done."
        if in_prog:
            created_d = in_prog.get("created_date")
            days_on = (today_date - created_d).days if created_d else 0
            note = (
                f" Stuck on '{in_prog['title']}' for {days_on}d."
                if days_on > 10
                else f" Working on '{in_prog['title']}'."
            )
            line += note
        elif done < total:
            next_pending = next((m for m in sorted_ms if m["status"] == "pending"), None)
            if next_pending:
                line += f" Next: '{next_pending['title']}'."
        lines.append(line)

    active_plan = raw.get("active_plan")
    if active_plan and active_plan.get("tasks"):
        tasks = active_plan["tasks"]
        done_count = sum(1 for t in tasks if t["status"] == "Completed")
        overdue = [
            t["title"]
            for t in tasks
            if t["status"] != "Completed"
            and t.get("due_date") is not None
            and t["due_date"] < today_date
        ]
        line = f"This week: {done_count}/{len(tasks)} tasks done."
        if overdue:
            line += f" Overdue: '{', '.join(overdue[:2])}'."
        lines.append(line)

    recent_topics = raw.get("recent_teacher_topics") or []
    if recent_topics:
        lines.append(f"Recently learned (Teacher): {', '.join(recent_topics)}.")

    all_assessments = raw.get("all_assessments_any_role") or []
    if all_assessments:
        stagnant = [
            a["skill_key"].replace("_", " ").title()
            for a in all_assessments
            if a["confidence"] <= 25
        ][:2]
        improved = sorted(
            [a for a in all_assessments if a["confidence"] > 60],
            key=lambda x: -x["confidence"],
        )
        momentum_parts = []
        if improved:
            top = improved[0]
            momentum_parts.append(f"{top['skill_key'].replace('_', ' ').title()} is strong.")
        if stagnant:
            momentum_parts.append(f"{', '.join(stagnant)} may need attention.")
        if momentum_parts:
            lines.append("Skill momentum: " + " ".join(momentum_parts))

    return "\n".join(f"- {l}" for l in lines)


def assemble_mentor_context_dict(raw: dict, today_date: date) -> dict:
    """Assemble the exact Mentor context dict from deduplicated raw records."""
    role = raw["target_role"] or "Software Engineer"
    key_to_label = get_key_to_label(role)

    role_assessments = [
        a for a in (raw.get("all_assessments_any_role") or [])
        if a.get("role") == role
    ]
    role_assessments_sorted = sorted(role_assessments, key=lambda x: x["confidence"])
    weak_areas = [
        key_to_label.get(a["skill_key"], a["skill_key"].replace("_", " ").title())
        for a in role_assessments_sorted[:5]
    ]

    confidence_map = {a["skill_key"]: int(a["confidence"]) for a in role_assessments}
    skill_profile: dict[str, dict[str, int]] = {}
    for category_name, skills in ROLE_ASSESSMENT_SKILLS.get(role, {}).items():
        skill_profile[category_name] = {
            s["label"]: confidence_map.get(s["key"], 25)
            for s in skills
        }

    strong_areas = [
        key_to_label.get(a["skill_key"], a["skill_key"].replace("_", " ").title())
        for a in role_assessments
        if a["confidence"] >= 75
    ]

    solve_dates = sorted(set(raw.get("solve_dates") or []), reverse=True)
    streak, expected = 0, today_date
    for d in solve_dates:
        if d == expected or d == expected - timedelta(days=1):
            streak += 1
            expected = d - timedelta(days=1)
        else:
            break

    active_plan = raw.get("active_plan")
    plan_completion = 0
    overdue_titles: list[str] = []
    if active_plan and active_plan.get("tasks"):
        tasks = active_plan["tasks"]
        completed = sum(1 for t in tasks if (t["status"] or "").lower() == "completed")
        total_tasks = len(tasks)
        plan_completion = round((completed / total_tasks) * 100) if total_tasks > 0 else 0
        overdue_titles = [
            t["title"]
            for t in tasks
            if t["status"] != "Completed"
            and t.get("due_date") is not None
            and t["due_date"] < today_date
        ][:5]

    if plan_completion < 40:
        tone = "firm_accountability"
    elif plan_completion >= 70:
        tone = "encouraging"
    else:
        tone = "balanced"

    roadmap = raw.get("roadmap")
    roadmap_ctx: dict = {"role": None, "next_milestone": None, "completed": 0, "total": 0}
    if roadmap:
        milestones = roadmap.get("milestones") or []
        total_ms = len(milestones)
        completed_ms = sum(1 for m in milestones if m["status"] == "completed")
        sorted_ms = sorted(milestones, key=lambda x: x["priority_order"])
        active_ms = next(
            (m for m in sorted_ms if m["status"] == "in_progress"),
            None,
        ) or next(
            (m for m in sorted_ms if m["status"] == "pending"),
            None,
        )
        roadmap_ctx = {
            "role": roadmap["role"],
            "next_milestone": (
                {"title": active_ms["title"], "category": active_ms["category"]}
                if active_ms
                else None
            ),
            "completed": completed_ms,
            "total": total_ms,
        }

    stats = raw.get("stats") or {}
    return {
        "profile": {
            "full_name": raw.get("full_name"),
            "target_role": role,
            "target_companies": raw.get("target_companies") or [],
        },
        "progress": {
            "readiness_score": float(stats.get("readiness_score") or 0),
            "dsa_solved": int(stats.get("dsa_solved") or 0),
            "planner_completion": plan_completion,
            "active_plan_title": active_plan["title"] if active_plan else None,
            "streak_days": streak,
        },
        "accountability": {
            "overdue_tasks": overdue_titles,
            "weak_areas": weak_areas,
            "strong_areas": strong_areas,
            "skill_profile": skill_profile,
            "tone": tone,
            "tone_instruction": TONE_INSTRUCTIONS.get(tone, ""),
        },
        "roadmap": roadmap_ctx,
        "latest_resume": raw.get("latest_resume"),
        "progress_snapshot": build_progress_snapshot_from_raw(raw, today_date),
    }
