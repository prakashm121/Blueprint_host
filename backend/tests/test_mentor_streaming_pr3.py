import asyncio
import contextlib
import json
import sys
import time
from pathlib import Path
from types import SimpleNamespace

import pytest
from fastapi import FastAPI
from google.genai import errors
from sqlalchemy import create_engine
from sqlalchemy.dialects.postgresql import ARRAY, JSONB
from sqlalchemy.ext.compiler import compiles

@compiles(ARRAY, "sqlite")
def _compile_array_sqlite(type_, compiler, **kw):
    return "TEXT"

@compiles(JSONB, "sqlite")
def _compile_jsonb_sqlite(type_, compiler, **kw):
    return "JSON"
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

BACKEND_DIR = Path(__file__).resolve().parent.parent
if str(BACKEND_DIR) not in sys.path:
    sys.path.insert(0, str(BACKEND_DIR))

from app.ai.errors import AI_STREAM_INTERRUPTED
from app.ai.gateway import AIGateway
from app.api import deps
from app.api import mentor as mentor_api
from app.core import cache as core_cache
from app.core import rate_limit
from app.core.cache import context_cache
from app.core.config import settings
from app.core.request_context import RequestDeadlineMiddleware
from app.db.session import Base
from app.models.assessment import Skill, UserSkillAssessment
from app.models.dashboard_stats import DashboardStatistics
from app.models.hub_progress import UserCodingProgress
from app.models.mentor import MentorConversation, MentorMessage
from app.models.outbox_event import OutboxEvent
from app.models.planner import PlannerTask, WeeklyPlan
from app.models.profile import Profile
from app.models.resume import ResumeAnalysis
from app.models.roadmap import RoadmapMilestone, RoleRoadmap
from app.models.user import User


@pytest.fixture
def anyio_backend():
    return "asyncio"


@pytest.fixture(autouse=True)
def isolated_cache(monkeypatch):
    monkeypatch.setattr(core_cache, "redis_client", None)
    context_cache.reset_in_memory_context_cache()
    rate_limit._windows.clear()
    yield
    context_cache.reset_in_memory_context_cache()
    rate_limit._windows.clear()


def _make_tracked_sqlite_db():
    engine = create_engine(
        "sqlite:///:memory:",
        connect_args={"check_same_thread": False},
        poolclass=StaticPool,
    )
    Base.metadata.create_all(
        bind=engine,
        tables=[
            User.__table__,
            Profile.__table__,
            DashboardStatistics.__table__,
            WeeklyPlan.__table__,
            PlannerTask.__table__,
            RoleRoadmap.__table__,
            RoadmapMilestone.__table__,
            Skill.__table__,
            UserSkillAssessment.__table__,
            UserCodingProgress.__table__,
            ResumeAnalysis.__table__,
            MentorConversation.__table__,
            MentorMessage.__table__,
            OutboxEvent.__table__,
        ],
    )
    RawSessionLocal = sessionmaker(autocommit=False, autoflush=False, bind=engine)
    state = {"open": 0}

    class TrackedSession:
        def __init__(self):
            self._inner = RawSessionLocal()
            state["open"] += 1

        def __getattr__(self, item):
            return getattr(self._inner, item)

        def close(self):
            try:
                self._inner.close()
            finally:
                state["open"] -= 1

    return TrackedSession, state


def _seed_user_and_convo(SessionFactory):
    db = SessionFactory()
    user = User(
        supabase_id="supa-pr3-1",
        email="pr3@example.com",
        full_name="PR3 Student",
        target_role="Backend Engineer",
        mentor_context_version=1,
    )
    db.add(user)
    db.flush()
    db.add(Profile(user_id=user.id, full_name="PR3 Student"))
    convo = MentorConversation(user_id=user.id, title="PR3 Chat", agent_mode="mentor")
    db.add(convo)
    db.commit()
    uid, cid = user.id, convo.id
    db.close()
    return uid, cid


async def _run_asgi_stream(app, path: str, body_dict: dict, disconnect_trigger: asyncio.Event):
    """Drive Starlette/FastAPI ASGI app directly with spec_version=2.3 (matching Uvicorn)."""
    body_bytes = json.dumps(body_dict).encode("utf-8")
    sent_events = []
    request_sent = False

    async def receive():
        nonlocal request_sent
        if not request_sent:
            request_sent = True
            return {"type": "http.request", "body": body_bytes, "more_body": False}
        await disconnect_trigger.wait()
        return {"type": "http.disconnect"}

    async def send(message):
        sent_events.append(message)

    scope = {
        "type": "http",
        "asgi": {"version": "3.0", "spec_version": "2.3"},
        "http_version": "1.1",
        "method": "POST",
        "scheme": "http",
        "path": path,
        "raw_path": path.encode("utf-8"),
        "query_string": b"",
        "headers": [
            (b"content-type", b"application/json"),
            (b"authorization", b"Bearer dummy-token"),
            (b"x-request-id", b"req-pr3-test"),
        ],
        "client": ("127.0.0.1", 55555),
        "server": ("127.0.0.1", 8000),
    }
    await app(scope, receive, send)
    return sent_events


