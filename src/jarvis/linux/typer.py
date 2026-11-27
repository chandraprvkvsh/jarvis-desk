"""Typing and key chords on Linux, with the same gates as the macOS QuartzTyper.

Backends: xdotool on X11 (also reaches XWayland windows), ydotool on Wayland (uinput; needs the ydotoold daemon and
write access to /dev/uinput, see `jarvis doctor`). Text goes after `--` (xdotool) or on stdin (ydotool), so text that
starts with a dash is never an option. Chords are built from this program's own key table, never from spoken text.

Gates (all fail closed; typers.QuartzTyper is the model):
  - the front app must be known (on Wayland: from AT-SPI) and must not be a lock screen / authentication prompt;
  - a password field with focus refuses typing (AT-SPI says so), in terminal-named apps too;
  - when AT-SPI cannot say what has focus, typing is refused too, except in terminals, which expose no fields
    (like macOS, a password typed at a shell prompt cannot be seen from here);
  - Return is a bare Return only in apps where it just starts a new line; in a terminal, browser, chat app or unknown
    app it becomes a space (chat apps: Shift+Return), so audio can never run, send or submit something.
"""

from __future__ import annotations

import re
import time
from collections.abc import Callable
from typing import Any

from .. import platform as plat
from ..typers import CHAT_APPS, NEVER_TYPE, TERMINALS, safe_return_apps
from ._run import Run, default_run
from .windows import front_app as _front_app

CHUNK_CHARS = 120
_ASCII = re.compile(r"[\t\x20-\x7e]*")

_X_KEYS = {"return": "Return", "tab": "Tab", "delete": "BackSpace", "escape": "Escape", "space": "space",
           "forwarddelete": "Delete", "left": "Left", "right": "Right", "up": "Up", "down": "Down",
           "leftbracket": "bracketleft", "rightbracket": "bracketright"}  # fmt: skip
_X_MODS = {"cmd": "ctrl", "ctrl": "ctrl", "opt": "alt", "shift": "shift"}  # "command" is the primary shortcut key

# Linux input-event key codes (linux/input-event-codes.h) for ydotool; US layout positions.
_Y_ROWS = {"q": 16, "w": 17, "e": 18, "r": 19, "t": 20, "y": 21, "u": 22, "i": 23, "o": 24, "p": 25,
           "a": 30, "s": 31, "d": 32, "f": 33, "g": 34, "h": 35, "j": 36, "k": 37, "l": 38,
           "z": 44, "x": 45, "c": 46, "v": 47, "b": 48, "n": 49, "m": 50}  # fmt: skip
_Y_DIGITS = {"1": 2, "2": 3, "3": 4, "4": 5, "5": 6, "6": 7, "7": 8, "8": 9, "9": 10, "0": 11}
_Y_NAMED = {"return": 28, "tab": 15, "space": 57, "delete": 14, "escape": 1, "forwarddelete": 111, "left": 105,
            "right": 106, "up": 103, "down": 108, "leftbracket": 26, "rightbracket": 27,
            **{f"f{n}": 58 + n for n in range(1, 11)}, "f11": 87, "f12": 88}  # fmt: skip
_Y_MODS = {"ctrl": 29, "shift": 42, "alt": 56}
YDOTOOL_KEYS = {**_Y_ROWS, **_Y_DIGITS, **_Y_NAMED}


class TypingUnavailable(RuntimeError):
    """Raised (never swallowed) when text cannot be typed faithfully, e.g. non-ASCII through ydotool."""


def _mods(mods: tuple[str, ...]) -> list[str]:
    out: list[str] = []
    for m in mods:
        t = _X_MODS[m]
        if t not in out:
            out.append(t)
    return out


def xdotool_chord(chord: Any) -> str:
    """'ctrl+shift+t' for xdotool key. Only names from the chord vocabulary can occur (see screen/keys.py)."""
    key = chord.key
    k = _X_KEYS.get(key) or (key.upper() if re.fullmatch(r"f\d{1,2}", key) else key)
    return "+".join([*_mods(chord.mods), k])


def ydotool_chord(chord: Any) -> list[str]:
    """['29:1', '46:1', '46:0', '29:0'] for ydotool key: modifiers down, key down/up, modifiers up (reverse)."""
    code = YDOTOOL_KEYS[chord.key]
    mods = [_Y_MODS[m] for m in _mods(chord.mods)]
    return [*(f"{c}:1" for c in mods), f"{code}:1", f"{code}:0", *(f"{c}:0" for c in reversed(mods))]


def _ydotool_env() -> dict[str, str] | None:
    return None  # the socket is found through YDOTOOL_SOCKET / XDG_RUNTIME_DIR by ydotool itself


