import asyncio
import logging
import time
from typing import Any, Optional

from google import genai
from google.genai import errors, types

from app.ai.errors import (
    AIError,
    AIProviderError,
    AIRateLimitError,
    AITimeoutError,
    AIValidationError,
    AIUnavailableError,
    AI_GENERATION_IDLE_TIMEOUT,
    AI_MODEL_UNAVAILABLE,
    AI_PRETOKEN_DEADLINE_EXCEEDED,
    AI_QUOTA_EXHAUSTED,
    AI_RATE_LIMITED,
    AI_REQUEST_DEADLINE_EXCEEDED,
    AI_STREAM_INTERRUPTED,
)
from app.ai.health_registry import CircuitState, ModelHealthRegistry  # noqa: F401 (re-exported for callers/tests)
from app.ai.router import ModelRouter
from app.core.config import settings
from app.core.request_context import RequestContext

logger = logging.getLogger("placementos.ai.gateway")

_THINKING_BUDGET_MAP = {
    "minimal": 0,
    "low": 1024,
    "medium": 4096,
    "high": 8192,
}


_THINKING_HEADROOM_3X = {
    "minimal": 0,
    "low": 1024,
    "medium": 3072,
    "high": 6144,
}


def build_thinking_config(model_name: str, level: Optional[str]) -> dict[str, Any]:
    """Build Gemini family-compatible thinking_config (3.x level vs 2.5 budget)."""
    norm = (level or "low").strip().lower()
    if norm not in _THINKING_BUDGET_MAP:
        norm = "medium"
    if "2.5" in (model_name or "").lower():
        return {"thinking_budget": _THINKING_BUDGET_MAP[norm]}
    return {"thinking_level": "MINIMAL" if norm == "minimal" else norm}


def _compute_effective_max_output_tokens(
    base_visible_tokens: int,
    thinking_cfg: Optional[dict[str, Any]],
) -> int:
    """
    Gemini models count thinking tokens inside max_output_tokens.
    Add the model's thinking budget/headroom on top of the visible response budget
    (6000) so adaptive thinking never starves the visible answer.
    """
    if not thinking_cfg:
        return base_visible_tokens
    if "thinking_budget" in thinking_cfg:
        headroom = max(0, int(thinking_cfg["thinking_budget"]))
    else:
        lvl = str(thinking_cfg.get("thinking_level", "low")).strip().lower()
        headroom = _THINKING_HEADROOM_3X.get(lvl, 1024)
    return min(65536, base_visible_tokens + headroom)


def normalize_stream_thinking_level(level: Optional[str]) -> str:
    """Resolve safe stream thinking level (never defaults to high on uncertainty)."""
    if not settings.AI_ENABLE_ADAPTIVE_THINKING:
        return "low"
    norm = (level or "low").strip().lower()
    if norm in ("minimal", "low", "medium", "high"):
        return norm
    return "medium"


_PROJECT_QUOTA_MARKERS = (
    "billing",
    "free_tier",
    "free tier",
    "daily limit",
    "per_day",
    "quota exceeded",
    "check your plan",
    "insufficient quota",
    "account",
    "spending cap",
)


async def _close_stream_safely(stream_response: Any) -> None:
    """Explicitly close the Gemini async stream generator and release HTTP resources."""
    if stream_response is None:
        return
    aclose = getattr(stream_response, "aclose", None)
    if callable(aclose):
        try:
            await asyncio.shield(aclose())
        except BaseException:
            pass


def _extract_retry_after(e: Exception) -> Optional[float]:
    response = getattr(e, "response", None)
    headers = getattr(response, "headers", None) if response is not None else None
    if headers:
        raw = headers.get("retry-after") or headers.get("Retry-After")
        if raw is not None:
            try:
                val = float(raw)
                max_ra = float(getattr(settings, "AI_RETRY_AFTER_MAX_SECONDS", 1800.0))
                return min(max(val, 5.0), max_ra)
            except (TypeError, ValueError):
                pass
    return None


