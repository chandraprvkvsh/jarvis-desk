"""Backends that put text into the focused app. Both need Accessibility permission for the host terminal app.

Quartz Unicode key events are preferred over pasteboard + Cmd-V: they never touch the user's clipboard, so there is
no restore race and no clobbering of a copied password or image. Events carry at most ~20 UTF-16 units each, so text
is sent in small chunks (limit reported by developer sources; verified here only by the unit tests and a live check).
"""

from __future__ import annotations

import ctypes
import ctypes.util
import os
import re
import subprocess
import time
from typing import Any

from . import platform as _plat

CHUNK_UNITS = 20
KEYCODES = {"return": 36, "tab": 48, "delete": 51, "escape": 53}


def utf16_len(s: str) -> int:
    return len(s.encode("utf-16-le")) // 2


def chunk_utf16(text: str, limit: int = CHUNK_UNITS) -> list[str]:
    """Split into pieces of at most `limit` UTF-16 units without ever splitting a surrogate pair."""
    out: list[str] = []
    cur, units = "", 0
    for ch in text:
        n = utf16_len(ch)
        if units + n > limit:
            out.append(cur)
            cur, units = "", 0
        cur += ch
        units += n
    if cur:
        out.append(cur)
    return out


def accessibility_trusted() -> bool:
    if _plat.is_linux():  # "may I drive input here": the helper (xdotool / ydotool) is ready
        from .linux.typer import input_ready

        return input_ready()
    lib = ctypes.util.find_library("ApplicationServices")
    if not lib:
        return False
    fn = ctypes.CDLL(lib).AXIsProcessTrusted
    fn.restype = ctypes.c_bool
    return bool(fn())


def secure_input_on() -> bool:
    if _plat.is_linux():  # a password field has focus, or that cannot be checked (fails closed)
        from .linux.typer import secure_input_on as linux_secure

        return linux_secure()
    lib = ctypes.util.find_library("Carbon")
    if not lib:
        return False
    fn = ctypes.CDLL(lib).IsSecureEventInputEnabled
    fn.restype = ctypes.c_bool
    return bool(fn())


# "new line" presses a bare Return ONLY in apps where Return just starts a new line. Everywhere else (terminals, editors
# with a terminal panel, browsers, chat apps, forms, dialogs, unknown apps) a bare Return can run, send or submit
# something, so audio must never produce one. Extend the safe list with JARVIS_RETURN_APPS=bundle.id,other.id
SAFE_RETURN_APPS = {
    "com.apple.TextEdit", "com.apple.Notes", "com.apple.iWork.Pages", "com.microsoft.Word", "md.obsidian",
    "net.shinyfrog.bear", "com.sublimetext.4", "com.barebones.bbedit", "com.apple.Stickies",
}  # fmt: skip
TERMINALS = {
    "com.apple.Terminal", "com.googlecode.iterm2", "com.mitchellh.ghostty", "org.alacritty",
    "net.kovidgoyal.kitty", "com.github.wez.wezterm", "dev.warp.Warp-Stable", "co.zeit.hyper", "org.tabby",
}  # fmt: skip
CHAT_APPS = {
    "com.tinyspeck.slackmacgap", "com.apple.MobileSMS", "com.hnc.Discord", "com.microsoft.teams2",
    "net.whatsapp.WhatsApp", "ru.keepcoder.Telegram",
    "com.anthropic.claudefordesktop",  # Claude: Return sends the message (bundle id read from the installed app)
}  # fmt: skip
NEVER_TYPE = {"com.apple.loginwindow", "com.apple.ScreenSaver.Engine"}  # lock screen / login window
SHIFT_FLAG = 0x20000  # kCGEventFlagMaskShift
# Linux app ids (lower-cased window classes) live in the same sets, so every Return / terminal / lock-screen rule
# applies identically on both platforms. Ids never collide with macOS bundle ids.
SAFE_RETURN_APPS |= _plat.LINUX_SAFE_RETURN_APPS
TERMINALS |= _plat.LINUX_TERMINALS
CHAT_APPS |= _plat.LINUX_CHAT_APPS
NEVER_TYPE |= _plat.LINUX_NEVER_TYPE


def safe_return_apps() -> set[str]:
    extra = {a.strip() for a in os.environ.get("JARVIS_RETURN_APPS", "").split(",") if a.strip()}
    return SAFE_RETURN_APPS | extra


def frontmost_bundle(run=subprocess.run) -> str | None:
    """Bundle id of the frontmost app via lsappinfo (no extra permission needed), or None if unknown. On Linux: the
    app id (lower-cased window class) of the window with focus."""
    if _plat.is_linux():
        from .linux.typer import frontmost_id

        return frontmost_id()
    try:
        asn = run(["lsappinfo", "front"], capture_output=True, text=True, timeout=3, check=False).stdout.strip()
        if not asn:
            return None
        info = run(["lsappinfo", "info", "-only", "bundleid", asn], capture_output=True, text=True, timeout=3,
                   check=False).stdout  # fmt: skip
    except (OSError, subprocess.TimeoutExpired):
        return None
    m = re.search(r'bundleID="([^"]+)"', info)
    return m.group(1) if m else None


