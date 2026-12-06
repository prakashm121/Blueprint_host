"""
request_context.py — Request-scoped deadline and request_id propagation.

Initializes http_started_at in ASGI scope["state"] at HTTP request entry so
FastAPI dependencies (auth, rate limits) are covered by the shared deadline.
"""
import time
import uuid
from typing import Any, Optional

from app.core.config import settings


class RequestContext:
    """Shared deadline budget across pre-token fallback, generation, and finalization."""

    def __init__(
        self,
        *,
        mode: str = "mentor",
        started_at: Optional[float] = None,
        perf_started_at: Optional[float] = None,
        request_id: Optional[str] = None,
        total_timeout: Optional[float] = None,
        pre_token_timeout: Optional[float] = None,
        finalization_reserve: Optional[float] = None,
    ):
        self.request_id: str = request_id or str(uuid.uuid4())
        self.started_at: float = started_at if started_at is not None else time.monotonic()
        self._perf_started_at: Optional[float] = (
            perf_started_at
            if perf_started_at is not None
            else (time.perf_counter() if started_at is None else None)
        )
        self.first_token_at: Optional[float] = None
        self._perf_first_token_at: Optional[float] = None
        self.http_timings: dict[str, Any] = {}
        self.trace: dict[str, Any] = {
            "request_id": self.request_id,
            "mode": (mode or "mentor").lower(),
            "fallback_count": 0,
            "fallback_wait_ms": 0.0,
        }
        self._apply_mode_deadlines(
            mode=mode,
            total_timeout=total_timeout,
            pre_token_timeout=pre_token_timeout,
            finalization_reserve=finalization_reserve,
        )

    def _apply_mode_deadlines(
        self,
        *,
        mode: str,
        total_timeout: Optional[float] = None,
        pre_token_timeout: Optional[float] = None,
        finalization_reserve: Optional[float] = None,
    ) -> None:
        self.mode: str = (mode or "mentor").lower()
        self.trace["mode"] = self.mode

        is_teacher = self.mode == "teacher"
        if total_timeout is None:
            total_timeout = (
                settings.TEACHER_TOTAL_TIMEOUT_SECONDS
                if is_teacher
                else settings.MENTOR_TOTAL_TIMEOUT_SECONDS
            )
        if pre_token_timeout is None:
            pre_token_timeout = (
                settings.TEACHER_PRETOKEN_TIMEOUT_SECONDS
                if is_teacher
                else settings.MENTOR_PRETOKEN_TIMEOUT_SECONDS
            )
        if finalization_reserve is None:
            finalization_reserve = settings.AI_FINALIZATION_RESERVE_SECONDS

        self.total_timeout: float = float(total_timeout)
        self.pre_token_timeout: float = float(pre_token_timeout)
        self.finalization_reserve: float = max(0.0, float(finalization_reserve))

        self.total_deadline: float = self.started_at + self.total_timeout
        self.generation_deadline: float = max(
            self.started_at, self.total_deadline - self.finalization_reserve
        )
        self.pre_token_deadline: float = min(
            self.started_at + self.pre_token_timeout,
            self.generation_deadline,
        )

    def recalculate_for_mode(self, new_mode: str) -> "RequestContext":
        """Recalculate mode-specific deadlines while preserving original started_at & request_id."""
        self._apply_mode_deadlines(mode=new_mode)
        return self

    def set_trace(self, **fields: Any) -> None:
        self.trace.update(fields)

    def remaining_generation(self) -> float:
        return max(0.0, self.generation_deadline - time.monotonic())

    def remaining_pre_token(self) -> float:
        return max(0.0, self.pre_token_deadline - time.monotonic())

    def remaining_finalization(self) -> float:
        return max(0.0, self.total_deadline - time.monotonic())

    def mark_first_token(self) -> float:
        now_m = time.monotonic()
        now_p = time.perf_counter()
        if self.first_token_at is None:
            self.first_token_at = now_m
            self._perf_first_token_at = now_p
        if self._perf_started_at is not None and self._perf_first_token_at is not None:
            return round(max(0.0, (self._perf_first_token_at - self._perf_started_at) * 1000.0), 2)
        return round(max(0.0, (self.first_token_at - self.started_at) * 1000.0), 2)

    def elapsed_ms(self) -> float:
        if self._perf_started_at is not None:
            return round(max(0.0, (time.perf_counter() - self._perf_started_at) * 1000.0), 2)
        return round(max(0.0, (time.monotonic() - self.started_at) * 1000.0), 2)


