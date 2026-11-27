"""Linux voice backends: speech engines, microphone capture and spoken feedback, all chosen by explicit configuration.

Nothing here is picked implicitly. Every setting is an environment variable or a literal `KEY=value` line in
`~/.config/jarvis/model.env` (environment wins; the file is read with the same rules as the rest of Jarvis: no shell
expansion, symlinked files ignored):

  JARVIS_STT_ENGINE      parakeet | faster-whisper | vosk. Unset on Linux is an error that names this key; unset on
                         macOS means parakeet (unchanged).
  JARVIS_STT_MODEL       faster-whisper: tiny.en | base.en | small.en (pinned revision, sha256-checked weights) or an
                         absolute path to a local CTranslate2 model folder. Default base.en.
  JARVIS_STT_COMPUTE     int8 (default) | int8_float32 | float32
  JARVIS_STT_DEVICE      cpu (default) | cuda
  JARVIS_STT_THREADS     CPU threads, 0 = the library default
  JARVIS_STT_LANGUAGE    two or three letters, default en
  JARVIS_STT_HOTWORDS    off (default) | on: bias command decoding toward app and command names
  JARVIS_VOSK_MODEL_PATH absolute path of an unpacked VOSK model folder (VOSK never downloads anything)
  JARVIS_AUDIO_BACKEND   sounddevice (default) | arecord | pw-record | auto (sounddevice, else arecord, else pw-record)
  JARVIS_AUDIO_DEVICE    sounddevice index/name; ALSA device for arecord (plughw:1,0); PipeWire target for pw-record
  JARVIS_TTS_ENGINE      espeak-ng | piper | none (unset = none: nothing is spoken on Linux)
  JARVIS_TTS_VOICE       espeak-ng voice, e.g. en-us
  JARVIS_TTS_RATE        espeak-ng words per minute, 80-400
  JARVIS_PIPER_MODEL     absolute path of a piper .onnx voice
  JARVIS_CUE_PLAYER      paplay | pw-play | aplay | auto | none (unset = none)

Engines run fixed argv lists (never a shell). Model files are fetched only at pinned revisions from an allowlist, with
telemetry off, cache first. The engines are permissively licensed (faster-whisper, CTranslate2: MIT; VOSK: Apache-2.0).
No code from GPL/AGPL dictation apps is used.
"""

from __future__ import annotations

import atexit
import contextlib
import hashlib
import math
import os
import re
import shutil
import struct
import subprocess
import sys
import tempfile
import threading
import wave
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from .config import DEFAULT_ENV_FILES, parse_env_file

SAMPLE_RATE = 16_000
MAX_WAV_SECONDS = 20 * 60


class VoiceConfigError(RuntimeError):
    """A voice setting is missing or invalid. The message names the key and never holds audio or heard text."""


# ----------------------------------------------------------------------------------------------------- settings
def pick(name: str, env: Mapping[str, str] | None = None, files: tuple[Path, ...] | None = None) -> str:
    """Environment first, then the literal assignments in model.env. "" when unset."""
    env = os.environ if env is None else env
    layers = [env] + [parse_env_file(f) for f in (files if files is not None else DEFAULT_ENV_FILES)]
    return next((str(layer[name]).strip() for layer in layers if str(layer.get(name, "")).strip()), "")


def _choice(name: str, allowed: tuple[str, ...], default: str, env: Any, files: Any) -> str:
    v = pick(name, env, files).lower()
    if not v:
        return default
    if v not in allowed:
        raise VoiceConfigError(f"{name} must be one of: {', '.join(allowed)}.")
    return v


def _int(name: str, lo: int, hi: int, default: int, env: Any, files: Any) -> int:
    v = pick(name, env, files)
    if not v:
        return default
    if not re.fullmatch(r"[0-9]{1,4}", v) or not lo <= int(v) <= hi:
        raise VoiceConfigError(f"{name} must be a whole number from {lo} to {hi}.")
    return int(v)


def _abs_path(name: str, v: str, *, want_dir: bool) -> Path:
    p = Path(v)
    if not p.is_absolute() or re.search(r"[\x00-\x1f\x7f]", v):
        raise VoiceConfigError(f"{name} must be an absolute path.")
    if not (p.is_dir() if want_dir else p.is_file()):
        raise VoiceConfigError(f"{name} does not point to an existing {'folder' if want_dir else 'file'}.")
    return p


