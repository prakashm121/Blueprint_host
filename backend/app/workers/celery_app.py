"""Celery application — handles reliable outbox draining and cleanup.

Time-based reminders and quiz restock run via GitHub Actions hitting internal
FastAPI endpoints. Outbox polling & retention cleanup run via Celery Worker +
single-instance Celery Beat scheduled on settings.OUTBOX_POLL_SECONDS.

Run locally:
  celery -A app.workers.celery_app worker --loglevel=info --pool=solo --without-gossip --without-mingle --without-heartbeat
  celery -A app.workers.celery_app beat --loglevel=info
"""

import os
from celery import Celery
from app.core.config import settings

CELERY_BROKER_URL = os.getenv("CELERY_BROKER_URL", settings.REDIS_URL)
if CELERY_BROKER_URL and CELERY_BROKER_URL.startswith("rediss://") and "?" not in CELERY_BROKER_URL:
    CELERY_BROKER_URL += "?ssl_cert_reqs=CERT_REQUIRED"

celery_app = Celery(
    "placementos_workers",
    broker=CELERY_BROKER_URL,
    backend=CELERY_BROKER_URL,
    include=["app.workers.tasks.outbox_tasks"],
)

celery_app.conf.update(
    task_serializer="json",
    accept_content=["json"],
    result_serializer="json",
    timezone="UTC",
    enable_utc=True,
    worker_prefetch_multiplier=1,
    broker_connection_retry_on_startup=True,
    broker_transport_options={
        "polling_interval": 1.5,
        "socket_timeout": settings.REDIS_SOCKET_TIMEOUT_SECONDS,
        "socket_connect_timeout": settings.REDIS_SOCKET_CONNECT_TIMEOUT_SECONDS,
    },
    beat_schedule={
        "process-mentor-context-outbox": {
            "task": "app.workers.tasks.outbox_tasks.process_outbox",
            "schedule": float(settings.OUTBOX_POLL_SECONDS),
        },
    },
)
