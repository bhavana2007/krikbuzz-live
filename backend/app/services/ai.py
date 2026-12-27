import asyncio
import logging
import re
import threading
import time
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from weakref import WeakKeyDictionary

import httpx
from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session, sessionmaker

from app.core.config import settings
from app.models.entities import AIProviderUsage, utcnow

logger = logging.getLogger(__name__)

_API_ROOT = "https://generativelanguage.googleapis.com/v1beta"
_LIST_MODELS_URL = f"{_API_ROOT}/models"
_GROQ_API_ROOT = "https://api.groq.com/openai/v1"
_GROQ_LIST_MODELS_URL = f"{_GROQ_API_ROOT}/models"
_GROQ_CHAT_URL = f"{_GROQ_API_ROOT}/chat/completions"
_MODEL_CACHE_SECONDS = 600.0
_MODEL_DISCOVERY_RETRY_SECONDS = 15.0
_MODEL_CIRCUIT_SECONDS = 300.0
_RATE_LIMIT_DEFAULT_SECONDS = 30.0
_RATE_LIMIT_MAX_SECONDS = 86_400.0
_MAX_INLINE_RETRY_SECONDS = 2.0
_MAX_RETRIES = 3
_MAX_MODEL_PAGES = 5
_BACKGROUND_AI_BURST = 2
_BACKGROUND_AI_REFILL_SECONDS = 15.0


@dataclass
class _ModelCache:
    models: tuple[str, ...] = ()
    expires_at: float = 0.0
    lock: asyncio.Lock = field(default_factory=asyncio.Lock)


_clients: WeakKeyDictionary[asyncio.AbstractEventLoop, httpx.AsyncClient] = (
    WeakKeyDictionary()
)
_model_caches: WeakKeyDictionary[asyncio.AbstractEventLoop, _ModelCache] = (
    WeakKeyDictionary()
)
_groq_model_caches: WeakKeyDictionary[asyncio.AbstractEventLoop, _ModelCache] = (
    WeakKeyDictionary()
)
_model_caches_lock = threading.Lock()
_circuit_lock = threading.Lock()
_model_circuit_until: dict[str, float] = {}
_groq_model_circuit_until: dict[str, float] = {}
_groq_auth_circuit_until = 0.0
_rate_limit_until = 0.0
_rate_limit_duration = 0.0
_groq_rate_limit_until = 0.0
_groq_rate_limit_duration = 0.0
_background_generation_lock = threading.Lock()
_budget_lock = threading.Lock()
_background_generation_tokens = float(_BACKGROUND_AI_BURST)
_background_generation_updated_at = time.monotonic()
_default_session_factory: sessionmaker[Session] | None = None


class AIUnavailable(RuntimeError):
    def __init__(self, message: str, retry_after: float | None = None) -> None:
        super().__init__(message)
        self.retry_after = retry_after


GeminiUnavailable = AIUnavailable


def _create_client() -> httpx.AsyncClient:
    return httpx.AsyncClient(
        timeout=httpx.Timeout(5.0, connect=2.0),
        limits=httpx.Limits(max_connections=8, max_keepalive_connections=4),
    )


def _get_client() -> httpx.AsyncClient:
    loop = asyncio.get_running_loop()
    client = _clients.get(loop)
    if client is None or client.is_closed:
        client = _create_client()
        _clients[loop] = client
    return client


def _get_model_cache(
    caches: WeakKeyDictionary[asyncio.AbstractEventLoop, _ModelCache] = _model_caches,
) -> _ModelCache:
    loop = asyncio.get_running_loop()
    with _model_caches_lock:
        cache = caches.get(loop)
        if cache is None:
            cache = _ModelCache()
            caches[loop] = cache
        return cache


_DURATION_PART_RE = re.compile(r"(\d+(?:\.\d+)?)\s*([hms])", re.IGNORECASE)


