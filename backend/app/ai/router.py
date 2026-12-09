"""
router.py — Evidence-safe Health-Aware Model Router.

Selection policy:
1. Skip OPEN circuits and HALF_OPEN models currently being probed elsewhere.
2. Do NOT let manual model_override silently bypass circuit protection unless
   explicitly forced via force_model_override=True.
3. In degraded mode (Redis unavailable), honor configured fallback order while
   skipping locally OPEN models.
4. In coordinated mode, prefer healthy CLOSED models (no recent failures),
   favor models with recent successes once healthy, penalize recent 503/timeout
   failures, and preserve configured pool order when health samples are sparse.
"""
import logging
import time
from typing import Optional

from app.ai.errors import AIUnavailableError, AI_MODEL_UNAVAILABLE
from app.ai.health_registry import CircuitState, ModelHealth, ModelHealthRegistry
from app.core.config import settings

logger = logging.getLogger("placementos.ai.router")


class ModelRouter:
    def __init__(self, health_registry: ModelHealthRegistry):
        self.health = health_registry

    def get_candidate_pool(
        self,
        task: str,
        model_override: Optional[str] = None,
        complexity: Optional[str] = None,
    ) -> list[str]:
        if model_override:
            return [model_override]

        if task == "resume_analysis":
            return list(settings.GEMINI_RESUME_MODELS)

        if task in ("roadmap_generation", "weekly_planner", "daily_breakdown"):
            return list(settings.GEMINI_ROADMAP_MODELS)

        if task in ("quiz_generation", "teaching_intent", "hybrid_routing", "greeting_response"):
            base_models = settings.GEMINI_MENTOR_MODELS
            light_models = getattr(settings, "GEMINI_LIGHT_MODELS", [])
            combined: list[str] = []
            for m in (light_models + base_models):
                if m not in combined:
                    combined.append(m)
            return combined

        if task in (
            "mentor_response",
            "teacher_response",
            "dsa",
            "interview_qa",
        ):
            base_models = list(settings.GEMINI_MENTOR_MODELS)
            light_models = list(getattr(settings, "GEMINI_LIGHT_MODELS", []))
            is_low = (complexity or "").strip().lower() == "low"
            ordered = (light_models + base_models) if (is_low and light_models) else (base_models + light_models)
            combined = []
            for m in ordered:
                if m not in combined:
                    combined.append(m)
            if getattr(settings, "AI_INCLUDE_EXPERIMENTAL_MODELS", False):
                for m in getattr(settings, "GEMINI_EXPERIMENTAL_MODELS", []):
                    if m not in combined:
                        combined.append(m)
            return combined

        return [settings.GEMINI_MODEL]

    async def select_from_pool(
        self,
        pool: list[str],
        *,
        model_override: Optional[str] = None,
        force_model_override: bool = False,
        task: Optional[str] = None,
        complexity: Optional[str] = None,
    ) -> list[str]:
        snapshots, coordinated = await self.health.get_snapshots(pool)

        if model_override and force_model_override:
            return pool

        eligible: list[tuple[int, str, ModelHealth]] = []
        for idx, m in enumerate(pool):
            h = snapshots.get(m, ModelHealth())
            if h.state == CircuitState.OPEN:
                continue
            if h.state == CircuitState.HALF_OPEN and h.probe_active:
                continue
            eligible.append((idx, m, h))

        if model_override and not eligible:
            raise AIUnavailableError(
                f"Requested model {model_override} is currently unavailable (circuit OPEN).",
                error_code=AI_MODEL_UNAVAILABLE,
            )

        if not coordinated:
            # Explicit degraded mode: honor configured pool order for locally eligible models.
            return [m for _, m, _ in eligible]

        min_samples = max(1, int(settings.AI_HEALTH_MIN_SAMPLES_FOR_LATENCY))
        max_ttft_age = float(getattr(settings, "AI_HEALTH_TTFT_MAX_AGE_SECONDS", 900.0))
        now_ep = time.time()
        light_set = set(getattr(settings, "GEMINI_LIGHT_MODELS", []))
        is_low_complexity = (complexity or "").strip().lower() == "low"
        prioritize_light = task in ("teaching_intent", "hybrid_routing", "greeting_response") or (
            is_low_complexity and task in ("mentor_response", "teacher_response")
        )
        prioritize_quality = not prioritize_light and task in (
            "mentor_response",
            "teacher_response",
            "resume_analysis",
            "roadmap_generation",
            "weekly_planner",
            "daily_breakdown",
            "dsa",
            "interview_qa",
        )

        def _rank_key(item: tuple[int, str, ModelHealth]):
            orig_idx, model_name, h = item
            recent_bad = h.recent_503 + h.recent_timeouts + h.consecutive_failures
            last_fail = max(h.last_failure, h.last_failure_at)
            has_recent_failure = last_fail > 0 and (now_ep - last_fail) <= max_ttft_age
            is_recovering = bool(h.recent_recovered) or (has_recent_failure and h.recent_successes < min_samples)

            if h.state == CircuitState.CLOSED and recent_bad == 0:
                tier = 0
            elif h.state == CircuitState.HALF_OPEN:
                tier = 1
            else:
                tier = 2

            # Model suitability / capability ordering before reliability & raw speed
            if prioritize_light:
                capability_bucket = 0 if model_name in light_set else 1
            elif prioritize_quality:
                capability_bucket = 1 if "-lite" in model_name.lower() else 0
            else:
                capability_bucket = 0

            # Reliability signal: consistently healthy (0) ranks ahead of recently recovered unconfirmed models (1)
            reliability_bucket = 1 if is_recovering else 0

            # Explicit 3 measurement groups: 0=Proven, 1=Partially observed, 2=Unmeasured/Stale
            is_fresh = h.last_success > 0 and (now_ep - h.last_success) <= max_ttft_age
            effective_ttft = (
                h.recent_avg_ttft_ms
                if h.recent_avg_ttft_ms > 0
                else (h.avg_ttft_ms or h.historical_avg_ttft_ms)
            )
            if is_fresh and effective_ttft > 0 and h.recent_successes >= min_samples and h.sample_count >= min_samples:
                group = 0
                ttft_bucket = int(effective_ttft // 500)
            elif is_fresh and h.recent_successes > 0 and effective_ttft > 0:
                group = 1
                ttft_bucket = int(effective_ttft // 500)
            else:
                group = 2
                ttft_bucket = 9999

            return (tier, capability_bucket, reliability_bucket, group, ttft_bucket, recent_bad, orig_idx)

        ranked = sorted(eligible, key=_rank_key)
        return [m for _, m, _ in ranked]
