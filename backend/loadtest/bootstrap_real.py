"""
bootstrap_real.py — Strict real-infrastructure bootstrap for load & verification tests.

Unlike loadtest/bootstrap.py (which isolates offline SQLite + stub auth runs),
this module configures the process to run exclusively against:
  - Live PostgreSQL / Supavisor (DATABASE_URL)
  - Live Supabase Auth (SUPABASE_URL + SUPABASE_ANON_KEY)
  - Live Redis / Upstash TLS (REDIS_URL, CACHE_BACKEND=redis)
  - Live Gemini API (GEMINI_API_KEY, optionally bounded to lite models)

No secrets are hardcoded here; all connection strings and keys are supplied via
environment variables (or backend/.env for GEMINI_API_KEY / INTERNAL_TRIGGER_SECRET
when omitted). Fails fast if any setting points to SQLite or a local auth stub.
"""
import os
import re
import sys
from pathlib import Path
from urllib.parse import urlparse

from dotenv import dotenv_values

HERE = Path(__file__).resolve().parent
BACKEND_DIR = HERE.parent

if str(BACKEND_DIR) not in sys.path:
    sys.path.insert(0, str(BACKEND_DIR))


def redact_secret_url(raw: str) -> str:
    """Mask embedded passwords in postgres:// or rediss:// URLs for safe display."""
    if not raw:
        return ""
    return re.sub(r":([^:@/]+)@", ":****@", raw)


def normalize_database_url(raw_url: str) -> str:
    if raw_url.startswith("postgres://"):
        return raw_url.replace("postgres://", "postgresql+psycopg://", 1)
    if raw_url.startswith("postgresql://") and "+psycopg" not in raw_url:
        return raw_url.replace("postgresql://", "postgresql+psycopg://", 1)
    return raw_url


def configure_real_env() -> None:
    """Validate and export real-mode env vars before importing `app` or `main`."""
    dotenv_path = BACKEND_DIR / ".env"
    dotenv_map = dotenv_values(dotenv_path) if dotenv_path.exists() else {}

    db_url = os.getenv("STRESS_DATABASE_URL") or os.getenv("DATABASE_URL") or ""
    if not db_url:
        raise RuntimeError(
            "Real mode requires STRESS_DATABASE_URL or DATABASE_URL pointing to PostgreSQL."
        )
    db_url = normalize_database_url(db_url)
    os.environ["DATABASE_URL"] = db_url

    supabase_url = (os.getenv("STRESS_SUPABASE_URL") or os.getenv("SUPABASE_URL") or "").rstrip("/")
    supabase_anon_key = os.getenv("STRESS_SUPABASE_ANON_KEY") or os.getenv("SUPABASE_ANON_KEY") or ""
    redis_url = os.getenv("STRESS_REDIS_URL") or os.getenv("REDIS_URL") or ""
    gemini_key = os.getenv("STRESS_GEMINI_API_KEY") or os.getenv("GEMINI_API_KEY") or dotenv_map.get("GEMINI_API_KEY", "")
    internal_secret = (
        os.getenv("INTERNAL_TRIGGER_SECRET")
        or dotenv_map.get("INTERNAL_TRIGGER_SECRET")
        or "real-stress-internal-secret"
    )

    if not db_url.startswith("postgresql+psycopg://"):
        raise RuntimeError(f"Refusing real mode with non-PostgreSQL DATABASE_URL: {redact_secret_url(db_url)}")
    if not supabase_url or "127.0.0.1" in supabase_url or "localhost" in supabase_url:
        raise RuntimeError(f"Refusing real mode without live SUPABASE_URL (got {supabase_url!r})")
    if not supabase_anon_key or supabase_anon_key.startswith("loadtest-"):
        raise RuntimeError("Refusing real mode without live SUPABASE_ANON_KEY")
    if not redis_url or not (redis_url.startswith("redis://") or redis_url.startswith("rediss://")):
        raise RuntimeError("Refusing real mode without live REDIS_URL (redis:// or rediss://)")

    os.environ["SUPABASE_URL"] = supabase_url
    os.environ["SUPABASE_ANON_KEY"] = supabase_anon_key
    os.environ["REDIS_URL"] = redis_url
    os.environ["CELERY_BROKER_URL"] = redis_url
    os.environ["CACHE_BACKEND"] = "redis"
    os.environ["INTERNAL_TRIGGER_SECRET"] = internal_secret
    os.environ.setdefault("APP_ENV", "development")
    os.environ.setdefault("WORKER_MODE", "embedded")
    if gemini_key:
        os.environ["GEMINI_API_KEY"] = gemini_key

    # Optional process-local toggles explicitly requested by real-mode stages
    if os.getenv("LOADTEST_DISABLE_GLOBAL_RL", "0") == "1":
        os.environ["GLOBAL_RATE_LIMIT_PER_MINUTE"] = "0"


configure_real_env()

from app.core.config import settings  # noqa: E402

assert settings.DATABASE_URL.startswith("postgresql+psycopg://"), "Expected PostgreSQL DATABASE_URL in real mode"
assert settings.CACHE_BACKEND == "redis" and settings.REDIS_URL, "Expected Redis cache backend in real mode"
assert "supabase.co" in settings.SUPABASE_URL or settings.SUPABASE_URL.startswith("https://"), (
    f"Expected live HTTPS SUPABASE_URL, got {settings.SUPABASE_URL!r}"
)

if os.getenv("LOADTEST_LITE_GEMINI", "0") == "1":
    lite_models = ["gemini-3.5-flash-lite", "gemini-3.1-flash-lite"]
    settings.GEMINI_MODEL = lite_models[0]
    settings.GEMINI_LIGHT_MODELS = lite_models
    settings.GEMINI_MENTOR_MODELS = lite_models
    settings.GEMINI_ROADMAP_MODELS = lite_models
    settings.GEMINI_RESUME_MODELS = lite_models

if os.getenv("LOADTEST_RAISE_AI_QUOTAS", "0") == "1":
    settings.MENTOR_MAX_PER_MINUTE = 1000
    settings.MENTOR_MAX_PER_DAY = 1000
    settings.MENTOR_MAX_PER_CONVERSATION = 1000
    settings.MENTOR_MAX_NEW_CONVERSATIONS_PER_DAY = 1000
    settings.PLANNER_DAILY_AI_PER_DAY = 1000
    settings.PLANNER_WEEKLY_AI_PER_DAY = 1000
    settings.ROADMAP_GENERATIONS_PER_DAY = 1000
    settings.QUIZ_GENERATION_PER_MINUTE = 1000
    settings.QUIZ_GENERATION_DAILY_LIMIT = 1000

_parsed_supa = urlparse(settings.SUPABASE_URL)
print(f"[bootstrap_real] POSTGRES = {redact_secret_url(settings.DATABASE_URL)}")
print(f"[bootstrap_real] REDIS    = {redact_secret_url(settings.REDIS_URL)}")
print(f"[bootstrap_real] SUPABASE = {_parsed_supa.scheme}://{_parsed_supa.netloc}")
