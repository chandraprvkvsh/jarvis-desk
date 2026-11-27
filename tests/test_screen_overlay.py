"""The click highlight: argument building, failure handling, and one real flash (JARVIS_MACOS_TESTS=1)."""

import os
import subprocess
import sys

import pytest

from jarvis.screen import overlay


def test_build_command_numbers_only():
    cmd = overlay.build_command((10, 20.5, 300, 40), 0.6, "00ff00")
    assert cmd[:3] == [sys.executable, "-m", "jarvis.screen.overlay"]
    assert cmd[3:] == ["10", "20.5", "300", "40", "0.6", "00ff00"]


def test_bad_color_falls_back():
    assert overlay.build_command((0, 0, 5, 5), 1, "red; rm -rf /")[-1] == overlay.DEFAULT_COLOR


def test_flash_passes_command_to_launcher():
    seen = []
    handle = overlay.flash((1, 2, 3, 4), 0.5, launcher=lambda c: seen.append(c) or "h", available=lambda: True)
    assert handle == "h" and seen[0][3:7] == ["1", "2", "3", "4"]


def test_seconds_clamped():
    seen = []
    overlay.flash((1, 2, 3, 4), 999, launcher=seen.append, available=lambda: True)
    assert seen[0][7] == "5"


@pytest.mark.parametrize(
    "frame",
    [None, (1, 2, 3), (0, 0, 0, 10), (0, 0, -5, 10), (float("nan"), 0, 5, 5), ("a", 0, 5, 5), (0, 0, float("inf"), 5)],
)
def test_invalid_frame_is_a_noop(frame):
    seen = []
    assert overlay.flash(frame, launcher=seen.append, available=lambda: True) is None
    assert seen == []


def test_launcher_failure_never_raises():
    def boom(cmd):
        raise OSError("no spawn")

    assert overlay.flash((1, 2, 3, 4), launcher=boom, available=lambda: True) is None


def test_no_appkit_is_a_noop():
    seen = []
    assert overlay.flash((1, 2, 3, 4), launcher=seen.append, available=lambda: False) is None
    assert seen == []


def test_disabled_highlighter_is_a_noop():
    seen = []
    overlay.make_highlighter(False, launcher=seen.append, available=lambda: True)((1, 2, 3, 4))
    assert seen == []


def test_enabled_highlighter_flashes():
    seen = []
    overlay.make_highlighter(True, 0.4, launcher=seen.append, available=lambda: True)((1, 2, 3, 4))
    assert len(seen) == 1 and seen[0][7] == "0.4"


def test_main_rejects_bad_args():
    assert overlay.main([]) == 2
    assert overlay.main(["0", "0", "0", "10", "1"]) == 2


@pytest.mark.skipif(os.environ.get("JARVIS_MACOS_TESTS") != "1", reason="set JARVIS_MACOS_TESTS=1 to run")
def test_real_flash_exits_cleanly():
    proc = overlay.flash((20, 60, 240, 60), 0.8)  # a corner of the screen, visible for under a second
    assert isinstance(proc, subprocess.Popen)
    assert proc.wait(timeout=8) == 0
