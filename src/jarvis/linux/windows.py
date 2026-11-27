"""Windows on X11 (and XWayland clients on Wayland) through wmctrl and xdotool: list, focus, move, minimise, close.

`wmctrl -lGpx` lines: `0x04200003  0 1234 10 20 300 400 xterm.XTerm  host title...` (id desktop pid x y w h class
host title). The title is the rest of the line and comes from another program, so it is untrusted: it is cleaned
(`clean_title`) and never reaches an argv. Windows are addressed by their numeric id, formatted by us from an int.

Wayland: native Wayland windows are invisible to X tools. `front_app()` therefore asks AT-SPI there (an X "active
window" can be a stale XWayland one while a native window really has focus) and fails closed when it cannot.
"""

from __future__ import annotations

import re
from typing import Any

from ..windows import MAX_WINDOWS, Rect, Win, clean_title
from ._run import Run, default_run, wid_hex

_SKIP_CLASSES = frozenset({"desktop_window", "gnome-panel", "xfce4-panel", "tint2", "plasmashell", "polybar",
                           "stalonetray", "conky", "nemo-desktop"})  # fmt: skip
_LINE = re.compile(r"^(0x[0-9a-fA-F]+)\s+(-?\d+)\s+(\d+)\s+(-?\d+)\s+(-?\d+)\s+(\d+)\s+(\d+)\s+"
                   r"(\S+)\s+(\S+)(?:\s+(.*))?$")
_CLS_SAFE = re.compile(r"[^a-z0-9._-]")


def app_id(wm_class: str) -> tuple[str, str]:
    """('XTerm', 'xterm') from 'xterm.XTerm' (instance.class). The id is the lower-cased class, safe as a trust key."""
    cls = wm_class.rsplit(".", 1)[-1] if "." in wm_class else wm_class
    return cls, _CLS_SAFE.sub("-", cls.lower())[:64]


