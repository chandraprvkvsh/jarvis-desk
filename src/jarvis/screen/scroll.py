"""Scroll the front window and list its controls. Both read only the front app, behind the same deny-list as click."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any

from . import policy
from .elements import CLICKABLE_ROLES, safe_words

AMOUNTS = {"small": 5, "page": 15, "large": 40, "end": 2000}  # in lines; "end" = to the top or bottom
MAX_LISTED = 12


@dataclass
class ScrollResult:
    ok: bool
    text: str
    spoken: str = ""


def post_scroll(lines: int, x: int, y: int) -> None:
    """Post a line-unit wheel event at (x, y). Positive lines scroll up (content moves down), as Quartz defines it."""
    import Quartz  # type: ignore[import-not-found]

    move = Quartz.CGEventCreateMouseEvent(None, Quartz.kCGEventMouseMoved, (x, y), Quartz.kCGMouseButtonLeft)
    Quartz.CGEventPost(Quartz.kCGHIDEventTap, move)
    left = abs(lines)
    sign = 1 if lines > 0 else -1
    while left > 0:  # chunks: one huge delta is clamped by many apps
        step = min(left, 20)
        ev = Quartz.CGEventCreateScrollWheelEvent(None, Quartz.kCGScrollEventUnitLine, 1, sign * step)
        Quartz.CGEventPost(Quartz.kCGHIDEventTap, ev)
        left -= step


def _gate(backend: Any, trust: Any = None) -> tuple[Any, ScrollResult | None]:
    """(the window, None) when the front app may be acted in, else (None, the refusal to give). `trust` is the
    controller's require_trust: it asks once per app, before the window is read."""

    def no(why: str) -> tuple[None, ScrollResult]:
        return None, ScrollResult(False, why + ".", "Not in this app.")

    front = getattr(backend, "frontmost", lambda: None)()
    if front is not None:
        why = policy.app_refusal(front[0], front[1])
        if why:
            return no(why)
        ask = trust(front[0], front[1]) if trust is not None else None
        if ask is not None:
            return None, ScrollResult(ask.ok, ask.text, ask.spoken)
    snap = backend.snapshot()
    if snap is None:
        return None, ScrollResult(False, "I can't read the screen: allow Accessibility for this terminal.",
                                  "Not in this app.")  # fmt: skip
    why = policy.app_refusal(snap.app, snap.bundle)
    if why:
        return no(why)
    ask = trust(snap.app, snap.bundle) if trust is not None else None
    if ask is not None:
        return None, ScrollResult(ask.ok, ask.text, ask.spoken)
    return snap, None


def scroll(backend: Any, direction: str, amount: str = "small", dry_run: bool = False,
           post: Any = post_scroll, trust: Any = None) -> ScrollResult:  # fmt: skip
    if direction not in ("up", "down") or amount not in AMOUNTS:
        return ScrollResult(False, "I can only scroll up or down.", "I can only scroll up or down.")
    snap, refused = _gate(backend, trust)
    if refused is not None:
        return refused
    lines = AMOUNTS[amount] * (1 if direction == "up" else -1)
    x, y, w, h = snap.window_frame
    cx, cy = x + w // 2, y + h // 2
    if dry_run:
        return ScrollResult(True, f"(dry run) would scroll {direction} {abs(lines)} lines.", f"Scrolled {direction}.")
    try:
        post(lines, cx, cy)
    except Exception:
        return ScrollResult(False, "I couldn't scroll.", "I couldn't scroll.")
    return ScrollResult(True, f"Scrolled {direction}.", f"Scrolled {direction}.")


def read_controls(backend: Any, trust: Any = None) -> ScrollResult:
    """Up to MAX_LISTED clickable control names. The text is screen content: callers must treat it as untrusted."""
    snap, refused = _gate(backend, trust)
    if refused is not None:
        return refused
    names: list[str] = []
    for e in snap.elements:
        if e.role not in CLICKABLE_ROLES or not e.enabled:
            continue
        name = safe_words(e.label or (e.aliases[0] if e.aliases else ""), 40)
        if name and name not in names:
            names.append(name)
        if len(names) >= MAX_LISTED:
            break
    if not names:
        return ScrollResult(False, "I can't see any controls.", "I can't see any controls.")
    n = len(names)
    return ScrollResult(True, "\n".join(f"{i}. {s}" for i, s in enumerate(names, 1)),
                        f"{n} controls on screen, listed on the screen.")  # fmt: skip
