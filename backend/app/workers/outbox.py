import json
import logging
import threading
import time
import uuid
from datetime import datetime, timedelta, timezone
from typing import Any, Optional

from sqlalchemy import delete, or_, select, text, update
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from app.core.config import settings
from app.db.session import SessionLocal
from app.models.outbox_event import OutboxEvent
from app.workers.handlers import HANDLERS

logger = logging.getLogger("placementos.outbox")

_LOCAL_DRAIN_LOCK = threading.Lock()


def _utc_now() -> datetime:
    return datetime.now(timezone.utc)


def enqueue_outbox(
    db: Session,
    event_type: str,
    payload: dict,
    *,
    idempotency_key: str | None = None,
    max_attempts: int | None = None,
) -> OutboxEvent | None:
    """Insert outbox row in the caller's transaction."""
    if idempotency_key:
        existing = (
            db.query(OutboxEvent)
            .filter(
                OutboxEvent.idempotency_key == idempotency_key,
                OutboxEvent.status.in_(("pending", "processed")),
            )
            .first()
        )
        if existing:
            return existing

    # Flush any pending changes from the parent transaction BEFORE establishing the savepoint
    # so we don't accidentally catch their IntegrityErrors when establishing the savepoint.
    db.flush()

    event = OutboxEvent(
        event_type=event_type,
        payload=json.dumps(payload),
        status="pending",
        max_attempts=max_attempts or settings.OUTBOX_MAX_ATTEMPTS,
        idempotency_key=idempotency_key,
    )

    try:
        with db.begin_nested():
            db.add(event)
            db.flush()
    except IntegrityError:
        if idempotency_key:
            return (
                db.query(OutboxEvent)
                .filter(OutboxEvent.idempotency_key == idempotency_key)
                .first()
            )
        raise
    return event


def _reclaim_stale_in_progress(db: Session, now_utc: datetime) -> int:
    """
    Recover abandoned in_progress events whose lease expired.
    Does NOT increment attempt_count (attempt_count was incremented once on claim).
    Transitions to dead_letter if attempt_count >= max_attempts, else returns to pending.
    """
    lease_cutoff = now_utc - timedelta(seconds=settings.OUTBOX_PROCESSING_TIMEOUT_SECONDS)
    query = db.query(OutboxEvent).filter(
        OutboxEvent.status == "in_progress",
        or_(
            OutboxEvent.claimed_at <= lease_cutoff,
            (OutboxEvent.claimed_at.is_(None) & (OutboxEvent.created_at <= lease_cutoff)),
        ),
    )
    if db.bind is not None and db.bind.dialect.name == "postgresql":
        query = query.with_for_update(skip_locked=True)

    stale_events = query.all()
    if not stale_events:
        return 0

    for event in stale_events:
        attempts = int(event.attempt_count or 0)
        max_att = int(event.max_attempts or settings.OUTBOX_MAX_ATTEMPTS)
        if attempts >= max_att:
            event.status = "dead_letter"
            event.dead_lettered_at = now_utc
            event.next_attempt_at = None
            event.last_error = event.last_error or "Processing lease expired at max attempts"
        else:
            event.status = "pending"
            event.next_attempt_at = now_utc
            event.last_error = event.last_error or "Processing lease expired"
        event.claim_token = None
        event.claimed_at = None

    db.commit()
    return len(stale_events)


def _claim_pending_events(db: Session, limit: int, now_utc: datetime) -> list[dict[str, Any]]:
    """
    Claim due pending events atomically, stamping a unique claim_token + claimed_at
    and incrementing attempt_count once per claim. Commits immediately before returning
    plain snapshots so handlers execute outside any DB lock.
    """
    query = (
        db.query(OutboxEvent)
        .filter(
            OutboxEvent.status == "pending",
            or_(
                OutboxEvent.next_attempt_at.is_(None),
                OutboxEvent.next_attempt_at <= now_utc,
            ),
        )
        .order_by(OutboxEvent.created_at.asc(), OutboxEvent.id.asc())
        .limit(limit)
    )
    if db.bind is not None and db.bind.dialect.name == "postgresql":
        query = query.with_for_update(skip_locked=True)

    events = query.all()
    if not events:
        return []

    claimed: list[dict[str, Any]] = []
    for event in events:
        token = str(uuid.uuid4())
        next_attempt_num = int(event.attempt_count or 0) + 1
        event.status = "in_progress"
        event.claim_token = token
        event.claimed_at = now_utc
        event.attempt_count = next_attempt_num
        claimed.append(
            {
                "id": event.id,
                "claim_token": token,
                "event_type": event.event_type,
                "payload": event.payload,
                "attempt_count": next_attempt_num,
                "max_attempts": int(event.max_attempts or settings.OUTBOX_MAX_ATTEMPTS),
            }
        )

    db.commit()
    return claimed


