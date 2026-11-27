"""Helpers for tests/linux (a fake runner and the real-X skip marker). Not a conftest: the suite's root conftest.py is
imported by name from other tests, and a second conftest.py on sys.path would shadow it."""

from __future__ import annotations

import shutil
import subprocess
import sys

import pytest


class FakeRun:
    """Records every call as (argv, input). `script` maps an argv prefix (tuple) to (returncode, stdout, stderr); the
    longest matching prefix wins; unknown calls succeed with empty output."""

    def __init__(self, script: dict[tuple[str, ...], tuple[int, str, str] | str] | None = None):
        self.calls: list[tuple[list[str], str | None]] = []
        self.script = script or {}

    def __call__(self, argv, input=None, timeout=5.0):  # noqa: A002
        assert isinstance(argv, list) and all(isinstance(a, str) for a in argv), "argv must be a list of str"
        self.calls.append((list(argv), input))
        best = max((k for k in self.script if tuple(argv[:len(k)]) == k), key=len, default=None)
        got = self.script.get(best, (0, "", "")) if best is not None else (0, "", "")
        if isinstance(got, str):
            got = (0, got, "")
        return subprocess.CompletedProcess(argv, got[0], got[1], got[2])

    @property
    def argvs(self) -> list[list[str]]:
        return [a for a, _ in self.calls]


def real_x_available() -> bool:
    import os

    return (sys.platform.startswith("linux") and bool(os.environ.get("DISPLAY"))
            and os.environ.get("JARVIS_LINUX_E2E") == "1"
            and all(shutil.which(t) for t in ("xdotool", "wmctrl", "xterm")))


requires_x = pytest.mark.skipif(
    not real_x_available(), reason="needs JARVIS_LINUX_E2E=1, a DISPLAY and xdotool/wmctrl/xterm")