def _parse_duration_seconds(raw: str | None) -> float | None:
    if raw is None:
        return None
    text = str(raw).strip()
    if not text:
        return None
    try:
        return min(_RATE_LIMIT_MAX_SECONDS, max(0.0, float(text)))
    except ValueError:
        pass
    parts = _DURATION_PART_RE.findall(text)
    if not parts:
        return None
    total = 0.0
    for amount, unit in parts:
        multiplier = 3600.0 if unit.lower() == "h" else 60.0 if unit.lower() == "m" else 1.0
        total += float(amount) * multiplier
    return min(_RATE_LIMIT_MAX_SECONDS, max(0.0, total))


def _response_retry_after(response: httpx.Response) -> float | None:
    retry_after = response.headers.get("Retry-After")
    if retry_after is None:
        try:
            details = response.json().get("error", {}).get("details", [])
            retry_after = next(
                (
                    item["retryDelay"]
                    for item in details
                    if isinstance(item, dict) and "retryDelay" in item
                ),
                None,
            )
        except (AttributeError, TypeError, ValueError):
            retry_after = None
    return _parse_duration_seconds(retry_after)


def _as_utc(value: datetime | None) -> datetime | None:
    if value is None:
        return None
    return value.replace(tzinfo=timezone.utc) if value.tzinfo is None else value.astimezone(timezone.utc)


def _get_or_create_usage(db: Session, provider: str, usage_date: str) -> AIProviderUsage:
    row = db.scalar(
        select(AIProviderUsage).where(
            AIProviderUsage.provider == provider,
            AIProviderUsage.usage_date == usage_date,
        )
    )
    if row is not None:
        return row
    row = AIProviderUsage(provider=provider, usage_date=usage_date)
    db.add(row)
    try:
        db.commit()
        db.refresh(row)
        return row
    except IntegrityError:
        db.rollback()
        existing = db.scalar(
            select(AIProviderUsage).where(
                AIProviderUsage.provider == provider,
                AIProviderUsage.usage_date == usage_date,
            )
        )
        assert existing is not None
        return existing


def _check_provider_budget(
    session_factory: sessionmaker[Session] | None,
    provider: str,
    *,
    background: bool,
) -> None:
    factory = session_factory or _default_session_factory
    if factory is None:
        return
    now = utcnow()
    usage_date = now.strftime("%Y-%m-%d")
    with _budget_lock, factory() as db:
        row = _get_or_create_usage(db, provider, usage_date)
        limited_until = _as_utc(row.rate_limited_until)
        if limited_until is not None and limited_until > now:
            remaining = max(1.0, (limited_until - now).total_seconds())
            raise AIUnavailable(
                f"{provider.title()} is rate limited for approximately {int(remaining)} seconds",
                retry_after=remaining,
            )
        if (
            settings.ai_daily_total_budget > 0
            and row.total_requests >= settings.ai_daily_total_budget
        ):
            raise AIUnavailable(f"{provider.title()} daily total budget exhausted")
        if (
            background
            and settings.ai_daily_background_budget > 0
            and row.background_requests >= settings.ai_daily_background_budget
        ):
            raise AIUnavailable(f"{provider.title()} daily background budget exhausted")


def _consume_provider_budget(
    session_factory: sessionmaker[Session] | None,
    provider: str,
    *,
    background: bool,
) -> None:
    factory = session_factory or _default_session_factory
    if factory is None:
        return
    now = utcnow()
    usage_date = now.strftime("%Y-%m-%d")
    with _budget_lock, factory() as db:
        row = _get_or_create_usage(db, provider, usage_date)
        limited_until = _as_utc(row.rate_limited_until)
        if limited_until is not None and limited_until > now:
            remaining = max(1.0, (limited_until - now).total_seconds())
            raise AIUnavailable(
                f"{provider.title()} is rate limited for approximately {int(remaining)} seconds",
                retry_after=remaining,
            )
        if (
            settings.ai_daily_total_budget > 0
            and row.total_requests >= settings.ai_daily_total_budget
        ):
            raise AIUnavailable(f"{provider.title()} daily total budget exhausted")
        if (
            background
            and settings.ai_daily_background_budget > 0
            and row.background_requests >= settings.ai_daily_background_budget
        ):
            raise AIUnavailable(f"{provider.title()} daily background budget exhausted")
        row.total_requests += 1
        if background:
            row.background_requests += 1
        else:
            row.interactive_requests += 1
        row.updated_at = now
        db.commit()