def focused_element_role() -> str | None:
    """Role (and subrole) of the element that has keyboard focus system-wide, e.g. "AXTextField" or
    "AXTextField/AXSecureTextField", via the Accessibility API. None on ANY failure (no pyobjc, no permission, no
    focused element, odd values): callers treat None as "unknown" and behave as they did before this check existed.
    pyobjc is imported lazily so importing this module needs no GUI libraries. On Linux the same strings come from
    AT-SPI ("AXTextField/AXSecureTextField" for a password field)."""
    if _plat.is_linux():
        from .linux.atspi import focused_role

        return focused_role()
    try:
        import ApplicationServices as AS  # needs the `voice` extra; imported here so module import stays cheap

        system = AS.AXUIElementCreateSystemWide()
        err, focused = AS.AXUIElementCopyAttributeValue(system, "AXFocusedUIElement", None)
        if err != 0 or focused is None:
            return None
        err, role = AS.AXUIElementCopyAttributeValue(focused, "AXRole", None)
        if err != 0 or not isinstance(role, str) or not role:
            return None
        err, sub = AS.AXUIElementCopyAttributeValue(focused, "AXSubrole", None)
        if err == 0 and isinstance(sub, str) and sub:
            return f"{role}/{sub}"
        return str(role)
    except Exception:  # noqa: BLE001  any failure means "unknown", never an error in the dictation path
        return None


ACCESSIBILITY_HELP = (
    "Typing needs Accessibility access. Open System Settings > Privacy & Security > Accessibility, switch on your "
    "terminal app (the one running jarvis), then restart it."
)


class QuartzTyper:
    def __init__(
        self,
        quartz: Any = None,
        trusted=accessibility_trusted,
        secure=secure_input_on,
        key_delay_s: float = 0.002,
        sleep=time.sleep,
        frontmost=frontmost_bundle,
    ):
        self._q = quartz
        self._trusted, self._secure = trusted, secure
        self._delay, self._sleep = key_delay_s, sleep
        self._frontmost = frontmost

    @property
    def q(self) -> Any:
        if self._q is None:
            import Quartz  # needs the `voice` extra

            self._q = Quartz
        return self._q

    def ready(self) -> str | None:
        """None if typing can work right now, otherwise a short reason."""
        try:
            self.q  # noqa: B018  (importing Quartz is the check)
        except ImportError:
            return "Typing needs the voice extras: uv pip install -e '.[voice]'"
        if not self._trusted():
            return ACCESSIBILITY_HELP
        if self._secure():
            return "A password field has focus (secure input is on), so I won't type."
        app = self._frontmost()
        if app is None:  # fail closed: if we cannot tell where the keys would land, do not type
            return "I can't tell which app is in front, so I won't type."
        if app in NEVER_TYPE:
            return "The screen is locked or at the login window, so I won't type."
        return None

    def focused_element_role(self) -> str | None:
        """See the module-level function; a method so HandsFree can ask the typer, and tests can replace it."""
        return focused_element_role()

    def _post(self, keycode: int, down: bool, text: str | None = None, flags: int = 0) -> None:
        ev = self.q.CGEventCreateKeyboardEvent(None, keycode, down)
        self.q.CGEventSetFlags(ev, flags)  # always set: a physically held Cmd/Ctrl must not turn typing into shortcuts
        if text is not None:
            self.q.CGEventKeyboardSetUnicodeString(ev, utf16_len(text), text)
        self.q.CGEventPost(self.q.kCGHIDEventTap, ev)

    def type_text(self, text: str) -> None:
        for line_no, line in enumerate(text.split("\n")):
            if line_no:
                self.press("return")
            for piece in chunk_utf16(line):
                self._post(0, True, piece)
                self._post(0, False, piece)
                self._sleep(self._delay)

    def press(self, key: str) -> None:
        flags = 0
        if key == "return":
            app = self._frontmost()
            if app in CHAT_APPS:  # Return would send the message; Shift+Return inserts a line break
                flags = SHIFT_FLAG
            elif app not in safe_return_apps():
                # Return could run, send or submit. A space keeps the character count honest for "scratch that".
                self.type_text(" ")
                return
        code = KEYCODES[key]
        self._post(code, True, flags=flags)
        self._post(code, False, flags=flags)
        if flags:  # a Shift left "held" in the system state would turn the user's next click into a Shift-click
            self._post(code, False, flags=0)
        self._sleep(self._delay)

    def backspace(self, count: int) -> None:
        for _ in range(count):
            self.press("delete")


class DryTyper:
    """Prints instead of typing: lets you rehearse dictation without Accessibility permission."""

    def __init__(self, out=print):
        self.out = out

    def ready(self) -> str | None:
        return None

    def type_text(self, text: str) -> None:
        self.out(f"[type] {text!r}")

    def press(self, key: str) -> None:
        self.out(f"[key] {key}")

    def backspace(self, count: int) -> None:
        self.out(f"[backspace x{count}]")