def _mark_processed(db: Session, event_id: int, claim_token: str, now_utc: datetime) -> bool:
    result = db.execute(
        update(OutboxEvent)
        .where(
            OutboxEvent.id == event_id,
            OutboxEvent.status == "in_progress",
            OutboxEvent.claim_token == claim_token,
        )
        .values(
            status="processed",
            processed_at=now_utc,
            claim_token=None,
            claimed_at=None,
            next_attempt_at=None,
            last_error=None,
        )
    )
    db.commit()
    return result.rowcount == 1


def _compute_backoff_seconds(attempt_count: int) -> int:
    base = max(1, int(settings.OUTBOX_RETRY_BASE_SECONDS))
    cap = max(base, int(settings.OUTBOX_RETRY_MAX_SECONDS))
    return min(cap, base * (2 ** max(0, attempt_count - 1)))


def _mark_failed(
    db: Session,
    item: dict[str, Any],
    error_msg: str,
    now_utc: datetime,
    *,
    force_dead_letter: bool = False,
) -> tuple[str, bool]:
    attempts = int(item["attempt_count"])
    max_attempts = int(item["max_attempts"])
    truncated_err = (error_msg or "")[:500]

    if force_dead_letter or attempts >= max_attempts:
        new_status = "dead_letter"
        values = {
            "status": "dead_letter",
            "dead_lettered_at": now_utc,
            "next_attempt_at": None,
            "claim_token": None,
            "claimed_at": None,
            "last_error": truncated_err,
        }
    else:
        new_status = "pending"
        delay_s = _compute_backoff_seconds(attempts)
        values = {
            "status": "pending",
            "next_attempt_at": now_utc + timedelta(seconds=delay_s),
            "claim_token": None,
            "claimed_at": None,
            "last_error": truncated_err,
        }

    result = db.execute(
        update(OutboxEvent)
        .where(
            OutboxEvent.id == item["id"],
            OutboxEvent.status == "in_progress",
            OutboxEvent.claim_token == item["claim_token"],
        )
        .values(**values)
    )
    db.commit()
    return new_status, result.rowcount == 1


def _release_unstarted_claim(db: Session, item: dict[str, Any], now_utc: datetime) -> bool:
    """Release an unstarted claim cleanly if drain deadline expires mid-batch."""
    reverted_attempt = max(0, int(item["attempt_count"]) - 1)
    result = db.execute(
        update(OutboxEvent)
        .where(
            OutboxEvent.id == item["id"],
            OutboxEvent.status == "in_progress",
            OutboxEvent.claim_token == item["claim_token"],
        )
        .values(
            status="pending",
            attempt_count=reverted_attempt,
            claim_token=None,
            claimed_at=None,
            next_attempt_at=now_utc,
        )
    )
    db.commit()
    return result.rowcount == 1


