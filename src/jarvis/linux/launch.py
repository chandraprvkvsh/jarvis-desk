"""Open apps, URLs and folders on Linux: fixed argv lists, no shell, nothing from outside parsed as an option.

Apps are resolved against the installed .desktop entries (XDG data dirs) and started with `gio launch <absolute path>`
(or `gtk-launch <desktop id>` when gio is missing). The name a user speaks is only ever compared against entry names;
the argv item is a path found by this module, always absolute (so it cannot start with a dash), or an id that matched
`_ID`. URLs have already passed tools.check_url (http/https only); here they are also percent-encoded so a space, quote,
backtick or newline cannot mean something to xdg-open's own scripts. Folders are absolute paths.
"""

from __future__ import annotations

import os
import re
import shutil
from collections.abc import Callable
from pathlib import Path
from urllib.parse import quote

_SAFE_NAME = re.compile(r"^\w[\w .&+'-]{0,63}$")  # the same rule as apps.py and tools._APP_NAME
_ID = re.compile(r"[A-Za-z0-9][A-Za-z0-9._+-]{0,120}")
_URL_SAFE = "%:/?#[]@!&=+,;-._~"
MAX_ENTRIES = 4000


def data_dirs(env: dict[str, str] | None = None) -> list[Path]:
    e = os.environ if env is None else env
    home = Path(e.get("XDG_DATA_HOME") or Path.home() / ".local" / "share")
    dirs = [home / "applications"]
    for d in (e.get("XDG_DATA_DIRS") or "/usr/local/share:/usr/share").split(":"):
        if d.strip():
            dirs.append(Path(d) / "applications")
    dirs += [Path("/var/lib/flatpak/exports/share/applications"), Path("/var/lib/snapd/desktop/applications")]
    return dirs


def parse_entry(text: str) -> dict[str, str] | None:
    """The [Desktop Entry] keys we use. None for hidden entries, non-applications, and the unreadable."""
    kv: dict[str, str] = {}
    inside = False
    for ln in text.splitlines():
        s = ln.strip()
        if s.startswith("["):
            inside = s == "[Desktop Entry]"
            continue
        if inside and "=" in s and not s.startswith("#"):
            k, _, v = s.partition("=")
            kv.setdefault(k.strip(), v.strip())  # unlocalised keys only count when they have no [xx]
    if kv.get("Type", "Application") != "Application" or kv.get("NoDisplay", "").lower() == "true":
        return None
    if kv.get("Hidden", "").lower() == "true" or not kv.get("Name") or not kv.get("Exec"):
        return None
    return kv


def scan(dirs: list[Path] | None = None) -> dict[str, tuple[str, Path]]:
    """{"xterm": ("XTerm", /usr/share/applications/xterm.desktop), ...}. Keys: lower-cased Name and desktop id stem.
    An earlier directory wins (user entries over system ones). Unsafe names are skipped."""
    out: dict[str, tuple[str, Path]] = {}
    seen = 0
    for d in dirs if dirs is not None else data_dirs():
        try:
            entries = sorted(d.glob("*.desktop"))
        except OSError:
            continue
        for p in entries:
            seen += 1
            if seen > MAX_ENTRIES:
                return out
            try:
                kv = parse_entry(p.read_text(encoding="utf-8", errors="replace")[:20000])
            except OSError:
                continue
            if kv is None:
                continue
            name = kv["Name"]
            if not _SAFE_NAME.match(name):
                continue
            out.setdefault(name.lower(), (name, p.resolve() if p.is_symlink() else p))
            stem = p.stem.lower()
            if _ID.fullmatch(p.stem):
                out.setdefault(stem, (name, p))
    return out


def url_argv(url: str) -> list[str]:
    """['xdg-open', 'https://...'] with every character that is not plainly URL-safe percent-encoded."""
    if not url.startswith(("http://", "https://")):
        raise ValueError("only http(s) URLs are opened")
    return ["xdg-open", quote(url, safe=_URL_SAFE)]


def folder_argv(path: Path) -> list[str]:
    p = str(path)
    if not p.startswith("/"):
        raise ValueError("folders are opened by absolute path")
    return ["xdg-open", p]


class LinuxLauncher:
    def __init__(self, entries: Callable[[], dict[str, tuple[str, Path]]] | None = None,
                 which: Callable[[str], str | None] | None = None):
        self._entries = entries or scan
        self._which = which or (lambda name: shutil.which(name))

    def resolve(self, name: str) -> tuple[str, Path] | None:
        if not _SAFE_NAME.match(name):
            return None
        return self._entries().get(name.strip().lower())

    def app_argv(self, name: str) -> list[str] | None:
        """argv that starts the app, or None when no installed entry has that name or no launcher is installed."""
        hit = self.resolve(name)
        if hit is None:
            return None
        path = hit[1]
        if self._which("gio") and path.is_absolute() and path.suffix == ".desktop":
            return ["gio", "launch", str(path)]
        if self._which("gtk-launch") and _ID.fullmatch(path.stem):
            return ["gtk-launch", path.stem]
        return None
