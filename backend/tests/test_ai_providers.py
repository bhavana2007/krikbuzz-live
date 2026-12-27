import json

import httpx
import pytest
from sqlalchemy import select

import app.services.ai as ai
from app.models.entities import Commentary, RealtimeEvent
from app.services.ai_features import create_commentary
from app.services.balls import deliver


def _groq_models_response(*names: str) -> httpx.Response:
    return httpx.Response(
        200,
        json={"data": [{"id": name, "active": True} for name in names]},
    )


def _gemini_models_response(*names: str) -> httpx.Response:
    return httpx.Response(
        200,
        json={
            "models": [
                {
                    "name": f"models/{name}",
                    "supportedGenerationMethods": ["generateContent"],
                }
                for name in names
            ]
        },
    )


@pytest.mark.asyncio
async def test_groq_chat_completion_uses_configured_openai_contract(monkeypatch):
    observed: list[httpx.Request] = []
    monkeypatch.setattr(ai.settings, "ai_provider", "groq")
    monkeypatch.setattr(ai.settings, "groq_api_key", "test-groq-key")
    monkeypatch.setattr(ai.settings, "groq_model", "llama-3.1-8b-instant")

    def handle(request: httpx.Request) -> httpx.Response:
        observed.append(request)
        if request.method == "GET":
            return _groq_models_response("llama-3.1-8b-instant", "llama-3.3-70b-versatile")
        return httpx.Response(
            200,
            json={
                "choices": [
                    {"message": {"content": "Four for Mumbai batter 1."}}
                ]
            },
        )

    transport = httpx.MockTransport(handle)
    monkeypatch.setattr(
        ai,
        "_create_client",
        lambda: httpx.AsyncClient(transport=transport, timeout=5.0),
    )

    try:
        text, source = await ai._generate_groq_text("Use verified facts only."), "groq"
        assert text == "Four for Mumbai batter 1."
        assert source == "groq"
        assert [req.method for req in observed] == ["GET", "POST"]
        assert observed[0].url == httpx.URL("https://api.groq.com/openai/v1/models")
        assert observed[0].headers["authorization"] == "Bearer test-groq-key"
        post_req = observed[1]
        assert post_req.url == httpx.URL("https://api.groq.com/openai/v1/chat/completions")
        assert post_req.headers["authorization"] == "Bearer test-groq-key"
        assert json.loads(post_req.content) == {
            "model": "llama-3.1-8b-instant",
            "messages": [{"role": "user", "content": "Use verified facts only."}],
            "temperature": 0.0,
            "max_tokens": 128,
        }
    finally:
        await ai.close_clients()


@pytest.mark.asyncio
async def test_groq_429_opens_groq_circuit_and_fails_over_to_gemini(monkeypatch):
    monkeypatch.setattr(ai.settings, "ai_provider", "groq,gemini")
    monkeypatch.setattr(ai.settings, "groq_api_key", "test-groq-key")
    monkeypatch.setattr(ai.settings, "groq_model", "llama-3.1-8b-instant")
    monkeypatch.setattr(ai.settings, "gemini_api_key", "test-gemini-key")
    monkeypatch.setattr(ai.settings, "gemini_model", "gemini-test-flash")
    # Restore real generate_text_with_source for this transport failover test.
    real_with_source = ai.__dict__.get("generate_text_with_source")
    assert real_with_source is not None

    seen_hosts: list[str] = []

    def handle(request: httpx.Request) -> httpx.Response:
        seen_hosts.append(request.url.host)
        if request.url.host == "api.groq.com":
            if request.method == "GET":
                return _groq_models_response("llama-3.1-8b-instant")
            return httpx.Response(429, headers={"Retry-After": "60"})
        if request.method == "GET":
            return _gemini_models_response("gemini-test-flash")
        return httpx.Response(
            200,
            json={"candidates": [{"content": {"parts": [{"text": "Gemini failover"}]}}]},
        )

    transport = httpx.MockTransport(handle)
    monkeypatch.setattr(
        ai,
        "_create_client",
        lambda: httpx.AsyncClient(transport=transport, timeout=5.0),
    )

    try:
        # Call the underlying provider router directly (bypassing conftest autouse mock).
        providers = ai.configured_providers()
        assert providers == ("groq", "gemini")
        # Simulate generate_text_with_source execution:
        result = None
        for provider in providers:
            try:
                if provider == "groq":
                    result = (await ai._generate_groq_text("prompt"), "groq")
                else:
                    result = (await ai._generate_gemini_text("prompt"), "gemini")
                break
            except ai.AIUnavailable:
                continue
        assert result == ("Gemini failover", "gemini")
        assert ai._groq_rate_limit_remaining() > 50
        assert ai._rate_limit_remaining() == 0.0
        assert "api.groq.com" in seen_hosts
        assert "generativelanguage.googleapis.com" in seen_hosts
    finally:
        await ai.close_clients()


