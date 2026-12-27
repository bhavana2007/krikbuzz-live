import time

import pytest
import pytest_asyncio
from httpx import ASGITransport, AsyncClient
from sqlalchemy import URL, create_engine
from sqlalchemy.orm import Session, sessionmaker

import app.services.ai as ai
from app.core.db import initialize_database
from app.main import create_app
from app.models.entities import Match
from app.services.ai import GeminiUnavailable


@pytest.fixture
def database(tmp_path):
    database_path = tmp_path / "test.sqlite"
    test_engine = create_engine(
        URL.create("sqlite", database=str(database_path)),
        connect_args={"check_same_thread": False},
    )
    initialize_database(test_engine)
    factory = sessionmaker(bind=test_engine, expire_on_commit=False)
    with factory() as db:
        db.add_all(
            [
                Match(id="demo", team_a="Mumbai", team_b="Chennai", max_overs=20),
                Match(id="other", team_a="North", team_b="South", max_overs=20),
            ]
        )
        db.commit()
    yield test_engine, factory
    test_engine.dispose()


@pytest.fixture
def local_moderation_factory():
    return _TestChatModerator


@pytest.fixture
def app(database, local_moderation_factory):
    test_engine, factory = database
    return create_app(
        session_factory=factory,
        db_engine=test_engine,
        simulator_enabled=False,
        poll_interval=0.01,
        moderation_model_factory=local_moderation_factory,
    )


@pytest_asyncio.fixture
async def client(app):
    async with app.router.lifespan_context(app):
        async with AsyncClient(
            transport=ASGITransport(app=app),
            base_url="http://testserver",
        ) as test_client:
            yield test_client


@pytest_asyncio.fixture
async def started_app(app):
    async with app.router.lifespan_context(app):
        yield app


@pytest.fixture
def session_factory(database) -> sessionmaker[Session]:
    return database[1]


class _TestChatModerator:
    async def moderate(self, message: str) -> bool:
        return bool(message.strip())

    def close(self) -> None:
        return None


@pytest.fixture(autouse=True)
def mock_gemini(monkeypatch):
    async def unavailable(prompt: str):
        if not prompt:
            raise AssertionError("Expected a non-empty Gemini prompt")
        raise GeminiUnavailable("Gemini is mocked in automated tests")

    async def unavailable_with_source(prompt: str):
        if not prompt:
            raise AssertionError("Expected a non-empty AI prompt")
        raise GeminiUnavailable("AI generation is mocked in automated tests")

    monkeypatch.setattr(ai.settings, "ai_provider", "gemini")
    monkeypatch.setattr(ai.settings, "groq_api_key", "")
    monkeypatch.setattr(
        ai, "_background_generation_tokens", float(ai._BACKGROUND_AI_BURST)
    )
    monkeypatch.setattr(
        ai, "_background_generation_updated_at", time.monotonic()
    )
    monkeypatch.setattr(ai, "_rate_limit_until", 0.0)
    monkeypatch.setattr(ai, "_rate_limit_duration", 0.0)
    monkeypatch.setattr(ai, "_model_circuit_until", {})
    monkeypatch.setattr(ai, "_groq_rate_limit_until", 0.0)
    monkeypatch.setattr(ai, "_groq_rate_limit_duration", 0.0)
    monkeypatch.setattr(ai, "_groq_model_circuit_until", {})
    monkeypatch.setattr(ai, "_groq_auth_circuit_until", 0.0)
    monkeypatch.setattr("app.services.ai.generate_text", unavailable)
    monkeypatch.setattr("app.services.ai_features.generate_text", unavailable)
    monkeypatch.setattr("app.services.ai_features.generate_text_with_source", unavailable_with_source)
    monkeypatch.setattr("app.api.engagement.generate_text", unavailable)
    monkeypatch.setattr("app.api.engagement.generate_text_with_source", unavailable_with_source)
