"""Screenshots for --vision on Linux: the desktop portal (GNOME, KDE), spectacle (KDE), grim (wlroots Wayland), or
scrot / ImageMagick import (X11). Returns PNG bytes; the file
is a private temp file that is removed at once. The whole screen is captured (no per-window capture, and no downscaling:
`max_side` is accepted for the caller's signature only), which is why --vision stays opt-in.
"""

from __future__ import annotations

import os
import shutil
import struct
import tempfile
from collections.abc import Callable

from .. import platform as plat
from ._run import Run, default_run

MAX_SIDE = 1280


def png_size(data: bytes) -> tuple[int, int] | None:
    if len(data) < 24 or data[:8] != b"\x89PNG\r\n\x1a\n" or data[12:16] != b"IHDR":
        return None
    w, h = struct.unpack(">II", data[16:24])
    return (w, h) if w > 0 and h > 0 else None


def capture_argv(session: plat.Session, out_path: str, which: Callable[[str], str | None] = shutil.which,
                 geometry: tuple[int, int, int, int] | None = None) -> list[str] | None:
    """The command that writes a PNG of the screen (or a region) to out_path; None when no tool fits the session."""
    for tool in plat.screenshot_tools(session):
        if tool == "portal":
            if which("gdbus") and os.path.exists(plat.PORTAL_PYTHON):
                return [plat.PORTAL_PYTHON, os.path.join(os.path.dirname(__file__), "portal_shot.py"), out_path]
            continue
        if not which(tool):
            continue
        if tool == "grim":
            argv = ["grim"]
            if geometry:
                x, y, w, h = geometry
                argv += ["-g", f"{x},{y} {w}x{h}"]
            return [*argv, out_path]
        if tool == "spectacle":
            return ["spectacle", "-b", "-n", "-f", "-o", out_path]
        if tool == "scrot":
            return ["scrot", "--overwrite", "--silent", out_path]  # whole screen; cropped below when geometry is known
        if tool == "import":
            return ["import", "-window", "root", out_path]
    return None


def capture_window_png(pid: int, max_side: int = MAX_SIDE, run: Run = default_run, session: plat.Session | None = None,
                       which: Callable[[str], str | None] = shutil.which) -> tuple[bytes, tuple[int, int]] | None:
    """PNG of the screen and its pixel size; None on any failure (no tool, tool failed, not a PNG)."""
    s = session or plat.current()
    fd, path = tempfile.mkstemp(prefix="jarvis-shot-", suffix=".png")
    os.close(fd)
    try:
        argv = capture_argv(s, path, which)
        if argv is None or run(argv, timeout=15).returncode != 0:
            return None
        with open(path, "rb") as f:
            data = f.read()
        size = png_size(data)
        return (data, size) if size else None
    except OSError:
        return None
    finally:
        try:
            os.unlink(path)
        except OSError:
            pass