class LinuxWindows:
    """WindowBackend on X (see windows.WindowBackend)."""

    def __init__(self, run: Run = default_run):
        self.run = run

    # -- reads
    def trusted(self) -> bool:
        return self.run(["wmctrl", "-d"]).returncode == 0

    def blocker(self) -> tuple[str, str, str]:
        """(code, why, hint) for why this backend cannot work now: tools not installed (exit 127), no display, Wayland,
        or a display that does not answer. See platform.x_blocker."""
        from .. import platform as plat

        missing = [t for t, argv in (("wmctrl", ["wmctrl", "-d"]), ("xdotool", ["xdotool", "version"]))
                   if self.run(argv).returncode == 127]
        return plat.x_blocker(plat.current(), missing, self.run(["wmctrl", "-d"]).returncode == 0)

    def _desktops(self) -> list[tuple[int, bool, tuple[int, int, int, int] | None]]:
        out = []
        for ln in self.run(["wmctrl", "-d"]).stdout.splitlines():
            m = re.match(r"^(\d+)\s+([*-]).*?WA:\s*(-?\d+),(-?\d+)\s+(\d+)x(\d+)", ln)
            if m:
                out.append((int(m.group(1)), m.group(2) == "*",
                            (int(m.group(3)), int(m.group(4)), int(m.group(5)), int(m.group(6)))))
            else:
                m2 = re.match(r"^(\d+)\s+([*-])", ln)
                if m2:
                    out.append((int(m2.group(1)), m2.group(2) == "*", None))
        return out

    def current_desktop(self) -> int | None:
        return next((n for n, cur, _ in self._desktops() if cur), None)

    def screens(self) -> list[Rect]:
        """Monitors (xrandr), clipped to the window manager's work area so panels are not covered."""
        work = next((wa for _, cur, wa in self._desktops() if cur and wa), None)
        rects: list[Rect] = []
        for ln in self.run(["xrandr", "--listmonitors"]).stdout.splitlines():
            m = re.search(r"\s(\d+)/\d+x(\d+)/\d+\+(-?\d+)\+(-?\d+)\s", ln + " ")
            if m:
                rects.append(Rect(int(m.group(3)), int(m.group(4)), int(m.group(1)), int(m.group(2))))
        if not rects:
            m = re.search(r"(\d+)\s+(\d+)", self.run(["xdotool", "getdisplaygeometry"]).stdout)
            if m:
                rects = [Rect(0, 0, int(m.group(1)), int(m.group(2)))]
            elif work:
                rects = [Rect(*work)]
        if work and rects:
            clipped = []
            for r in rects:
                x1, y1 = max(r.x, work[0]), max(r.y, work[1])
                x2, y2 = min(r.x + r.w, work[0] + work[2]), min(r.y + r.h, work[1] + work[3])
                clipped.append(Rect(x1, y1, x2 - x1, y2 - y1) if x2 > x1 and y2 > y1 else r)
            rects = clipped
        return sorted(rects, key=lambda r: (r.x, r.y))

    def active_id(self) -> int | None:
        cp = self.run(["xdotool", "getactivewindow"])
        s = cp.stdout.strip()
        return int(s) if cp.returncode == 0 and s.isdigit() else None

    def _list(self) -> list[tuple[int, int, int, Win]]:
        """(window id, desktop, pid, Win) for every managed window, current desktop or not."""
        cp = self.run(["wmctrl", "-lGpx"])
        if cp.returncode != 0:
            return []
        active = self.active_id()
        out = []
        for ln in cp.stdout.splitlines():
            m = _LINE.match(ln)
            if not m:
                continue
            wid, desk, pid = int(m.group(1), 16), int(m.group(2)), int(m.group(3))
            x, y, w, h = (int(m.group(i)) for i in (4, 5, 6, 7))
            cls, ident = app_id(m.group(8))
            if ident in _SKIP_CLASSES or w < 20 or h < 20:
                continue
            out.append((wid, desk, pid, Win(cls, ident, clean_title(m.group(10)), Rect(x, y, w, h),
                                            focused=(wid == active), handle=wid)))
        return out

    def front_bundle(self) -> str | None:
        fa = front_app(self.run)
        return fa[1] if fa else None

    def windows(self, bundles: set[str] | None, name: str | None) -> list[Win]:
        cur = self.current_desktop()
        front = self.front_bundle()
        want = {b.lower() for b in bundles} if bundles is not None else None
        out = []
        for _wid, desk, _pid, w in self._list():
            if cur is not None and desk not in (cur, -1):
                continue  # like Spaces on macOS: the current desktop only (elsewhere() has the rest)
            if want is not None and w.bundle not in want:
                continue
            if name is not None and name.lower() not in (w.app.lower(), w.bundle):
                continue
            if bundles is None and name is None and w.bundle != front:
                continue
            out.append(w)
        return out[:MAX_WINDOWS]

    def elsewhere(self, bundles: set[str] | None, name: str | None) -> list[tuple[int, Win]]:
        cur = self.current_desktop()
        want = {b.lower() for b in bundles} if bundles is not None else None
        out = []
        for _wid, desk, _pid, w in self._list():
            if desk in (cur, -1):
                continue
            if want is not None and w.bundle not in want:
                continue
            if name is not None and name.lower() not in (w.app.lower(), w.bundle):
                continue
            out.append((desk, w))
        return out[:MAX_WINDOWS]

    def desktop_of(self, w: Win) -> int | None:
        return next((d for wid, d, _p, _w in self._list() if wid == w.handle and d >= 0), None)

    # -- actions (a window is addressed by its numeric id)
    @staticmethod
    def _id(w: Win) -> str | None:
        return wid_hex(w.handle) if isinstance(w.handle, int) and w.handle > 0 else None

    def move(self, w: Win, rect: Rect) -> bool:
        wid = self._id(w)
        if wid is None:
            return False
        # a maximised window ignores a resize: take that state off first (harmless when it is not set)
        self.run(["wmctrl", "-i", "-r", wid, "-b", "remove,maximized_vert,maximized_horz"])
        e = f"0,{int(rect.x)},{int(rect.y)},{int(rect.w)},{int(rect.h)}"
        return self.run(["wmctrl", "-i", "-r", wid, "-e", e]).returncode == 0

    def focus(self, w: Win) -> bool:
        wid = self._id(w)
        return wid is not None and self.run(["wmctrl", "-i", "-a", wid]).returncode == 0

    def minimize(self, w: Win) -> bool:
        wid = self._id(w)
        return wid is not None and self.run(["xdotool", "windowminimize", str(int(w.handle))]).returncode == 0

    def close(self, w: Win) -> bool:
        """Ask the window to close (WM_DELETE_WINDOW), as its close button does: the app may still ask to save."""
        wid = self._id(w)
        return wid is not None and self.run(["wmctrl", "-i", "-c", wid]).returncode == 0

    def hide_app(self, name: str) -> bool | None:
        """No such thing as hiding an app on X: None means 'no app of that name' to the caller, so refuse plainly."""
        return None


def front_app(run: Run = default_run, session: Any = None) -> tuple[str, str, int] | None:
    """(name, app id, pid) of the app with keyboard focus; None when unknown. Wayland asks AT-SPI only."""
    from .. import platform as plat

    s = session or plat.current()
    if s.is_wayland:
        from .atspi import active_app

        return active_app()
    be = LinuxWindows(run)
    active = be.active_id()
    if active is None:
        return None
    for wid, _d, pid, w in be._list():
        if wid == active:
            return (w.app, w.bundle, pid)
    return None