@pytest.mark.anyio
async def test_no_db_session_held_during_gemini_stream_and_completed_status(monkeypatch):
    TrackedSession, db_state = _make_tracked_sqlite_db()
    uid, cid = _seed_user_and_convo(TrackedSession)
    assert db_state["open"] == 0

    # Test real short-session auth dependency closes its DB session immediately!
    monkeypatch.setattr(deps, "SessionLocal", TrackedSession)
    monkeypatch.setattr(
        deps,
        "verify_supabase_token_with_api",
        lambda token: {"id": "supa-pr3-1", "email": "pr3@example.com"},
    )
    monkeypatch.setattr(mentor_api, "SessionLocal", TrackedSession)

    gw = AIGateway()
    monkeypatch.setattr(gw, "_resolve_models", lambda task, model_override=None: ["m-fast"])
    from app.services.mentor import service as mentor_service
    monkeypatch.setattr(mentor_service, "ai_gateway", gw)

    open_counts_during_gemini = []

    async def fake_stream(*, model, contents, config):
        open_counts_during_gemini.append(db_state["open"])

        async def _gen():
            open_counts_during_gemini.append(db_state["open"])
            yield SimpleNamespace(text="Hello ")
            await asyncio.sleep(0.02)
            open_counts_during_gemini.append(db_state["open"])
            yield SimpleNamespace(text="Student!")

        return _gen()

    gw.client.aio.models.generate_content_stream = fake_stream

    app = FastAPI()
    app.add_middleware(RequestDeadlineMiddleware)
    app.include_router(mentor_api.router, prefix="/api/v1/mentor")

    never_disconnect = asyncio.Event()
    # Trigger disconnect event only wouldn't be needed if stream ends, wait:
    # In ASGI, listen_for_disconnect awaits receive() until disconnect OR stream completes!
    # When stream_response completes first, Starlette cancels listen_for_disconnect!
    sent = await _run_asgi_stream(
        app,
        f"/api/v1/mentor/conversations/{cid}/stream",
        {"content": "what should i focus on in my roadmap"},
        never_disconnect,
    )

    # ZERO DB sessions were open at any point inside Gemini generation!
    assert open_counts_during_gemini == [0, 0, 0]
    assert db_state["open"] == 0
    assert gw.semaphore._value == settings.GEMINI_CONCURRENCY

    body_text = b"".join(m.get("body", b"") for m in sent if m["type"] == "http.response.body").decode("utf-8")
    assert '"Hello "' in body_text
    assert '"Student!"' in body_text
    assert '"done": true' in body_text

    check_db = TrackedSession()
    msgs = check_db.query(MentorMessage).filter(MentorMessage.conversation_id == cid).order_by(MentorMessage.id.asc()).all()
    assert len(msgs) == 2
    assert msgs[1].content == "Hello Student!"
    assert msgs[1].status == "completed"
    assert msgs[1].error_code is None
    check_db.close()


@pytest.mark.anyio
async def test_native_starlette_disconnect_before_first_token_cancels_gemini_and_frees_permits(monkeypatch):
    TrackedSession, db_state = _make_tracked_sqlite_db()
    uid, cid = _seed_user_and_convo(TrackedSession)

    monkeypatch.setattr(deps, "SessionLocal", TrackedSession)
    monkeypatch.setattr(
        deps,
        "verify_supabase_token_with_api",
        lambda token: {"id": "supa-pr3-1", "email": "pr3@example.com"},
    )
    monkeypatch.setattr(mentor_api, "SessionLocal", TrackedSession)

    gw = AIGateway()
    monkeypatch.setattr(gw, "_resolve_models", lambda task, model_override=None: ["m-slow"])
    from app.services.mentor import service as mentor_service
    monkeypatch.setattr(mentor_service, "ai_gateway", gw)

    entered_gemini = asyncio.Event()
    sdk_stream_closed = False

    async def slow_pre_ttft_stream(*, model, contents, config):
        async def _sdk_gen():
            nonlocal sdk_stream_closed
            stack = contextlib.AsyncExitStack()
            async with stack:
                async def _mark():
                    nonlocal sdk_stream_closed
                    sdk_stream_closed = True
                stack.push_async_callback(_mark)
                entered_gemini.set()
                await asyncio.sleep(5.0)
                yield SimpleNamespace(text="should never emit")

        return _sdk_gen()

    gw.client.aio.models.generate_content_stream = slow_pre_ttft_stream

    app = FastAPI()
    app.add_middleware(RequestDeadlineMiddleware)
    app.include_router(mentor_api.router, prefix="/api/v1/mentor")

    disconnect_ev = asyncio.Event()

    async def trigger_disconnect():
        await entered_gemini.wait()
        await asyncio.sleep(0.03)
        disconnect_ev.set()

    t0 = time.monotonic()
    await asyncio.gather(
        _run_asgi_stream(
            app,
            f"/api/v1/mentor/conversations/{cid}/stream",
            {"content": "what is my roadmap"},
            disconnect_ev,
        ),
        trigger_disconnect(),
    )
    elapsed = time.monotonic() - t0

    assert elapsed < 2.0
    assert sdk_stream_closed is True
    assert gw.semaphore._value == settings.GEMINI_CONCURRENCY
    assert db_state["open"] == 0

    check_db = TrackedSession()
    msgs = check_db.query(MentorMessage).filter(MentorMessage.conversation_id == cid).all()
    assert len(msgs) == 0  # unanswered user_msg was cleaned up
    check_db.close()