class AIGateway:
    def __init__(self):
        # Explicit RetryOptions(attempts=1): SDK must not perform hidden retries
        # outside gateway budget/fallback control.
        self.client = genai.Client(
            api_key=settings.GEMINI_API_KEY,
            http_options=types.HttpOptions(
                retry_options=types.HttpRetryOptions(attempts=1)
            ),
        )
        # Global process-level concurrency limit + per-model bulkheads.
        self.semaphore = asyncio.Semaphore(settings.GEMINI_CONCURRENCY)
        self._model_semaphores: dict[str, asyncio.Semaphore] = {}
        self.health = ModelHealthRegistry()
        self.router = ModelRouter(self.health)

    def _get_model_semaphore(self, model: str) -> asyncio.Semaphore:
        sem = self._model_semaphores.get(model)
        if sem is None:
            sem = asyncio.Semaphore(max(1, int(settings.AI_PER_MODEL_CONCURRENCY)))
            self._model_semaphores[model] = sem
        return sem

    def _resolve_models(
        self,
        task: str,
        model_override: str | None = None,
        complexity: str | None = None,
    ) -> list[str]:
        return self.router.get_candidate_pool(task, model_override=model_override, complexity=complexity)

    def _classify_error(self, e: Exception) -> Optional[str]:
        status_code = getattr(e, "code", getattr(e, "status", None))

        if status_code == 404:
            return "404"
        if status_code == 429:
            return "429"
        if status_code == 503:
            return "503"

        err_str = str(e).lower()
        if "404" in err_str or "not_found" in err_str:
            return "404"
        if "429" in err_str or "quota" in err_str or "exhausted" in err_str:
            return "429"
        if "503" in err_str or "unavailable" in err_str:
            return "503"
        if "timeout" in err_str:
            return "TIMEOUT"
        if "connection" in err_str:
            return "CONNECTION"

        return None

    def _is_project_wide_quota_429(self, e: Exception) -> bool:
        err_str = str(e).lower()
        if any(m in err_str for m in _PROJECT_QUOTA_MARKERS):
            if "per_minute" in err_str or "rpm" in err_str or "tpm" in err_str:
                ctx.set_trace(
                    generation_ms=round((time.monotonic() - stream_start_time) * 1000.0, 2),
                )
                return False
            return True
        return False

    async def _acquire_bulkhead(
        self,
        model: str,
        timeout_s: float,
    ) -> tuple[bool, Optional[asyncio.Semaphore]]:
        """
        Acquire per-model semaphore FIRST, then bounded global process semaphore.
        If global acquisition times out, release per-model permit immediately so
        waiting for global capacity never traps per-model capacity.
        """
        if timeout_s <= 0:
            return False, None

        model_sem = self._get_model_semaphore(model)
        t_start = time.monotonic()
        try:
            await asyncio.wait_for(model_sem.acquire(), timeout=timeout_s)
        except asyncio.TimeoutError:
            return False, None

        rem_after_model = timeout_s - (time.monotonic() - t_start)
        global_wait = min(rem_after_model, float(settings.AI_GLOBAL_SEMAPHORE_WAIT_CAP_SECONDS))
        if global_wait <= 0:
            model_sem.release()
            return False, None

        try:
            await asyncio.wait_for(self.semaphore.acquire(), timeout=global_wait)
            return True, model_sem
        except asyncio.TimeoutError:
            model_sem.release()
            return False, None

    def _release_bulkhead(self, acquired: bool, model_sem: Optional[asyncio.Semaphore]) -> None:
        if acquired:
            self.semaphore.release()
            if model_sem is not None:
                model_sem.release()

    async def generate(
        self,
        task: str,
        prompt: str,
        schema: Any = None,
        timeout: float | None = None,
        model_override: str | None = None,
        return_model: bool = False,
        request_context: Optional[RequestContext] = None,
        force_model_override: bool = False,
    ) -> Any:
        if task == "resume_analysis":
            default_timeout = 180.0
            max_tokens = 8192
            max_attempts = 3
        elif task in ("teaching_intent", "hybrid_routing"):
            default_timeout = settings.AI_CLASSIFICATION_TIMEOUT_SECONDS
            max_tokens = 150
            max_attempts = 1
        else:
            default_timeout = settings.GEMINI_REQUEST_TIMEOUT
            max_tokens = settings.GEMINI_MAX_TOKENS
            max_attempts = 2

        timeout_s = timeout if timeout is not None else default_timeout
        now = time.monotonic()
        request_deadline = now + timeout_s
        if request_context is not None:
            ctx_cap = (
                request_context.pre_token_deadline
                if task in ("teaching_intent", "hybrid_routing")
                else request_context.generation_deadline
            )
            request_deadline = min(request_deadline, ctx_cap)

        candidate_pool = self._resolve_models(task, model_override)
        models = await self.router.select_from_pool(
            candidate_pool,
            model_override=model_override,
            force_model_override=force_model_override,
            task=task,
        )

        config_kwargs: dict[str, Any] = {
            "temperature": settings.GEMINI_TEMPERATURE,
            "top_p": settings.GEMINI_TOP_P,
            "top_k": settings.GEMINI_TOP_K,
            "max_output_tokens": max_tokens,
        }
        if schema:
            config_kwargs["response_mime_type"] = "application/json"
            config_kwargs["response_schema"] = schema

        def _build_gen_config(model_name: str) -> genai.types.GenerateContentConfig:
            per_model_kwargs = dict(config_kwargs)
            if task in ("teaching_intent", "hybrid_routing"):
                per_model_kwargs["thinking_config"] = build_thinking_config(model_name, "minimal")
            return genai.types.GenerateContentConfig(**per_model_kwargs)

        last_error: Optional[Exception] = None
        start_time_total = time.time()
        model_budget_cap = settings.AI_MAX_FALLBACK_ATTEMPTS
        models_tried = 0

        for current_model in models:
            if models_tried >= model_budget_cap:
                break

            allowed, probe_token = await self.health.acquire_attempt(current_model)
            if not allowed:
                logger.info("[AI Gateway] %s SKIPPED (unhealthy/busy probe)", current_model)
                continue

            models_tried += 1
            for attempt in range(max_attempts):
                remaining = request_deadline - time.monotonic()
                if remaining <= 0:
                    await self.health.release_probe(current_model, probe_token)
                    raise AITimeoutError(
                        f"Request budget of {timeout_s:.1f}s exceeded.",
                        error_code=(
                            AI_PRETOKEN_DEADLINE_EXCEEDED
                            if task in ("teaching_intent", "hybrid_routing")
                            else AI_REQUEST_DEADLINE_EXCEEDED
                        ),
                    )

                stream_response = None
                acquired = False
                model_sem = None
                probe_resolved = False
                try:
                    logger.info(
                        "[AI Gateway] task=%s model=%s attempt=%d",
                        task,
                        current_model,
                        attempt + 1,
                    )

                    acquired, model_sem = await self._acquire_bulkhead(current_model, remaining)
                    if not acquired:
                        raise AITimeoutError(
                            "Concurrency bulkhead wait exceeded request deadline.",
                            error_code=AI_PRETOKEN_DEADLINE_EXCEEDED,
                        )

                    time_left = max(0.1, request_deadline - time.monotonic())
                    ttft_cap = (
                        2.2
                        if task == "hybrid_routing"
                        else settings.AI_TTFT_TIMEOUT_SECONDS
                        if task == "teaching_intent"
                        else min(30.0, timeout_s)
                    )
                    ttft_timeout = min(ttft_cap, time_left)

                    stream_start = time.monotonic()
                    stream_response = await asyncio.wait_for(
                        self.client.aio.models.generate_content_stream(
                            model=current_model,
                            contents=prompt,
                            config=_build_gen_config(current_model),
                        ),
                        timeout=ttft_timeout,
                    )

                    full_text: list[str] = []
                    first_chunk_received = False
                    first_ttft_ms = None
                    stream_iterator = stream_response.__aiter__()
                    ttft_deadline = stream_start + ttft_timeout

                    try:
                        while not first_chunk_received:
                            rem_ttft = min(
                                ttft_deadline - time.monotonic(),
                                request_deadline - time.monotonic(),
                            )
                            if rem_ttft <= 0:
                                raise asyncio.TimeoutError("TTFT Timeout: Model stuck in queue")
                            first_chunk = await asyncio.wait_for(
                                stream_iterator.__anext__(), timeout=rem_ttft
                            )
                            if first_chunk.text:
                                first_chunk_received = True
                                first_ttft_ms = (time.monotonic() - stream_start) * 1000.0
                                full_text.append(first_chunk.text)
                    except StopAsyncIteration:
                        pass
                    except asyncio.TimeoutError:
                        raise asyncio.TimeoutError("TTFT Timeout: Model stuck in queue")

                    if first_chunk_received:
                        time_left_for_rest = request_deadline - time.monotonic()
                        if time_left_for_rest <= 0:
                            raise asyncio.TimeoutError("Request deadline reached mid-generation")

                        async def consume_rest():
                            async for chunk in stream_iterator:
                                if chunk.text:
                                    full_text.append(chunk.text)

                        await asyncio.wait_for(consume_rest(), timeout=time_left_for_rest)

                    response_text = "".join(full_text)
                    if not response_text:
                        raise AIProviderError(
                            f"Model {current_model} returned an empty response."
                        )

                    text_output = response_text.strip()
                    latency = time.time() - start_time_total

                    if schema:
                        try:
                            if text_output.startswith("```"):
                                text_output = "\n".join(text_output.split("\n")[1:-1]).strip()
                            if "{" in text_output and "}" in text_output:
                                text_output = text_output[text_output.find("{"):text_output.rfind("}") + 1]

                            validated_obj = schema.model_validate_json(text_output)
                            logger.info(
                                "[AI Gateway] SUCCESS task=%s model=%s latency=%.2fs validated=true",
                                task,
                                current_model,
                                latency,
                            )
                            await self.health.record_success(
                                current_model, ttft_ms=first_ttft_ms, probe_token=probe_token
                            )
                            probe_resolved = True
                            return (
                                (validated_obj, current_model)
                                if return_model
                                else validated_obj
                            )
                        except Exception as ve:
                            logger.warning(
                                "[AI Gateway] VALIDATION ERROR on %s: %s",
                                current_model,
                                ve,
                            )
                            last_error = AIValidationError(
                                f"Model {current_model} returned JSON that failed validation against {schema.__name__}: {ve}"
                            )
                            if attempt < max_attempts - 1:
                                await asyncio.sleep(min(1.0, max(0.0, request_deadline - time.monotonic())))
                                continue
                            break

                    logger.info(
                        "[AI Gateway] SUCCESS task=%s model=%s latency=%.2fs validated=false",
                        task,
                        current_model,
                        latency,
                    )
                    await self.health.record_success(
                        current_model, ttft_ms=first_ttft_ms, probe_token=probe_token
                    )
                    probe_resolved = True
                    return (
                        (text_output, current_model)
                        if return_model
                        else text_output
                    )

                except errors.APIError as e:
                    logger.warning(
                        "[AI Gateway] API error on %s, attempt=%d: %s",
                        current_model,
                        attempt + 1,
                        e,
                    )
                    error_type = self._classify_error(e)
                    retry_after = _extract_retry_after(e)

                    if error_type == "429":
                        await self.health.record_failure(
                            current_model, "429", retry_after, probe_token=probe_token
                        )
                        probe_resolved = True
                        if self._is_project_wide_quota_429(e):
                            raise AIRateLimitError(
                                f"Project-wide quota exhausted: {e}",
                                error_code=AI_QUOTA_EXHAUSTED,
                            ) from e
                        last_error = AIRateLimitError(
                            f"{current_model} rate limited: {e}",
                            error_code=AI_RATE_LIMITED,
                        )
                        break

                    if error_type:
                        await self.health.record_failure(
                            current_model, error_type, retry_after, probe_token=probe_token
                        )
                        probe_resolved = True
                        last_error = AIUnavailableError(
                            f"{current_model} returned an API error: {e}",
                            error_code=AI_MODEL_UNAVAILABLE,
                        )
                        break

                    last_error = AIProviderError(f"{current_model} returned an API error: {e}")
                    if attempt < max_attempts - 1:
                        await asyncio.sleep(min(1.0, max(0.0, request_deadline - time.monotonic())))
                        continue
                    break

                except AITimeoutError as e:
                    last_error = e
                    raise

                except asyncio.TimeoutError:
                    logger.warning(
                        "[AI Gateway] Timeout on %s, attempt=%d",
                        current_model,
                        attempt + 1,
                    )
                    last_error = AITimeoutError(
                        f"{current_model} timed out",
                        error_code=AI_REQUEST_DEADLINE_EXCEEDED,
                    )
                    if task not in ("teaching_intent", "hybrid_routing"):
                        await self.health.record_failure(
                            current_model, "TIMEOUT", probe_token=probe_token
                        )
                    probe_resolved = True
                    break

                except Exception as e:
                    logger.warning(
                        "[AI Gateway] Unexpected error on %s: %s",
                        current_model,
                        e,
                    )
                    last_error = e
                    break

                finally:
                    await _close_stream_safely(stream_response)
                    self._release_bulkhead(acquired, model_sem)
                    if probe_token and not probe_resolved:
                        await self.health.release_probe(current_model, probe_token)

        latency = time.time() - start_time_total
        logger.error(
            "[AI Gateway] FAILED task=%s latency=%.2fs last_error=%r",
            task,
            latency,
            last_error,
        )

        if isinstance(last_error, AIError):
            raise last_error

        raise AIUnavailableError(
            f"All configured AI models are temporarily unavailable or failed. Last error: {last_error}",
            error_code=AI_MODEL_UNAVAILABLE,
        )

    async def generate_stream(
        self,
        task: str,
        prompt: str,
        timeout: float | None = None,
        model_override: str | None = None,
        request_context: Optional[RequestContext] = None,
        force_model_override: bool = False,
        thinking_level: Optional[str] = None,
    ):
        if task in ("mentor_response", "teacher_response"):
            max_tokens = 6000
        elif task == "greeting_response":
            max_tokens = 200  # Explicit short budget exception for non-deterministic greeting replies
        else:
            max_tokens = settings.GEMINI_MAX_TOKENS

        if request_context is not None:
            ctx = request_context
        else:
            inferred_mode = "teacher" if task == "teacher_response" else "mentor"
            ctx = RequestContext(
                mode=inferred_mode,
                total_timeout=timeout,
                pre_token_timeout=timeout if timeout is not None else None,
            )

        stream_complexity = ctx.trace.get("complexity")
        if stream_complexity is None and thinking_level in ("minimal", "low", "medium", "high"):
            stream_complexity = "low" if thinking_level == "minimal" else thinking_level

        try:
            candidate_pool = self._resolve_models(task, model_override, complexity=stream_complexity)
        except TypeError:
            candidate_pool = self._resolve_models(task, model_override)

        try:
            models = await self.router.select_from_pool(
                candidate_pool,
                model_override=model_override,
                force_model_override=force_model_override,
                task=task,
                complexity=stream_complexity,
            )
        except TypeError:
            models = await self.router.select_from_pool(
                candidate_pool,
                model_override=model_override,
                force_model_override=force_model_override,
                task=task,
            )

        effective_thinking = normalize_stream_thinking_level(
            thinking_level if thinking_level is not None else ctx.trace.get("thinking_level", "low")
        )
        ctx.set_trace(thinking_level=effective_thinking)

        base_config_kwargs: dict[str, Any] = {
            "temperature": settings.GEMINI_TEMPERATURE,
            "top_p": settings.GEMINI_TOP_P,
            "top_k": settings.GEMINI_TOP_K,
            "max_output_tokens": max_tokens,
        }

        def _build_stream_config(model_name: str) -> tuple[genai.types.GenerateContentConfig, Optional[dict[str, Any]]]:
            per_model_kwargs = dict(base_config_kwargs)
            applied_cfg_dict: Optional[dict[str, Any]] = None
            if task in ("mentor_response", "teacher_response", "greeting_response"):
                lvl = "minimal" if task == "greeting_response" else effective_thinking
                tcfg = build_thinking_config(model_name, lvl)
                per_model_kwargs["thinking_config"] = tcfg
                if task in ("mentor_response", "teacher_response"):
                    per_model_kwargs["max_output_tokens"] = _compute_effective_max_output_tokens(max_tokens, tcfg)
            sdk_cfg = genai.types.GenerateContentConfig(**per_model_kwargs)
            if getattr(sdk_cfg, "thinking_config", None) is not None:
                applied_cfg_dict = sdk_cfg.thinking_config.model_dump(mode="json", exclude_none=True)
            return sdk_cfg, applied_cfg_dict

        max_fallback_attempts = max(1, int(settings.AI_MAX_FALLBACK_ATTEMPTS))
        is_greeting_task = task == "greeting_response"
        total_fallback_budget = float(
            settings.AI_GREETING_FALLBACK_BUDGET_SECONDS
            if is_greeting_task
            else settings.AI_FALLBACK_BUDGET_SECONDS
        )
        attempts_made = 0
        last_error: Optional[AIError] = None
        fallback_started_at = time.perf_counter()
        fallback_wait_ms = 0.0
        attempt_records: list[dict[str, Any]] = []

        for current_model in models:
            if attempts_made >= max_fallback_attempts:
                logger.warning(
                    "[AI Gateway] Reached max fallback attempts (%d)",
                    max_fallback_attempts,
                )
                break

            allowed, probe_token = await self.health.acquire_attempt(current_model)
            if not allowed:
                logger.info(
                    "[AI Gateway] STREAM SKIPPED %s (unhealthy/busy probe)",
                    current_model,
                )
                continue

            remaining_pre = ctx.remaining_pre_token()
            remaining_gen = ctx.remaining_generation()
            if remaining_pre <= 0 or remaining_gen <= 0:
                await self.health.release_probe(current_model, probe_token)
                raise AITimeoutError(
                    "Pre-first-token or generation deadline exceeded.",
                    error_code=AI_PRETOKEN_DEADLINE_EXCEEDED if remaining_pre <= 0 else AI_REQUEST_DEADLINE_EXCEEDED,
                )

            elapsed_fallback = time.perf_counter() - fallback_started_at
            rem_fallback = total_fallback_budget - elapsed_fallback
            if attempts_made >= 1 and rem_fallback <= 0:
                await self.health.release_probe(current_model, probe_token)
                logger.warning(
                    "[AI Gateway] Cumulative fallback budget (%.1fs) exhausted after %d attempts",
                    total_fallback_budget,
                    attempts_made,
                )
                break

            attempts_made += 1
            if is_greeting_task:
                configured_ttft = float(settings.AI_GREETING_TTFT_TIMEOUT_SECONDS)
            elif attempts_made == 1:
                configured_ttft = float(settings.AI_TTFT_TIMEOUT_SECONDS)
            else:
                configured_ttft = float(settings.AI_RETRY_TTFT_TIMEOUT_SECONDS)

            ttft_timeout = min(configured_ttft, max(0.05, rem_fallback), remaining_pre, remaining_gen)
            stream_response = None
            acquired = False
            model_sem = None
            got_first_token = False
            probe_resolved = False
            attempt_t0 = time.perf_counter()
            attempt_outcome = "ERROR"
            applied_thinking_cfg: Optional[dict[str, Any]] = None
            provider_output_chunks = 0
            provider_output_chars = 0
            provider_max_chunk_gap_ms = 0.0
            prev_provider_chunk_mono: Optional[float] = None
            first_tok_mono: Optional[float] = None
            stream_start_time: Optional[float] = None

            ctx.set_trace(
                selected_model=current_model,
                fallback_count=max(0, attempts_made - 1),
                circuit_state=self.health._get_health(current_model).state.value,
            )

            try:
                logger.info(
                    "[AI Gateway] STREAM task=%s model=%s attempt=%d/%d ttft_budget=%.2fs",
                    task,
                    current_model,
                    attempts_made,
                    max_fallback_attempts,
                    ttft_timeout,
                )

                acquired, model_sem = await self._acquire_bulkhead(
                    current_model, min(remaining_pre, remaining_gen, max(0.05, rem_fallback))
                )
                if not acquired:
                    attempt_outcome = "BULKHEAD_TIMEOUT"
                    raise AITimeoutError(
                        "Concurrency bulkhead wait exceeded pre-token deadline.",
                        error_code=AI_PRETOKEN_DEADLINE_EXCEEDED,
                    )

                stream_start_time = time.perf_counter()
                remaining_after_sem = min(
                    ctx.remaining_pre_token(),
                    ctx.remaining_generation(),
                    max(0.0, total_fallback_budget - (stream_start_time - fallback_started_at)),
                )
                if remaining_after_sem <= 0:
                    attempt_outcome = "DEADLINE"
                    raise AITimeoutError(
                        "Pre-first-token deadline exceeded while waiting for concurrency slot.",
                        error_code=AI_PRETOKEN_DEADLINE_EXCEEDED,
                    )
                ttft_timeout = min(configured_ttft, remaining_after_sem)
                ttft_deadline = stream_start_time + ttft_timeout

                sdk_cfg, applied_thinking_cfg = _build_stream_config(current_model)
                ctx.set_trace(applied_thinking_config=applied_thinking_cfg)

                stream_response = await asyncio.wait_for(
                    self.client.aio.models.generate_content_stream(
                        model=current_model,
                        contents=prompt,
                        config=sdk_cfg,
                    ),
                    timeout=ttft_timeout,
                )

                stream_iterator = stream_response.__aiter__()

                # 1. Wait for the first non-empty text token within TTFT + pre-token + generation budget
                try:
                    while not got_first_token:
                        rem_ttft = min(
                            ttft_deadline - time.perf_counter(),
                            ctx.remaining_pre_token(),
                            ctx.remaining_generation(),
                        )
                        if rem_ttft <= 0:
                            raise asyncio.TimeoutError("TTFT Timeout: Model stuck in queue")

                        first_chunk = await asyncio.wait_for(
                            stream_iterator.__anext__(),
                            timeout=rem_ttft,
                        )
                        if first_chunk.text:
                            got_first_token = True
                            first_tok_mono = time.perf_counter()
                            prev_provider_chunk_mono = first_tok_mono
                            provider_output_chunks = 1
                            provider_output_chars = len(first_chunk.text)
                            ttft = first_tok_mono - stream_start_time
                            e2e_ttft_ms = ctx.mark_first_token()
                            attempt_outcome = "OK"
                            ctx.set_trace(
                                model_ttft_ms=round(ttft * 1000.0, 2),
                                server_e2e_ttft_ms=e2e_ttft_ms,
                                end_to_end_ttft_ms=e2e_ttft_ms,
                                fallback_wait_ms=round(fallback_wait_ms, 2),
                            )
                            logger.info(
                                "[Latency] TTFT model=%s ttft=%.3fs",
                                current_model,
                                ttft,
                            )
                            await self.health.record_success(
                                current_model, ttft_ms=ttft * 1000.0, probe_token=probe_token
                            )
                            probe_resolved = True
                            yield first_chunk.text
                except StopAsyncIteration:
                    pass
                except asyncio.TimeoutError:
                    raise asyncio.TimeoutError("TTFT Timeout: Model stuck in queue")

                if not got_first_token:
                    attempt_outcome = "EMPTY"
                    last_error = AIProviderError(
                        f"Model {current_model} closed stream before emitting any token."
                    )
                    continue

                # 2. Once first token is streamed, NEVER switch models.
                while True:
                    rem_gen = ctx.remaining_generation()
                    if rem_gen <= 0:
                        raise AITimeoutError(
                            "Generation deadline reached before finalization reserve.",
                            error_code=AI_REQUEST_DEADLINE_EXCEEDED,
                        )

                    chunk_timeout = min(settings.AI_STREAM_IDLE_TIMEOUT_SECONDS, rem_gen)
                    try:
                        next_chunk = await asyncio.wait_for(
                            stream_iterator.__anext__(),
                            timeout=chunk_timeout,
                        )
                    except StopAsyncIteration:
                        break
                    except asyncio.TimeoutError as te:
                        if ctx.remaining_generation() <= 0 or rem_gen <= settings.AI_STREAM_IDLE_TIMEOUT_SECONDS:
                            raise AITimeoutError(
                                "Generation deadline reached before finalization reserve.",
                                error_code=AI_REQUEST_DEADLINE_EXCEEDED,
                            ) from te
                        raise AITimeoutError(
                            f"Stream idle timeout ({settings.AI_STREAM_IDLE_TIMEOUT_SECONDS}s) exceeded on {current_model}.",
                            error_code=AI_GENERATION_IDLE_TIMEOUT,
                        ) from te

                    if next_chunk.text:
                        now_chunk_mono = time.perf_counter()
                        if prev_provider_chunk_mono is not None:
                            gap_ms = (now_chunk_mono - prev_provider_chunk_mono) * 1000.0
                            if gap_ms > provider_max_chunk_gap_ms:
                                provider_max_chunk_gap_ms = gap_ms
                        prev_provider_chunk_mono = now_chunk_mono
                        provider_output_chunks += 1
                        provider_output_chars += len(next_chunk.text)
                        yield next_chunk.text

                stream_done_mono = time.perf_counter()
                tail_s = max(0.0, stream_done_mono - first_tok_mono) if first_tok_mono is not None else 0.0
                tail_ms = round(tail_s * 1000.0, 2)
                gen_s = max(0.0, stream_done_mono - stream_start_time) if stream_start_time is not None else tail_s
                throughput_window_s = tail_s if tail_s >= 0.005 else max(0.001, gen_s)
                chars_per_sec = round(provider_output_chars / max(0.001, throughput_window_s), 2)
                ctx.set_trace(
                    stream_tail_ms=tail_ms,
                    generation_ms=round(gen_s * 1000.0, 2),
                    output_chunks=provider_output_chunks,
                    output_chars=provider_output_chars,
                    chars_per_sec=chars_per_sec,
                    provider_max_chunk_gap_ms=round(provider_max_chunk_gap_ms, 2),
                )
                return

            except errors.APIError as e:
                error_type = self._classify_error(e)
                attempt_outcome = error_type or "API_ERROR"
                logger.warning(
                    "[AI Gateway] STREAM error on %s got_first_token=%s: %s",
                    current_model,
                    got_first_token,
                    e,
                )
                if got_first_token:
                    raise AIProviderError(
                        f"Stream interrupted after partial output on {current_model}: {e}",
                        error_code=AI_STREAM_INTERRUPTED,
                    ) from e

                retry_after = _extract_retry_after(e)

                if error_type == "429":
                    await self.health.record_failure(
                        current_model, "429", retry_after, probe_token=probe_token
                    )
                    probe_resolved = True
                    if self._is_project_wide_quota_429(e):
                        raise AIRateLimitError(
                            f"Project-wide quota exhausted: {e}",
                            error_code=AI_QUOTA_EXHAUSTED,
                        ) from e
                    last_error = AIRateLimitError(
                        f"{current_model} rate limited: {e}",
                        error_code=AI_RATE_LIMITED,
                    )
                    continue

                if error_type:
                    await self.health.record_failure(
                        current_model, error_type, retry_after, probe_token=probe_token
                    )
                    probe_resolved = True
                    last_error = AIUnavailableError(
                        f"{current_model} unavailable: {e}",
                        error_code=AI_MODEL_UNAVAILABLE,
                    )
                else:
                    last_error = AIProviderError(f"{current_model} API error: {e}")
                continue

            except AITimeoutError as e:
                attempt_outcome = e.error_code
                if got_first_token:
                    raise
                if e.error_code == AI_PRETOKEN_DEADLINE_EXCEEDED:
                    raise
                last_error = e
                continue

            except asyncio.TimeoutError as te:
                if got_first_token:
                    attempt_outcome = "IDLE_TIMEOUT"
                    raise AITimeoutError(
                        f"Stream timed out after partial output on {current_model}.",
                        error_code=AI_GENERATION_IDLE_TIMEOUT,
                    ) from te

                attempt_outcome = "TIMEOUT"
                logger.warning(
                    "[AI Gateway] STREAM TTFT timeout on %s",
                    current_model,
                )
                await self.health.record_failure(
                    current_model, "TIMEOUT", probe_token=probe_token
                )
                probe_resolved = True
                last_error = AITimeoutError(
                    f"{current_model} TTFT timeout exceeded.",
                    error_code=AI_PRETOKEN_DEADLINE_EXCEEDED,
                )
                continue

            except Exception as e:
                attempt_outcome = type(e).__name__
                logger.warning(
                    "[AI Gateway] STREAM unexpected error on %s got_first_token=%s: %s",
                    current_model,
                    got_first_token,
                    e,
                )
                if got_first_token:
                    raise AIProviderError(
                        f"Stream interrupted after partial output on {current_model}: {e}",
                        error_code=AI_STREAM_INTERRUPTED,
                    ) from e
                last_error = AIProviderError(str(e))
                continue

            finally:
                attempt_elapsed_ms = (time.perf_counter() - attempt_t0) * 1000.0
                if not got_first_token:
                    fallback_wait_ms += attempt_elapsed_ms
                else:
                    fin_mono = time.perf_counter()
                    partial_tail_s = max(0.0, fin_mono - first_tok_mono) if first_tok_mono is not None else 0.0
                    ctx.set_trace(
                        output_chunks=provider_output_chunks,
                        output_chars=provider_output_chars,
                        provider_max_chunk_gap_ms=round(provider_max_chunk_gap_ms, 2),
                        stream_tail_ms=ctx.trace.get("stream_tail_ms") or round(partial_tail_s * 1000.0, 2),
                    )
                attempt_records.append(
                    {
                        "model": current_model,
                        "outcome": attempt_outcome,
                        "ms": round(attempt_elapsed_ms, 2),
                        "thinking_config": applied_thinking_cfg,
                    }
                )
                ctx.set_trace(
                    attempts=list(attempt_records),
                    fallback_wait_ms=round(fallback_wait_ms, 2),
                )
                logger.info(
                    "[AI Gateway] ATTEMPT_END model=%s attempt=%d outcome=%s elapsed=%.1fms",
                    current_model,
                    attempts_made,
                    attempt_outcome,
                    attempt_elapsed_ms,
                )
                await _close_stream_safely(stream_response)
                self._release_bulkhead(acquired, model_sem)
                if probe_token and not probe_resolved:
                    await self.health.release_probe(current_model, probe_token)

        if attempts_made == 0:
            raise AIUnavailableError(
                "All configured AI models are temporarily unavailable (circuits OPEN).",
                error_code=AI_MODEL_UNAVAILABLE,
            )

        if ctx.remaining_pre_token() <= 0:
            raise AITimeoutError(
                "Pre-first-token deadline exceeded across fallback attempts.",
                error_code=AI_PRETOKEN_DEADLINE_EXCEEDED,
            )

        if last_error is not None:
            raise last_error

        raise AIUnavailableError(
            "All models failed during streaming.",
            error_code=AI_MODEL_UNAVAILABLE,
        )


ai_gateway = AIGateway()