def _persist_provider_rate_limit(
    session_factory: sessionmaker[Session] | None,
    provider: str,
    retry_after: float,
) -> None:
    factory = session_factory or _default_session_factory
    if factory is None or retry_after <= 0:
        return
    now = utcnow()
    usage_date = now.strftime("%Y-%m-%d")
    deadline = now + timedelta(seconds=min(_RATE_LIMIT_MAX_SECONDS, retry_after))
    with _budget_lock, factory() as db:
        row = _get_or_create_usage(db, provider, usage_date)
        existing = _as_utc(row.rate_limited_until)
        if existing is None or deadline > existing:
            row.rate_limited_until = deadline
            row.updated_at = now
            db.commit()


def _record_provider_headers(
    session_factory: sessionmaker[Session] | None,
    provider: str,
    response: httpx.Response,
) -> None:
    remaining_raw = response.headers.get("x-ratelimit-remaining-requests")
    if remaining_raw is None:
        return
    try:
        remaining = int(float(remaining_raw.strip()))
    except ValueError:
        return
    if remaining > 0:
        return
    reset_seconds = (
        _parse_duration_seconds(response.headers.get("x-ratelimit-reset-requests"))
        or _RATE_LIMIT_DEFAULT_SECONDS
    )
    if provider == "groq":
        now = time.monotonic()
        with _circuit_lock:
            global _groq_rate_limit_duration, _groq_rate_limit_until
            if now + reset_seconds > _groq_rate_limit_until:
                _groq_rate_limit_until = now + reset_seconds
                _groq_rate_limit_duration = reset_seconds
    _persist_provider_rate_limit(session_factory, provider, reset_seconds)


def _retry_delay(response: httpx.Response | None, attempt: int) -> float:
    fallback = min(1.0, 0.2 * (2**attempt))
    if response is None:
        return fallback
    retry_after = _response_retry_after(response)
    if retry_after is None:
        return fallback
    return min(_MAX_INLINE_RETRY_SECONDS, retry_after)


def _rate_limit_remaining() -> float:
    with _circuit_lock:
        return min(
            _RATE_LIMIT_MAX_SECONDS,
            _rate_limit_duration,
            max(0.0, _rate_limit_until - time.monotonic()),
        )


def reserve_background_generation() -> bool:
    global _background_generation_tokens, _background_generation_updated_at
    now = time.monotonic()
    with _background_generation_lock:
        elapsed = max(0.0, now - _background_generation_updated_at)
        _background_generation_tokens = min(
            float(_BACKGROUND_AI_BURST),
            _background_generation_tokens
            + elapsed / _BACKGROUND_AI_REFILL_SECONDS,
        )
        _background_generation_updated_at = now
        if _background_generation_tokens < 1.0:
            return False
        _background_generation_tokens -= 1.0
        return True


def _open_rate_limit(response: httpx.Response) -> float:
    global _rate_limit_duration, _rate_limit_until
    retry_after = _response_retry_after(response) or _RATE_LIMIT_DEFAULT_SECONDS
    retry_after = min(_RATE_LIMIT_MAX_SECONDS, retry_after)
    now = time.monotonic()
    with _circuit_lock:
        already_open = _rate_limit_until > now
        deadline = now + retry_after
        if deadline > _rate_limit_until:
            _rate_limit_until = deadline
            _rate_limit_duration = retry_after
    if not already_open:
        logger.warning(
            "Gemini returned HTTP 429; pausing generation for up to %s seconds",
            int(retry_after),
        )
    return retry_after


