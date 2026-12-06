"""
mentor_context.py — Non-blocking, stampede-safe Mentor context retrieval.

Uses a single dedicated ThreadPoolExecutor with explicit bounded admission
(asyncio.Semaphore). Cancelled/timed-out coroutines never release admission
permits early while the underlying DB worker thread is still running.
"""
import asyncio
import logging
import random
import weakref
from concurrent.futures import ThreadPoolExecutor
from typing import Any, Callable, Optional

from sqlalchemy.orm import Session

from app.core.cache.context_cache import (
    fenced_publish_snapshot,
    get_app_today,
    read_snapshot_atomic,
    read_snapshot_for_version,
    release_context_lock,
    sync_context_version_monotonic,
    try_acquire_context_lock,
)
from app.core.config import settings
from app.core.request_context import RequestContext
from app.repositories.mentor_context_repository import (
    ContextVersionChanged,
    build_context_snapshot,
    fetch_authoritative_db_version,
)

logger = logging.getLogger("placementos.mentor.context")

_CONTEXT_EXECUTOR = ThreadPoolExecutor(
    max_workers=max(1, int(settings.CONTEXT_BUILD_MAX_WORKERS)),
    thread_name_prefix="mentor-ctx",
)
_ADMISSION_SEMS: weakref.WeakKeyDictionary[asyncio.AbstractEventLoop, asyncio.Semaphore] = (
    weakref.WeakKeyDictionary()
)


def _get_admission_semaphore() -> asyncio.Semaphore:
    loop = asyncio.get_running_loop()
    sem = _ADMISSION_SEMS.get(loop)
    if sem is None:
        sem = asyncio.Semaphore(max(1, int(settings.CONTEXT_BUILD_MAX_ADMISSION)))
        _ADMISSION_SEMS[loop] = sem
    return sem


async def run_bounded_context_build(
    user_id: int,
    expected_version: int,
    today_date,
    *,
    timeout_s: float,
    session_factory: Optional[Callable[[], Session]] = None,
) -> tuple[int, dict[str, Any]]:
    """
    Execute synchronous snapshot builder in the dedicated bounded executor.
    Admission permit is released strictly when the worker Future completes,
    even if the awaiting coroutine is cancelled or times out.
    """
    if timeout_s <= 0:
        raise asyncio.TimeoutError("No remaining budget for context build admission")

    sem = _get_admission_semaphore()
    loop = asyncio.get_running_loop()

    t_start = loop.time()
    await asyncio.wait_for(sem.acquire(), timeout=timeout_s)

    rem_after_acq = timeout_s - (loop.time() - t_start)
    if rem_after_acq <= 0:
        sem.release()
        raise asyncio.TimeoutError("Budget exhausted waiting for context build admission")

    future = loop.run_in_executor(
        _CONTEXT_EXECUTOR,
        build_context_snapshot,
        user_id,
        expected_version,
        today_date,
        session_factory,
    )

    def _release_on_thread_done(_fut) -> None:
        try:
            loop.call_soon_threadsafe(sem.release)
        except RuntimeError:
            pass

    future.add_done_callback(_release_on_thread_done)

    # Shield so coroutine cancellation stops awaiting without prematurely
    # invalidating the callback that tracks actual thread completion.
    return await asyncio.wait_for(asyncio.shield(future), timeout=rem_after_acq)


