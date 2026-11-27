"""Window control: list, focus and arrange the windows of an app (typically several terminals) across the screens.

Two layers. The first is pure: ordering windows, laying them out on screens, and reading the spoken grammar. It needs no
permission and is fully tested. The second, `AXWindows`, talks to macOS through the Accessibility API (the permission
dictation already needs). Window titles come from other programs, so they are untrusted text: they are printed (cleaned
and capped) and never spoken.

Numbering: "terminal two" means the second window in reading order (screen by screen, then top to bottom, then left to
right). It is recomputed from where the windows are NOW, so arranging them left to right makes the numbers match what
you see. Windows on other Spaces and minimised ones: macOS only reports the current Space reliably, so those are not
listed (a minimised window is brought back when you focus it by number).
"""

from __future__ import annotations

import math
import re
from dataclasses import dataclass, field
from typing import Any, Protocol

MAX_WINDOWS = 24  # a layout or a list never touches more than this many windows
SAME_ROW_PX = 60  # windows whose tops are this close are on one "row" when numbering


@dataclass(frozen=True)
class Rect:
    x: int
    y: int
    w: int
    h: int

    @property
    def center(self) -> tuple[float, float]:
        return self.x + self.w / 2, self.y + self.h / 2

    def contains(self, px: float, py: float) -> bool:
        return self.x <= px < self.x + self.w and self.y <= py < self.y + self.h


@dataclass
class Win:
    app: str  # localized app name
    bundle: str
    title: str  # untrusted: from another program
    rect: Rect
    focused: bool = False  # the key window of the front app
    handle: Any = field(default=None, repr=False)  # backend-specific (an AX element)
    minimized: bool = False


class WindowBackend(Protocol):
    def trusted(self) -> bool: ...
    def screens(self) -> list[Rect]: ...
    def windows(self, bundles: set[str] | None, name: str | None) -> list[Win]: ...
    def move(self, w: Win, rect: Rect) -> bool: ...
    def focus(self, w: Win) -> bool: ...
    def front_bundle(self) -> str | None: ...


# --- pure: ordering and layout -----------------------------------------------------------------------------------
def screen_index(rect: Rect, screens: list[Rect]) -> int:
    """Which screen holds the window's centre (the nearest one if it is off every screen)."""
    cx, cy = rect.center
    for i, s in enumerate(screens):
        if s.contains(cx, cy):
            return i
    if not screens:
        return 0
    return min(range(len(screens)), key=lambda i: (screens[i].center[0] - cx) ** 2 + (screens[i].center[1] - cy) ** 2)


def order_windows(wins: list[Win], screens: list[Rect]) -> list[Win]:
    """Reading order: screen (left to right), then row (top to bottom), then column (left to right). Stable: ties are
    broken by app and title so the numbering does not flicker between two calls."""
    out: list[Win] = []
    for s in sorted({screen_index(w.rect, screens) for w in wins}):
        here = sorted((w for w in wins if screen_index(w.rect, screens) == s), key=lambda w: (w.rect.y, w.rect.x))
        row: list[Win] = []
        for w in here:  # a new row starts when a window sits SAME_ROW_PX or more below the row's first window
            if row and w.rect.y - row[0].rect.y >= SAME_ROW_PX:
                out.extend(sorted(row, key=lambda x: (x.rect.x, x.app, x.title)))
                row = []
            row.append(w)
        out.extend(sorted(row, key=lambda x: (x.rect.x, x.app, x.title)))
    return out


def grid(n: int, area: Rect) -> list[Rect]:
    """n equal cells in reading order. Columns follow the area's shape (wide areas get more columns), and the last row
    is stretched so no space is left empty."""
    if n <= 0:
        return []
    if n == 1:
        return [area]
    ratio = max(0.25, min(4.0, area.w / max(1, area.h)))
    cols = max(1, min(n, round(math.sqrt(n * ratio))))
    rows = math.ceil(n / cols)
    out: list[Rect] = []
    for r in range(rows):
        in_row = cols if r < rows - 1 else n - cols * (rows - 1)
        top, bottom = area.y + area.h * r // rows, area.y + area.h * (r + 1) // rows
        for c in range(in_row):
            left, right = area.x + area.w * c // in_row, area.x + area.w * (c + 1) // in_row
            out.append(Rect(left, top, right - left, bottom - top))
    return out