async def _request(
    method: str,
    url: str,
    *,
    headers: dict[str, str] | None = None,
    params: dict[str, str | int] | None = None,
    json_body: dict | None = None,
    provider_label: str = "Gemini",
    before_post: Callable[[], None] | None = None,
) -> httpx.Response:
    request_headers = (
        headers
        if headers is not None
        else {"x-goog-api-key": settings.gemini_api_key}
    )
    last_error: Exception | None = None
    for attempt in range(_MAX_RETRIES):
        if method == "POST" and before_post is not None:
            await asyncio.to_thread(before_post)
        try:
            response = await _get_client().request(
                method,
                url,
                headers=request_headers,
                params=params,
                json=json_body,
            )
        except httpx.HTTPError as error:
            last_error = error
            if attempt < _MAX_RETRIES - 1:
                await asyncio.sleep(_retry_delay(None, attempt))
                continue
            logger.warning(
                "%s transport failed after retries (%s)",
                provider_label,
                type(error).__name__,
            )
            raise AIUnavailable(f"{provider_label} request failed") from error

        if response.status_code == 429:
            retry_after = _response_retry_after(response)
            if (
                attempt < _MAX_RETRIES - 1
                and (retry_after is None or retry_after <= _MAX_INLINE_RETRY_SECONDS)
            ):
                await asyncio.sleep(_retry_delay(response, attempt))
                continue
            return response
        if response.status_code >= 500:
            last_error = AIUnavailable(
                f"{provider_label} returned HTTP {response.status_code}"
            )
            if attempt < _MAX_RETRIES - 1:
                await asyncio.sleep(_retry_delay(response, attempt))
                continue
        return response
    raise AIUnavailable(f"{provider_label} request failed") from last_error


def _model_identifier(name: str) -> str:
    return name.removeprefix("models/")


def _is_flash_model(model: str) -> bool:
    lowered = model.lower()
    return "flash" in lowered and (
        "flash-lite" in lowered or "flash" in lowered
    )


def _model_priority(model: str) -> tuple[int, int, str]:
    lowered = model.lower()
    is_preview = "preview" in lowered or "experimental" in lowered
    is_lite = "flash-lite" in lowered
    return (int(is_preview), 0 if is_lite else 1, lowered)


async def _fetch_models() -> tuple[str, ...]:
    models: set[str] = set()
    params: dict[str, str | int] = {"pageSize": 100}
    for _ in range(_MAX_MODEL_PAGES):
        response = await _request("GET", _LIST_MODELS_URL, params=params)
        if response.is_error:
            if response.status_code == 429:
                _open_rate_limit(response)
            logger.warning(
                "Gemini ListModels returned HTTP %s", response.status_code
            )
            raise GeminiUnavailable(
                f"Gemini ListModels returned HTTP {response.status_code}"
            )
        try:
            page = response.json()
            for model in page.get("models", []):
                name = _model_identifier(model.get("name", ""))
                methods = model.get("supportedGenerationMethods", [])
                if name and "generateContent" in methods and _is_flash_model(name):
                    models.add(name)
            page_token = page.get("nextPageToken")
        except (AttributeError, TypeError, ValueError) as error:
            raise GeminiUnavailable("Gemini ListModels returned an invalid response") from error
        if not page_token:
            break
        params = {"pageSize": 100, "pageToken": page_token}
    return tuple(sorted(models, key=_model_priority))


async def _available_models() -> tuple[str, ...]:
    cache = _get_model_cache()
    now = time.monotonic()
    if cache.expires_at > now:
        return cache.models
    async with cache.lock:
        now = time.monotonic()
        if cache.expires_at > now:
            return cache.models
        try:
            cache.models = await _fetch_models()
        except GeminiUnavailable:
            cache.expires_at = time.monotonic() + _MODEL_DISCOVERY_RETRY_SECONDS
            raise
        cache.expires_at = time.monotonic() + _MODEL_CACHE_SECONDS
        return cache.models


def _model_circuit_is_open(model: str, now: float) -> bool:
    with _circuit_lock:
        until = _model_circuit_until.get(model, 0.0)
        if until <= now:
            _model_circuit_until.pop(model, None)
            return False
        return True


def _open_model_circuit(model: str) -> None:
    now = time.monotonic()
    with _circuit_lock:
        already_open = _model_circuit_until.get(model, 0.0) > now
        _model_circuit_until[model] = now + _MODEL_CIRCUIT_SECONDS
    cache = _get_model_cache()
    cache.expires_at = 0.0
    if not already_open:
        logger.warning(
            "Gemini model %s returned HTTP 404; opening its circuit for %s seconds",
            model,
            int(_MODEL_CIRCUIT_SECONDS),
        )


