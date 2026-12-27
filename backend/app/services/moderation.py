import asyncio
import json
import logging
import math
import re
import threading
import time
import unicodedata
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Protocol, Sequence

import httpx
import numpy as np
import onnxruntime as ort
from huggingface_hub import snapshot_download
from huggingface_hub.errors import HfHubHTTPError
from tokenizers import Tokenizer

logger = logging.getLogger(__name__)

MODEL_ID = "minuva/MiniLMv2-toxic-jigsaw-lite-onnx"
MODEL_REVISION = "82158a0b785a545700601d6a72634528f2b917c2"
MODEL_FILES = [
    "config.json",
    "tokenizer.json",
    "model_optimized_quantized.onnx",
]
MAX_TOKENS = 256
TOXIC_THRESHOLD = 0.5
SEVERE_TOXIC_THRESHOLD = 0.5
INFERENCE_WORKERS = 2
INFERENCE_QUEUE_CAPACITY = 8
INFERENCE_TIMEOUT_SECONDS = 1.0
_LEET_TRANSLATION = str.maketrans(
    {"0": "o", "1": "i", "3": "e", "4": "a", "5": "s", "7": "t", "@": "a", "$": "s"}
)
_SPACED_LETTERS = re.compile(
    r"(?<![a-z0-9])(?:[a-z0-9][\s._-]+){2,}[a-z0-9](?![a-z0-9])",
    re.IGNORECASE,
)
_REPEATED_CHARACTERS = re.compile(r"(.)\1{2,}")


class ModerationUnavailable(RuntimeError):
    pass


class ModerationModelLoadError(ModerationUnavailable):
    pass


class ChatModerator(Protocol):
    async def moderate(self, message: str) -> bool: ...

    def close(self) -> None: ...


class TokenEncoding(Protocol):
    ids: list[int]
    attention_mask: list[int]
    type_ids: list[int]


class ModerationTokenizer(Protocol):
    def encode(self, text: str) -> TokenEncoding: ...


class ModelTensor(Protocol):
    name: str


class ModerationSession(Protocol):
    def get_inputs(self) -> Sequence[ModelTensor]: ...

    def get_outputs(self) -> Sequence[ModelTensor]: ...

    def run(
        self,
        output_names: Sequence[str],
        input_feed: dict[str, np.ndarray],
    ) -> Sequence[Any]: ...

    def get_providers(self) -> Sequence[str]: ...


@dataclass(frozen=True)
class ToxicityScores:
    toxic: float
    severe_toxic: float


def _sigmoid(value: float) -> float:
    if value >= 0:
        return 1.0 / (1.0 + math.exp(-value))
    exponential = math.exp(value)
    return exponential / (1.0 + exponential)


def _obfuscation_variants(message: str) -> tuple[str, ...]:
    normalized = unicodedata.normalize("NFKC", message).casefold().translate(
        _LEET_TRANSLATION
    )
    collapsed = "".join(
        character
        for character in normalized
        if not unicodedata.category(character).startswith("P")
    )
    collapsed = _REPEATED_CHARACTERS.sub(r"\1\1", collapsed)
    collapsed = _SPACED_LETTERS.sub(
        lambda match: re.sub(r"[\s._-]+", "", match.group(0)),
        collapsed,
    )
    return tuple(dict.fromkeys((message, normalized, collapsed)))