@pytest.mark.anyio
async def test_native_starlette_disconnect_mid_stream_persists_interrupted_status(monkeypatch):
    TrackedSession, db_state = _make_tracked_sqlite_db()
    uid, cid = _seed_user_and_convo(TrackedSession)

    monkeypatch.setattr(deps, "SessionLocal", TrackedSession)
    monkeypatch.setattr(
        deps,
        "verify_supabase_token_with_api",
        lambda token: {"id": "supa-pr3-1", "email": "pr3@example.com"},
    )
    monkeypatch.setattr(mentor_api, "SessionLocal", TrackedSession)

    gw = AIGateway()
    monkeypatch.setattr(gw, "_resolve_models", lambda task, model_override=None: ["m-mid"])
    from app.services.mentor import service as mentor_service
    monkeypatch.setattr(mentor_service, "ai_gateway", gw)

    sdk_stream_closed = False
    disconnect_ev = asyncio.Event()

    async def mid_stream_pause(*, model, contents, config):
        async def _sdk_gen():
            nonlocal sdk_stream_closed
            stack = contextlib.AsyncExitStack()
            async with stack:
                async def _mark():
                    nonlocal sdk_stream_closed
                    sdk_stream_closed = True
                stack.push_async_callback(_mark)
                yield SimpleNamespace(text="Partial one ")
                await asyncio.sleep(5.0)
                yield SimpleNamespace(text="Partial two")

        return _sdk_gen()

    gw.client.aio.models.generate_content_stream = mid_stream_pause
    monkeypatch.setattr(mentor_api, "build_teacher_context", lambda d, u, t: {"student_proficiency": "beginner", "student_confidence": 25})
    async def _fast_mentor_ctx(*a, **kw):
        return {"profile": {"full_name": "PR3 Student", "target_role": "Backend"}, "accountability": {}, "roadmap": {}, "progress_snapshot": "ok"}
    monkeypatch.setattr(mentor_api, "get_mentor_context_async", _fast_mentor_ctx)

    app = FastAPI()
    app.add_middleware(RequestDeadlineMiddleware)
    app.include_router(mentor_api.router, prefix="/api/v1/mentor")

    # Wrap send to trigger disconnect as soon as first SSE chunk is delivered
    body_bytes = json.dumps({"content": "how should i prepare for backend interviews", "model_override": None}).encode("utf-8")
    request_sent = False
    sent_events = []

    async def receive():
        nonlocal request_sent
        if not request_sent:
            request_sent = True
            return {"type": "http.request", "body": body_bytes, "more_body": False}
        await disconnect_ev.wait()
        return {"type": "http.disconnect"}

    async def send(msg):
        sent_events.append(msg)
        if msg["type"] == "http.response.body" and b"Partial one" in msg.get("body", b""):
            disconnect_ev.set()

    scope = {
        "type": "http",
        "asgi": {"version": "3.0", "spec_version": "2.3"},
        "http_version": "1.1",
        "method": "POST",
        "scheme": "http",
        "path": f"/api/v1/mentor/conversations/{cid}/stream",
        "raw_path": f"/api/v1/mentor/conversations/{cid}/stream".encode("utf-8"),
        "query_string": b"",
        "headers": [
            (b"content-type", b"application/json"),
            (b"authorization", b"Bearer dummy-token"),
        ],
        "client": ("127.0.0.1", 55556),
        "server": ("127.0.0.1", 8000),
    }

    t0 = time.monotonic()
    await app(scope, receive, send)
    assert (time.monotonic() - t0) < 2.0
    assert sdk_stream_closed is True
    assert gw.semaphore._value == settings.GEMINI_CONCURRENCY
    assert db_state["open"] == 0

    check_db = TrackedSession()
    msgs = check_db.query(MentorMessage).filter(MentorMessage.conversation_id == cid).order_by(MentorMessage.id.asc()).all()
    assert len(msgs) == 2
    assert msgs[1].content == "Partial one "
    assert msgs[1].status == "interrupted"
    assert msgs[1].error_code == "CLIENT_DISCONNECTED"
    check_db.close()


