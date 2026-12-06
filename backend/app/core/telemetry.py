"""
telemetry.py — Local, non-blocking per-request observability and stage latency collector.

Zero external SDKs (no PostHog, no remote telemetry calls) and zero disk log-file writes.
Uses a bounded drop-on-overflow queue drained by a background worker thread into an
in-memory rolling window and ``placementos.telemetry`` logs.
"""
from __future__ import annotations

import logging
import math
import queue
import threading
from collections import Counter, deque
from typing import Any, Optional

from app.core.config import settings

logger = logging.getLogger("placementos.telemetry")

_SENSITIVE_KEYS = frozenset(
    {
        "prompt",
        "message",
        "content",
        "body",
        "authorization",
        "cookie",
        "token",
        "api_key",
        "password",
        "history",
        "exception_detail",
        "traceback",
        "secret",
    }
)

_TIMING_FIELDS = (
    "auth_ms",
    "pre_db_ms",
    "router_ms",
    "classifier_ms",
    "context_ms",
    "fallback_wait_ms",
    "model_ttft_ms",
    "server_e2e_ttft_ms",
    "http_first_chunk_ms",
    "stream_tail_ms",
    "provider_max_chunk_gap_ms",
    "asgi_max_chunk_gap_ms",
    "finalization_ms",
    "http_response_complete_ms",
    "total_ms",
    "unattributed_ms",
    "output_chunks",
    "output_chars",
    "chars_per_sec",
)


def sanitize_telemetry_payload(payload: dict[str, Any]) -> dict[str, Any]:
    """Strip prompts, user messages, credentials, headers, and raw stack traces."""
    clean: dict[str, Any] = {}
    for key, value in payload.items():
        if str(key).lower() in _SENSITIVE_KEYS:
            continue
        if isinstance(value, dict):
            clean[key] = sanitize_telemetry_payload(value)
        elif isinstance(value, (list, tuple)):
            sanitized_items = []
            for item in value:
                if isinstance(item, dict):
                    sanitized_items.append(sanitize_telemetry_payload(item))
                elif not isinstance(item, str) or len(item) <= 128:
                    sanitized_items.append(item)
            clean[key] = sanitized_items
        else:
            clean[key] = value
    return clean


def _percentile(values: list[float], pct: float) -> Optional[float]:
    if not values:
        return None
    sorted_vals = sorted(values)
    idx = (len(sorted_vals) - 1) * (pct / 100.0)
    lo = int(math.floor(idx))
    hi = int(math.ceil(idx))
    if lo == hi:
        return round(sorted_vals[lo], 2)
    frac = idx - lo
    interp = sorted_vals[lo] * (1.0 - frac) + sorted_vals[hi] * frac
    return round(interp, 2)


