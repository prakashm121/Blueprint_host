#!/bin/bash

echo "Starting FastAPI..."
uvicorn main:app --host 0.0.0.0 --port "$PORT" &
API_PID=$!

echo "Starting Celery Worker..."
celery -A app.workers.celery_app worker --loglevel=info --pool=solo --without-gossip --without-mingle --without-heartbeat &
WORKER_PID=$!

# Single-instance Render deployment: run one dedicated Celery Beat process in-container
# (overlapping outbox drains are additionally fenced by a PostgreSQL advisory lock).
echo "Starting Celery Beat..."
celery -A app.workers.celery_app beat -s /tmp/celerybeat-schedule --loglevel=info &
BEAT_PID=$!

echo "FastAPI PID: $API_PID"
echo "Worker PID: $WORKER_PID"
echo "Beat PID: $BEAT_PID"

trap "kill $API_PID $WORKER_PID $BEAT_PID" SIGTERM SIGINT

wait