class RequestDeadlineMiddleware:
    """
    Pure-ASGI middleware capturing monotonic HTTP entry timestamp, request_id,
    and non-buffering ASGI send response timing (http_first_chunk_ms / http_response_complete_ms).
    """

    def __init__(self, app):
        self.app = app

    async def __call__(self, scope, receive, send):
        if scope.get("type") != "http":
            await self.app(scope, receive, send)
            return

        state = scope.setdefault("state", {})
        if "http_started_at" not in state:
            state["http_started_at"] = time.monotonic()
        if "http_perf_started_at" not in state:
            state["http_perf_started_at"] = time.perf_counter()
        perf_started_at = state["http_perf_started_at"]
        if "request_id" not in state:
            req_id = None
            for k, v in scope.get("headers") or ():
                if k.lower() == b"x-request-id":
                    decoded = v.decode("latin-1").strip()
                    if decoded:
                        req_id = decoded[:64]
                    break
            state["request_id"] = req_id or str(uuid.uuid4())
        http_timings = state.setdefault("http_timings", {})
        prev_asgi_body_mono: Optional[float] = None
        asgi_max_chunk_gap_ms: float = 0.0
        asgi_body_chunks: int = 0

        async def wrapped_send(message):
            nonlocal prev_asgi_body_mono, asgi_max_chunk_gap_ms, asgi_body_chunks
            if message.get("type") == "http.response.body":
                now_mono = time.perf_counter()
                elapsed_ms = round((now_mono - perf_started_at) * 1000.0, 2)
                if message.get("body"):
                    if "http_first_chunk_ms" not in http_timings:
                        http_timings["http_first_chunk_ms"] = elapsed_ms
                    if prev_asgi_body_mono is not None:
                        gap_ms = round((now_mono - prev_asgi_body_mono) * 1000.0, 2)
                        if gap_ms > asgi_max_chunk_gap_ms:
                            asgi_max_chunk_gap_ms = gap_ms
                    prev_asgi_body_mono = now_mono
                    asgi_body_chunks += 1
                    http_timings["asgi_max_chunk_gap_ms"] = asgi_max_chunk_gap_ms
                    http_timings["asgi_body_chunks"] = asgi_body_chunks
                if not message.get("more_body", False):
                    # Server-side ASGI send completion boundary (more_body=False)
                    http_timings["http_response_complete_ms"] = elapsed_ms
            await send(message)

        try:
            await self.app(scope, receive, wrapped_send)
        finally:
            on_done = state.get("on_request_done")
            if callable(on_done):
                try:
                    on_done()
                except Exception:
                    pass


def create_request_context_from_request(request, *, mode: str) -> RequestContext:
    """Construct RequestContext anchored to ASGI entry time if present."""
    state = getattr(request, "state", None)
    started_at = getattr(state, "http_started_at", None) if state is not None else None
    perf_started_at = getattr(state, "http_perf_started_at", None) if state is not None else None
    request_id = getattr(state, "request_id", None) if state is not None else None
    ctx = RequestContext(
        mode=mode,
        started_at=started_at,
        perf_started_at=perf_started_at,
        request_id=request_id,
    )
    if state is not None:
        timings = getattr(state, "http_timings", None)
        if isinstance(timings, dict):
            ctx.http_timings = timings
    return ctx
