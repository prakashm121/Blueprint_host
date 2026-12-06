"""Celery tasks for reliable transactional outbox draining and retention cleanup."""
from app.workers.celery_app import celery_app
from app.workers.outbox import cleanup_outbox_events, drain_pending_outbox


@celery_app.task(
    name="app.workers.tasks.outbox_tasks.process_outbox",
    ignore_result=True,
)
def process_outbox_task() -> dict:
    """
    Drain pending outbox events (within a monotonic deadline and advisory lock)
    and delete expired processed/dead-letter records in bounded batches.
    """
    drain_summary = drain_pending_outbox()
    cleanup_summary = cleanup_outbox_events()
    return {
        "drain": drain_summary,
        "cleanup": cleanup_summary,
    }
