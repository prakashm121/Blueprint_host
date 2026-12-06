import logging
import sys
from contextlib import asynccontextmanager

from fastapi import Depends, FastAPI
from fastapi.responses import JSONResponse
from fastapi.middleware.cors import CORSMiddleware

from app.core.config import settings
from app.api import auth, profile, planner, onboarding, mentor, notifications, hub, vault, assessments, roadmap, resume, internal
from app.api.deps import get_current_active_user
from app.core.rate_limit import RateLimitMiddleware, TrustedProxyMiddleware
from app.core.request_context import RequestDeadlineMiddleware
from app.models.user import User
from app.db.session import init_db
from app.core.telemetry import telemetry
from app.workers.outbox import outbox_stats

logger = logging.getLogger("placementos")
if not logger.handlers:
    _placementos_handler = logging.StreamHandler(sys.stdout)
    _placementos_handler.setFormatter(logging.Formatter("%(levelname)s:     %(message)s"))
    logger.addHandler(_placementos_handler)
logger.setLevel(logging.INFO)
if "pytest" not in sys.modules:
    logger.propagate = False


@asynccontextmanager
async def lifespan(app: FastAPI):
    logger.info("PlacementOS API starting (worker_mode=%s)", settings.WORKER_MODE)
    yield
    telemetry.shutdown(timeout=2.0)
    logger.info("PlacementOS API shutting down")


_is_production = settings.APP_ENV.lower() == "production"

app = FastAPI(
    title=settings.PROJECT_NAME,
    version="0.1.0",
    description="PlacementOS API — FastAPI + Celery outbox architecture",
    lifespan=lifespan,
    # Interactive docs / schema are disabled in production (set APP_ENV=production).
    docs_url=None if _is_production else "/docs",
    redoc_url=None if _is_production else "/redoc",
    openapi_url=None if _is_production else "/openapi.json",
)

# Added before CORS so CORS stays outermost and 429 responses still carry CORS headers.
app.add_middleware(
    RateLimitMiddleware,
    limit=settings.GLOBAL_RATE_LIMIT_PER_MINUTE,
    exempt_paths=(
        "/health",
        "/",
        f"{settings.API_V1_STR}/internal/scan-planner-reminders",
        f"{settings.API_V1_STR}/internal/quiz-restock",
    ),
)

app.add_middleware(TrustedProxyMiddleware)

app.add_middleware(RequestDeadlineMiddleware)

app.add_middleware(
    CORSMiddleware,
    allow_origins=[settings.FRONTEND_URL],
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)

app.include_router(auth.router, prefix=f"{settings.API_V1_STR}/auth", tags=["auth"])
app.include_router(profile.router, prefix=f"{settings.API_V1_STR}/profile", tags=["profile"])
app.include_router(planner.router, prefix=f"{settings.API_V1_STR}/planner", tags=["planner"])
app.include_router(onboarding.router, prefix=f"{settings.API_V1_STR}/onboarding", tags=["onboarding"])
app.include_router(mentor.router, prefix=f"{settings.API_V1_STR}/mentor", tags=["mentor"])
app.include_router(notifications.router, prefix=f"{settings.API_V1_STR}/notifications", tags=["notifications"])
app.include_router(hub.router, prefix=f"{settings.API_V1_STR}/hub", tags=["hub"])
app.include_router(vault.router, prefix=f"{settings.API_V1_STR}/vault", tags=["vault"])
app.include_router(assessments.router, prefix=f"{settings.API_V1_STR}/assessments", tags=["assessments"])
app.include_router(roadmap.router, prefix=f"{settings.API_V1_STR}/roadmap", tags=["roadmap"])
app.include_router(resume.router, prefix=f"{settings.API_V1_STR}/resume", tags=["resume"])
app.include_router(internal.router, prefix=f"{settings.API_V1_STR}/internal", tags=["internal"])

init_db()

@app.get("/", response_class=JSONResponse)
def read_root():
    return {"service": "placementos-backend", "status": "ok"}

@app.get("/health")
def health_check():
    return {"status": "healthy"}

@app.get(f"{settings.API_V1_STR}/status")
def api_status():
    return {"api": settings.PROJECT_NAME, "version": "v1"}

@app.get(f"{settings.API_V1_STR}/status/workers")
def worker_status(_user: User = Depends(get_current_active_user)):
    """Ops endpoint — outbox backlog and worker mode (authenticated)."""
    return {"success": True, "data": outbox_stats()}