def _select_model(models: tuple[str, ...]) -> str:
    now = time.monotonic()
    eligible = [
        model for model in models if not _model_circuit_is_open(model, now)
    ]
    preferred = _model_identifier(settings.gemini_model.strip())
    if preferred.lower() != "auto" and preferred in eligible:
        return preferred
    if eligible:
        return min(eligible, key=_model_priority)
    raise GeminiUnavailable("No eligible Gemini Flash model is currently available")


async def close_clients() -> None:
    clients = list(_clients.items())
    _clients.clear()
    with _model_caches_lock:
        _model_caches.clear()
        _groq_model_caches.clear()
    for loop, client in clients:
        if loop.is_closed() or client.is_closed:
            continue
        try:
            await client.aclose()
        except RuntimeError:
            pass


def _groq_rate_limit_remaining() -> float:
    with _circuit_lock:
        return min(
            _RATE_LIMIT_MAX_SECONDS,
            _groq_rate_limit_duration,
            max(0.0, _groq_rate_limit_until - time.monotonic()),
        )


def _open_groq_rate_limit(response: httpx.Response) -> float:
    global _groq_rate_limit_duration, _groq_rate_limit_until
    retry_after = _response_retry_after(response) or _RATE_LIMIT_DEFAULT_SECONDS
    retry_after = min(_RATE_LIMIT_MAX_SECONDS, retry_after)
    now = time.monotonic()
    with _circuit_lock:
        already_open = _groq_rate_limit_until > now
        deadline = now + retry_after
        if deadline > _groq_rate_limit_until:
            _groq_rate_limit_until = deadline
            _groq_rate_limit_duration = retry_after
    if not already_open:
        logger.warning(
            "Groq returned HTTP 429; pausing Groq generation for up to %s seconds",
            int(retry_after),
        )
    return retry_after


def _groq_auth_circuit_is_open(now: float) -> bool:
    with _circuit_lock:
        return _groq_auth_circuit_until > now


def _open_groq_auth_circuit() -> None:
    global _groq_auth_circuit_until
    now = time.monotonic()
    with _circuit_lock:
        already_open = _groq_auth_circuit_until > now
        _groq_auth_circuit_until = now + _MODEL_CIRCUIT_SECONDS
    if not already_open:
        logger.warning(
            "Groq authentication failed; opening Groq circuit for %s seconds",
            int(_MODEL_CIRCUIT_SECONDS),
        )


def _groq_model_circuit_is_open(model: str, now: float) -> bool:
    with _circuit_lock:
        until = _groq_model_circuit_until.get(model, 0.0)
        if until <= now:
            _groq_model_circuit_until.pop(model, None)
            return False
        return True


def _open_groq_model_circuit(model: str) -> None:
    now = time.monotonic()
    with _circuit_lock:
        already_open = _groq_model_circuit_until.get(model, 0.0) > now
        _groq_model_circuit_until[model] = now + _MODEL_CIRCUIT_SECONDS
    cache = _get_model_cache(_groq_model_caches)
    cache.expires_at = 0.0
    if not already_open:
        logger.warning(
            "Groq model %s returned HTTP 404; opening its circuit for %s seconds",
            model,
            int(_MODEL_CIRCUIT_SECONDS),
        )


def _is_groq_chat_model(model: str) -> bool:
    lowered = model.lower()
    excluded = ("whisper", "guard", "tts", "safeguard", "embedding", "orpheus")
    return not any(token in lowered for token in excluded)


def _groq_model_priority(model: str) -> tuple[int, int, str]:
    lowered = model.lower()
    is_instant = "instant" in lowered or "8b" in lowered or "allam" in lowered
    is_versatile = "versatile" in lowered or "qwen" in lowered
    is_reasoning = "gpt-oss" in lowered
    rank = 0 if is_instant else 1 if is_versatile else 3 if is_reasoning else 2
    return (rank, len(lowered), lowered)


