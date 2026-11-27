"""Microphone capture for push-to-talk. Needs the `voice` extra (sounddevice, numpy)."""

from __future__ import annotations

import io
import queue
import sys
import threading
import time
import wave
from collections.abc import Callable
from typing import Any

SAMPLE_RATE = 16_000
MAX_SECONDS = 20.0
MIN_SECONDS = 0.3
MIN_RMS = 0.005  # below this the clip is treated as silence (float32 samples in [-1, 1])


def to_wav_bytes(samples: Any, rate: int = SAMPLE_RATE) -> bytes:
    """float32 mono samples in [-1, 1] -> 16-bit PCM WAV bytes."""
    import numpy as np

    pcm = (np.clip(np.asarray(samples, dtype="float32"), -1.0, 1.0) * 32767).astype("<i2")
    buf = io.BytesIO()
    with wave.open(buf, "wb") as w:
        w.setnchannels(1)
        w.setsampwidth(2)
        w.setframerate(rate)
        w.writeframes(pcm.tobytes())
    return buf.getvalue()


def has_speech(samples: Any, rate: int = SAMPLE_RATE) -> bool:
    """Cheap gate: long enough and loud enough to be worth sending to the recogniser."""
    import numpy as np

    arr = np.asarray(samples, dtype="float32")
    if arr.size < MIN_SECONDS * rate:
        return False
    return float(np.sqrt(np.mean(arr**2))) >= MIN_RMS


def _configured_device() -> Any:
    """JARVIS_AUDIO_DEVICE for sounddevice (an index or a name), or None for PortAudio's default input."""
    from .linux_voice import audio_device

    dev = audio_device()
    return (int(dev) if dev.isdigit() else dev) if dev else None


def _open_input(callback: Callable[..., None], block_samples: int, sd_open: Callable[[], Any]) -> Any:
    """JARVIS_AUDIO_BACKEND picks the input: sounddevice (the default and the only macOS path), arecord, pw-record, or
    auto (sounddevice, else a capture tool). Unset means sounddevice, exactly as before."""
    from .linux_voice import open_input

    return open_input(callback, block_samples, sd_open)


class Recorder:
    """Record from the default input until `stop` is set (or MAX_SECONDS passes)."""

    def __init__(self, stream_factory: Callable[..., Any] | None = None):
        self._factory = stream_factory

    def _make_stream(self, callback: Callable[..., None]) -> Any:
        if self._factory is not None:
            return self._factory(callback)

        def sd_open() -> Any:
            import sounddevice as sd

            return sd.InputStream(samplerate=SAMPLE_RATE, channels=1, dtype="float32", callback=callback,
                                  device=_configured_device())  # fmt: skip

        return _open_input(callback, int(SAMPLE_RATE * 0.03), sd_open)

    def record(self, stop: threading.Event, max_seconds: float = MAX_SECONDS) -> Any:
        import numpy as np

        chunks: list[Any] = []

        def cb(indata: Any, frames: int, time_info: Any, status: Any) -> None:
            chunks.append(np.array(indata[:, 0] if getattr(indata, "ndim", 1) > 1 else indata, dtype="float32"))

        with self._make_stream(cb):
            stop.wait(timeout=max_seconds)
        return np.concatenate(chunks) if chunks else np.zeros(0, dtype="float32")


def _mic_hint() -> str:
    from .linux_voice import uses_subprocess_input

    if sys.platform == "linux" or uses_subprocess_input():
        return ("is one connected, is JARVIS_AUDIO_BACKEND / JARVIS_AUDIO_DEVICE right, and is it not muted or in use? "
                "Microphone access may also be blocked by your sound server or sandbox.")
    return ("is one connected, and does your terminal app have Microphone access in System Settings > Privacy & "
            "Security?")


class MicError(RuntimeError):
    """The microphone could not be opened at all (none connected, or access denied). The message holds no audio."""


STALL_S = 3.0  # the input delivers a block every 30 ms; this long with none means the device went away
# A live microphone is never EXACTLY zero (there is always some noise). A stream that keeps delivering blocks of pure
# zeros for this long is deaf: macOS switched the default input (AirPods) or the Mac woke from sleep and the old device
# now feeds silence. A hardware mute switch looks the same; the backoff below keeps that from becoming a loop.
ZERO_STALL_S = 4.0
NO_AUDIO_HINT = " If you just allowed the mic, restart jarvis."
RETRY_FIRST_S = 1.0
RETRY_MAX_S = 30.0


