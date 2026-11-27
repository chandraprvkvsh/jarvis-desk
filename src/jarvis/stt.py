"""Speech-to-text. The default engine is Parakeet TDT 0.6B v2 via parakeet-mlx (on-device, ~1.4 GB peak)."""

from __future__ import annotations

import contextlib
import math
import os
import tempfile
import time
from collections.abc import Callable
from pathlib import Path
from typing import Any, Protocol

from .audio import to_wav_bytes

BOOST_RETRY_S = 60.0  # a booster that failed to build is tried again only for a changed list, at most this often
DEFAULT_MODEL = "mlx-community/parakeet-tdt-0.6b-v2"
# The exact upstream revision this project was tested with (weights are safetensors, not pickle). Pinning means a
# later change to the Hugging Face repo can never silently swap the model that listens to your microphone.
PINNED_REVISION = "8ae155301e23d820d82aa60d24817c900e69e487"
ALLOWED_FILES = ["config.json", "model.safetensors"]  # nothing else is ever fetched: no .bin/.pt/.py from the repo


def resolve_model(model_id: str, revision: str | None = PINNED_REVISION) -> str:
    """Local folder of the pinned model snapshot. Uses the cache and makes NO network request when it is there
    (an unpinned load sends update-check requests to huggingface.co on every start). Downloads only on first use."""
    if "/" not in model_id or model_id.startswith(("/", ".", "~")):
        return model_id  # already a local path
    from huggingface_hub import snapshot_download

    with contextlib.suppress(Exception):  # not cached yet
        folder = snapshot_download(model_id, revision=revision, local_files_only=True, allow_patterns=ALLOWED_FILES)
        if all((Path(folder) / f).exists() for f in ALLOWED_FILES):
            return folder
    # not cached, or only partly (an interrupted download leaves the folder without the weights): fetch what is missing
    return snapshot_download(model_id, revision=revision, allow_patterns=ALLOWED_FILES)


def _is_garbage(result: Any) -> bool:
    """Reject non-finite token-confidence results while supporting decoders without token metadata."""
    try:
        return any(math.isnan(t.confidence) for t in result.tokens)
    except Exception:  # noqa: BLE001  no tokens, or no confidence on them
        return False


class Transcriber(Protocol):
    def transcribe_file(self, path: str | Path) -> str: ...

    def transcribe_samples(self, samples: Any) -> str: ...


class ParakeetTranscriber:
    def __init__(
        self, model_id: str = DEFAULT_MODEL, model: Any = None,
        vocabulary: dict[str, float] | Callable[[], dict[str, float]] | None = None,
    ):
        self.model_id = model_id
        self._model = model
        # None: no boosting. A callable is asked before every command utterance (vocab.vocabulary_source): when what it
        # returns changes (you edited commands.json), the booster is rebuilt for the next utterance.
        self._vocab = vocabulary
        self._boosted: Any = None
        self._boosted_key: tuple | None = None  # the vocabulary the current booster was built from
        self._boost_failed = False  # the last build failed and no booster is in use: plain decoding
        self._failed_at = 0.0
        self._clock = time.monotonic

    def _load(self) -> Any:
        if self._model is None:
            from parakeet_mlx import from_pretrained  # needs the `voice` extra

            self._model = from_pretrained(resolve_model(self.model_id))
        return self._model

    def _current_vocab(self) -> dict[str, float] | None:
        if not callable(self._vocab):
            return self._vocab
        try:
            got = self._vocab()
        except Exception:  # noqa: BLE001  the list could not be read now: keep the booster we have
            return None
        return got if isinstance(got, dict) else None

    def _boost_config(self) -> Any:
        """Beam decoding with the vocabulary boosted. Built once, and again only when the vocabulary changed. The new
        config is built aside and then swapped in with one assignment, so an utterance never sees half a booster. A
        failed build (older parakeet-mlx, odd model, an entry it rejects) quietly means plain decoding, which is always
        a safe answer; it is tried again only when the list changes, at most once per BOOST_RETRY_S. A failed rebuild
        keeps the booster already in use."""
        if not self._vocab:
            return None
        vocab = self._current_vocab()
        if vocab is None:
            return self._boosted
        key = tuple(vocab.items())
        if key == self._boosted_key and (self._boosted is not None or self._boost_failed):
            return self._boosted  # nothing changed (or this very list already failed)
        if self._boost_failed and self._clock() - self._failed_at < BOOST_RETRY_S:
            return None
        if not vocab:
            return self._boosted
        try:
            from parakeet_mlx import Beam, DecodingConfig, boost

            booster = boost.lift(boost.words(vocab), self._load().vocabulary)
            config = DecodingConfig(decoding=Beam(beam_size=5, booster=booster))
        except Exception:  # noqa: BLE001
            if self._boosted is None:
                self._boost_failed, self._failed_at = True, self._clock()
            self._boosted_key = key  # do not retry the same list on every utterance
            return self._boosted
        self._boosted, self._boosted_key, self._boost_failed = config, key, False
        return config

    def _transcribe_wav(self, samples: Any, config: Any = None) -> str:
        """The library reads files only, so write a private temp WAV and delete it straight away."""
        with tempfile.TemporaryDirectory(prefix="jarvis-") as d:  # mkdtemp is mode 0700
            wav = Path(d) / "utt.wav"
            fd = os.open(wav, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
            with os.fdopen(fd, "wb") as f:
                f.write(to_wav_bytes(samples))
            return self._decode(wav, config)

    def _decode(self, path: str | Path, config: Any = None) -> str:
        """Text of one decode. A garbage decode (NaN confidences) is run once more; if that is garbage too, the
        answer is "" (heard as silence), so junk such as "<unk><unk>..." is never typed or taken as a command."""
        model = self._load()
        for _ in range(2):
            if config is None:
                result = model.transcribe(str(path))
            else:
                result = model.transcribe(str(path), decoding_config=config)
            if not _is_garbage(result):
                return result.text.strip()
        return ""

    def warm_up(self, seconds: tuple[float, ...] = (1.0, 3.0, 8.0)) -> None:
        """Run throwaway audio of a few lengths through both decoding paths. The first real transcription otherwise
        pays a one-time compile cost, and so does the first clip of a new length."""
        import numpy as np

        rng = np.random.default_rng(0)
        for s in seconds:
            noise = (rng.standard_normal(int(16_000 * s)) * 0.002).astype("float32")
            self.transcribe_samples(noise)
            self.transcribe_command(noise)

    def transcribe_file(self, path: str | Path) -> str:
        return self._decode(path)

    def transcribe_samples(self, samples: Any) -> str:
        """Plain decoding: faithful to what was said. Used for dictation."""
        return self._transcribe_wav(samples)

    def transcribe_command(self, samples: Any) -> str:
        """Decoding biased toward the names the assistant acts on (sites, apps, wake word). For command mode only."""
        return self._transcribe_wav(samples, self._boost_config())


def make_transcriber(vocabulary: dict[str, float] | Callable[[], dict[str, float]] | None = None) -> Transcriber:
    """The speech engine named by JARVIS_STT_ENGINE (see linux_voice.py). macOS with nothing set: Parakeet, unchanged;
    Linux with nothing set is an error that names the key."""
    from .linux_voice import make_transcriber as _make

    return _make(vocabulary)
