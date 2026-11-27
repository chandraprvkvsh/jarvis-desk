"""Split a continuous microphone stream into utterances. Energy-based, so there is no extra model or licence.

Speech starts after a few consecutive loud frames and ends after `end_silence_s` of quiet. A short pre-roll is kept
so the first syllable is not clipped. The threshold follows the room: it is a multiple of a running noise-floor
estimate, with an absolute minimum so a silent room does not trigger on a keyboard click.
"""

from __future__ import annotations

from collections import deque
from typing import Any

import numpy as np

SAMPLE_RATE = 16_000


class Segmenter:
    def __init__(
        self,
        rate: int = SAMPLE_RATE,
        frame_ms: int = 30,
        pre_roll_s: float = 0.5,  # RealtimeSTT's default is 1.0 s; 0.5 s is enough for onsets and keeps clips short
        end_silence_s: float = 0.7,  # scouted defaults range 0.2-1.2 s; 0.6-0.8 s avoids cutting mid-sentence pauses
        max_s: float = 20.0,
        min_s: float = 0.35,
        start_frames: int = 3,
        floor_mult: float = 3.0,
        min_threshold: float = 0.006,
        floor_window_s: float = 8.0,
        floor_pct: float = 10.0,
        floor_cap: float = 0.08,
    ):
        self.rate = rate
        self.frame = int(rate * frame_ms / 1000)
        self._pre = deque(maxlen=max(1, int(pre_roll_s * 1000 / frame_ms)))
        self._end_frames = int(end_silence_s * 1000 / frame_ms)
        self._max_frames = int(max_s * 1000 / frame_ms)
        self._min_frames = int(min_s * 1000 / frame_ms)
        self._start_frames = start_frames
        self.floor_mult, self.min_threshold = floor_mult, min_threshold
        self.floor = 0.003
        self._hist: deque[float] = deque(maxlen=max(10, int(floor_window_s * 1000 / frame_ms)))
        self._floor_pct, self._floor_cap = floor_pct, floor_cap
        self._rest = np.zeros(0, dtype="float32")
        self.reset()

    def reset(self) -> None:
        """Forget any partial utterance (e.g. after the assistant spoke, so it cannot hear itself)."""
        self._pre.clear()
        self._speech: list[Any] = []
        self._in_speech = False
        self._loud = 0
        self._quiet = 0
        self._active = 0
        self._rest = np.zeros(0, dtype="float32")

    @property
    def threshold(self) -> float:
        return max(self.min_threshold, self.floor * self.floor_mult)

    @property
    def in_speech(self) -> bool:
        return self._in_speech

    def feed(self, samples: Any) -> list[Any]:
        """Add audio; return a list of completed utterances (float32 arrays), usually empty."""
        clean = np.nan_to_num(np.asarray(samples, dtype="float32").reshape(-1), nan=0.0, posinf=1.0, neginf=-1.0)
        data = np.concatenate([self._rest, clean])
        n = len(data) // self.frame
        self._rest = data[n * self.frame :]
        out: list[Any] = []
        for i in range(n):
            done = self._frame(data[i * self.frame : (i + 1) * self.frame])
            if done is not None:
                out.append(done)
        return out

    def _frame(self, f: Any) -> Any | None:
        rms = float(np.sqrt(np.mean(f * f)))
        # Room noise = a low percentile of recent frame energy. Speech pauses keep it low; steady noise raises it.
        self._hist.append(rms)
        if len(self._hist) >= 10:
            self.floor = min(float(np.percentile(self._hist, self._floor_pct)), self._floor_cap)
        loud = rms >= self.threshold
        if not self._in_speech:
            if not loud:
                self._loud = 0
                self._pre.append(f)
                return None
            self._loud += 1
            self._pre.append(f)
            if self._loud >= self._start_frames:
                self._in_speech, self._quiet, self._active = True, 0, self._loud
                self._speech = list(self._pre)
                self._pre.clear()
            return None
        self._speech.append(f)
        self._active += 1
        self._quiet = 0 if loud else self._quiet + 1
        if self._quiet >= self._end_frames or len(self._speech) >= self._max_frames:
            return self._finish()
        return None

    def _finish(self) -> Any | None:
        trimmed = self._active - self._quiet  # frames of actual speech: no pre-roll, no closing silence
        audio = np.concatenate(self._speech) if self._speech else None
        self._speech, self._in_speech, self._loud, self._quiet, self._active = [], False, 0, 0, 0
        if audio is None or trimmed < self._min_frames:
            return None  # a click or cough, not speech
        return audio