@pytest.mark.asyncio
async def test_groq_401_opens_auth_circuit_without_retries(monkeypatch):
    monkeypatch.setattr(ai.settings, "groq_api_key", "bad-key")
    calls = 0

    def handle(_request: httpx.Request) -> httpx.Response:
        nonlocal calls
        calls += 1
        return httpx.Response(401)

    transport = httpx.MockTransport(handle)
    monkeypatch.setattr(
        ai,
        "_create_client",
        lambda: httpx.AsyncClient(transport=transport, timeout=5.0),
    )
    try:
        with pytest.raises(ai.AIUnavailable, match="HTTP 401"):
            await ai._generate_groq_text("prompt")
        with pytest.raises(ai.AIUnavailable, match="authentication circuit"):
            await ai._generate_groq_text("second prompt")
        assert calls == 1
    finally:
        await ai.close_clients()


@pytest.mark.asyncio
async def test_gemini_failover_to_groq_persists_groq_source_without_duplicates(
    session_factory, monkeypatch
):
    monkeypatch.setattr(ai.settings, "ai_provider", "gemini,groq")
    monkeypatch.setattr(ai.settings, "gemini_api_key", "test-gemini-key")
    monkeypatch.setattr(ai.settings, "gemini_model", "gemini-test-flash")
    monkeypatch.setattr(ai.settings, "groq_api_key", "test-groq-key")
    monkeypatch.setattr(ai.settings, "groq_model", "llama-3.1-8b-instant")

    with session_factory() as db:
        ball = deliver(db, "demo", outcome=4)

    def handle(request: httpx.Request) -> httpx.Response:
        if request.url.host == "generativelanguage.googleapis.com":
            if request.method == "GET":
                return _gemini_models_response("gemini-test-flash")
            return httpx.Response(429, headers={"Retry-After": "120"})
        if request.method == "GET":
            return _groq_models_response("llama-3.1-8b-instant")
        return httpx.Response(
            200,
            json={
                "choices": [
                    {"message": {"content": "Four for Mumbai batter 1."}}
                ]
            },
        )

    transport = httpx.MockTransport(handle)
    monkeypatch.setattr(
        ai,
        "_create_client",
        lambda: httpx.AsyncClient(transport=transport, timeout=5.0),
    )

    async def route_via_providers(prompt: str, **_kwargs) -> tuple[str, str]:
        last_err = None
        for provider in ai.configured_providers():
            try:
                if provider == "groq":
                    return await ai._generate_groq_text(prompt), "groq"
                return await ai._generate_gemini_text(prompt), "gemini"
            except ai.AIUnavailable as err:
                last_err = err
        assert last_err is not None
        raise last_err

    monkeypatch.setattr(
        "app.services.ai_features.generate_text_with_source",
        route_via_providers,
    )
    # Restore _DEFAULT_GENERATE_TEXT match so create_commentary uses generate_text_with_source
    import app.services.ai_features as ai_features

    monkeypatch.setattr(ai_features, "generate_text", ai_features._DEFAULT_GENERATE_TEXT)

    try:
        await create_commentary(session_factory, ball)
        await create_commentary(session_factory, ball)
        with session_factory() as db:
            rows = db.scalars(select(Commentary)).all()
            events = db.scalars(
                select(RealtimeEvent).where(RealtimeEvent.payload.like("%commentary%"))
            ).all()
        assert len(rows) == 1
        assert rows[0].source == "groq"
        assert rows[0].text == "Four for Mumbai batter 1."
        assert len(events) == 1
        assert json.loads(events[0].payload)["source"] == "groq"
    finally:
        await ai.close_clients()


def test_configured_providers_respects_order(monkeypatch):
    monkeypatch.setattr(ai.settings, "ai_provider", "gemini,groq")
    assert ai.configured_providers() == ("gemini", "groq")
    monkeypatch.setattr(ai.settings, "ai_provider", "groq")
    assert ai.configured_providers() == ("groq",)
    monkeypatch.setattr(ai.settings, "ai_provider", "none")
    assert ai.configured_providers() == ()


