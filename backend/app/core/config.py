import os
import secrets
from pathlib import Path
from dotenv import load_dotenv

BASE_DIR = Path(__file__).resolve().parent.parent.parent
load_dotenv(BASE_DIR / ".env")

class Settings:
    PROJECT_NAME: str = "Blueprint"
    API_V1_STR: str = "/api/v1"
    APP_ENV: str = os.getenv("APP_ENV", "development")
    # Not used for auth (Supabase handles that); random per-process default instead of a guessable constant.
    SECRET_KEY: str = os.getenv("SECRET_KEY") or secrets.token_urlsafe(32)
    ACCESS_TOKEN_EXPIRE_MINUTES: int = 60 * 24 * 8  # 8 days
    raw_db_url = os.getenv("DATABASE_URL", "sqlite:///./placementos.db")
    if raw_db_url.startswith("postgres://"):
        raw_db_url = raw_db_url.replace("postgres://", "postgresql+psycopg://", 1)
    elif raw_db_url.startswith("postgresql://"):
        raw_db_url = raw_db_url.replace("postgresql://", "postgresql+psycopg://", 1)
    DATABASE_URL: str = raw_db_url
    GEMINI_API_KEY: str = os.getenv("GEMINI_API_KEY", "")
    GEMINI_MODEL: str = os.getenv("GEMINI_MODEL", "gemini-3.5-flash") # Legacy, fallback for old uses
    # Verified High-Quality -> Responsive Fallback Pool
    GEMINI_MENTOR_MODELS: list[str] = [
        "gemini-3.5-flash",
        "gemini-3.1-flash-lite",
        "gemini-3.5-flash-lite",
        "gemini-2.5-flash",
    ]
    # Heavy Extraction Pool (High Quality -> Lite Fallbacks)
    GEMINI_RESUME_MODELS: list[str] = [
        "gemini-3.5-flash",
        "gemini-3.1-flash-lite",
        "gemini-3.5-flash-lite",
        "gemini-2.5-flash",
    ]
    # Reasoning Pool
    GEMINI_ROADMAP_MODELS: list[str] = [
        "gemini-3.5-flash",
        "gemini-3.1-flash-lite",
        "gemini-3.5-flash-lite",
        "gemini-2.5-flash",
    ]
    # Configurable experimental / temporarily-unreliable models (disabled by default in prod)
    GEMINI_EXPERIMENTAL_MODELS: list[str] = [
        "gemini-3.8-flash",
        "gemini-3.7-flash",
        "gemini-3.6-flash",
    ]
    AI_INCLUDE_EXPERIMENTAL_MODELS: bool = os.getenv("AI_INCLUDE_EXPERIMENTAL_MODELS", "false").lower() == "true"
    # Lightweight Pool (Removed 2.5-flash-lite due to 404 NOT FOUND)
    GEMINI_LIGHT_MODELS: list[str] = [
        "gemini-3.1-flash-lite",
        "gemini-3.5-flash-lite",
        "gemini-3.5-flash",
    ]
    GEMINI_TEMPERATURE: float = float(os.getenv("GEMINI_TEMPERATURE", "0.7"))
    GEMINI_MAX_TOKENS: int = int(os.getenv("GEMINI_MAX_TOKENS", "8192"))
    GEMINI_TOP_P: float = float(os.getenv("GEMINI_TOP_P", "0.95"))
    GEMINI_TOP_K: int = int(os.getenv("GEMINI_TOP_K", "40"))
    GEMINI_CONCURRENCY: int = int(os.getenv("GEMINI_CONCURRENCY", "10"))
    GEMINI_REQUEST_TIMEOUT: float = float(os.getenv("GEMINI_REQUEST_TIMEOUT", "120.0"))
    MENTOR_TOTAL_TIMEOUT_SECONDS: float = float(os.getenv("MENTOR_TOTAL_TIMEOUT_SECONDS", "45.0"))
    MENTOR_PRETOKEN_TIMEOUT_SECONDS: float = float(os.getenv("MENTOR_PRETOKEN_TIMEOUT_SECONDS", "35.0"))
    TEACHER_TOTAL_TIMEOUT_SECONDS: float = float(os.getenv("TEACHER_TOTAL_TIMEOUT_SECONDS", "90.0"))
    TEACHER_PRETOKEN_TIMEOUT_SECONDS: float = float(os.getenv("TEACHER_PRETOKEN_TIMEOUT_SECONDS", "38.0"))
    AI_TTFT_TIMEOUT_SECONDS: float = float(os.getenv("AI_TTFT_TIMEOUT_SECONDS", "9.0"))
    AI_RETRY_TTFT_TIMEOUT_SECONDS: float = float(os.getenv("AI_RETRY_TTFT_TIMEOUT_SECONDS", "5.0"))
    AI_FALLBACK_BUDGET_SECONDS: float = float(os.getenv("AI_FALLBACK_BUDGET_SECONDS", "16.0"))
    AI_GREETING_TTFT_TIMEOUT_SECONDS: float = float(os.getenv("AI_GREETING_TTFT_TIMEOUT_SECONDS", "2.0"))
    AI_GREETING_FALLBACK_BUDGET_SECONDS: float = float(os.getenv("AI_GREETING_FALLBACK_BUDGET_SECONDS", "3.5"))
    AI_STREAM_IDLE_TIMEOUT_SECONDS: float = float(os.getenv("AI_STREAM_IDLE_TIMEOUT_SECONDS", "15.0"))
    AI_FINALIZATION_RESERVE_SECONDS: float = float(os.getenv("AI_FINALIZATION_RESERVE_SECONDS", "4.0"))
    AI_MAX_FALLBACK_ATTEMPTS: int = int(os.getenv("AI_MAX_FALLBACK_ATTEMPTS", "4"))
    APP_CALENDAR_TIMEZONE: str = os.getenv("APP_CALENDAR_TIMEZONE", "Asia/Kolkata")
    CONTEXT_BUILD_MAX_WORKERS: int = int(os.getenv("CONTEXT_BUILD_MAX_WORKERS", "4"))
    CONTEXT_BUILD_MAX_ADMISSION: int = int(os.getenv("CONTEXT_BUILD_MAX_ADMISSION", "4"))
    CONTEXT_BUILD_DB_STATEMENT_TIMEOUT_MS: int = int(os.getenv("CONTEXT_BUILD_DB_STATEMENT_TIMEOUT_MS", "2500"))
    CONTEXT_SNAPSHOT_TTL_SECONDS: int = int(os.getenv("CONTEXT_SNAPSHOT_TTL_SECONDS", "3600"))
    CONTEXT_LOCK_TTL_SECONDS: int = int(os.getenv("CONTEXT_LOCK_TTL_SECONDS", "30"))
    AI_PER_MODEL_CONCURRENCY: int = int(os.getenv("AI_PER_MODEL_CONCURRENCY", "4"))
    AI_GLOBAL_SEMAPHORE_WAIT_CAP_SECONDS: float = float(os.getenv("AI_GLOBAL_SEMAPHORE_WAIT_CAP_SECONDS", "2.0"))
    AI_HEALTH_PROBE_TTL_SECONDS: int = int(os.getenv("AI_HEALTH_PROBE_TTL_SECONDS", "15"))
    AI_HEALTH_MIN_SAMPLES_FOR_LATENCY: int = int(os.getenv("AI_HEALTH_MIN_SAMPLES_FOR_LATENCY", "5"))
    AI_HEALTH_MAX_COOLDOWN_SECONDS: float = float(os.getenv("AI_HEALTH_MAX_COOLDOWN_SECONDS", "600.0"))
    AI_HEALTH_TTFT_MAX_AGE_SECONDS: float = float(os.getenv("AI_HEALTH_TTFT_MAX_AGE_SECONDS", "900.0"))
    AI_HEALTH_REDIS_TTL_SECONDS: int = int(os.getenv("AI_HEALTH_REDIS_TTL_SECONDS", "1800"))
    AI_RETRY_AFTER_MAX_SECONDS: float = float(os.getenv("AI_RETRY_AFTER_MAX_SECONDS", "1800.0"))
    AI_CLASSIFICATION_TIMEOUT_SECONDS: float = float(os.getenv("AI_CLASSIFICATION_TIMEOUT_SECONDS", "2.5"))
    AI_ENABLE_ADAPTIVE_THINKING: bool = os.getenv("AI_ENABLE_ADAPTIVE_THINKING", "true").lower() == "true"
    AI_ENABLE_HYBRID_ROUTING: bool = os.getenv("AI_ENABLE_HYBRID_ROUTING", "true").lower() == "true"
    AI_HYBRID_ROUTING_CONFIDENCE_THRESHOLD: float = float(os.getenv("AI_HYBRID_ROUTING_CONFIDENCE_THRESHOLD", "0.6"))
    ENABLE_TELEMETRY: bool = os.getenv(
        "ENABLE_TELEMETRY",
        "false" if APP_ENV.lower() == "production" else "true",
    ).lower() == "true"
    TELEMETRY_QUEUE_MAX_SIZE: int = int(os.getenv("TELEMETRY_QUEUE_MAX_SIZE", "1000"))
    TELEMETRY_HISTORY_SIZE: int = int(os.getenv("TELEMETRY_HISTORY_SIZE", "1000"))
    # Supabase
    SUPABASE_URL: str = os.getenv("SUPABASE_URL", "")
    SUPABASE_JWT_SECRET: str = os.getenv("SUPABASE_JWT_SECRET", "")
    # Publishable (public-by-design) key used for the server-side token check. The default keeps
    # existing deployments working; set SUPABASE_ANON_KEY in the environment to override it.
    SUPABASE_ANON_KEY: str = os.getenv("SUPABASE_ANON_KEY", "sb_publishable_Rf2TcAUwPhvVSSBP6J73MQ_LzRNLoL6")
    FRONTEND_URL: str = os.getenv("FRONTEND_URL", "http://localhost:5173")

    # Workers & cache
    REDIS_URL: str = os.getenv("REDIS_URL", "redis://localhost:6379/0")
    CACHE_BACKEND: str = os.getenv("CACHE_BACKEND", "redis" if os.getenv("REDIS_URL") else "memory")
    REDIS_SOCKET_TIMEOUT_SECONDS: float = float(os.getenv("REDIS_SOCKET_TIMEOUT_SECONDS", "2.0"))
    REDIS_SOCKET_CONNECT_TIMEOUT_SECONDS: float = float(os.getenv("REDIS_SOCKET_CONNECT_TIMEOUT_SECONDS", "2.0"))
    CELERY_BROKER_URL: str = os.getenv("CELERY_BROKER_URL", os.getenv("REDIS_URL", "redis://localhost:6379/0"))
    WORKER_MODE: str = os.getenv("WORKER_MODE", "celery")
    OUTBOX_BATCH_SIZE: int = int(os.getenv("OUTBOX_BATCH_SIZE", "50"))
    OUTBOX_MAX_ATTEMPTS: int = int(os.getenv("OUTBOX_MAX_ATTEMPTS", "5"))
    OUTBOX_POLL_SECONDS: int = int(os.getenv("OUTBOX_POLL_SECONDS", "60"))
    OUTBOX_MAX_DRAIN_BATCHES: int = int(os.getenv("OUTBOX_MAX_DRAIN_BATCHES", "10"))
    OUTBOX_DRAIN_MAX_SECONDS: float = float(os.getenv("OUTBOX_DRAIN_MAX_SECONDS", "45.0"))
    OUTBOX_PROCESSING_TIMEOUT_SECONDS: int = int(os.getenv("OUTBOX_PROCESSING_TIMEOUT_SECONDS", "300"))
    OUTBOX_RETRY_BASE_SECONDS: int = int(os.getenv("OUTBOX_RETRY_BASE_SECONDS", "30"))
    OUTBOX_RETRY_MAX_SECONDS: int = int(os.getenv("OUTBOX_RETRY_MAX_SECONDS", "300"))
    OUTBOX_PROCESSED_RETENTION_HOURS: int = int(os.getenv("OUTBOX_PROCESSED_RETENTION_HOURS", "24"))
    OUTBOX_DEAD_LETTER_RETENTION_DAYS: int = int(os.getenv("OUTBOX_DEAD_LETTER_RETENTION_DAYS", "7"))
    OUTBOX_CLEANUP_BATCH_SIZE: int = int(os.getenv("OUTBOX_CLEANUP_BATCH_SIZE", "500"))
    OUTBOX_ADVISORY_LOCK_ID: int = int(os.getenv("OUTBOX_ADVISORY_LOCK_ID", "8421001"))

    # Rate limits (all overridable via env). "Day" = IST calendar day.
    GLOBAL_RATE_LIMIT_PER_MINUTE: int = int(os.getenv("GLOBAL_RATE_LIMIT_PER_MINUTE", "600"))   # per IP; 0 disables
    MENTOR_MAX_PER_MINUTE: int = int(os.getenv("MENTOR_MAX_PER_MINUTE", "6"))
    MENTOR_MAX_PER_DAY: int = int(os.getenv("MENTOR_MAX_PER_DAY", "60"))
    MENTOR_MAX_PER_CONVERSATION: int = int(os.getenv("MENTOR_MAX_PER_CONVERSATION", "40"))
    MENTOR_MAX_NEW_CONVERSATIONS_PER_DAY: int = int(os.getenv("MENTOR_MAX_NEW_CONVERSATIONS_PER_DAY", "30"))
    MENTOR_MAX_MESSAGE_CHARS: int = int(os.getenv("MENTOR_MAX_MESSAGE_CHARS", "4000"))
    RESUME_MAX_NEW_UPLOADS_PER_DAY: int = int(os.getenv("RESUME_MAX_NEW_UPLOADS_PER_DAY", "2"))
    PLANNER_DAILY_AI_PER_DAY: int = int(os.getenv("PLANNER_DAILY_AI_PER_DAY", "6"))
    PLANNER_WEEKLY_AI_PER_DAY: int = int(os.getenv("PLANNER_WEEKLY_AI_PER_DAY", "5"))
    ROADMAP_GENERATIONS_PER_DAY: int = int(os.getenv("ROADMAP_GENERATIONS_PER_DAY", "5"))
    QUIZ_GENERATION_PER_MINUTE: int = int(os.getenv("QUIZ_GENERATION_PER_MINUTE", "3"))
    QUIZ_GENERATION_DAILY_LIMIT: int = int(os.getenv("QUIZ_GENERATION_DAILY_LIMIT", "5"))

    # Trusted proxy header resolution (explicitly opt-in with verified ingress CIDRs)
    TRUST_PROXY_HEADERS: bool = os.getenv("TRUST_PROXY_HEADERS", "false").lower() == "true"
    TRUSTED_PROXY_HOSTS: str = os.getenv("TRUSTED_PROXY_HOSTS", "")
    TRUST_CF_ENTERPRISE_TRUE_CLIENT_IP: bool = os.getenv("TRUST_CF_ENTERPRISE_TRUE_CLIENT_IP", "false").lower() == "true"
    TRUST_X_FORWARDED_FOR: bool = os.getenv("TRUST_X_FORWARDED_FOR", "false").lower() == "true"

    # Shared secret for internal cron-trigger endpoints (e.g. GitHub Actions scheduled scans)
    INTERNAL_TRIGGER_SECRET: str = os.getenv("INTERNAL_TRIGGER_SECRET", "")
    @property
    def uses_celery(self) -> bool:
        return self.WORKER_MODE == "celery"
settings = Settings()
