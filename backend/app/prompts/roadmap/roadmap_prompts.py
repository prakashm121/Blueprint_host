def build_roadmap_prompt(
    target_role: str,
    prep_stage: str,
    weak_areas: list[str],
) -> str:
    weak_str = ", ".join(weak_areas) if weak_areas else "None specified"
    return f"""You are an expert AI Career Coach building a placement preparation roadmap.
Target Role: {target_role}
Preparation Stage: {prep_stage}
Identified Weak Areas: {weak_str}

Return EXACTLY 10-15 milestones as a JSON array of objects with this schema:
{{
  "title": "Specific actionable milestone",
  "description": "- First step\\n- Second step\\n- Third step\\n- Fourth step\\n- Fifth step",
  "category": "Projects",
  "priority_order": 0
}}

IMPORTANT: "description" must be 5-7 bullet points, each starting with "- " and separated by
a JSON-escaped newline (\\n) exactly like the example above, so the field stays valid JSON.
Never run bullets together on one line or join them with "- " alone and no newline.
Output ONLY the JSON array, with no other text before or after it.
"""

def _format_milestone_block(milestones: list[dict]) -> str:
    if not milestones:
        return "None"
    lines: list[str] = []
    for idx, m in enumerate(milestones, start=1):
        title = m.get("title") or "Untitled milestone"
        category = m.get("category") or "General"
        desc = (m.get("description") or "").strip()
        lines.append(f"{idx}. {title} [{category}]")
        if desc:
            for step in desc.splitlines():
                clean = step.strip()
                if clean:
                    lines.append(f"   {clean}")
    return "\n".join(lines)


def build_weekly_prompt(
    ctx: dict,
    carry_over_titles: list[str],
    new_count: int,
) -> str:
    profile = ctx.get("profile") or {}
    progress = ctx.get("progress") or {}
    weak_areas = ctx.get("weak_areas") or []
    completed_titles = ctx.get("completed_task_titles") or []
    in_progress_ms = ctx.get("in_progress_milestones")
    all_ms = ctx.get("next_roadmap_milestones") or []
    if in_progress_ms is None:
        in_progress_ms = [m for m in all_ms if m.get("status") == "in_progress"]
    pending_ms = [m for m in all_ms if m.get("status") != "in_progress"]
    resume = ctx.get("latest_resume") or {}

    target_role = profile.get("target_role") or "Software Engineer"
    prep_stage = profile.get("preparation_status") or "early"
    months_grad = profile.get("months_to_graduation")
    companies = ", ".join(profile.get("target_companies") or []) or "Not specified"
    weak_str = ", ".join(weak_areas) if weak_areas else "None identified"
    resume_impr = ", ".join((resume.get("improvements") or [])[:3]) or "None"

    in_prog_str = _format_milestone_block(in_progress_ms)
    pending_str = _format_milestone_block(pending_ms)
    carry_str = "\n".join(f"- {t}" for t in carry_over_titles) if carry_over_titles else "None"
    completed_str = "\n".join(f"- {t}" for t in completed_titles[:15]) if completed_titles else "None"

    if in_progress_ms:
        priority_directive = (
            "CRITICAL ROADMAP RULE: The student has active IN-PROGRESS roadmap milestone(s) listed above. "
            "Make sure a majority of this week's new tasks directly break down and advance those IN-PROGRESS "
            "milestone(s) using their sub-steps, before pulling extra work from upcoming pending milestones or weak areas."
        )
    elif pending_ms:
        priority_directive = (
            "ROADMAP RULE: Focus heavily on the earliest upcoming PENDING roadmap milestone (#1 above) "
            "while balancing weak areas and consistent coding/interview practice."
        )
    else:
        priority_directive = (
            "ROADMAP RULE: No pending/in-progress roadmap milestones remain; tailor tasks to the student's "
            "weak areas, resume improvements, and target role interview readiness."
        )

    return f"""You are an expert AI Placement Coach building this week's study plan for a student.

Student Profile:
- Target Role: {target_role}
- Preparation Stage: {prep_stage}
- Months to Graduation: {months_grad if months_grad is not None else "Unknown"}
- Target Companies: {companies}
- Current Progress: Readiness {progress.get("readiness_score", 0)}%, DSA solved {progress.get("dsa_solved", 0)}, Weak Areas: {weak_str}
- Resume Improvements Needed: {resume_impr}

In-Progress Roadmap Milestones (HIGHEST PRIORITY):
{in_prog_str}

Upcoming Pending Roadmap Milestones:
{pending_str}

{priority_directive}

Already Planned / Carried Over This Week (DO NOT DUPLICATE):
{carry_str}

Recently Completed Tasks (DO NOT REPEAT):
{completed_str}

Generate EXACTLY {new_count} specific, actionable tasks for this week.
Requirements:
- Each "category" MUST be one of: "DSA", "Subjects", "Resume", "Projects", "Company Preparation", "Mock Interview".
- Each "priority" MUST be one of: "High", "Medium", "Low".
- Each "estimated_minutes" MUST be an integer between 30 and 120.

Return ONLY valid JSON matching:
{{
  "tasks": [
    {{
      "title": "Specific actionable task",
      "category": "Projects",
      "priority": "High",
      "estimated_minutes": 60
    }}
  ]
}}
"""

def build_daily_prompt(task_titles: list[str], available_minutes: int) -> str:
    tasks_str = "\n".join(f"- {t}" for t in task_titles)
    return f"""You are an expert AI Career Coach helping a student prepare for placements.
The student has {available_minutes} minutes available today and these tasks planned:
{tasks_str}

Break each task into specific, actionable sub-steps that fit within the available time.

Return ONLY a JSON array of objects with this exact schema:
{{
  "title": "string",
  "category": "string",
  "estimated_minutes": <integer>,
  "status": "Pending",
  "source": "ai_daily_breakdown"
}}
"""