def layout_spread(n: int, screens: list[Rect]) -> list[Rect]:
    """One window per screen; with more windows than screens the windows are shared out evenly, screen by screen, and
    tiled inside each. Result i is the rectangle for window i (in reading order)."""
    if n <= 0 or not screens:
        return []
    s = len(screens)
    base, extra = divmod(n, s)
    out: list[Rect] = []
    for i, area in enumerate(screens):
        count = base + (1 if i < extra else 0)
        out.extend(grid(count, area))
    return out


def layout_tile(n: int, screen: Rect) -> list[Rect]:
    return grid(n, screen)


# --- pure: spoken grammar ----------------------------------------------------------------------------------------
_NUM_WORDS = {"one": 1, "two": 2, "to": 2, "too": 2, "three": 3, "four": 4, "for": 4, "five": 5, "six": 6,
              "seven": 7, "eight": 8, "nine": 9, "ten": 10}  # fmt: skip
_ORDINALS = {"first": 1, "second": 2, "third": 3, "fourth": 4, "fifth": 5, "sixth": 6, "seventh": 7, "eighth": 8,
             "ninth": 9, "tenth": 10}  # fmt: skip
_NOUN = r"(?P<noun>terminals?|windows?)"
_NUM = rf"(?:\d{{1,2}}|{'|'.join(_NUM_WORDS)})"
_ORD = "|".join(_ORDINALS)
_REL = r"next|previous|prior|last|other|another"
_ARRANGE_STRONG = re.compile(r"^(?:arrange|organi[sz]e|spread(?: out)?|distribute|split|tile|lay out|layout|line up)\b")
_ARRANGE_WEAK = re.compile(r"^(?:put|place|move|separate|set up|show|give|open|display)\b")
_SCREEN_WORD = re.compile(r"\b(?:screens?|displays?|monitors?)\b")
_TILE_WORD = re.compile(r"\b(?:tile|tiled|grid|side by side)\b")
# The only words allowed around the target of an arrange command. Anything else ("arrange a meeting with the windows
# team") means it is not about the layout of windows.
_ARRANGE_WORDS = frozenset(
    "a an the my all each every these those both them it of on in to onto into across over among between per its own "
    "their one two three four five six seven eight separate different other another screen screens display displays "
    "monitor monitors so that is are be can i see evenly side by grid same new open out up and with full size equal "
    "tile tiled".split()
)
_LIST = re.compile(
    rf"^(?:list|what|which|how many|show)\s+(?:(?:all|my|of|the)\s+)*(?:(?P<app>[a-z0-9.]+(?: [a-z0-9.]+)?)\s+)?{_NOUN}"
    r"(?:\s+(?:are|do i have|i have|have i got|there|open|running))*$"
)
_STOP_APP_WORDS = {
    "each", "all", "every", "these", "those", "my", "the", "some", "both", "other", "any", "open", "of", "your", "new",
    "two", "three", "four", "five", "this", "that", "to", "so", "on", "in", "one",
}  # fmt: skip


_TITLE_VERB = r"(?:go to|switch to|change to|focus|focus on|bring up|jump to|take me to|pull up|show me)"
_TITLE_WORD = r"[a-z0-9][a-z0-9.+-]*"
_TITLE_FORMS = (
    re.compile(rf"{_TITLE_VERB}\s+(?P<t>{_TITLE_WORD}(?: {_TITLE_WORD})?)\s+(?:terminal(?: window)?|one)"),
    re.compile(rf"(?:{_TITLE_VERB}\s+)?(?:terminal|terminal window|window|one)\s+(?:with|running|for|that has|showing)"
               rf"\s+(?P<t>{_TITLE_WORD}(?: {_TITLE_WORD})?)(?:\s+(?:in it|on it|open|running|in))?"),
)
_NOT_TITLES = frozenset(_STOP_APP_WORDS) | frozenset(_ORDINALS) | frozenset(_NUM_WORDS) | frozenset(
    "next previous prior last other another terminal terminals window windows number new a an it".split()
)


