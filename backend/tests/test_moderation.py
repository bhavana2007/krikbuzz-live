import asyncio
import threading
from collections.abc import Sequence
from dataclasses import dataclass

import numpy as np
import pytest

from app.services.moderation import (
    LocalToxicityModerator,
    ModerationModelLoadError,
    ModerationUnavailable,
    _obfuscation_variants,
)


@dataclass
class FakeEncoding:
    ids: list[int]
    attention_mask: list[int]
    type_ids: list[int]


@dataclass
class FakeTensor:
    name: str


class FakeTokenizer:
    def encode(self, text: str) -> FakeEncoding:
        return FakeEncoding(
            ids=[101, len(text), 102],
            attention_mask=[1, 1, 1],
            type_ids=[0, 0, 0],
        )


class StaticSession:
    def __init__(
        self,
        logits: list[float] | None = None,
        failure: Exception | None = None,
    ):
        self.logits = logits or [-4.0, -4.0]
        self.failure = failure

    def get_inputs(self) -> list[FakeTensor]:
        return [
            FakeTensor(name="input_ids"),
            FakeTensor(name="attention_mask"),
            FakeTensor(name="token_type_ids"),
        ]

    def get_outputs(self) -> list[FakeTensor]:
        return [FakeTensor(name="logits")]

    def get_providers(self) -> list[str]:
        return ["CPUExecutionProvider"]

    def run(
        self,
        output_names: Sequence[str],
        input_feed: dict[str, np.ndarray],
    ) -> list[np.ndarray]:
        assert list(output_names) == ["logits"]
        assert set(input_feed) == {"input_ids", "attention_mask", "token_type_ids"}
        if self.failure is not None:
            raise self.failure
        return [np.asarray([self.logits], dtype=np.float32)]


def _moderator(
    logits: list[float] | None = None,
    failure: Exception | None = None,
    *,
    id2label: dict[str, str] | None = None,
) -> LocalToxicityModerator:
    return LocalToxicityModerator(
        StaticSession(logits, failure),
        FakeTokenizer(),
        id2label or {"0": "toxic", "1": "severe_toxic"},
    )


@pytest.mark.asyncio
async def test_local_moderator_applies_toxic_and_severe_toxic_thresholds():
    safe = _moderator([-4.0, -4.0])
    toxic = _moderator([1.0, -4.0])
    severe = _moderator([-4.0, 1.0])
    try:
        assert await safe.moderate("Chennai wins")
        assert not await toxic.moderate("abusive text")
        assert not await severe.moderate("threatening text")
        scores = await safe.scores("hi")
        assert scores.toxic == pytest.approx(0.017986, abs=0.00001)
        assert scores.severe_toxic == pytest.approx(0.017986, abs=0.00001)
    finally:
        safe.close()
        toxic.close()
        severe.close()


@pytest.mark.asyncio
async def test_local_moderator_fails_closed_when_inference_fails():
    moderator = _moderator(failure=Exception("test inference failure"))
    try:
        with pytest.raises(ModerationUnavailable):
            await moderator.moderate("hi")
    finally:
        moderator.close()


def test_local_moderator_rejects_an_unexpected_label_mapping():
    with pytest.raises(ModerationModelLoadError):
        _moderator(id2label={"0": "safe", "1": "unsafe"})


def test_obfuscation_normalization_catches_leetspeak_and_spaced_letters():
    assert "you are an idiot" in _obfuscation_variants("Y0U are an 1.d.i.0.t")
    assert "idiot" in _obfuscation_variants("i d i o t")


@pytest.mark.asyncio
async def test_bounded_inference_capacity_rejects_overflow():
    started = threading.Event()
    release = threading.Event()

    class BlockingSession(StaticSession):
        def run(
            self,
            output_names: Sequence[str],
            input_feed: dict[str, np.ndarray],
        ) -> list[np.ndarray]:
            started.set()
            release.wait(timeout=2)
            return super().run(output_names, input_feed)

    moderator = LocalToxicityModerator(
        BlockingSession(),
        FakeTokenizer(),
        {"0": "toxic", "1": "severe_toxic"},
        workers=1,
        queue_capacity=0,
        inference_timeout_seconds=2,
    )
    first = asyncio.create_task(moderator.scores("first"))
    try:
        assert await asyncio.to_thread(started.wait, 1)
        with pytest.raises(ModerationUnavailable, match="capacity"):
            await moderator.scores("overflow")
        release.set()
        await first
    finally:
        release.set()
        moderator.close()