def audio_backend(env: Any = None, files: Any = None) -> str:
    return _choice("JARVIS_AUDIO_BACKEND", ("sounddevice", "arecord", "pw-record", "auto"), "sounddevice", env, files)


_DEVICE_OK = re.compile(r"[A-Za-z0-9_:,.=@+-]{1,64}")


def audio_device(env: Any = None, files: Any = None) -> str:
    """The configured device string, or "". Never starts with a dash (it would be read as an option)."""
    v = pick("JARVIS_AUDIO_DEVICE", env, files)
    if v and (not _DEVICE_OK.fullmatch(v) or v.startswith("-")):
        raise VoiceConfigError("JARVIS_AUDIO_DEVICE has characters that are not allowed in a device name.")
    return v


# --------------------------------------------------------------------------------------------- pinned models
ALLOWED_FILES = ["config.json", "model.bin", "tokenizer.json", "vocabulary.txt"]  # no pickle, no .py, nothing else
# model.bin is CTranslate2's own binary format (not a pickle); tokenizer.json is JSON. Revisions and the sha256 of the
# weights were read from the Hugging Face API on 2026-11-26; a later change to the upstream repos cannot swap them.
FASTER_WHISPER_PINS: dict[str, tuple[str, str, str]] = {
    "tiny.en": ("Systran/faster-whisper-tiny.en", "0d3d19a32d3338f10357c0889762bd8d64bbdeba",
                "1a5afae06a4db91c975c9a9d78be5cc110ee4ea022ad57d55492e4550e936b2a"),
    "base.en": ("Systran/faster-whisper-base.en", "3d3d5dee26484f91867d81cb899cfcf72b96be6c",
                "2a166925539a16005f14ff328359f9b9adb9dc4fb631bb3b227526862e93e2ef"),
    "small.en": ("Systran/faster-whisper-small.en", "d1d751a5f8271d482d14ca55d9e2deeebbae577f",
                 "62b2a45b05ee59acb4a5341b33ee35e041395d378d418a18acfe4c9e768ee37a"),
}  # fmt: skip
DEFAULT_FW_MODEL = "base.en"