@pytest.mark.anyio
async def test_mid_stream_ai_error_persists_interrupted_status_and_error_code(monkeypatch):
    TrackedSession, db_state = _make_tracked_sqlite_db()
    uid, cid = _seed_user_and_convo(TrackedSession)

    monkeypatch.setattr(deps, "SessionLocal", TrackedSession)
    monkeypatch.setattr(
        deps,
        "verify_supabase_token_with_api",
        lambda token: {"id": "supa-pr3-1", "email": "pr3@example.com"},
    )
    monkeypatch.setattr(mentor_api, "SessionLocal", TrackedSession)

    gw = AIGateway()
    monkeypatch.setattr(gw, "_resolve_models", lambda task, model_override=None: ["m1"])
    from app.services.mentor import service as mentor_service
    monkeypatch.setattr(mentor_service, "ai_gateway", gw)

    async def fail_after_first(*, model, contents, config):
        async def _sdk_gen():
            yield SimpleNamespace(text="First part ")
            raise errors.APIError(503, {"error": {"code": 503, "message": "Dropped"}}, None)
        return _sdk_gen()

    gw.client.aio.models.generate_content_stream = fail_after_first

    app = FastAPI()
    app.add_middleware(RequestDeadlineMiddleware)
    app.include_router(mentor_api.router, prefix="/api/v1/mentor")

    sent = await _run_asgi_stream(
        app,
        f"/api/v1/mentor/conversations/{cid}/stream",
        {"content": "explain"},
        asyncio.Event(),
    )
    body_text = b"".join(m.get("body", b"") for m in sent if m["type"] == "http.response.body").decode("utf-8")
    assert '"First part "' in body_text
    assert '"error": "The AI service is unavailable right now."' in body_text
    assert '"done": true' not in body_text
    assert db_state["open"] == 0

    check_db = TrackedSession()
    msgs = check_db.query(MentorMessage).filter(MentorMessage.conversation_id == cid).order_by(MentorMessage.id.asc()).all()
    assert len(msgs) == 2
    assert msgs[1].content == "First part "
    assert msgs[1].status == "interrupted"
    assert msgs[1].error_code == AI_STREAM_INTERRUPTED
    check_db.close()


@pytest.mark.anyio
async def test_finalization_db_failure_logs_request_id_and_does_not_crash(monkeypatch, caplog):
    TrackedSession, db_state = _make_tracked_sqlite_db()
    uid, cid = _seed_user_and_convo(TrackedSession)

    monkeypatch.setattr(deps, "SessionLocal", TrackedSession)
    monkeypatch.setattr(
        deps,
        "verify_supabase_token_with_api",
        lambda token: {"id": "supa-pr3-1", "email": "pr3@example.com"},
    )
    monkeypatch.setattr(mentor_api, "SessionLocal", TrackedSession)

    gw = AIGateway()
    monkeypatch.setattr(gw, "_resolve_models", lambda task, model_override=None: ["m1"])
    from app.services.mentor import service as mentor_service
    monkeypatch.setattr(mentor_service, "ai_gateway", gw)

    async def ok_stream(*, model, contents, config):
        async def _sdk_gen():
            yield SimpleNamespace(text="Complete answer")
        return _sdk_gen()

    gw.client.aio.models.generate_content_stream = ok_stream

    # Force persistence failure inside _persist_completed_message_sync
    def failing_persist(*, convo_id, user_id, reply_text, request_id):
        mentor_api.logger.error("[Stream] Finalization persistence failed request_id=%s chars=%d: simulated DB outage", request_id, len(reply_text))
        return None

    monkeypatch.setattr(mentor_api, "_persist_completed_message_sync", failing_persist)

    app = FastAPI()
    app.add_middleware(RequestDeadlineMiddleware)
    app.include_router(mentor_api.router, prefix="/api/v1/mentor")

    with caplog.at_level("ERROR", logger="placementos.mentor.api"):
        sent = await _run_asgi_stream(
            app,
            f"/api/v1/mentor/conversations/{cid}/stream",
            {"content": "what is my roadmap"},
            asyncio.Event(),
        )

    body_text = b"".join(m.get("body", b"") for m in sent if m["type"] == "http.response.body").decode("utf-8")
    assert '"Complete answer"' in body_text
    assert '"done": true' not in body_text
    assert "req-pr3-test" in caplog.text
    assert db_state["open"] == 0