class LinuxTyper:
    def __init__(self, run: Run = default_run, session: Any = None, front: Callable[[], Any] | None = None,
                 focus: Callable[[], tuple[str, str]] | None = None, sleep: Callable[[float], None] = time.sleep,
                 key_delay_s: float = 0.002):
        self.run = run
        self._session = session
        self._front = front or (lambda: _front_app(run, self.session))
        self._focus = focus  # () -> (state, detail); default AT-SPI
        self._sleep = sleep
        self._delay = key_delay_s

    @property
    def session(self) -> Any:
        return self._session or plat.current()

    @property
    def wayland(self) -> bool:
        return bool(self.session.is_wayland)

    # -- gates
    def backend_problem(self) -> str | None:
        if self.wayland:
            from .probes import ydotool_ready

            ok, why = ydotool_ready()
            return None if ok else f"Typing on Wayland needs ydotool, and it is not ready: {why}. {plat.access_help()}"
        if not self.session.display:
            return "There is no X display (DISPLAY is not set), so I cannot type. " + plat.access_help()
        if self.run(["xdotool", "version"]).returncode != 0:
            return plat.access_help()
        return None

    def focus_state(self) -> tuple[str, str]:
        if self._focus is not None:
            return self._focus()
        from .atspi import focus_state

        return focus_state()

    def guard_reason(self) -> str | None:
        """Why keys must not go to the focus right now (None: fine). Shared by typing and key chords."""
        fa = self._front()
        if fa is None:
            return "I can't tell which app is in front, so I won't type."  # fail closed
        ident = str(fa[1]).lower()
        if ident in NEVER_TYPE:
            return "The screen is locked or a sign-in prompt is up, so I won't type."
        state, detail = self.focus_state()
        if state == "password":  # asked first, whatever the app calls itself: a WM_CLASS / AT-SPI name is only a claim
            return "A password field has focus, so I won't type."
        if ident in TERMINALS:  # fixed list of terminal emulator ids; a real terminal publishes no password field, so
            return None  # an app that merely carries the name gets the same field check as any other app
        if state == "normal":
            return None
        if state == "unknown":
            return ("I can't check whether a password field has focus (AT-SPI is not available: "
                    f"{detail}), so I won't type. Install at-spi2-core, python3-gi and gir1.2-atspi-2.0.")
        return "I can't see which field has focus in this app, so I won't type."  # "none"

    def ready(self) -> str | None:
        return self.backend_problem() or self.guard_reason()

    def focused_element_role(self) -> str | None:
        """AX-style role ('AXTextField/AXSecureTextField', 'AXButton') of the focused control; None if unknown."""
        from .atspi import focused_role

        try:
            return focused_role()
        except Exception:  # noqa: BLE001  unknown is never an error in the dictation path
            return None

    # -- delivery
    def _x_type(self, text: str) -> None:
        self.run(["xdotool", "type", "--clearmodifiers", "--delay", "6", "--", text], timeout=30)

    def _y_type(self, text: str) -> None:
        self.run(["ydotool", "type", "--key-delay", "6", "--file", "-"], input=text, timeout=30)

    def type_text(self, text: str) -> None:
        if self.wayland and not all(_ASCII.fullmatch(line) for line in text.split("\n")):
            raise TypingUnavailable("ydotool can only type plain ASCII; nothing was typed")
        for n, line in enumerate(text.split("\n")):
            if n:
                self.press("return")
            for i in range(0, len(line), CHUNK_CHARS):
                piece = "".join(c for c in line[i:i + CHUNK_CHARS] if c == "\t" or c.isprintable())
                if not piece:
                    continue
                (self._y_type if self.wayland else self._x_type)(piece)
                self._sleep(self._delay)

    def _front_id(self) -> str:
        fa = self._front()
        return str(fa[1]).lower() if fa else ""

    def _send_key(self, key: str, shift: bool = False) -> None:
        mods = ("shift",) if shift else ()
        c = _Chord(mods, key)
        if self.wayland:
            self.run(["ydotool", "key", *ydotool_chord(c)])
        else:
            self.run(["xdotool", "key", "--clearmodifiers", "--", xdotool_chord(c)])

    def press(self, key: str) -> None:
        if key not in ("return", "tab", "delete", "escape"):
            raise ValueError(f"unsupported key: {key!r}")
        if key == "return":
            app = self._front_id()
            if app in {c.lower() for c in CHAT_APPS}:
                self._send_key("return", shift=True)  # a line break, never "send"
                self._sleep(self._delay)
                return
            if app not in {a.lower() for a in safe_return_apps()}:
                self.type_text(" ")  # Return could run, send or submit: a space keeps the character count honest
                return
        self._send_key(key)
        self._sleep(self._delay)

    def backspace(self, count: int) -> None:
        for _ in range(count):
            self.press("delete")


class _Chord:
    def __init__(self, mods: tuple[str, ...], key: str):
        self.mods, self.key = mods, key


def send_chord(chord: Any, run: Run = default_run, session: Any = None) -> None:
    """Toolbox key_sender for Linux. Raises when the helper is missing or fails (the Toolbox then says it could not
    press the keys). Held modifiers are cleared first (xdotool --clearmodifiers)."""
    s = session or plat.current()
    if s.is_wayland:
        cp = run(["ydotool", "key", *ydotool_chord(chord)])
    else:
        cp = run(["xdotool", "key", "--clearmodifiers", "--", xdotool_chord(chord)])
    if cp.returncode != 0:
        raise OSError("key press failed")


# --- module-level answers used by typers.py on Linux ------------------------------------------------------------
def input_ready() -> bool:
    return LinuxTyper().backend_problem() is None


def secure_input_on() -> bool:
    """True when keys must not go to the focus (password field, or it cannot be checked): the Toolbox then refuses."""
    return LinuxTyper().guard_reason() is not None


def secure_reason() -> str | None:
    return LinuxTyper().guard_reason()


def frontmost_id() -> str | None:
    fa = _front_app()
    return str(fa[1]) if fa else None


__all__ = ["LinuxTyper", "TypingUnavailable", "send_chord", "xdotool_chord", "ydotool_chord"]
