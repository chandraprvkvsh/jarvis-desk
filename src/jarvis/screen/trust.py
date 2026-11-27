"""Which apps the user has said jarvis may click in. Clicking is opt-in per app: a deny-list can never know every app
(a password manager nobody has heard of), an allow-list can. The file holds bundle ids (or a folded app name when
the app has none), one per line, readable by the user only. It never holds screen text."""

from __future__ import annotations

import contextlib
import os
import re
from pathlib import Path

from .elements import fold

DEFAULT_PATH = Path.home() / ".config" / "jarvis" / "screen_apps"


def _key(app: str, bundle: str) -> str:
    """The one line that stands for an app: its bundle id if it has one, else its folded name. Anything that could break
    the file (newlines, '#') is dropped, so an app name cannot write a second entry."""
    raw_bundle = bundle.strip().lower()
    if raw_bundle and not re.fullmatch(r"[a-z0-9._-]+", raw_bundle):
        return ""  # a bundle id with any other character is a look-alike of a real one: never remembered or matched
    b = raw_bundle
    name = " ".join(re.sub(r"[^\w ]|_", "", fold(app), flags=re.UNICODE).split())  # letters of any script, no '#'
    return b or name


class TrustStore:
    def __init__(self, path: Path | str | None = None):
        env = os.environ.get("JARVIS_SCREEN_TRUST_FILE")
        self.path = Path(path) if path is not None else Path(env) if env else DEFAULT_PATH

    def entries(self) -> set[str]:
        try:
            lines = self.path.read_text(encoding="utf-8").splitlines()
        except (OSError, ValueError):  # missing, unreadable or not UTF-8: nothing is trusted
            return set()
        return {ln.strip().lower() for ln in lines if ln.strip() and not ln.lstrip().startswith("#")}  # fmt: skip

    def is_trusted(self, app: str, bundle: str) -> bool:
        have = self.entries()
        return bool(have) and any(k and k in have for k in (_key("", bundle), _key(app, "")))

    def add(self, app: str, bundle: str) -> bool:
        """Remember an app. False when there is nothing safe to write (an unreadable name, a look-alike bundle id)."""
        key = _key(app, bundle)
        if not key:
            return False
        if key in self.entries():
            return True
        self.path.parent.mkdir(parents=True, exist_ok=True)
        tmp = self.path.with_name(self.path.name + ".tmp")
        body = "\n".join(sorted(self.entries() | {key})) + "\n"
        fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            f.write(body)
        os.replace(tmp, self.path)
        with contextlib.suppress(OSError):
            os.chmod(self.path, 0o600)
        return True
