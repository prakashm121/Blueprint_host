import os
import sys

BACKEND_ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))
if BACKEND_ROOT not in sys.path:
    sys.path.insert(0, BACKEND_ROOT)

import httpx
import pytest

from main import app
from app.api import hub as hub_api
from app.api.deps import get_current_user
from app.core import cache as core_cache
from app.core import rate_limit
from app.core.config import settings
from app.db.session import get_db
from app.models.user import User


def _dummy_db():
    yield None


@pytest.fixture(autouse=True)
def clean_limits(monkeypatch):
    with rate_limit._lock:
        rate_limit._windows.clear()
    monkeypatch.setattr(settings, "CACHE_BACKEND", "memory")
    monkeypatch.setattr(core_cache, "redis_client", None)
    yield
    with rate_limit._lock:
        rate_limit._windows.clear()


@pytest.mark.anyio
async def test_quiz_generate_stream_requires_auth():
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
        r = await client.post(
            "/api/v1/hub/quiz/generate/stream",
            json={"section": None, "topic": "Spring Boot", "difficulty": "Medium"},
        )
        assert r.status_code == 401


@pytest.mark.anyio
async def test_quiz_generate_stream_resolves_scope_and_enforces_burst_and_daily_quotas(monkeypatch):
    calls = []

    async def fake_stream_generate_questions(*, db, section, topic, difficulty, role=None, category=None, skill=None):
        calls.append({"section": section, "topic": topic, "difficulty": difficulty})
        yield 'data: {"status": "complete", "inserted": 5}\n\n'

    monkeypatch.setattr(hub_api, "stream_generate_questions", fake_stream_generate_questions)
    monkeypatch.setattr(settings, "QUIZ_GENERATION_PER_MINUTE", 3)
    monkeypatch.setattr(settings, "QUIZ_GENERATION_DAILY_LIMIT", 5)

    active_user = {"obj": User(id=101, email="u1@example.com", full_name="User 1")}
    app.dependency_overrides[get_db] = _dummy_db
    app.dependency_overrides[get_current_user] = lambda: active_user["obj"]

    try:
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
            # 1. Sub-topic chosen without section card -> 200
            r1 = await client.post(
                "/api/v1/hub/quiz/generate/stream",
                json={"section": None, "topic": "Spring Boot", "difficulty": "Medium"},
            )
            assert r1.status_code == 200
            assert calls[-1] == {"section": "Backend", "topic": "Spring Boot", "difficulty": "Medium"}

            # 2. "All" sent for section, topic, difficulty -> 200
            r2 = await client.post(
                "/api/v1/hub/quiz/generate/stream",
                json={"section": "All", "topic": "All", "difficulty": "All"},
            )
            assert r2.status_code == 200
            assert calls[-1]["difficulty"] == "Medium"

            # 3. Genuinely mismatched topic for an explicit section still returns 400
            #    and MUST NOT consume daily quota
            r4 = await client.post(
                "/api/v1/hub/quiz/generate/stream",
                json={"section": "Backend", "topic": "Binary Search", "difficulty": "Medium"},
            )
            assert r4.status_code == 400

            # 4. Burst limit tripped on 4th request within 60s -> 429
            r_burst = await client.post(
                "/api/v1/hub/quiz/generate/stream",
                json={"section": "backend", "topic": "fastapi", "difficulty": "hard"},
            )
            assert r_burst.status_code == 429
            assert "retry-after" in r_burst.headers

            # 5. Another user has independent burst + daily quotas
            active_user["obj"] = User(id=202, email="u2@example.com", full_name="User 2")
            r_u2 = await client.post(
                "/api/v1/hub/quiz/generate/stream",
                json={"section": "backend", "topic": "fastapi", "difficulty": "hard"},
            )
            assert r_u2.status_code == 200
            assert calls[-1] == {"section": "Backend", "topic": "FastAPI", "difficulty": "Hard"}

            # 6. Exhaust daily quota cleanly without hitting burst (raise burst temporarily)
            monkeypatch.setattr(settings, "QUIZ_GENERATION_PER_MINUTE", 20)
            monkeypatch.setattr(settings, "QUIZ_GENERATION_DAILY_LIMIT", 2)
            r_u2_b = await client.post(
                "/api/v1/hub/quiz/generate/stream",
                json={"section": "Backend", "topic": "FastAPI", "difficulty": "Easy"},
            )
            assert r_u2_b.status_code == 200
            r_u2_c = await client.post(
                "/api/v1/hub/quiz/generate/stream",
                json={"section": "Backend", "topic": "FastAPI", "difficulty": "Medium"},
            )
            assert r_u2_c.status_code == 429
            assert "Daily quiz generation limit" in r_u2_c.json()["detail"]
    finally:
        app.dependency_overrides.pop(get_db, None)
        app.dependency_overrides.pop(get_current_user, None)
