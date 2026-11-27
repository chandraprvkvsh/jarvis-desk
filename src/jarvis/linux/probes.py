"""Read-only probes for `jarvis doctor` (capabilities in platform.py). Each answers (ok, reason) and never raises."""

from __future__ import annotations

import os
import stat

from ._run import default_run

_TMP_SOCKET = os.path.join(os.sep + "tmp", ".ydotool_socket")  # noqa: S108  ydotoold's own default location


def x_reachable(run=default_run) -> bool:
    if not os.environ.get("DISPLAY"):
        return False
    cp = run(["xdotool", "getdisplaygeometry"])
    if cp.returncode == 0:
        return True
    return run(["wmctrl", "-d"]).returncode == 0


def ydotool_socket() -> str:
    env = os.environ.get("YDOTOOL_SOCKET")
    if env:
        return env
    runtime = os.environ.get("XDG_RUNTIME_DIR")
    for cand in ((os.path.join(runtime, ".ydotool_socket"),) if runtime else ()) + (_TMP_SOCKET,):
        if os.path.exists(cand):
            return cand
    return os.path.join(runtime, ".ydotool_socket") if runtime else _TMP_SOCKET


def ydotool_ready(which=None) -> tuple[bool, str]:
    import shutil

    if (which or shutil.which)("ydotool") is None:
        return False, "ydotool is not installed"
    sock = ydotool_socket()
    try:
        mode = os.stat(sock).st_mode
    except OSError:
        return False, f"ydotoold is not running (no socket at {sock})"
    if not stat.S_ISSOCK(mode) or not os.access(sock, os.W_OK):
        return False, f"cannot write to {sock}"
    return True, ""


def atspi() -> tuple[bool, str]:
    from .atspi import availability

    return availability()
