import json
import time

import httpx
import pytest

import app.services.ai as ai
from app.services.ai import generate_text as real_generate_text


def _models_response(*names: str) -> httpx.Response:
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


def test_retry_info_429_opens_bounded_generation_circuit(monkeypatch):
    monkeypatch.setattr(ai, "_rate_limit_until", 0.0)
    response = httpx.Response(
        429,
        json={
            "error": {
                "details": [
                    {
                        "@type": "type.googleapis.com/google.rpc.RetryInfo",
                        "retryDelay": "12546s",
                    }
                ]
            }
        },
    )

    retry_after = ai._open_rate_limit(response)

    assert retry_after == 12_546
    assert 12_545 < ai._rate_limit_remaining() <= 12_546


def test_background_generation_budget_refills_but_preserves_interactive_capacity(
    monkeypatch,
):
    monkeypatch.setattr(ai, "_background_generation_tokens", 0.0)
    monkeypatch.setattr(
        ai, "_background_generation_updated_at", time.monotonic()
    )

    assert ai.reserve_background_generation() is False

    monkeypatch.setattr(
        ai,
        "_background_generation_updated_at",
        time.monotonic() - ai._BACKGROUND_AI_REFILL_SECONDS,
    )
    assert ai.reserve_background_generation() is True
    assert ai.reserve_background_generation() is False


@pytest.mark.asyncio
async def test_gemini_generate_content_request_uses_configured_api_contract(
    monkeypatch,
):
    observed = []
    monkeypatch.setattr(ai.settings, "gemini_api_key", "test-api-key")
    monkeypatch.setattr(ai.settings, "gemini_model", "gemini-test-flash")

    def handle(request):
        observed.append(request)
        if request.method == "GET":
            return _models_response("gemini-test-flash")
        return httpx.Response(
            200,
            json={
                "candidates": [
                    {"content": {"parts": [{"text": "Verified response"}]}}
                ]
            },
        )

    transport = httpx.MockTransport(handle)
    monkeypatch.setattr(
        ai,
        "_create_client",
        lambda: httpx.AsyncClient(transport=transport, timeout=8.0),
    )

    try:
        assert await real_generate_text("Use verified facts only.") == "Verified response"
        assert [request.method for request in observed] == ["GET", "POST"]
        assert observed[0].url.path == "/v1beta/models"
        assert observed[0].headers["x-goog-api-key"] == "test-api-key"
        request = observed[1]
        assert request.method == "POST"
        assert request.url.path.endswith(
            "/v1beta/models/gemini-test-flash:generateContent"
        )
        assert request.headers["x-goog-api-key"] == "test-api-key"
        assert json.loads(request.content) == {
            "contents": [{"parts": [{"text": "Use verified facts only."}]}]
        }
    finally:
        await ai.close_clients()


@pytest.mark.asyncio
async def test_gemini_retries_rate_limit_then_returns_text(monkeypatch):
    statuses = iter((429, 200))
    monkeypatch.setattr(ai.settings, "gemini_api_key", "test-api-key")
    monkeypatch.setattr(ai.settings, "gemini_model", "auto")
    waits = []

    async def no_wait(seconds):
        waits.append(seconds)
        return None

    monkeypatch.setattr(ai.asyncio, "sleep", no_wait)

    def handle(request):
        if request.method == "GET":
            return _models_response("gemini-test-flash")
        status = next(statuses)
        if status == 429:
            return httpx.Response(429, headers={"Retry-After": "1"})
        return httpx.Response(
            200,
            json={"candidates": [{"content": {"parts": [{"text": "Recovered"}]}}]},
        )

    transport = httpx.MockTransport(handle)
    monkeypatch.setattr(
        ai,
        "_create_client",
        lambda: httpx.AsyncClient(transport=transport, timeout=8.0),
    )
    try:
        assert await real_generate_text("prompt") == "Recovered"
        assert waits == [1.0]
    finally:
        await ai.close_clients()


@pytest.mark.asyncio
async def test_gemini_long_rate_limit_opens_global_circuit(monkeypatch):
    requests = []
    monkeypatch.setattr(ai.settings, "gemini_api_key", "test-api-key")
    monkeypatch.setattr(ai.settings, "gemini_model", "auto")
    monkeypatch.setattr(ai, "_rate_limit_until", 0.0)
    monkeypatch.setattr(ai, "_model_circuit_until", {})

    def handle(request):
        requests.append(request)
        if request.method == "GET":
            return _models_response("gemini-test-flash-lite")
        return httpx.Response(
            429,
            json={
                "error": {
                    "details": [
                        {
                            "@type": "type.googleapis.com/google.rpc.RetryInfo",
                            "retryDelay": "12546s",
                        }
                    ]
                }
            },
        )

    transport = httpx.MockTransport(handle)
    monkeypatch.setattr(
        ai,
        "_create_client",
        lambda: httpx.AsyncClient(transport=transport, timeout=8.0),
    )
    try:
        with pytest.raises(ai.GeminiUnavailable, match="HTTP 429"):
            await real_generate_text("first prompt")
        with pytest.raises(ai.GeminiUnavailable, match="rate limited"):
            await real_generate_text("second prompt")
        assert [request.method for request in requests].count("POST") == 1
        assert ai._rate_limit_remaining() > 12_000
    finally:
        await ai.close_clients()


@pytest.mark.asyncio
async def test_model_discovery_cache_and_404_circuit_choose_available_fallback(
    monkeypatch,
):
    monkeypatch.setattr(ai.settings, "gemini_api_key", "test-api-key")
    monkeypatch.setattr(ai.settings, "gemini_model", "auto")
    monkeypatch.setattr(ai, "_model_circuit_until", {})
    requests = []

    def handle(request):
        requests.append(request)
        if request.method == "GET":
            return _models_response(
                "gemini-test-flash-lite",
                "gemini-test-flash",
            )
        if request.url.path.endswith("gemini-test-flash-lite:generateContent"):
            return httpx.Response(404)
        return httpx.Response(
            200,
            json={"candidates": [{"content": {"parts": [{"text": "Fallback"}]}}]},
        )

    transport = httpx.MockTransport(handle)
    monkeypatch.setattr(
        ai,
        "_create_client",
        lambda: httpx.AsyncClient(transport=transport, timeout=8.0),
    )
    try:
        with pytest.raises(ai.GeminiUnavailable):
            await real_generate_text("first prompt")
        assert await real_generate_text("second prompt") == "Fallback"
        assert [request.method for request in requests].count("GET") == 2
        assert sum(
            request.url.path.endswith("gemini-test-flash-lite:generateContent")
            for request in requests
        ) == 1
        assert sum(
            request.url.path.endswith("gemini-test-flash:generateContent")
            for request in requests
        ) == 1
    finally:
        await ai.close_clients()


@pytest.mark.asyncio
async def test_gemini_unavailable_without_key_fails_explicitly(monkeypatch):
    monkeypatch.setattr(ai.settings, "gemini_api_key", "")
    with pytest.raises(ai.GeminiUnavailable):
        await real_generate_text("prompt")