def process_outbox_events(
    *,
    batch_size: Optional[int] = None,
    deadline_monotonic: Optional[float] = None,
    now_utc: Optional[datetime] = None,
    return_details: bool = False,
) -> int | dict[str, int]:
    """
    Reclaim stale leases, claim one due batch (TX1 committed immediately), execute handlers
    outside the claim lock, and fence status updates on claim_token (TX2).
    """
    effective_batch = int(batch_size or settings.OUTBOX_BATCH_SIZE)
    current_now = now_utc or _utc_now()

    stats = {
        "reclaimed": 0,
        "claimed": 0,
        "processed": 0,
        "retried": 0,
        "dead_lettered": 0,
        "stale_rejected": 0,
        "released": 0,
    }

    claim_db = SessionLocal()
    try:
        stats["reclaimed"] = _reclaim_stale_in_progress(claim_db, current_now)
        claimed_items = _claim_pending_events(claim_db, effective_batch, current_now)
        stats["claimed"] = len(claimed_items)
    except Exception:
        logger.exception("outbox claim failed")
        claim_db.rollback()
        return stats if return_details else 0
    finally:
        claim_db.close()

    if not claimed_items:
        return stats if return_details else 0

    for idx, item in enumerate(claimed_items):
        if deadline_monotonic is not None and time.monotonic() >= deadline_monotonic:
            for remaining_item in claimed_items[idx:]:
                rel_db = SessionLocal()
                try:
                    if _release_unstarted_claim(rel_db, remaining_item, _utc_now()):
                        stats["released"] += 1
                except Exception:
                    rel_db.rollback()
                finally:
                    rel_db.close()
            break

        handler = HANDLERS.get(item["event_type"])
        if not handler:
            upd_db = SessionLocal()
            try:
                _, applied = _mark_failed(
                    upd_db,
                    item,
                    f"No handler for {item['event_type']}",
                    _utc_now(),
                    force_dead_letter=True,
                )
                if applied:
                    stats["dead_lettered"] += 1
                else:
                    stats["stale_rejected"] += 1
            finally:
                upd_db.close()
            continue

        try:
            payload = json.loads(item["payload"])
            start_dt = _utc_now()
            handler(payload)
            done_dt = _utc_now()

            upd_db = SessionLocal()
            try:
                applied = _mark_processed(upd_db, item["id"], item["claim_token"], done_dt)
            finally:
                upd_db.close()

            if applied:
                stats["processed"] += 1
                logger.info(
                    "outbox processed id=%s type=%s duration_ms=%d",
                    item["id"],
                    item["event_type"],
                    int((done_dt - start_dt).total_seconds() * 1000),
                )
            else:
                stats["stale_rejected"] += 1
                logger.warning(
                    "outbox stale claim rejected on completion id=%s type=%s token=%s",
                    item["id"],
                    item["event_type"],
                    item["claim_token"],
                )
        except Exception as exc:
            err_str = str(exc)[:500]
            upd_db = SessionLocal()
            try:
                new_status, applied = _mark_failed(upd_db, item, err_str, _utc_now())
            finally:
                upd_db.close()

            if not applied:
                stats["stale_rejected"] += 1
                logger.warning(
                    "outbox stale claim rejected on failure id=%s type=%s token=%s",
                    item["id"],
                    item["event_type"],
                    item["claim_token"],
                )
            elif new_status == "dead_letter":
                stats["dead_lettered"] += 1
                logger.error(
                    "outbox dead_letter id=%s type=%s attempt=%s error=%s",
                    item["id"],
                    item["event_type"],
                    item["attempt_count"],
                    err_str,
                )
            else:
                stats["retried"] += 1
                logger.warning(
                    "outbox retry id=%s type=%s attempt=%s error=%s",
                    item["id"],
                    item["event_type"],
                    item["attempt_count"],
                    err_str,
                )

    return stats if return_details else stats["processed"]


def _acquire_drain_lock(db: Session) -> bool:
    if db.bind is not None and db.bind.dialect.name == "postgresql":
        row = db.execute(
            text("SELECT pg_try_advisory_lock(:lock_id)"),
            {"lock_id": int(settings.OUTBOX_ADVISORY_LOCK_ID)},
        ).scalar()
        return bool(row)
    return _LOCAL_DRAIN_LOCK.acquire(blocking=False)


def _release_drain_lock(db: Session) -> None:
    if db.bind is not None and db.bind.dialect.name == "postgresql":
        try:
            db.execute(
                text("SELECT pg_advisory_unlock(:lock_id)"),
                {"lock_id": int(settings.OUTBOX_ADVISORY_LOCK_ID)},
            )
            db.commit()
        except Exception:
            logger.exception("Failed releasing advisory lock")
        return
    if _LOCAL_DRAIN_LOCK.locked():
        _LOCAL_DRAIN_LOCK.release()