async def _fetch_groq_models() -> tuple[str, ...]:
    response = await _request(
        "GET",
        _GROQ_LIST_MODELS_URL,
        headers={"Authorization": f"Bearer {settings.groq_api_key}"},
        provider_label="Groq",
    )
    if response.status_code in (401, 403):
        _open_groq_auth_circuit()
        raise AIUnavailable(f"Groq ListModels returned HTTP {response.status_code}")
    if response.is_error:
        if response.status_code == 429:
            _open_groq_rate_limit(response)
        logger.warning("Groq ListModels returned HTTP %s", response.status_code)
        raise AIUnavailable(f"Groq ListModels returned HTTP {response.status_code}")
    try:
        payload = response.json()
        models = {
            str(item["id"]).strip()
            for item in payload.get("data", [])
            if isinstance(item, dict)
            and item.get("id")
            and item.get("active", True)
            and _is_groq_chat_model(str(item["id"]))
        }
    except (AttributeError, KeyError, TypeError, ValueError) as error:
        raise AIUnavailable("Groq ListModels returned an invalid response") from error
    return tuple(sorted(models, key=_groq_model_priority))


async def _available_groq_models() -> tuple[str, ...]:
    cache = _get_model_cache(_groq_model_caches)
    now = time.monotonic()
    if cache.expires_at > now:
        return cache.models
    async with cache.lock:
        now = time.monotonic()
        if cache.expires_at > now:
            return cache.models
        try:
            cache.models = await _fetch_groq_models()
        except AIUnavailable:
            cache.expires_at = time.monotonic() + _MODEL_DISCOVERY_RETRY_SECONDS
            raise
        cache.expires_at = time.monotonic() + _MODEL_CACHE_SECONDS
        return cache.models


def _select_groq_model(models: tuple[str, ...]) -> str:
    now = time.monotonic()
    eligible = [
        model for model in models if not _groq_model_circuit_is_open(model, now)
    ]
    preferred = settings.groq_model.strip()
    if preferred and preferred.lower() != "auto" and preferred in eligible:
        return preferred
    if eligible:
        return min(eligible, key=_groq_model_priority)
    raise AIUnavailable("No eligible Groq chat model is currently available")


async def _generate_groq_text(
    prompt: str,
    *,
    background: bool = False,
    session_factory: sessionmaker[Session] | None = None,
) -> str:
    if not settings.groq_api_key:
        raise AIUnavailable("GROQ_API_KEY is not configured")
    if _groq_auth_circuit_is_open(time.monotonic()):
        raise AIUnavailable("Groq authentication circuit is open")
    remaining = _groq_rate_limit_remaining()
    if remaining:
        raise AIUnavailable(
            f"Groq is rate limited for approximately {int(remaining)} seconds",
            retry_after=remaining,
        )
    await asyncio.to_thread(
        _check_provider_budget, session_factory, "groq", background=background
    )
    models = await _available_groq_models()
    if not models:
        raise AIUnavailable("Groq lists no eligible chat completion model")
    model = _select_groq_model(models)
    response = await _request(
        "POST",
        _GROQ_CHAT_URL,
        headers={"Authorization": f"Bearer {settings.groq_api_key}"},
        json_body={
            "model": model,
            "messages": [{"role": "user", "content": prompt}],
            "temperature": 0.0,
            "max_tokens": 128,
        },
        provider_label="Groq",
        before_post=lambda: _consume_provider_budget(
            session_factory, "groq", background=background
        ),
    )
    await asyncio.to_thread(_record_provider_headers, session_factory, "groq", response)
    if response.status_code in (401, 403):
        _open_groq_auth_circuit()
        raise AIUnavailable(f"Groq returned HTTP {response.status_code}") from None
    if response.status_code == 404:
        _open_groq_model_circuit(model)
        raise AIUnavailable(f"Groq model {model} returned HTTP 404") from None
    if response.status_code == 429:
        retry_after = _open_groq_rate_limit(response)
        await asyncio.to_thread(
            _persist_provider_rate_limit, session_factory, "groq", retry_after
        )
        raise AIUnavailable(
            f"Groq returned HTTP 429; retry after approximately {int(retry_after)} seconds",
            retry_after=retry_after,
        )
    if response.is_error:
        logger.warning(
            "Groq chat completions returned HTTP %s for model %s",
            response.status_code,
            model,
        )
        raise AIUnavailable(f"Groq returned HTTP {response.status_code}")
    try:
        body = response.json()
        return body["choices"][0]["message"]["content"].strip()
    except (KeyError, IndexError, TypeError, ValueError) as error:
        raise AIUnavailable("Groq returned an invalid response") from error