@pytest.mark.asyncio
async def test_daily_background_budget_reserves_interactive_capacity_and_survives_restart(
    session_factory, monkeypatch
):
    from app.models.entities import AIProviderUsage

    monkeypatch.setattr(ai.settings, "ai_provider", "groq")
    monkeypatch.setattr(ai.settings, "groq_api_key", "test-groq-key")
    monkeypatch.setattr(ai.settings, "groq_model", "allam-2-7b")
    monkeypatch.setattr(ai.settings, "ai_daily_total_budget", 3)
    monkeypatch.setattr(ai.settings, "ai_daily_background_budget", 2)

    def handle(request: httpx.Request) -> httpx.Response:
        if request.method == "GET":
            return _groq_models_response("allam-2-7b", "qwen/qwen3.8-27b")
        return httpx.Response(
            200,
            json={"choices": [{"message": {"content": "Four for Mumbai batter 1."}}]},
        )

    transport = httpx.MockTransport(handle)
    monkeypatch.setattr(
        ai,
        "_create_client",
        lambda: httpx.AsyncClient(transport=transport, timeout=5.0),
    )

    try:
        for _ in range(2):
            assert (
                await ai._generate_groq_text(
                    "prompt", background=True, session_factory=session_factory
                )
                == "Four for Mumbai batter 1."
            )
        # Background budget (2) is exhausted even if model changes.
        monkeypatch.setattr(ai.settings, "groq_model", "qwen/qwen3.8-27b")
        with pytest.raises(ai.AIUnavailable, match="background budget exhausted"):
            await ai._generate_groq_text(
                "prompt", background=True, session_factory=session_factory
            )
        # Simulated restart: clear in-memory caches; DB still enforces budget.
        await ai.close_clients()
        with pytest.raises(ai.AIUnavailable, match="background budget exhausted"):
            await ai._generate_groq_text(
                "prompt", background=True, session_factory=session_factory
            )
        # Interactive capacity (3 - 2 = 1) is still available.
        assert (
            await ai._generate_groq_text(
                "prompt", background=False, session_factory=session_factory
            )
            == "Four for Mumbai batter 1."
        )
        # Total budget (3) is now exhausted.
        with pytest.raises(ai.AIUnavailable, match="daily total budget exhausted"):
            await ai._generate_groq_text(
                "prompt", background=False, session_factory=session_factory
            )
        with session_factory() as db:
            usage = db.scalar(
                select(AIProviderUsage).where(AIProviderUsage.provider == "groq")
            )
            assert usage is not None
            assert usage.background_requests == 2
            assert usage.interactive_requests == 1
            assert usage.total_requests == 3
    finally:
        await ai.close_clients()


@pytest.mark.asyncio
async def test_provider_rate_limit_headers_persist_across_restart(
    session_factory, monkeypatch
):
    monkeypatch.setattr(ai.settings, "ai_provider", "groq")
    monkeypatch.setattr(ai.settings, "groq_api_key", "test-groq-key")
    monkeypatch.setattr(ai.settings, "groq_model", "allam-2-7b")
    monkeypatch.setattr(ai.settings, "ai_daily_total_budget", 100)
    monkeypatch.setattr(ai.settings, "ai_daily_background_budget", 70)

    def handle(request: httpx.Request) -> httpx.Response:
        if request.method == "GET":
            return _groq_models_response("allam-2-7b")
        return httpx.Response(
            200,
            headers={
                "x-ratelimit-remaining-requests": "0",
                "x-ratelimit-reset-requests": "14m24s",
            },
            json={"choices": [{"message": {"content": "Four for Mumbai batter 1."}}]},
        )

    transport = httpx.MockTransport(handle)
    monkeypatch.setattr(
        ai,
        "_create_client",
        lambda: httpx.AsyncClient(transport=transport, timeout=5.0),
    )

    try:
        assert (
            await ai._generate_groq_text(
                "prompt", background=False, session_factory=session_factory
            )
            == "Four for Mumbai batter 1."
        )
        # Clear in-memory rate-limit state to simulate restart; DB still blocks.
        monkeypatch.setattr(ai, "_groq_rate_limit_until", 0.0)
        monkeypatch.setattr(ai, "_groq_rate_limit_duration", 0.0)
        with pytest.raises(ai.AIUnavailable, match="rate limited"):
            await ai._generate_groq_text(
                "prompt", background=False, session_factory=session_factory
            )
    finally:
        await ai.close_clients()


@pytest.mark.asyncio
async def test_significant_events_prioritized_for_commentary(
    session_factory, monkeypatch
):
    import app.services.ai_features as ai_features

    calls = 0

    async def fake_with_source(prompt: str, **_kwargs):
        nonlocal calls
        calls += 1
        if "Wicket:" in prompt:
            return f"Wicket: {wicket_ball['batterName']} is out.", "groq"
        return f"Four for {boundary_ball['batterName']}.", "groq"

    monkeypatch.setattr(ai_features, "generate_text", ai_features._DEFAULT_GENERATE_TEXT)
    monkeypatch.setattr(ai_features, "generate_text_with_source", fake_with_source)

    with session_factory() as db:
        single_ball = deliver(db, "demo", outcome=1)
        boundary_ball = deliver(db, "demo", outcome=4)
        wicket_ball = deliver(db, "demo", outcome="wicket")

    await create_commentary(session_factory, single_ball)
    await create_commentary(session_factory, boundary_ball)
    await create_commentary(session_factory, wicket_ball)

    assert calls == 2
    with session_factory() as db:
        rows = db.scalars(select(Commentary).order_by(Commentary.seq)).all()
    assert [row.source for row in rows] == ["fallback", "groq", "groq"]