class LocalToxicityModerator:
    def __init__(
        self,
        session: ModerationSession,
        tokenizer: ModerationTokenizer,
        id2label: dict[str, str],
        *,
        workers: int = INFERENCE_WORKERS,
        queue_capacity: int = INFERENCE_QUEUE_CAPACITY,
        inference_timeout_seconds: float = INFERENCE_TIMEOUT_SECONDS,
    ) -> None:
        if id2label != {"0": "toxic", "1": "severe_toxic"}:
            raise ModerationModelLoadError(
                "The moderation model labels do not match the expected mapping"
            )
        if workers < 1 or queue_capacity < 0 or inference_timeout_seconds <= 0:
            raise ValueError("Invalid moderation executor capacity")

        self._session = session
        self._tokenizer = tokenizer
        self._input_names = tuple(item.name for item in session.get_inputs())
        if (
            "input_ids" not in self._input_names
            or "attention_mask" not in self._input_names
            or any(
                name not in {"input_ids", "attention_mask", "token_type_ids"}
                for name in self._input_names
            )
        ):
            raise ModerationModelLoadError(
                "The moderation model has unsupported input names"
            )
        self._executor = ThreadPoolExecutor(
            max_workers=workers,
            thread_name_prefix="chat-moderation",
        )
        self._capacity = threading.BoundedSemaphore(workers + queue_capacity)
        self._inference_timeout_seconds = inference_timeout_seconds

    async def scores(self, message: str) -> ToxicityScores:
        if not message or len(message) > 500:
            raise ValueError("Moderation input must contain 1 to 500 characters")
        if any(character.isalpha() and not character.isascii() for character in message):
            raise ModerationUnavailable(
                "The local moderation model supports English Latin-script text only"
            )
        if not self._capacity.acquire(blocking=False):
            raise ModerationUnavailable("Local moderation capacity is busy")

        loop = asyncio.get_running_loop()
        try:
            work = loop.run_in_executor(
                self._executor,
                self._score_sync,
                message,
            )
        except RuntimeError as error:
            self._capacity.release()
            logger.exception("Could not schedule local chat moderation inference")
            raise ModerationUnavailable(
                "Local moderation inference could not be scheduled"
            ) from error
        slot_owned = True
        try:
            return await asyncio.wait_for(
                asyncio.shield(work),
                timeout=self._inference_timeout_seconds,
            )
        except asyncio.TimeoutError as error:
            work.add_done_callback(lambda _: self._capacity.release())
            slot_owned = False
            raise ModerationUnavailable(
                "Local moderation inference timed out"
            ) from error
        except asyncio.CancelledError:
            work.add_done_callback(lambda _: self._capacity.release())
            slot_owned = False
            raise
        except ModerationUnavailable:
            raise
        except Exception as error:
            logger.exception("Local chat moderation inference failed")
            raise ModerationUnavailable(
                "Local moderation inference failed"
            ) from error
        finally:
            if slot_owned:
                self._capacity.release()

    async def moderate(self, message: str) -> bool:
        scores = await self.scores(message)
        return (
            scores.toxic < TOXIC_THRESHOLD
            and scores.severe_toxic < SEVERE_TOXIC_THRESHOLD
        )

    def _score_sync(self, message: str) -> ToxicityScores:
        maximum = {"toxic": 0.0, "severe_toxic": 0.0}
        output_names = [output.name for output in self._session.get_outputs()]
        for variant in _obfuscation_variants(message):
            encoding = self._tokenizer.encode(variant)
            features = {
                "input_ids": np.asarray([encoding.ids], dtype=np.int64),
                "attention_mask": np.asarray(
                    [encoding.attention_mask], dtype=np.int64
                ),
                "token_type_ids": np.asarray(
                    [encoding.type_ids], dtype=np.int64
                ),
            }
            outputs = self._session.run(
                output_names,
                {name: features[name] for name in self._input_names},
            )
            logits = np.asarray(outputs[0]).reshape(-1)
            if logits.size != 2 or not np.isfinite(logits).all():
                raise ValueError("The moderation model returned invalid logits")
            maximum["toxic"] = max(
                maximum["toxic"], _sigmoid(float(logits[0]))
            )
            maximum["severe_toxic"] = max(
                maximum["severe_toxic"], _sigmoid(float(logits[1]))
            )
        return ToxicityScores(
            toxic=maximum["toxic"],
            severe_toxic=maximum["severe_toxic"],
        )

    def close(self) -> None:
        self._executor.shutdown(wait=True, cancel_futures=True)


def load_local_moderator(
    cache_dir: str | Path,
) -> LocalToxicityModerator:
    started = time.perf_counter()
    try:
        model_dir = Path(
            snapshot_download(
                repo_id=MODEL_ID,
                revision=MODEL_REVISION,
                cache_dir=str(Path(cache_dir).expanduser()),
                allow_patterns=MODEL_FILES,
                max_workers=4,
                etag_timeout=10,
            )
        )
        config = json.loads((model_dir / "config.json").read_text(encoding="utf-8"))
        raw_id2label = config.get("id2label") if isinstance(config, dict) else None
        if not isinstance(raw_id2label, dict):
            raise ModerationModelLoadError(
                "The moderation model config has no valid label mapping"
            )
        id2label = {
            str(index): label
            for index, label in raw_id2label.items()
        }
        if int(config.get("num_labels", len(id2label))) != 2:
            raise ModerationModelLoadError(
                "The moderation model must expose exactly two toxicity labels"
            )

        try:
            tokenizer = Tokenizer.from_file(str(model_dir / "tokenizer.json"))
        except Exception as error:
            raise ModerationModelLoadError(
                "Could not load the moderation tokenizer"
            ) from error
        tokenizer.enable_truncation(max_length=MAX_TOKENS)
        options = ort.SessionOptions()
        options.execution_mode = ort.ExecutionMode.ORT_SEQUENTIAL
        options.intra_op_num_threads = 1
        options.inter_op_num_threads = 1
        options.graph_optimization_level = ort.GraphOptimizationLevel.ORT_ENABLE_ALL
        try:
            session = ort.InferenceSession(
                str(model_dir / "model_optimized_quantized.onnx"),
                sess_options=options,
                providers=["CPUExecutionProvider"],
            )
        except Exception as error:
            raise ModerationModelLoadError(
                "Could not initialize the moderation ONNX session"
            ) from error
        if "CPUExecutionProvider" not in session.get_providers():
            raise ModerationModelLoadError(
                "The moderation model did not initialize on CPU"
            )
        moderator = LocalToxicityModerator(session, tokenizer, id2label)
    except ModerationModelLoadError:
        raise
    except (
        HfHubHTTPError,
        httpx.HTTPError,
        OSError,
        RuntimeError,
        ValueError,
        KeyError,
        TypeError,
    ) as error:
        raise ModerationModelLoadError(
            "Could not load the pinned local chat moderation model"
        ) from error

    logger.info(
        "Loaded local chat moderation model %s at revision %s in %.1f ms",
        MODEL_ID,
        MODEL_REVISION,
        (time.perf_counter() - started) * 1000,
    )
    return moderator
