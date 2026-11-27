"""Output volume on Linux through wpctl (PipeWire) or pactl (PulseAudio), fixed argv, no shell."""

from __future__ import annotations

import re
import shutil
from collections.abc import Callable

from ._run import Run, default_run

_SINK = "@DEFAULT_AUDIO_SINK@"


class LinuxVolume:
    def __init__(self, run: Run = default_run, which: Callable[[str], str | None] = shutil.which):
        self.run, self._which = run, which

    def _tool(self) -> str | None:
        return "wpctl" if self._which("wpctl") else "pactl" if self._which("pactl") else None

    def get(self) -> int | None:
        t = self._tool()
        if t == "wpctl":
            m = re.search(r"Volume:\s*([0-9.]+)", self.run(["wpctl", "get-volume", _SINK]).stdout)
            return round(float(m.group(1)) * 100) if m else None
        if t == "pactl":
            m = re.search(r"(\d{1,3})%", self.run(["pactl", "get-sink-volume", "@DEFAULT_SINK@"]).stdout)
            return int(m.group(1)) if m else None
        return None

    def set(self, level: int) -> tuple[bool, str]:
        n = max(0, min(100, int(level)))
        t = self._tool()
        if t == "wpctl":
            cp = self.run(["wpctl", "set-volume", _SINK, f"{n}%"])
            self.run(["wpctl", "set-mute", _SINK, "0"])
        elif t == "pactl":
            cp = self.run(["pactl", "set-sink-volume", "@DEFAULT_SINK@", f"{n}%"])
            self.run(["pactl", "set-sink-mute", "@DEFAULT_SINK@", "0"])
        else:
            return False, "no volume tool found (install wireplumber or pulseaudio-utils)"
        return cp.returncode == 0, (cp.stderr or "failed").strip()[:200]

    def mute(self, on: bool) -> tuple[bool, str]:
        t = self._tool()
        flag = "1" if on else "0"
        if t == "wpctl":
            cp = self.run(["wpctl", "set-mute", _SINK, flag])
        elif t == "pactl":
            cp = self.run(["pactl", "set-sink-mute", "@DEFAULT_SINK@", flag])
        else:
            return False, "no volume tool found (install wireplumber or pulseaudio-utils)"
        return cp.returncode == 0, (cp.stderr or "failed").strip()[:200]
