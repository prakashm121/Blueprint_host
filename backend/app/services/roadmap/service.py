import json
import logging
from typing import List
from app.ai.gateway import ai_gateway
from app.prompts.roadmap.roadmap_prompts import build_roadmap_prompt, build_weekly_prompt, build_daily_prompt
from app.services.roadmap.schemas import RoadmapMilestone, WeeklyTask, WeeklyPlanOutput, DailyTask

logger = logging.getLogger("placementos.roadmap.service")


def _strip_json_fences(text: str) -> str:
    cleaned = (text or "").strip()
    if cleaned.startswith("```"):
        cleaned = "\n".join(cleaned.split("\n")[1:-1]).strip()
    return cleaned

async def generate_role_roadmap_async(
    target_role: str,
    prep_stage: str,
    weak_areas: list[str],
) -> List[RoadmapMilestone]:
    prompt = build_roadmap_prompt(target_role, prep_stage, weak_areas)
    # Wrap in a list model for Pydantic v2 validation via Gateway (or just validate inside service if Gateway only supports objects)
    # We'll just let Gateway return text and parse it here since Gateway's T is for BaseModel, not List[BaseModel].
    # Actually, Gateway can return text if no schema is passed.
    try:
        text = await ai_gateway.generate(
            task="roadmap_generation",
            prompt=prompt,
            timeout=120.0
        )
        data = json.loads(_strip_json_fences(text))
        return [RoadmapMilestone(**item) for item in data]
    except Exception as e:
        logger.error(f"Failed to generate roadmap: {e}")
        return []

async def generate_weekly_tasks_async(
    ctx: dict,
    carry_over_titles: list[str],
    new_count: int,
) -> List[WeeklyTask]:
    prompt = build_weekly_prompt(ctx, carry_over_titles, new_count)
    try:
        result = await ai_gateway.generate(
            task="weekly_planner",
            prompt=prompt,
            schema=WeeklyPlanOutput,
            timeout=120.0,
        )
        return list(result.tasks)[:new_count]
    except Exception as e:
        logger.error(f"Failed to generate weekly tasks: {e}")
        return []

async def generate_daily_breakdown_async(
    task_titles: list[str],
    available_minutes: int
) -> List[DailyTask]:
    prompt = build_daily_prompt(task_titles, available_minutes)
    try:
        text = await ai_gateway.generate(
            task="daily_breakdown",
            prompt=prompt,
            timeout=120.0
        )
        data = json.loads(_strip_json_fences(text))
        return [DailyTask(**item) for item in data]
    except Exception as e:
        logger.error(f"Failed to generate daily breakdown: {e}")
        return []