async def get_mentor_context_async(
    user_id: int,
    *,
    expected_version: Optional[int] = None,
    request_context: Optional[RequestContext] = None,
    session_factory: Optional[Callable[[], Session]] = None,
    user_obj: Any = None,
) -> dict[str, Any]:
    """
    Retrieve complete Mentor context snapshot with strict version & date freshness.
    Normal cache hits execute in 1 Redis RTT and 0 DB queries.
    """
    today_date = get_app_today(user_obj)
    today_str = today_date.isoformat()

    def _budget_remaining() -> float:
        if request_context is not None:
            return max(0.0, request_context.remaining_pre_token())
        return 10.0

    max_cycles = 5
    for _ in range(max_cycles):
        # 1. Atomic 1-RTT Lua read
        redis_ver, envelope = read_snapshot_atomic(user_id)

        if redis_ver is not None and envelope is not None:
            env_ver = int(envelope.get("version", -1))
            env_date = envelope.get("snapshot_date")
            if (
                env_ver == int(redis_ver)
                and env_date == today_str
                and (expected_version is None or int(redis_ver) >= int(expected_version))
            ):
                logger.info("[Context] HIT user_id=%s version=%s date=%s", user_id, redis_ver, today_str)
                return envelope["data"]

        # If DB knows a newer version than Redis (e.g., outbox not yet caught up),
        # sync Redis monotonically and check direct key for expected_version.
        if expected_version is not None and (redis_ver is None or int(redis_ver) < int(expected_version)):
            sync_context_version_monotonic(user_id, int(expected_version))
            direct_env = read_snapshot_for_version(user_id, int(expected_version))
            if (
                direct_env is not None
                and int(direct_env.get("version", -1)) == int(expected_version)
                and direct_env.get("snapshot_date") == today_str
            ):
                return direct_env["data"]
            target_version = int(expected_version)
        elif redis_ver is not None:
            target_version = int(redis_ver)
        else:
            # First time ever: read authoritative DB version or default 1
            target_version = await asyncio.get_running_loop().run_in_executor(
                _CONTEXT_EXECUTOR,
                fetch_authoritative_db_version,
                user_id,
                session_factory,
            )
            sync_context_version_monotonic(user_id, target_version)

        # 2. Try acquiring owner-token stampede lock
        lock_token = try_acquire_context_lock(
            user_id,
            target_version,
            ttl_seconds=settings.CONTEXT_LOCK_TTL_SECONDS,
        )

        if lock_token is not None:
            try:
                build_budget = min(8.0, max(0.2, _budget_remaining() * 0.5))
                built_ver, ctx_dict = await run_bounded_context_build(
                    user_id,
                    target_version,
                    today_date,
                    timeout_s=build_budget,
                    session_factory=session_factory,
                )
                new_envelope = {
                    "version": built_ver,
                    "snapshot_date": today_str,
                    "data": ctx_dict,
                }
                pub_status = fenced_publish_snapshot(
                    user_id=user_id,
                    expected_version=target_version,
                    lock_token=lock_token,
                    envelope=new_envelope,
                    expected_date=today_str,
                    ttl_seconds=settings.CONTEXT_SNAPSHOT_TTL_SECONDS,
                )
                if pub_status == 1:
                    logger.info("[Context] MISS->BUILT user_id=%s version=%s date=%s", user_id, built_ver, today_str)
                    return ctx_dict

                # Fencing rejected publication (obsolete revision or expired lock)
                logger.info(
                    "Context snapshot fencing rejected publish user_id=%s target_ver=%s status=%s",
                    user_id,
                    target_version,
                    pub_status,
                )
                release_context_lock(user_id, target_version, lock_token)
                auth_ver = await asyncio.get_running_loop().run_in_executor(
                    _CONTEXT_EXECUTOR,
                    fetch_authoritative_db_version,
                    user_id,
                    session_factory,
                )
                sync_context_version_monotonic(user_id, auth_ver)
                expected_version = auth_ver
                continue

            except ContextVersionChanged as cvc:
                # Revision changed mid-transaction: discard, release lock, re-read authoritative version
                logger.info(
                    "Context version changed during build user_id=%s expected=%s actual=%s",
                    user_id,
                    cvc.expected_version,
                    cvc.actual_version,
                )
                release_context_lock(user_id, target_version, lock_token)
                sync_context_version_monotonic(user_id, cvc.actual_version)
                r_ver, _ = read_snapshot_atomic(user_id)
                if r_ver is not None and int(r_ver) >= cvc.actual_version:
                    expected_version = int(r_ver)
                else:
                    expected_version = cvc.actual_version
                    sync_context_version_monotonic(user_id, expected_version)
                continue
            finally:
                release_context_lock(user_id, target_version, lock_token)

        # 3. Contended waiter: wait boundedly and recheck Redis; NEVER stampede directly to DB.
        wait_cap = min(2.0, max(0.05, _budget_remaining() * 0.35))
        deadline = asyncio.get_running_loop().time() + wait_cap
        while asyncio.get_running_loop().time() < deadline:
            await asyncio.sleep(random.uniform(0.04, 0.08))
            r_ver, env = read_snapshot_atomic(user_id)
            if (
                r_ver is not None
                and env is not None
                and int(env.get("version", -1)) == int(r_ver)
                and env.get("snapshot_date") == today_str
                and (expected_version is None or int(r_ver) >= int(expected_version))
            ):
                return env["data"]
        # Loop back so only ONE waiter re-acquires NX lock if builder failed/expired.

    # Final bounded direct build fallback if retries exhausted within budget
    auth_ver = await asyncio.get_running_loop().run_in_executor(
        _CONTEXT_EXECUTOR,
        fetch_authoritative_db_version,
        user_id,
        session_factory,
    )
    _, ctx_dict = await run_bounded_context_build(
        user_id,
        auth_ver,
        today_date,
        timeout_s=min(5.0, max(0.2, _budget_remaining())),
        session_factory=session_factory,
    )
    return ctx_dict