def terminal_title_target(t: str) -> str | None:
    """"switch to codex terminal" / "go to claude one" / "terminal with claude" -> "codex" / "claude". A verb is needed
    unless the word "terminal" or "window" is there, so "the big one" said near the microphone is not a command. None
    for numbers, next/previous and the other words that already mean a window by position."""
    for rx in _TITLE_FORMS:
        m = rx.fullmatch(t)
        if m:
            words = m.group("t").split()
            if any(w in _NOT_TITLES for w in words):
                return None
            return " ".join(words)
    return None


def _num(word: str) -> int | None:
    return int(word) if word.isdigit() else _NUM_WORDS.get(word)


def _app_for(noun: str, name: str | None, installed: dict[str, str] | None) -> str | None:
    """Spoken noun (+ optional app name) -> target spec: "terminals" (every terminal app), "" (the front app) or an
    app name. None when the name is not an installed app (so "the pod bay windows" is not ours)."""
    if noun.startswith("terminal"):
        return "terminals" if not name or name in _STOP_APP_WORDS else None  # "click terminal two" is a click
    if not name or name in _STOP_APP_WORDS:
        return ""
    if name in ("terminal", "terminals"):
        return "terminals"
    aliases = {"chrome": "Google Chrome", "browser": "Google Chrome", "vs code": "Visual Studio Code",
               "code": "Visual Studio Code"}  # fmt: skip
    if name in aliases:
        return aliases[name]
    apps = installed or {}
    return apps.get(name)


def parse_window_command(t: str, installed: dict[str, str] | None = None) -> tuple[str, dict[str, str]] | None:
    """Normalised utterance -> (tool, args) or None. Whole-utterance rules, so ordinary sentences are left alone.

    Arranging needs a plural or an arrange verb with a screen/grid word; focusing needs a number, "next"/"previous"
    or "last", or the verbs change/switch with no "to" ("switch to terminal" is the existing open-app command)."""
    t = t.strip()
    if not t or len(t.split()) > 18:
        return None
    # --- focus: "next terminal", "terminal two", "go to the third window", "last chrome window" ---
    m = re.fullmatch(
        rf"(?:(?:go to|switch to|change to|focus|select|show|bring up|pick|use|go)\s+)?"
        rf"(?:(?P<ord>{_ORD})\s+|(?P<rel>{_REL})\s+)?(?:(?P<name>[a-z0-9.]+(?: [a-z0-9.]+)?)\s+)?"
        rf"{_NOUN}(?:\s+(?:number\s+)?(?P<num>{_NUM}))?",
        t,
    )
    if m:
        name = m.group("name")
        which = None
        if m.group("ord"):
            which = str(_ORDINALS[m.group("ord")])
        elif m.group("rel"):
            which = {"next": "next", "previous": "previous", "prior": "previous", "last": "last",
                     "other": "next", "another": "next"}[m.group("rel")]  # fmt: skip
        elif m.group("num"):
            which = str(_num(m.group("num")))
        app = _app_for(m.group("noun"), name, installed)
        if which and app is not None and (which != "0"):
            return "focus_window", {"app": app, "which": which}
    m = re.fullmatch(rf"(?:change|switch|swap|cycle)\s+(?:(?P<name>[a-z0-9.]+)\s+)?{_NOUN}", t)
    if m and m.group("name") not in _STOP_APP_WORDS:  # "switch to terminal" is the open-app command, not this
        app = _app_for(m.group("noun"), m.group("name"), installed)
        if app is not None:
            return "focus_window", {"app": app, "which": "next"}
    # --- focus a terminal by words of its title: "switch to the codex terminal", "go to the claude one" ---
    title = terminal_title_target(t)
    if title:
        return "focus_window", {"app": "terminals", "which": "next", "title": title}
    # --- list ---
    m = _LIST.match(t)
    if m:
        app = _app_for(m.group("noun"), m.group("app"), installed)
        if app is not None and m.group("noun").endswith("s"):
            return "list_windows", {"app": app}
    # --- arrange: a strong verb or a tile word, or a weak verb that also names screens ---
    verb = _ARRANGE_STRONG.match(t) or _ARRANGE_WEAK.match(t)
    strong = bool(_ARRANGE_STRONG.match(t))
    tile_word, screen_word = _TILE_WORD.search(t), _SCREEN_WORD.search(t)
    if verb and (strong or screen_word or tile_word):
        words = t[verb.end():].split()
        idx = next((k for k, w in enumerate(words) if re.fullmatch(_NOUN, w)), None)
        if idx is not None:
            noun = words[idx]
            name = words[idx - 1] if idx > 0 and words[idx - 1] not in _ARRANGE_WORDS else None
            rest = words[:idx - 1 if name else idx] + words[idx + 1:]
            plural = noun.endswith("s") or bool({"each", "every"} & set(words))
            app = _app_for(noun, name, installed) if name else _app_for(noun, None, installed)
            if app is not None and plural and all(w in _ARRANGE_WORDS for w in rest):
                mode = "tile" if tile_word and not screen_word else "spread" if screen_word else "auto"
                return "arrange_windows", {"app": app, "mode": mode}
    return None


