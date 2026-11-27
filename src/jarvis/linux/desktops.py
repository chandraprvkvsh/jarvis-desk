"""Virtual desktops (workspaces) of an EWMH window manager, through wmctrl.

`LinuxDesktopBackend` implements the existing `DesktopBackend` protocol (read the layout, step, add, windows on other
desktops). `LinuxDesktops` reuses the whole `Desktops` controller (grammar, spread, progress, result wording) and only
replaces the three operations that were macOS-specific: switching (wmctrl -s instead of Control+Arrow), adding (wmctrl
-n instead of Mission Control) and moving a window (wmctrl -t instead of dragging its title bar, which needs no mouse).

Every operation is checked by reading the layout again, as on macOS. A window manager with no workspaces, or with
dynamic ones that refuse `wmctrl -n`, produces a plain failure, never a guess. On Wayland only XWayland windows and the
compositor's EWMH workspaces are visible; GNOME's Wayland session usually answers "cannot read the desktops".
"""

from __future__ import annotations

import re
import time
from collections.abc import Callable

from ..desktops import MAX_DESKTOPS, Desktops, Layout, Result
from ..windows import Win
from ._run import Run, default_run, wid_hex
from .windows import LinuxWindows


class LinuxDesktopBackend:
    def __init__(self, run: Run = default_run):
        self.run = run
        self.win = LinuxWindows(run)

    def layout(self) -> Layout | None:
        rows = []
        for ln in self.run(["wmctrl", "-d"]).stdout.splitlines():
            m = re.match(r"^(\d+)\s+([*-])", ln)
            if m:
                rows.append((int(m.group(1)), m.group(2) == "*"))
        if not rows:
            return None
        spaces = tuple(n for n, _ in rows)
        active = next((n for n, cur in rows if cur), -1)
        return Layout(spaces, active, 1)

    def blocker(self) -> tuple[str, str, str]:
        return self.win.blocker()

    def step(self, direction: int) -> bool:
        lay = self.layout()
        if lay is None or lay.index == 0:
            return False
        target = lay.index - 1 + (1 if direction > 0 else -1)
        if not 0 <= target < lay.count:
            return False
        return self.run(["wmctrl", "-s", str(target)]).returncode == 0

    def goto_index(self, zero_based: int) -> bool:
        return self.run(["wmctrl", "-s", str(int(zero_based))]).returncode == 0

    def window_space(self, w: Win) -> int | None:
        return self.win.desktop_of(w)

    def drag_begin(self, w: Win) -> bool:
        return False  # never used: LinuxDesktops moves windows with wmctrl -t

    def drag_end(self) -> None:
        return None

    def add_space(self) -> bool:
        lay = self.layout()
        if lay is None or lay.count >= MAX_DESKTOPS:
            return False
        return self.run(["wmctrl", "-n", str(lay.count + 1)]).returncode == 0

    def elsewhere(self, bundles: set[str] | None, name: str | None) -> list[tuple[int, Win]]:
        return self.win.elsewhere(bundles, name)

    def count_windows(self, bundle: str) -> int:
        b = bundle.lower()
        return sum(1 for _w, _d, _p, w in self.win._list() if w.bundle == b)

    def _spaces_of_wid(self, wid: int) -> list[int]:
        for w, d, _p, _win in self.win._list():
            if w == int(wid):
                return [d] if d >= 0 else []
        return []

    def _wid(self, w: Win) -> int | None:
        return w.handle if isinstance(w.handle, int) else None

    def send_to(self, w: Win, zero_based: int) -> bool:
        if not isinstance(w.handle, int) or w.handle <= 0:
            return False
        return self.run(["wmctrl", "-i", "-r", wid_hex(w.handle), "-t", str(int(zero_based))]).returncode == 0


class LinuxDesktops(Desktops):
    def __init__(self, backend: LinuxDesktopBackend | None = None, run: Run = default_run,
                 sleep: Callable[[float], None] = time.sleep, clock: Callable[[], float] = time.monotonic):
        super().__init__(backend or LinuxDesktopBackend(run), sleep, clock)
        self.be: LinuxDesktopBackend

    def _wait_active(self, index: int, tries: int = 12) -> bool:
        for _ in range(tries):
            now = self.layout()
            if now is not None and now.index == index:
                return True
            self._sleep(0.1)
        return False

    def go_to(self, number: int) -> Result:
        lay, bad = self._ready()
        if bad is not None or lay is None:
            return bad or Result(False, "no desktops")
        if not 1 <= number <= lay.count:
            n = lay.count
            return Result(False, f"there {'is' if n == 1 else 'are'} only {n} desktop{'' if n == 1 else 's'}",
                          f"There {'is' if n == 1 else 'are'} only {n}.")
        if number == lay.index:
            return Result(True, f"already on desktop {number}", f"Already on desktop {number}.")
        if not self.be.goto_index(number - 1) or not self._wait_active(number):
            now = self.layout()
            return Result(False, f"the desktop did not change (stopped at desktop {now.index if now else 0}); the "
                                 "window manager may not support workspace switching", "The desktop did not change.")
        return Result(True, f"desktop {number} of {lay.count}", f"Desktop {number}.")

    def add(self) -> Result:
        lay, bad = self._ready()
        if bad is not None or lay is None:
            return bad or Result(False, "no desktops")
        if lay.count >= MAX_DESKTOPS:
            return Result(False, f"at most {MAX_DESKTOPS} desktops", f"That is the most I add: {MAX_DESKTOPS}.")
        if not self.be.add_space():
            return Result(False, "the window manager refused to add a desktop (dynamic workspaces, or no EWMH "
                                 "support): add one in its settings", "I could not add a desktop.")
        for _ in range(10):
            now = self.layout()
            if now is not None and now.count == lay.count + 1:
                return Result(True, f"added desktop {now.count}", f"Added desktop {now.count}.")
            self._sleep(0.1)
        return Result(False, "no desktop was added", "I could not add a desktop.")

    def move_window(self, w: Win, number: int) -> Result:
        """Send a window to desktop `number` and follow it there (like the macOS behaviour), then verify."""
        lay, bad = self._ready()
        if bad is not None or lay is None:
            return bad or Result(False, "no desktops")
        if not 1 <= number <= lay.count:
            return Result(False, f"there are only {lay.count} desktops", f"There are only {lay.count}.")
        if number == lay.index:
            return Result(True, f"already on desktop {number}", f"It is already on desktop {number}.")
        if not self.be.send_to(w, number - 1):
            return Result(False, "I could not move that window", "I could not move that window.")
        for _ in range(10):
            if self.be.window_space(w) == number - 1:
                break
            self._sleep(0.1)
        else:
            return Result(False, f"the window manager does not show the window on desktop {number}",
                          "I could not move that window.")
        follow = self.go_to(number)
        if not follow.ok:
            return Result(False, f"moved the window to desktop {number} but could not follow it: {follow.text}",
                          "Moved it, but I did not follow.")
        return Result(True, f"moved to desktop {number}", f"Moved to desktop {number}.")
