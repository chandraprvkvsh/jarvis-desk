"""Names of the apps installed on this computer, so "open telegram" or "open spotify" needs no model call."""

from __future__ import annotations

import re
import time
from pathlib import Path

APP_DIRS = (
    Path("/Applications"),
    Path("/System/Applications"),
    Path("/System/Applications/Utilities"),
    Path("/Applications/Utilities"),
    Path.home() / "Applications",
)
_SAFE_NAME = re.compile(r"^\w[\w .&+'-]{0,63}$")  # the same rule open_app enforces
_TTL_S = 300.0
_cache: tuple[float, dict[str, str]] = (-1e9, {})


def scan(dirs: tuple[Path, ...] = APP_DIRS) -> dict[str, str]:
    """{"visual studio code": "Visual Studio Code", ...}. Unreadable folders and unsafe names are skipped."""
    apps: dict[str, str] = {}
    for d in dirs:
        try:
            entries = sorted(d.iterdir())
        except OSError:
            continue
        for e in entries:
            if e.suffix == ".app" and _SAFE_NAME.match(e.stem):
                apps.setdefault(e.stem.lower(), e.stem)
    return apps


def installed_apps(clock=time.monotonic, dirs: tuple[Path, ...] = APP_DIRS) -> dict[str, str]:
    """Cached for a few minutes: a new install is picked up without restarting."""
    global _cache
    now = clock()
    if now - _cache[0] > _TTL_S:
        from . import platform as plat

        if plat.is_linux() and dirs is APP_DIRS:  # installed .desktop entries instead of /Applications
            from .linux.launch import scan as scan_desktop_entries

            _cache = (now, {k: label for k, (label, _path) in scan_desktop_entries().items()})
        else:
            _cache = (now, scan(dirs))
    return _cache[1]