def shell_text(text: str) -> str:
    """Speech-to-text output -> what to type at a shell prompt: no sentence capital or full stop, and spoken "dash" and
    "pipe" become - and |. Deliberately small: "slash" and "dot" are ordinary words too often to guess. The text is only
    typed; a Return is never pressed in a terminal, so the user reads it and presses Return themselves."""
    t = " ".join(text.split())
    t = re.sub(r"(?i)\bdouble dash\s+(?=\w)", "--", t)
    t = re.sub(r"(?i)\bdash\s+(?=\w)", "-", t)
    t = re.sub(r"(?i)\s+pipe\s+", " | ", t)
    t = re.sub(r"(?<=\w)[.,;!?]+$", "", t)  # a sentence's full stop, not the "." in "git add ." or "cd .."
    first = t.split(" ", 1)[0]
    if first[:1].isupper() and first[1:].islower():  # "Git", "Ls", "Cd": sentence casing, never how a command starts
        t = first.lower() + t[len(first):]
    return t


# --- the real backend ---------------------------------------------------------------------------------------------
def clean_title(s: Any) -> str:
    text = "".join(c for c in str(s or "") if c.isprintable())[:80]
    return re.sub(r"\s+", " ", text).strip()


class AXWindows:
    """Windows through the Accessibility API. pyobjc is imported lazily so the module imports without it."""

    def __init__(self, timeout_s: float = 0.7):
        self.timeout_s = timeout_s

    @staticmethod
    def _as() -> Any:
        import ApplicationServices as AS

        return AS

    def trusted(self) -> bool:
        try:
            return bool(self._as().AXIsProcessTrusted())
        except Exception:  # noqa: BLE001
            return False

    def screens(self) -> list[Rect]:
        """Usable area of every display (menu bar and Dock excluded), top-left origin, left to right then top down."""
        from AppKit import NSScreen

        scr = list(NSScreen.screens())
        if not scr:
            return []
        primary_h = scr[0].frame().size.height
        rects = []
        for s in scr:
            v = s.visibleFrame()
            rects.append(Rect(round(v.origin.x), round(primary_h - (v.origin.y + v.size.height)),
                              round(v.size.width), round(v.size.height)))  # fmt: skip
        return sorted(rects, key=lambda r: (r.x, r.y))

    def front_bundle(self) -> str | None:
        from .screen.ax import frontmost_app

        info = frontmost_app()
        return info[1] if info else None

    def _app_el(self, pid: int) -> Any:
        AS = self._as()
        el = AS.AXUIElementCreateApplication(pid)
        AS.AXUIElementSetMessagingTimeout(el, self.timeout_s)
        return el

    def _get(self, el: Any, attr: str) -> Any:
        err, val = self._as().AXUIElementCopyAttributeValue(el, attr, None)
        return val if err == 0 else None

    def windows(self, bundles: set[str] | None, name: str | None) -> list[Win]:
        from AppKit import NSWorkspace

        AS = self._as()
        front = self.front_bundle()
        out: list[Win] = []
        for app in NSWorkspace.sharedWorkspace().runningApplications():
            if app.activationPolicy() != 0:  # regular apps only: no menu-bar helpers or background agents
                continue
            bundle = str(app.bundleIdentifier() or "")
            label = str(app.localizedName() or "")
            if bundles is not None and bundle not in bundles:
                continue
            if name is not None and label.lower() != name.lower():
                continue
            if bundles is None and name is None and bundle != front:
                continue
            el = self._app_el(int(app.processIdentifier()))
            wins = self._get(el, "AXWindows") or []
            focused_win = self._get(el, "AXFocusedWindow") if bundle == front else None
            for w in list(wins)[:MAX_WINDOWS]:
                if self._get(w, "AXRole") != "AXWindow" or self._get(w, "AXSubrole") not in ("AXStandardWindow", None):
                    continue  # sheets, dialogs, floating panels
                pos, size = self._get(w, "AXPosition"), self._get(w, "AXSize")
                if pos is None or size is None:
                    continue
                ok1, p = AS.AXValueGetValue(pos, AS.kAXValueCGPointType, None)
                ok2, s = AS.AXValueGetValue(size, AS.kAXValueCGSizeType, None)
                if not (ok1 and ok2):
                    continue
                out.append(Win(label, bundle, clean_title(self._get(w, "AXTitle")),
                               Rect(round(p.x), round(p.y), round(s.width), round(s.height)),
                               focused=bool(focused_win is not None and focused_win == w),
                               handle=w, minimized=bool(self._get(w, "AXMinimized"))))  # fmt: skip
        return out[:MAX_WINDOWS]

    def move(self, w: Win, rect: Rect) -> bool:
        """Position, size, then position again: a window moved to a bigger display can clamp its first size."""
        import Quartz  # noqa: F401  (CGPoint/CGSize come from here)

        AS = self._as()
        from Quartz import CGPointMake, CGSizeMake

        if w.minimized:
            AS.AXUIElementSetAttributeValue(w.handle, "AXMinimized", False)
        pos = AS.AXValueCreate(AS.kAXValueCGPointType, CGPointMake(rect.x, rect.y))
        size = AS.AXValueCreate(AS.kAXValueCGSizeType, CGSizeMake(rect.w, rect.h))
        ok = AS.AXUIElementSetAttributeValue(w.handle, "AXPosition", pos) == 0
        ok = AS.AXUIElementSetAttributeValue(w.handle, "AXSize", size) == 0 and ok
        AS.AXUIElementSetAttributeValue(w.handle, "AXPosition", pos)
        return ok

    def minimize(self, w: Win) -> bool:
        """Send the window to the Dock (reversible: click it there, or "terminal two" focuses it again)."""
        return self._as().AXUIElementSetAttributeValue(w.handle, "AXMinimized", True) == 0

    def hide_app(self, name: str) -> bool | None:
        """Hide a running app by its exact name ("" = the front app), as Command-H does, without sending a key. None
        when no regular app of that name is running; False when macOS refused."""
        from AppKit import NSWorkspace

        front = self.front_bundle() if not name else None
        for app in NSWorkspace.sharedWorkspace().runningApplications():
            if app.activationPolicy() != 0:  # regular apps only
                continue
            label, bundle = str(app.localizedName() or ""), str(app.bundleIdentifier() or "")
            if (name and label.lower() == name.lower()) or (not name and front and bundle == front):
                return bool(app.hide())
        return None

    def focus(self, w: Win) -> bool:
        AS = self._as()
        if w.minimized:
            AS.AXUIElementSetAttributeValue(w.handle, "AXMinimized", False)
        err, pid = AS.AXUIElementGetPid(w.handle, None)
        if err == 0 and pid:
            AS.AXUIElementSetAttributeValue(self._app_el(int(pid)), "AXFrontmost", True)
        ok = AS.AXUIElementPerformAction(w.handle, "AXRaise") == 0
        AS.AXUIElementSetAttributeValue(w.handle, "AXMain", True)
        return ok