class BlockStream:
    """Continuous microphone blocks for hands-free listening. Iterate it; call flush() to drop queued audio.

    If the input goes away while listening (AirPods disconnect, a USB mic is pulled, sleep/wake, access revoked), the
    callback simply stops: no error is raised. So the time of the last block is watched, and a silent or inactive
    stream is closed and reopened with a growing pause between attempts, telling `on_problem` why. A stream that keeps
    delivering only exact zeros for ZERO_STALL_S is treated the same way (the device switched under it); each reopen
    asks for the CURRENT default input device."""

    def __init__(self, stream_factory: Callable[..., Any] | None = None, block_s: float = 0.03,
                 on_problem: Callable[[str], None] | None = None, clock: Callable[[], float] = time.monotonic,
                 stall_s: float = STALL_S, zero_stall_s: float = ZERO_STALL_S):  # fmt: skip
        self._factory = stream_factory
        self._q: queue.Queue[Any] = queue.Queue()
        self._block = int(SAMPLE_RATE * block_s)
        self.on_problem = on_problem
        self._clock = clock
        self._stall_s = stall_s
        self._last_block = 0.0
        self._zero_s = zero_stall_s
        self._last_sound = 0.0  # time of the newest block with any non-zero sample
        self._heard_any = False  # any non-zero sample since this stream was created
        self.reconnects = 0  # how many times the stream was reopened (for tests and the log)

    def flush(self) -> None:
        """Discard audio captured while we were busy (e.g. running a command), so it is not heard late."""
        try:
            while True:
                self._q.get_nowait()
        except queue.Empty:
            pass

    def _callback(self, indata: Any, frames: int, time_info: Any, status: Any) -> None:
        import numpy as np

        block = np.array(indata[:, 0] if getattr(indata, "ndim", 1) > 1 else indata, dtype="float32")
        now = self._clock()
        self._last_block = now
        if block.size and bool(np.any(block != 0)):
            self._last_sound = now
            self._heard_any = True
        self._q.put(block)

    def _open(self) -> Any:
        if self._factory is not None:
            return self._factory(self._callback)

        def sd_open() -> Any:
            import sounddevice as sd

            return sd.InputStream(samplerate=SAMPLE_RATE, channels=1, dtype="float32", blocksize=self._block,
                                  callback=self._callback, device=self._default_input(sd))  # fmt: skip

        return _open_input(self._callback, self._block, sd_open)

    @staticmethod
    def _default_input(sd: Any) -> Any:
        """The input device macOS uses NOW, asked again at every open (after _refresh_devices, so a headset that just
        became the default is seen). None (PortAudio's own default) when it cannot be read. JARVIS_AUDIO_DEVICE, when
        set, always wins."""
        configured = _configured_device()
        if configured is not None:
            return configured
        try:
            dev = sd.query_devices(kind="input")
            idx = dev.get("index") if isinstance(dev, dict) else None
            return idx if isinstance(idx, int) and idx >= 0 else None
        except Exception:  # noqa: BLE001  no default input right now: let the open itself fail and be retried
            return None

    def _refresh_devices(self) -> None:
        """PortAudio keeps the device list it saw at start; a headset plugged in later is only found after a restart
        of the library. Only for the real sounddevice backend; any failure just means the old list is used."""
        if self._factory is not None:
            return
        from .linux_voice import uses_subprocess_input

        if uses_subprocess_input():  # arecord / pw-record: nothing cached in PortAudio
            return
        try:
            import sounddevice as sd

            sd._terminate()  # noqa: SLF001
            sd._initialize()  # noqa: SLF001
        except Exception:  # noqa: BLE001, S110
            pass

    def _tell(self, msg: str) -> None:
        if self.on_problem is not None:
            try:
                self.on_problem(msg)
            except Exception:  # noqa: BLE001, S110  a failing message must not end listening
                pass

    def _stalled(self, s: Any) -> bool:
        return self._clock() - self._last_block > self._stall_s or getattr(s, "active", True) is False

    def _deaf(self) -> bool:
        """Blocks arrive, but every sample has been exactly zero for ZERO_STALL_S."""
        return self._clock() - self._last_sound > self._zero_s

    def _opened(self) -> None:
        now = self._clock()
        self._last_block = self._last_sound = now  # each open gets the full grace period

    def blocks(self, stop: threading.Event) -> Any:
        """Yield audio blocks, or None about every 0.2 s while there is none (so the caller's timers run). The first
        open must work (MicError otherwise); a microphone lost later is reopened with backoff until `stop`."""
        try:
            s = self._open()
            s.__enter__()
        except Exception as e:  # noqa: BLE001  PortAudioError and friends: say what, never a traceback
            raise MicError(f"I cannot open the microphone ({type(e).__name__}): {_mic_hint()}") from e
        self._opened()
        wait = RETRY_FIRST_S
        outage = False  # between "lost" and the first block of audio after it: each message is said once per outage
        open_failed = False
        try:
            while not stop.is_set():
                if s is not None:
                    try:
                        block = self._q.get(timeout=0.2)
                    except queue.Empty:
                        block = None
                    if block is not None and not self._deaf():
                        if outage and bool(block.size) and bool((block != 0).any()):  # zeros are no recovery
                            outage = open_failed = False
                            wait = RETRY_FIRST_S  # audio flows again: the next loss starts with a short pause
                            self._tell("The microphone is back.")
                        yield block
                        continue
                    if block is None and not self._stalled(s):
                        yield None  # lets the caller run timers (e.g. dictation idle timeout) while nobody is speaking
                        continue
                    self._close(s)
                    s = None
                    if not outage:
                        # only zeros since the very first open is how macOS feeds an app the mic was denied to
                        hint = block is not None and not self._heard_any
                        self._tell("I lost the microphone, reconnecting." + (NO_AUDIO_HINT if hint else ""))
                    outage = True
                # reconnect: wait (still ticking the caller), then try once; the pause doubles up to RETRY_MAX_S and is
                # only reset by real audio, so a device that opens but never delivers cannot make this spin
                deadline = self._clock() + wait
                wait = min(wait * 2, RETRY_MAX_S)
                while not stop.is_set() and self._clock() < deadline:
                    stop.wait(0.2)
                    yield None
                if stop.is_set():
                    break
                self._refresh_devices()
                self.flush()  # whatever the old device left queued is stale
                try:
                    s = self._open()
                    s.__enter__()
                except Exception as e:  # noqa: BLE001
                    s = None
                    if not open_failed:
                        self._tell(f"The microphone is still unavailable ({type(e).__name__}); I will keep trying.")
                    open_failed = True
                    continue
                self._opened()
                self.reconnects += 1
        finally:
            if s is not None:
                self._close(s)

    @staticmethod
    def _close(s: Any) -> None:
        try:
            s.__exit__(None, None, None)
        except Exception:  # noqa: BLE001, S110  a vanished device may fail to close; it is dropped anyway
            pass