def drain_pending_outbox(
    *,
    max_batches: Optional[int] = None,
    max_runtime_seconds: Optional[float] = None,
    batch_size: Optional[int] = None,
) -> dict[str, Any]:
    """
    Drain pending outbox events in bounded batches within a monotonic deadline,
    protected by a PostgreSQL advisory lock (or local non-blocking lock on SQLite).
    """
    batches_cap = max(1, int(max_batches or settings.OUTBOX_MAX_DRAIN_BATCHES))
    runtime_cap = float(max_runtime_seconds or settings.OUTBOX_DRAIN_MAX_SECONDS)
    eff_batch = int(batch_size or settings.OUTBOX_BATCH_SIZE)

    summary: dict[str, Any] = {
        "skipped_locked": False,
        "deadline_reached": False,
        "batches": 0,
        "reclaimed": 0,
        "claimed": 0,
        "processed": 0,
        "retried": 0,
        "dead_lettered": 0,
        "stale_rejected": 0,
        "released": 0,
    }

    lock_db = SessionLocal()
    acquired = False
    try:
        acquired = _acquire_drain_lock(lock_db)
        if not acquired:
            summary["skipped_locked"] = True
            return summary

        deadline = time.monotonic() + runtime_cap
        for _ in range(batches_cap):
            if time.monotonic() >= deadline:
                summary["deadline_reached"] = True
                break

            batch_stats = process_outbox_events(
                batch_size=eff_batch,
                deadline_monotonic=deadline,
                return_details=True,
            )
            if batch_stats["claimed"] > 0:
                summary["batches"] += 1
            for k in ("reclaimed", "claimed", "processed", "retried", "dead_lettered", "stale_rejected", "released"):
                summary[k] += int(batch_stats[k])

            if batch_stats["claimed"] < eff_batch:
                break
            if time.monotonic() >= deadline:
                summary["deadline_reached"] = True
                break

        return summary
    finally:
        if acquired:
            _release_drain_lock(lock_db)
        lock_db.close()


def _delete_expired_batch(
    db: Session,
    status_val: str,
    timestamp_col,
    cutoff: datetime,
    limit: int,
) -> int:
    ids = list(
        db.execute(
            select(OutboxEvent.id)
            .where(
                OutboxEvent.status == status_val,
                timestamp_col.isnot(None),
                timestamp_col <= cutoff,
            )
            .order_by(timestamp_col.asc(), OutboxEvent.id.asc())
            .limit(limit)
        ).scalars()
    )
    if not ids:
        return 0
    res = db.execute(delete(OutboxEvent).where(OutboxEvent.id.in_(ids)))
    db.commit()
    return int(res.rowcount or 0)


def cleanup_outbox_events(
    *,
    batch_size: Optional[int] = None,
    max_batches: int = 10,
    now_utc: Optional[datetime] = None,
) -> dict[str, int]:
    """
    Delete expired processed events (after OUTBOX_PROCESSED_RETENTION_HOURS) and expired
    dead_letter events (after OUTBOX_DEAD_LETTER_RETENTION_DAYS) in bounded batches.
    """
    eff_batch = max(1, int(batch_size or settings.OUTBOX_CLEANUP_BATCH_SIZE))
    current_now = now_utc or _utc_now()
    processed_cutoff = current_now - timedelta(hours=max(0, int(settings.OUTBOX_PROCESSED_RETENTION_HOURS)))
    dead_cutoff = current_now - timedelta(days=max(0, int(settings.OUTBOX_DEAD_LETTER_RETENTION_DAYS)))

    deleted_processed = 0
    deleted_dead_letter = 0

    db = SessionLocal()
    try:
        for _ in range(max_batches):
            n = _delete_expired_batch(db, "processed", OutboxEvent.processed_at, processed_cutoff, eff_batch)
            deleted_processed += n
            if n < eff_batch:
                break

        for _ in range(max_batches):
            n = _delete_expired_batch(db, "dead_letter", OutboxEvent.dead_lettered_at, dead_cutoff, eff_batch)
            deleted_dead_letter += n
            if n < eff_batch:
                break

        if deleted_processed or deleted_dead_letter:
            logger.info(
                "outbox cleanup deleted_processed=%d deleted_dead_letter=%d",
                deleted_processed,
                deleted_dead_letter,
            )
        return {
            "deleted_processed": deleted_processed,
            "deleted_dead_letter": deleted_dead_letter,
        }
    except Exception:
        logger.exception("outbox cleanup failed")
        db.rollback()
        return {
            "deleted_processed": deleted_processed,
            "deleted_dead_letter": deleted_dead_letter,
        }
    finally:
        db.close()


def outbox_stats() -> dict:
    db = SessionLocal()
    try:
        rows = db.query(OutboxEvent.status, OutboxEvent.id).all()
        counts: dict[str, int] = {}
        for status, _ in rows:
            counts[status] = counts.get(status, 0) + 1
        return {
            "outbox": counts,
            "worker_mode": settings.WORKER_MODE,
            "uses_celery": settings.uses_celery,
        }
    finally:
        db.close()