class TelemetryCollector:
    """Bounded drop-on-overflow local telemetry collector and P50/P95 aggregator."""

    def __init__(
        self,
        *,
        queue_max_size: Optional[int] = None,
        history_size: Optional[int] = None,
        start_worker: bool = True,
    ):
        q_size = max(1, int(queue_max_size or settings.TELEMETRY_QUEUE_MAX_SIZE))
        h_size = max(1, int(history_size or settings.TELEMETRY_HISTORY_SIZE))
        self._queue: queue.Queue[Optional[dict[str, Any]]] = queue.Queue(maxsize=q_size)
        self._history: deque[dict[str, Any]] = deque(maxlen=h_size)
        self._lock = threading.Lock()
        self._dropped_count = 0
        self._recorded_count = 0
        self._status_counts: Counter[str] = Counter()
        self._error_counts: Counter[str] = Counter()
        self._mode_counts: Counter[str] = Counter()
        self._model_counts: Counter[str] = Counter()
        self._stop_event = threading.Event()
        self._worker: Optional[threading.Thread] = None
        if start_worker:
            self._ensure_worker()

    def _ensure_worker(self) -> None:
        if self._worker is None or not self._worker.is_alive():
            self._stop_event.clear()
            self._worker = threading.Thread(
                target=self._drain_loop,
                name="placementos-telemetry-worker",
                daemon=True,
            )
            self._worker.start()

    def _consume_event(self, event: dict[str, Any]) -> None:
        with self._lock:
            self._history.append(event)
            self._recorded_count += 1
            if event.get("status"):
                self._status_counts[str(event["status"])] += 1
            if event.get("error_code"):
                self._error_counts[str(event["error_code"])] += 1
            if event.get("mode"):
                self._mode_counts[str(event["mode"])] += 1
            if event.get("selected_model"):
                self._model_counts[str(event["selected_model"])] += 1

        def _fmt_ms(val: Any) -> str:
            return f"{val:.1f}ms" if isinstance(val, (int, float)) else "-"

        logger.info(
            "[Telemetry] mode=%s cls_src=%s complexity=%s model=%s status=%s | "
            "auth=%s pre_db=%s classification=%s context=%s fallback_wait=%s ttft=%s "
            "stream_tail=%s generation=%s finalization=%s http_first=%s http_complete=%s total=%s",
            event.get("mode", "-"),
            event.get("classifier_source", "-"),
            event.get("complexity", "-"),
            event.get("selected_model", "-"),
            event.get("status", "-"),
            _fmt_ms(event.get("auth_ms")),
            _fmt_ms(event.get("pre_db_ms")),
            _fmt_ms(event.get("classifier_ms") if event.get("classifier_ms") is not None else event.get("router_ms")),
            _fmt_ms(event.get("context_ms")),
            _fmt_ms(event.get("fallback_wait_ms")),
            _fmt_ms(event.get("model_ttft_ms")),
            _fmt_ms(event.get("stream_tail_ms")),
            _fmt_ms(event.get("generation_ms")),
            _fmt_ms(event.get("finalization_ms")),
            _fmt_ms(event.get("http_first_chunk_ms")),
            _fmt_ms(event.get("http_response_complete_ms")),
            _fmt_ms(event.get("total_ms")),
        )

    def _drain_loop(self) -> None:
        while not self._stop_event.is_set() or not self._queue.empty():
            try:
                item = self._queue.get(timeout=0.1)
            except queue.Empty:
                continue
            try:
                if item is None:
                    break
                self._consume_event(item)
            finally:
                self._queue.task_done()

    def record_trace(self, payload: dict[str, Any]) -> bool:
        """Enqueue one sanitized per-request trace in memory without blocking."""
        if (getattr(settings, "APP_ENV", "development") or "").lower() == "production":
            return False
        if not settings.ENABLE_TELEMETRY:
            return False
        sanitized = sanitize_telemetry_payload(payload)
        try:
            self._queue.put_nowait(sanitized)
            return True
        except queue.Full:
            with self._lock:
                self._dropped_count += 1
            return False

    def flush(self, timeout: float = 2.0) -> None:
        while not self._queue.empty():
            if self._worker is not None and self._worker.is_alive():
                self._queue.join()
                break
            try:
                item = self._queue.get_nowait()
            except queue.Empty:
                break
            try:
                if item is not None:
                    self._consume_event(item)
            finally:
                self._queue.task_done()
        if self._worker is not None and self._worker.is_alive():
            done = threading.Event()

            def _waiter():
                self._queue.join()
                done.set()

            t = threading.Thread(target=_waiter, daemon=True)
            t.start()
            done.wait(timeout=max(0.0, timeout))

    def shutdown(self, timeout: float = 2.0) -> None:
        self._stop_event.set()
        if self._worker is not None and self._worker.is_alive():
            try:
                self._queue.put_nowait(None)
            except queue.Full:
                pass
            self._worker.join(timeout=max(0.1, timeout))

    def get_summary(self, include_recent: int = 20) -> dict[str, Any]:
        with self._lock:
            records = list(self._history)
            dropped = self._dropped_count
            recorded = self._recorded_count
            status_counts = dict(self._status_counts)
            error_counts = dict(self._error_counts)
            mode_counts = dict(self._mode_counts)
            model_counts = dict(self._model_counts)

        latencies: dict[str, dict[str, Any]] = {}
        for field in _TIMING_FIELDS:
            vals = [float(r[field]) for r in records if isinstance(r.get(field), (int, float))]
            latencies[field] = {
                "count": len(vals),
                "p50_ms": _percentile(vals, 50.0),
                "p95_ms": _percentile(vals, 95.0),
            }

        return {
            "enabled": bool(settings.ENABLE_TELEMETRY),
            "recorded_total": recorded,
            "window_size": len(records),
            "dropped_total": dropped,
            "by_status": status_counts,
            "by_error_code": error_counts,
            "by_mode": mode_counts,
            "by_model": model_counts,
            "latencies": latencies,
            "recent": records[-max(0, int(include_recent)):] if include_recent else [],
        }

    def reset(self) -> None:
        while not self._queue.empty():
            try:
                self._queue.get_nowait()
                self._queue.task_done()
            except queue.Empty:
                break
        with self._lock:
            self._history.clear()
            self._dropped_count = 0
            self._recorded_count = 0
            self._status_counts.clear()
            self._error_counts.clear()
            self._mode_counts.clear()
            self._model_counts.clear()


telemetry = TelemetryCollector()