async def _generate_gemini_text(
    prompt: str,
    *,
    background: bool = False,
    session_factory: sessionmaker[Session] | None = None,
) -> str:
    if not settings.gemini_api_key:
        raise AIUnavailable("GEMINI_API_KEY is not configured")
    remaining = _rate_limit_remaining()
    if remaining:
        raise AIUnavailable(
            f"Gemini is rate limited for approximately {int(remaining)} seconds",
            retry_after=remaining,
        )
    await asyncio.to_thread(
        _check_provider_budget, session_factory, "gemini", background=background
    )
    models = await _available_models()
    if not models:
        raise AIUnavailable(
            "Google lists no Flash model supporting generateContent"
        )
    model = _select_model(models)
    endpoint = f"{_API_ROOT}/models/{model}:generateContent"
    response = await _request(
        "POST",
        endpoint,
        json_body={"contents": [{"parts": [{"text": prompt}]}]},
        provider_label="Gemini",
        before_post=lambda: _consume_provider_budget(
            session_factory, "gemini", background=background
        ),
    )
    await asyncio.to_thread(_record_provider_headers, session_factory, "gemini", response)
    if response.status_code == 404:
        _open_model_circuit(model)
        raise AIUnavailable(
            f"Gemini model {model} returned HTTP 404"
        ) from None
    if response.status_code == 429:
        retry_after = _open_rate_limit(response)
        await asyncio.to_thread(
            _persist_provider_rate_limit, session_factory, "gemini", retry_after
        )
        raise AIUnavailable(
            f"Gemini returned HTTP 429; retry after approximately "
            f"{int(retry_after)} seconds",
            retry_after=retry_after,
        )
    if response.is_error:
        logger.warning(
            "Gemini generateContent returned HTTP %s for model %s",
            response.status_code,
            model,
        )
        raise AIUnavailable(
            f"Gemini returned HTTP {response.status_code}"
        )
    try:
        body = response.json()
        return body["candidates"][0]["content"]["parts"][0]["text"].strip()
    except (KeyError, IndexError, TypeError, ValueError) as error:
        raise AIUnavailable("Gemini returned an invalid response") from error


def configured_providers() -> tuple[str, ...]:
    raw = settings.ai_provider.strip().lower()
    if not raw or raw == "auto":
        return ("groq", "gemini")
    if raw in ("none", "off", "disabled"):
        return ()
    providers: list[str] = []
    for item in raw.split(","):
        name = item.strip()
        if name in ("groq", "gemini") and name not in providers:
            providers.append(name)
    return tuple(providers)


async def _generate_text_with_source(
    prompt: str,
    *,
    background: bool = False,
    session_factory: sessionmaker[Session] | None = None,
) -> tuple[str, str]:
    providers = configured_providers()
    if not providers:
        raise AIUnavailable("No AI generation providers are enabled")
    last_error: AIUnavailable | None = None
    for provider in providers:
        try:
            if provider == "groq":
                return (
                    await _generate_groq_text(
                        prompt,
                        background=background,
                        session_factory=session_factory,
                    ),
                    "groq",
                )
            if provider == "gemini":
                return (
                    await _generate_gemini_text(
                        prompt,
                        background=background,
                        session_factory=session_factory,
                    ),
                    "gemini",
                )
        except AIUnavailable as error:
            last_error = error
            continue
    assert last_error is not None
    raise last_error


async def generate_text_with_source(
    prompt: str,
    *,
    background: bool = False,
    session_factory: sessionmaker[Session] | None = None,
) -> tuple[str, str]:
    return await _generate_text_with_source(
        prompt,
        background=background,
        session_factory=session_factory,
    )


async def generate_text(
    prompt: str,
    *,
    background: bool = False,
    session_factory: sessionmaker[Session] | None = None,
) -> str:
    text, _ = await _generate_text_with_source(
        prompt,
        background=background,
        session_factory=session_factory,
    )
    return text
