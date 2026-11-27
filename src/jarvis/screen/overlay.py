"""Show the user which control is about to be clicked ("highlight, then act").

A CLI process has no run loop, so the outline is drawn by a short-lived child process
(`python -m jarvis.screen.overlay x y w h seconds [rrggbb]`). The child is a background app (no Dock icon, never
activated), its window ignores the mouse and does not take focus, and it kills itself after a hard deadline.
`flash` never raises and never blocks the caller.
"""

from __future__ import annotations

import importlib.util
import math
import subprocess
import sys
from collections.abc import Callable, Sequence
from typing import Any

Frame = tuple[float, float, float, float]  # x, y, width, height in screen points, top-left origin (as AX reports)

DEFAULT_COLOR = "ff3b30"  # system red
BORDER = 3  # outline thickness in points
MAX_SECONDS = 5.0
GRACE = 3.0  # extra seconds before the child kills itself, if the window server never answers


def _seconds(value: object) -> float:
    try:
        s = float(value)  # type: ignore[arg-type]
    except (TypeError, ValueError):
        return 0.6
    return min(max(s, 0.05), MAX_SECONDS) if math.isfinite(s) else 0.6


def _hex(color: object) -> str:
    c = str(color or "").lstrip("#").lower()
    return c if len(c) == 6 and all(ch in "0123456789abcdef" for ch in c) else DEFAULT_COLOR


def _valid(frame: object) -> Frame | None:
    try:
        x, y, w, h = (float(v) for v in frame)  # type: ignore[union-attr]
    except (TypeError, ValueError):
        return None
    if not all(math.isfinite(v) for v in (x, y, w, h)) or w <= 0 or h <= 0 or w > 20000 or h > 20000:
        return None
    return x, y, w, h


def build_command(frame: Frame, seconds: float, color: str = DEFAULT_COLOR) -> list[str]:
    """argv for the child. Numbers only, no shell, so nothing from the screen can be injected."""
    x, y, w, h = frame
    return [sys.executable, "-m", "jarvis.screen.overlay", f"{x:g}", f"{y:g}", f"{w:g}", f"{h:g}",
            f"{seconds:g}", _hex(color)]  # fmt: skip


def appkit_available() -> bool:
    return importlib.util.find_spec("AppKit") is not None


def _spawn(cmd: Sequence[str]) -> Any:
    """Default launcher: start the child detached and return at once (the caller may wait on the handle)."""
    return subprocess.Popen(list(cmd), stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                            stderr=subprocess.DEVNULL, start_new_session=True)  # fmt: skip


def flash(
    frame: Frame,
    seconds: float = 0.6,
    color: str = DEFAULT_COLOR,
    *,
    launcher: Callable[[Sequence[str]], Any] | None = None,
    available: Callable[[], bool] | None = None,
) -> Any:
    """Outline `frame` on screen for `seconds`. Returns the child handle (or None); never raises, never blocks."""
    try:
        f = _valid(frame)
        if f is None or not (available or appkit_available)():
            return None
        return (launcher or _spawn)(build_command(f, _seconds(seconds), color))
    except Exception:  # noqa: BLE001 - a cosmetic hint must never break a click
        return None


def make_highlighter(
    enabled: bool, seconds: float = 0.6, color: str = DEFAULT_COLOR, **kw: Any
) -> Callable[[Frame], None]:
    """A callable(frame) for the controller's optional `highlight` hook. A no-op when disabled."""
    if not enabled:
        return lambda frame: None

    def highlight(frame: Frame) -> None:
        flash(frame, seconds, color, **kw)

    return highlight


# --- the child process -------------------------------------------------------------------------------------------


def _show(frame: Frame, seconds: float, color: str) -> None:  # pragma: no cover - needs a window server
    import AppKit
    import Foundation

    app = AppKit.NSApplication.sharedApplication()
    app.setActivationPolicy_(AppKit.NSApplicationActivationPolicyAccessory)  # no Dock icon, never frontmost
    x, y, w, h = frame
    screen_h = AppKit.NSScreen.screens()[0].frame().size.height  # the primary screen: origin of both coordinate spaces
    pad = BORDER  # draw just outside the control so the outline does not cover it
    rect = AppKit.NSMakeRect(x - pad, screen_h - (y + h) - pad, w + 2 * pad, h + 2 * pad)
    win = AppKit.NSWindow.alloc().initWithContentRect_styleMask_backing_defer_(
        rect, AppKit.NSWindowStyleMaskBorderless,
        AppKit.NSBackingStoreBuffered, False)  # fmt: skip
    win.setOpaque_(False)
    win.setBackgroundColor_(AppKit.NSColor.clearColor())
    win.setHasShadow_(False)
    win.setIgnoresMouseEvents_(True)
    win.setReleasedWhenClosed_(False)
    win.setLevel_(AppKit.NSScreenSaverWindowLevel)  # above full-screen apps and the menu bar
    win.setCollectionBehavior_(AppKit.NSWindowCollectionBehaviorCanJoinAllSpaces
                               | AppKit.NSWindowCollectionBehaviorFullScreenAuxiliary
                               | AppKit.NSWindowCollectionBehaviorStationary
                               | AppKit.NSWindowCollectionBehaviorIgnoresCycle)  # fmt: skip
    view = win.contentView()
    view.setWantsLayer_(True)
    r, g, b = (int(color[i : i + 2], 16) / 255 for i in (0, 2, 4))
    layer = view.layer()
    layer.setBorderWidth_(BORDER)
    layer.setCornerRadius_(4)
    layer.setBorderColor_(AppKit.NSColor.colorWithSRGBRed_green_blue_alpha_(r, g, b, 0.95).CGColor())
    win.orderFrontRegardless()  # shows without activating this process or taking key focus
    Foundation.NSRunLoop.currentRunLoop().runUntilDate_(Foundation.NSDate.dateWithTimeIntervalSinceNow_(seconds))
    win.orderOut_(None)


def main(argv: list[str] | None = None) -> int:
    import os
    import signal

    args = sys.argv[1:] if argv is None else argv
    if len(args) < 5:
        print("usage: python -m jarvis.screen.overlay x y w h seconds [rrggbb]", file=sys.stderr)
        return 2
    frame = _valid(args[:4])
    if frame is None:
        return 2
    seconds = _seconds(args[4])
    color = _hex(args[5]) if len(args) > 5 else DEFAULT_COLOR
    signal.signal(signal.SIGALRM, lambda *_: os._exit(1))  # hard deadline, whatever the window server does
    signal.alarm(int(seconds + GRACE) + 1)
    try:
        _show(frame, seconds, color)
    except Exception as exc:  # noqa: BLE001
        print(f"overlay failed: {exc}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