def _sha256(path: Path) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as f:
        for chunk in iter(lambda: f.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


def _complete(folder: str, sha: str) -> bool:
    d = Path(folder)
    return all((d / f).is_file() for f in ALLOWED_FILES) and _sha256(d / "model.bin") == sha


def resolve_faster_whisper(name: str) -> str:
    """Local folder of a pinned model. Cache first with NO network request when the cached files verify; downloads
    only the allowlisted files at the pinned revision, then verifies the weights' sha256."""
    os.environ["HF_HUB_DISABLE_TELEMETRY"] = "1"
    if name not in FASTER_WHISPER_PINS:
        p = _abs_path("JARVIS_STT_MODEL", name, want_dir=True) if name.startswith("/") else None
        if p is None:
            raise VoiceConfigError(
                f"JARVIS_STT_MODEL must be one of {', '.join(FASTER_WHISPER_PINS)} or an absolute model folder.")
        missing = [f for f in ("config.json", "model.bin") if not (p / f).is_file()]
        if missing:
            raise VoiceConfigError(f"JARVIS_STT_MODEL folder lacks {', '.join(missing)}.")
        return str(p)
    repo, rev, sha = FASTER_WHISPER_PINS[name]
    from huggingface_hub import snapshot_download

    with contextlib.suppress(Exception):  # not cached yet
        folder = snapshot_download(repo, revision=rev, local_files_only=True, allow_patterns=ALLOWED_FILES)
        if _complete(folder, sha):
            return folder
    folder = snapshot_download(repo, revision=rev, allow_patterns=ALLOWED_FILES)
    if not _complete(folder, sha):
        raise VoiceConfigError(f"The downloaded {name} model failed its integrity check; it was not used.")
    return folder


# ------------------------------------------------------------------------------------------- transcript hygiene
_ANNOTATION = re.compile(r"\[[^\]]{0,40}\]|\([^)]{0,40}\)|\*[^*]{0,40}\*|♪+")  # [BLANK_AUDIO] (music) *sigh*
_HALLUCINATIONS = frozenset({
    "you", "thank you", "thank you.", "thanks", "thanks for watching", "thank you for watching", "bye", "bye bye",
    "bye.", "so", "okay", "the end", "subtitles by the amara.org community", "i'm sorry", "oh", "uh", "um", "hmm",
    "you.", "thanks for watching!", "thank you for watching!", "mm-hmm", "yeah",
})  # what Whisper-family models say over silence and noise
MIN_AVG_LOGPROB = -1.0
MAX_NO_SPEECH = 0.6
MAX_COMPRESSION = 2.4


def _norm(t: str) -> str:
    return re.sub(r"\s+", " ", re.sub(r"[^\w' ]+", "", t.lower())).strip()


def clean_text(text: str) -> str:
    """Whisper-style annotations removed; text with no letters or digits is silence."""
    t = re.sub(r"\s+", " ", _ANNOTATION.sub(" ", text)).strip()
    return t if re.search(r"[^\W_]", t) else ""


_STOCK_NORMALISED = frozenset(re.sub(r"\s+", " ", re.sub(r"[^\w' ]+", "", h.replace("-", " "))).strip()
                              for h in _HALLUCINATIONS)


def is_stock_phrase(text: str) -> bool:
    """True when the WHOLE transcript is only a phrase Whisper-family models invent over silence and noise (case,
    punctuation and spacing ignored). A stock phrase inside a longer utterance is real speech and is not matched."""
    return _norm(text.replace("-", " ")) in _STOCK_NORMALISED


def _repetitive(text: str) -> bool:
    words = _norm(text).split()
    run = best = 1
    for a, b in zip(words, words[1:], strict=False):
        run = run + 1 if a == b else 1
        best = max(best, run)
    return best >= 5


_DIGIT_WORDS = {"zero": "0", "one": "1", "two": "2", "three": "3", "four": "4", "five": "5", "six": "6",
                "seven": "7", "eight": "8", "nine": "9"}
_CONFIRM_WORD = re.compile(r"(?i)\b(confirm(?: click)?)[\s,]+(" + "|".join(_DIGIT_WORDS) + r")\s*[.!?]?\s*$")


def digitize_confirm(text: str) -> str:
    """"Confirm four." -> "Confirm 4": Whisper-family models often spell a lone digit, but the confirmation flow reads
    the digit character after "confirm" (Parakeet writes digits). Only a digit word that ENDS the utterance right after
    "confirm" changes; the code still has to equal the one that was asked for, so this cannot confirm anything.
    The function itself is pure text; WHERE it runs is the guard: transcribe_samples, transcribe_command and
    transcribe_file (commands, --wav, push-to-talk) apply it, transcribe_dictation (hands-free dictation, chosen by
    HandsFree while a dictation session is active) does not, so dictated prose is never altered."""
    return _CONFIRM_WORD.sub(lambda m: f"{m.group(1)} {_DIGIT_WORDS[m.group(2).lower()]}", text)


def accept_segments(segs: list[Any], digits: bool = True) -> str:
    """Join the trustworthy segments, or "" (heard as silence) for junk. A segment is dropped when the model itself says
    it is probably not speech, or its confidence is non-finite, or it is the stock phrase a Whisper model invents over
    silence and noise while also being unsure. A transcript that is ONLY a stock phrase is dropped whatever the metrics
    (None included); a stock phrase inside longer speech is kept. Repeated-word loops are junk too.
    `digits=False` (dictation) skips digitize_confirm."""
    kept: list[str] = []
    for s in segs:
        text = clean_text(getattr(s, "text", "") or "")
        if not text:
            continue
        lp = getattr(s, "avg_logprob", None)
        ns = getattr(s, "no_speech_prob", None)
        cr = getattr(s, "compression_ratio", None)
        vals = [v for v in (lp, ns, cr) if isinstance(v, (int, float))]
        if any(math.isnan(v) for v in vals):
            return ""
        both = isinstance(ns, (int, float)) and isinstance(lp, (int, float))
        if both and ns > MAX_NO_SPEECH and lp < MIN_AVG_LOGPROB:
            continue
        if isinstance(cr, (int, float)) and cr > MAX_COMPRESSION:
            return ""
        unsure = (isinstance(ns, (int, float)) and ns > 0.2) or (isinstance(lp, (int, float)) and lp < -0.7)
        if _norm(text) in _HALLUCINATIONS and unsure:
            continue
        kept.append(text)
    out = " ".join(kept).strip()
    if is_stock_phrase(out) or _repetitive(out):
        return ""
    return digitize_confirm(out) if digits else out


# ----------------------------------------------------------------------------------------------- audio input
def read_wav_samples(path: str | Path) -> Any:
    """float32 mono 16 kHz samples from a 16-bit PCM WAV, or None when the file is not one (the caller then hands the
    path to the engine's own decoder). Longer than MAX_WAV_SECONDS is refused."""
    import numpy as np

    try:
        with wave.open(str(path), "rb") as w:
            if w.getsampwidth() != 2 or w.getcomptype() != "NONE":
                return None
            rate, ch, n = w.getframerate(), w.getnchannels(), w.getnframes()
            if not (rate > 0 and ch > 0):
                return None
            limit = MAX_WAV_SECONDS * rate  # a streamed header (espeak-ng --stdout) may claim a huge frame count
            raw = w.readframes(min(n, limit + 1))
            if len(raw) > limit * ch * 2:
                raise VoiceConfigError("The audio file is too long.")
    except (wave.Error, EOFError):
        return None
    x = np.frombuffer(raw[: len(raw) // (2 * ch) * 2 * ch], dtype="<i2").astype("float32") / 32768.0
    x = x.reshape(-1, ch).mean(axis=1) if ch > 1 else x
    if rate != SAMPLE_RATE and x.size:
        t = np.arange(int(x.size * SAMPLE_RATE / rate)) * (rate / SAMPLE_RATE)
        x = np.interp(t, np.arange(x.size), x).astype("float32")
    return x


class SubprocessStream:
    """A microphone stream from arecord or pw-record (fixed argv, no shell): s16le mono 16 kHz on a pipe, turned into
    float32 blocks and handed to `callback` exactly like sounddevice does. A context manager with `active`, so
    BlockStream's stall detection and reconnect work unchanged."""

    def __init__(self, argv: list[str], callback: Callable[..., None], block_samples: int = 480,
                 popen: Callable[..., Any] | None = None, wav_header: bool = False):  # fmt: skip
        self.argv, self._cb, self._n = list(argv), callback, max(1, block_samples)
        self._popen, self._wav = popen, wav_header  # None: subprocess.Popen, looked up when started
        self._proc: Any = None
        self._thread: threading.Thread | None = None

    @property
    def active(self) -> bool:
        t = self._thread
        return self._proc is not None and self._proc.poll() is None and t is not None and t.is_alive()

    def __enter__(self) -> SubprocessStream:
        self._proc = (self._popen or subprocess.Popen)(self.argv, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                                 stderr=subprocess.DEVNULL, close_fds=True)  # fmt: skip
        self._thread = threading.Thread(target=self._pump, daemon=True)
        self._thread.start()
        return self

    def _skip_header(self, out: Any) -> bool:
        head = out.read(12)
        if len(head) < 12 or head[:4] != b"RIFF":
            return False
        while True:  # chunks up to "data"; the size of "data" may be unknown (streamed), which is fine
            hdr = out.read(8)
            if len(hdr) < 8:
                return False
            cid, size = hdr[:4], struct.unpack("<I", hdr[4:])[0]
            if cid == b"data":
                return True
            out.read(size + (size & 1))

    def _pump(self) -> None:
        import numpy as np

        out = self._proc.stdout
        try:
            if self._wav and not self._skip_header(out):
                return
            while True:
                data = out.read(self._n * 2)
                if not data:
                    return
                data = data[: len(data) // 2 * 2]
                if data:
                    block = np.frombuffer(data, dtype="<i2").astype("float32") / 32768.0
                    self._cb(block.reshape(-1, 1), block.size, None, None)
        except (OSError, ValueError):
            return

    def __exit__(self, *exc: Any) -> None:
        p = self._proc
        if p is not None:
            with contextlib.suppress(OSError):
                p.terminate()
            try:
                p.wait(timeout=2)
            except Exception:  # noqa: BLE001
                with contextlib.suppress(OSError):
                    p.kill()
            with contextlib.suppress(Exception):
                p.stdout.close()
        if self._thread is not None:
            self._thread.join(timeout=2)


def recorder_argv(tool: str, device: str = "") -> list[str]:
    """Fixed argv for a capture tool: raw/streamed s16le, 16 kHz, mono, to stdout."""
    if tool == "arecord":
        argv = ["arecord", "-q", "-t", "raw", "-f", "S16_LE", "-r", str(SAMPLE_RATE), "-c", "1"]
        return argv + (["-D", device] if device else [])
    if tool == "pw-record":
        argv = ["pw-record", "--rate", str(SAMPLE_RATE), "--channels", "1", "--format", "s16"]
        return argv + (["--target", device] if device else []) + ["-"]
    raise VoiceConfigError("JARVIS_AUDIO_BACKEND must be sounddevice, arecord, pw-record or auto.")


def subprocess_stream(callback: Callable[..., None], block_samples: int, tool: str,
                      device: str = "") -> SubprocessStream:
    if shutil.which(tool) is None:
        raise VoiceConfigError(f"JARVIS_AUDIO_BACKEND={tool} but {tool} is not installed.")
    return SubprocessStream(recorder_argv(tool, device), callback, block_samples, wav_header=(tool == "pw-record"))


def open_input(callback: Callable[..., None], block_samples: int, sd_open: Callable[[], Any],
               env: Any = None, files: Any = None) -> Any:
    """The input stream for the configured backend. `sd_open` builds the sounddevice stream (the existing path)."""
    backend = audio_backend(env, files)
    device = audio_device(env, files)
    if backend == "sounddevice":
        return sd_open()
    if backend in ("arecord", "pw-record"):
        return subprocess_stream(callback, block_samples, backend, device)
    try:  # auto: sounddevice first, then whichever capture tool exists
        return sd_open()
    except Exception as first:  # noqa: BLE001  PortAudio missing, or no device it can open
        for tool in ("arecord", "pw-record"):
            if shutil.which(tool):
                return subprocess_stream(callback, block_samples, tool, device)
        raise VoiceConfigError(
            "No audio input works: sounddevice failed and neither arecord nor pw-record exists.") from first


def uses_subprocess_input(env: Any = None, files: Any = None) -> bool:
    return audio_backend(env, files) in ("arecord", "pw-record")


# ------------------------------------------------------------------------------------------------- engines
@dataclass(frozen=True)
class SttSettings:
    engine: str
    model: str = DEFAULT_FW_MODEL
    compute: str = "int8"
    device: str = "cpu"
    threads: int = 0
    language: str = "en"
    hotwords: bool = False
    vosk_path: str = ""


def stt_settings(env: Any = None, files: Any = None) -> SttSettings:
    engine = pick("JARVIS_STT_ENGINE", env, files).lower()
    if not engine:
        if sys.platform == "darwin":
            return SttSettings("parakeet")
        raise VoiceConfigError(
            "Set JARVIS_STT_ENGINE to faster-whisper, vosk or parakeet (environment or ~/.config/jarvis/model.env).")
    if engine not in ("parakeet", "faster-whisper", "vosk"):
        raise VoiceConfigError("JARVIS_STT_ENGINE must be parakeet, faster-whisper or vosk.")
    lang = pick("JARVIS_STT_LANGUAGE", env, files).lower() or "en"
    if not re.fullmatch(r"[a-z]{2,3}", lang):
        raise VoiceConfigError("JARVIS_STT_LANGUAGE must be two or three letters.")
    vosk = pick("JARVIS_VOSK_MODEL_PATH", env, files)
    if engine == "vosk":
        if not vosk:
            raise VoiceConfigError("Set JARVIS_VOSK_MODEL_PATH to an unpacked VOSK model folder.")
        vosk = str(_abs_path("JARVIS_VOSK_MODEL_PATH", vosk, want_dir=True))
    return SttSettings(
        engine=engine, model=pick("JARVIS_STT_MODEL", env, files) or DEFAULT_FW_MODEL,
        compute=_choice("JARVIS_STT_COMPUTE", ("int8", "int8_float32", "float32"), "int8", env, files),
        device=_choice("JARVIS_STT_DEVICE", ("cpu", "cuda"), "cpu", env, files),
        threads=_int("JARVIS_STT_THREADS", 0, 64, 0, env, files), language=lang,
        hotwords=_choice("JARVIS_STT_HOTWORDS", ("off", "on"), "off", env, files) == "on", vosk_path=vosk,
    )  # fmt: skip


MAX_HOTWORDS = 40


def _hotwords(vocab: Mapping[str, float] | None) -> str | None:
    if not vocab:
        return None
    best = sorted(vocab.items(), key=lambda kv: -kv[1])
    words = [w for w, _ in best if isinstance(w, str) and re.fullmatch(r"[A-Za-z0-9' .+-]{1,32}", w)]
    return ", ".join(dict.fromkeys(words))[:400] if words else None


class _Base:
    """Shared plumbing: a Transcriber needs transcribe_file and transcribe_samples."""

    def transcribe_command(self, samples: Any) -> str:
        return self.transcribe_samples(samples)

    def transcribe_dictation(self, samples: Any) -> str:
        """Dictated prose: like transcribe_samples but never rewrites "confirm four"."""
        return self.transcribe_samples(samples)

    def warm_up(self, seconds: tuple[float, ...] = (1.0, 3.0)) -> None:
        import numpy as np

        rng = np.random.default_rng(0)
        for s in seconds:
            self.transcribe_samples((rng.standard_normal(int(SAMPLE_RATE * s)) * 0.002).astype("float32"))

    def transcribe_samples(self, samples: Any) -> str:  # pragma: no cover - overridden
        raise NotImplementedError

    def transcribe_file(self, path: str | Path) -> str:
        samples = read_wav_samples(path)
        if samples is None:
            raise VoiceConfigError("Only 16-bit PCM WAV files are supported by this engine.")
        return self.transcribe_samples(samples)


class FasterWhisperTranscriber(_Base):
    """faster-whisper (CTranslate2, MIT) on CPU by default. Segments the model doubts are dropped (accept_segments)."""

    def __init__(self, settings: SttSettings | None = None, model: Any = None,
                 vocabulary: Mapping[str, float] | Callable[[], Mapping[str, float]] | None = None):  # fmt: skip
        self.settings = settings or SttSettings("faster-whisper")
        self._model = model
        self._vocab = vocabulary

    def _load(self) -> Any:
        if self._model is None:
            os.environ["HF_HUB_DISABLE_TELEMETRY"] = "1"
            path = resolve_faster_whisper(self.settings.model)
            from faster_whisper import WhisperModel  # needs the voice-linux extra

            s = self.settings
            self._model = WhisperModel(path, device=s.device, compute_type=s.compute, cpu_threads=s.threads,
                                       local_files_only=True)  # fmt: skip
        return self._model

    def _vocab_now(self) -> Mapping[str, float] | None:
        try:
            v = self._vocab() if callable(self._vocab) else self._vocab
        except Exception:  # noqa: BLE001  the list could not be read now: plain decoding
            return None
        return v if isinstance(v, Mapping) else None

    def _run(self, audio: Any, hotwords: str | None = None, digits: bool = True) -> str:
        kw: dict[str, Any] = {"language": self.settings.language, "beam_size": 5, "temperature": 0.0,
                              "condition_on_previous_text": False, "vad_filter": True,
                              "without_timestamps": True}  # fmt: skip
        if hotwords:
            kw["hotwords"] = hotwords
        segments, _info = self._load().transcribe(audio, **kw)
        return accept_segments(list(segments), digits)

    def transcribe_samples(self, samples: Any) -> str:
        return self._run(samples)

    def transcribe_dictation(self, samples: Any) -> str:
        return self._run(samples, digits=False)

    def transcribe_command(self, samples: Any) -> str:
        hw = _hotwords(self._vocab_now()) if self.settings.hotwords else None
        return self._run(samples, hw)

    def transcribe_file(self, path: str | Path) -> str:
        samples = read_wav_samples(path)
        return self._run(samples if samples is not None else str(path))  # other formats: the engine's decoder


class VoskTranscriber(_Base):
    """VOSK (Kaldi, Apache-2.0): small and fast, lower accuracy, no punctuation. Local, explicit model folder."""

    def __init__(self, settings: SttSettings | None = None, model: Any = None):
        self.settings = settings or SttSettings("vosk")
        self._model = model

    def _load(self) -> Any:
        if self._model is None:
            from vosk import Model, SetLogLevel  # needs the voice-linux extra

            SetLogLevel(-1)
            self._model = Model(self.settings.vosk_path)
        return self._model

    def transcribe_samples(self, samples: Any) -> str:
        return self._decode(samples, True)

    def transcribe_dictation(self, samples: Any) -> str:
        return self._decode(samples, False)

    def _decode(self, samples: Any, digits: bool) -> str:
        import json

        import numpy as np
        from vosk import KaldiRecognizer

        pcm = (np.clip(np.asarray(samples, dtype="float32"), -1.0, 1.0) * 32767).astype("<i2").tobytes()
        rec = KaldiRecognizer(self._load(), SAMPLE_RATE)
        rec.SetWords(True)
        for i in range(0, len(pcm), 8000):
            rec.AcceptWaveform(pcm[i : i + 8000])
        try:
            res = json.loads(rec.FinalResult())
        except ValueError:
            return ""
        text = clean_text(str(res.get("text", "")))
        confs = [w.get("conf") for w in res.get("result", []) if isinstance(w, dict)]
        if any(isinstance(c, float) and math.isnan(c) for c in confs):
            return ""
        if is_stock_phrase(text) or _repetitive(text):
            return ""
        return digitize_confirm(text) if digits else text


def make_transcriber(vocabulary: Any = None, env: Any = None, files: Any = None) -> Any:
    """The Transcriber for the configured engine. Parakeet stays the macOS default; on Linux name the engine."""
    s = stt_settings(env, files)
    if s.engine == "faster-whisper":
        return FasterWhisperTranscriber(s, vocabulary=vocabulary)
    if s.engine == "vosk":
        return VoskTranscriber(s)
    from .stt import ParakeetTranscriber

    return ParakeetTranscriber(vocabulary=vocabulary)


# ------------------------------------------------------------------------------------------ spoken feedback
CUE_TONES = {  # event -> list of (frequency Hz, seconds); synthesized locally, no system sound files are needed
    "awake": [(880, 0.07)], "ok": [(1320, 0.06)], "error": [(220, 0.25)], "nothing": [(440, 0.1)],
    "start_typing": [(660, 0.07), (990, 0.07)], "stop_typing": [(990, 0.07), (660, 0.07)],
    "waiting": [(520, 0.1), (520, 0.1)],
}  # fmt: skip
_ESPEAK_VOICE = re.compile(r"[A-Za-z0-9+_-]{1,32}")


def _tone_wav(parts: list[tuple[int, float]], rate: int = 22_050) -> bytes:
    import io

    frames = bytearray()
    for freq, secs in parts:
        n = int(rate * secs)
        for i in range(n):
            env = min(1.0, i / 200, (n - i) / 200)  # short fade: no click
            frames += struct.pack("<h", int(9000 * env * math.sin(2 * math.pi * freq * i / rate)))
        frames += b"\x00\x00" * int(rate * 0.02)
    buf = io.BytesIO()
    with wave.open(buf, "wb") as w:
        w.setnchannels(1)
        w.setsampwidth(2)
        w.setframerate(rate)
        w.writeframes(bytes(frames))
    return buf.getvalue()


class LinuxFeedbackBackend:
    """Builds the fixed argv lists (or process pipelines) for cues and speech. Text reaching `start_say` has already
    passed speakable_text; espeak-ng gets it after `--` and without -m (no markup is parsed), piper gets it on stdin."""

    def __init__(self, tts: str = "none", cue_player: str = "none", voice: str = "", rate: int = 0,
                 piper_model: str = "", which: Callable[[str], str | None] = shutil.which):  # fmt: skip
        self.tts, self.cue_player, self.voice, self.rate, self.piper_model = tts, cue_player, voice, rate, piper_model
        self._which = which
        self._dir: str | None = None
        self._lock = threading.Lock()

    def _player(self) -> str | None:
        if self.cue_player in ("none", ""):
            return None
        names = ("paplay", "pw-play", "aplay") if self.cue_player == "auto" else (self.cue_player,)
        return next((n for n in names if self._which(n)), None)

    def _cue_file(self, name: str) -> str | None:
        with self._lock:
            if self._dir is None:
                self._dir = tempfile.mkdtemp(prefix="jarvis-cues-")  # mode 0700
                atexit.register(shutil.rmtree, self._dir, True)
            path = Path(self._dir) / f"{name}.wav"
            if not path.exists():
                fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
                with os.fdopen(fd, "wb") as f:
                    f.write(_tone_wav(CUE_TONES[name]))
            return str(path)

    def cue_argv(self, name: str) -> list[str] | None:
        player = self._player()
        if player is None or name not in CUE_TONES:
            return None
        path = self._cue_file(name)
        return [player, "-q", path] if player == "aplay" else [player, path]

    def say_argv(self, text: str) -> list[str] | None:
        """espeak-ng argv, or None (piper uses start_say; none speaks nothing)."""
        if self.tts != "espeak-ng" or not text or not self._which("espeak-ng"):
            return None
        argv = ["espeak-ng"]
        if self.voice:
            argv += ["-v", self.voice]
        if self.rate:
            argv += ["-s", str(self.rate)]
        return argv + ["--", text]

    def _piper_rate(self) -> int:
        """The voice's own sample rate from its .onnx.json (22050 when it cannot be read)."""
        import json

        try:
            rate = json.loads(Path(self.piper_model + ".json").read_text(encoding="utf-8"))["audio"]["sample_rate"]
            return rate if isinstance(rate, int) and 8000 <= rate <= 48000 else 22_050
        except (OSError, ValueError, KeyError, TypeError):
            return 22_050

    def start_say(self, text: str, popen: Callable[..., Any]) -> Any:
        """Start speaking; returns the process to wait on, or None. Never raises for a missing tool."""
        if self.tts == "espeak-ng":
            argv = self.say_argv(text)
            return popen(argv, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL) if argv else None
        if self.tts == "piper" and self.piper_model and self._which("piper"):
            player = self._player() or next((n for n in ("aplay", "paplay") if self._which(n)), None)
            if player is None:
                return None
            tts = popen(["piper", "--model", self.piper_model, "--output-raw"], stdin=subprocess.PIPE,
                        stdout=subprocess.PIPE, stderr=subprocess.DEVNULL)  # fmt: skip
            try:
                tts.stdin.write(text.encode("utf-8") + b"\n")
                tts.stdin.close()
            except OSError:
                return None
            r = str(self._piper_rate())
            raw = ["aplay", "-q", "-t", "raw", "-f", "S16_LE", "-r", r, "-c", "1"] if player == "aplay" else [
                "pw-play", "--rate", r, "--channels", "1", "--format", "s16", "-"] if player == "pw-play" else [
                "paplay", "--raw", f"--rate={r}", "--channels=1", "--format=s16le"]
            return popen(raw, stdin=tts.stdout, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        return None


def feedback_backend(env: Any = None, files: Any = None, platform: str | None = None) -> LinuxFeedbackBackend | None:
    """The Linux feedback backend when this is Linux AND a feedback key is set; else None (the macOS path is used)."""
    if (platform or sys.platform) != "linux":
        return None
    tts = pick("JARVIS_TTS_ENGINE", env, files)
    cue = pick("JARVIS_CUE_PLAYER", env, files)
    if not (tts or cue):
        return None
    tts = _choice("JARVIS_TTS_ENGINE", ("espeak-ng", "piper", "none"), "none", env, files)
    cue = _choice("JARVIS_CUE_PLAYER", ("paplay", "pw-play", "aplay", "auto", "none"), "none", env, files)
    voice = pick("JARVIS_TTS_VOICE", env, files)
    if voice and (not _ESPEAK_VOICE.fullmatch(voice) or voice.startswith("-")):
        raise VoiceConfigError("JARVIS_TTS_VOICE has characters that are not allowed.")
    piper = pick("JARVIS_PIPER_MODEL", env, files)
    if tts == "piper":
        if not piper:
            raise VoiceConfigError("Set JARVIS_PIPER_MODEL to a piper .onnx voice when JARVIS_TTS_ENGINE=piper.")
        piper = str(_abs_path("JARVIS_PIPER_MODEL", piper, want_dir=False))
    rate = _int("JARVIS_TTS_RATE", 80, 400, 0, env, files)
    return LinuxFeedbackBackend(tts, cue, voice, rate, piper)
