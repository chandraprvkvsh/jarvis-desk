"""Desktops (macOS Spaces): switch between them, add them, and put each terminal on its own.

macOS has no public API for any of this, so it is built from what works and is checked after every step:

* Switching is the system's own Control+Left/Right Arrow, one desktop at a time, and each step is only counted once the
  active desktop really changed (the animation drops presses that arrive too fast).
* Moving a window is "hold its title bar, press Control+Arrow, let go", which is what a person does. The private
  SkyLight call that used to move windows is accepted and does nothing on current macOS, so it is not used. Before the
  mouse goes down, an Accessibility hit test must show the window's own title bar under the pointer (never a tab or a
  button, which a drag would tear off), and the button is always released, even when something fails halfway.
* Adding a desktop is a click on Mission Control's "+" button. Its position is not exposed to Accessibility, so the
  click is aimed by screen geometry and the result is checked by counting desktops.
* Reading (which desktops exist, which one is active, which desktop a window is on) uses read-only SkyLight calls.

Every result is verified by reading the desktop list again, so a failure is reported, never assumed away. Only the main
display's desktops are handled; with several displays the commands say so and do nothing.

The controller (`Desktops`) holds all the logic and talks to a small backend, so the logic is fully tested with a fake
desktop machine. `MacDesktops` is the real backend and is exercised by the opt-in real-window test.
"""

from __future__ import annotations

import re
import time
from collections.abc import Callable
from dataclasses import dataclass
from typing import Any, Protocol

from .platform import where
from .windows import _NUM_WORDS, _ORDINALS, Rect, Win, _app_for, clean_title

MAX_DESKTOPS = 16  # "Switch to Desktop N" goes this far, and so does a person's patience
MAX_SPREAD = 8  # one command never grabs more than this many windows
STEP_WAIT_S = 1.8  # how long one Control+Arrow may take to change the active desktop
POLL_S = 0.1
SPREAD_S_PER_WINDOW = 10  # rough: about 4 s to add a desktop, 2 s to see it, 3-4 s to drag a window there and back
on_progress: Callable[[str], None] | None = None  # set by the listener: prints and speaks progress of long commands


@dataclass(frozen=True)
class Layout:
    """The desktops of the main display, left to right (Mission Control order)."""

    spaces: tuple[int, ...]  # desktop ids
    active: int  # id of the desktop being shown
    displays: int = 1  # how many displays have desktops of their own

    @property
    def count(self) -> int:
        return len(self.spaces)

    @property
    def index(self) -> int:
        """1-based number of the active desktop (0 if it is not in the list)."""
        return self.spaces.index(self.active) + 1 if self.active in self.spaces else 0

    def index_of(self, space: int) -> int:
        return self.spaces.index(space) + 1 if space in self.spaces else 0


@dataclass
class Result:
    ok: bool
    text: str
    spoken: str = ""


class DesktopBackend(Protocol):
    def layout(self) -> Layout | None: ...
    def step(self, direction: int) -> bool: ...  # one Control+Left (-1) or Control+Right (+1)
    def window_space(self, w: Win) -> int | None: ...  # the desktop a window of the current desktop sits on
    def drag_begin(self, w: Win) -> bool: ...  # mouse down on the window's title bar; False: refused, nothing held
    def drag_end(self) -> None: ...  # mouse up, pointer back where it was; safe to call at any time
    def add_space(self) -> bool: ...  # Mission Control "+" (not verified here: the caller counts)
    def elsewhere(self, bundles: set[str] | None, name: str | None) -> list[tuple[int, Win]]: ...


# --- pure: planning and grammar ---------------------------------------------------------------------------------
def spread_plan(n_windows: int, count: int, home: int) -> tuple[int, list[int]]:
    """(desktops to add, target desktop number for each window after the first). The first window stays where it is;
    every other window gets a NEW desktop added after the existing ones. Pure, so the arithmetic is tested alone."""
    n = max(0, min(n_windows, MAX_SPREAD))
    need = max(0, n - 1)
    return need, [count + 1 + k for k in range(need)]


_DESK = r"desktops?"
_NUM = rf"(?:\d{{1,2}}|{'|'.join(_NUM_WORDS)})"
_ORD = "|".join(_ORDINALS)
_GO = r"(?:go to|switch to|change to|show|jump to|take me to|move to|open|focus|select|bring up|go|switch)"
_LEAD = r"(?:(?:let s|i want to|i d like to|i would like to|i need to)\s+)?"  # "let's go to desktop two"
_GOV = rf"{_LEAD}{_GO}"
_LEAD_NOISE = re.compile(r"^(?:(?:uh|uhm|um|er|erm|ah|hmm|okay|ok|so|well|yeah)\s+)+")  # a spoken "uh, desktop two"
_ORD_NUM = r"\d{1,2}(?:st|nd|rd|th)"  # "2nd desktop"
_GO_NOUN = r"(?:virtual\s+)?(?:desktops?|workspaces?)|spaces?"
_REL = {"next": "next", "previous": "previous", "prior": "previous", "last": "last", "first": "1",
        "left": "previous", "right": "next"}  # fmt: skip
_DESK_VERBS = frozenset(
    "put place move send spread separate arrange organize organise split distribute give set up show open make create "
    "tile".split()
)  # fmt: skip
_DESK_FILLER = frozenset(
    "a an the my all each every these those both them it of on in to onto into across over between per its own their "
    "one two three four five six seven eight separate different other another so that is are be can i see for new "
    "apiece and with by itself themselves".split()
)  # fmt: skip
_DESK_MARKERS = frozenset("each every own separate different per across apiece one spread split distribute".split())
_NOUN_RE = re.compile(r"terminals?|windows?")


def parse_desktop_command(t: str, installed: dict[str, str] | None = None) -> tuple[str, dict[str, str]] | None:
    """Normalised utterance -> (tool, args) or None. Whole-utterance rules: "open desktop" is the Desktop FOLDER and
    "show desktop" is a macOS feature, so a desktop needs a number or next/previous/first/last to be a target."""
    t = _LEAD_NOISE.sub("", " ".join(t.strip().split()))
    if not t or len(t.split()) > 16:
        return None
    # --- move the front window: "move this window to desktop three" ---
    m = re.fullmatch(
        rf"(?:move|send|put|take|shift)\s+(?:this|that|the|my|current)?\s*(?:window|terminal)?\s*(?:it\s+)?"
        rf"(?:over\s+)?(?:to|on|onto)\s+(?:the\s+)?(?:(?P<rel>next|previous|prior|last|first)\s+{_DESK}|"
        rf"(?P<ord>{_ORD}|{_ORD_NUM})\s+{_DESK}|{_DESK}\s+(?:number\s+)?(?P<num>{_NUM}))",
        t,
    )
    if m and re.match(r"(?:move|send|put|take|shift)\s+(?:this|that|the|my|current|it|window|terminal)\b", t):
        if m.group("ord"):
            which = _ord_which(m.group("ord"))
        else:
            which = _REL.get(m.group("rel") or "") if m.group("rel") else _which_num(m.group("num"))
        if which:
            return "move_to_desktop", {"which": which}
    # --- go to a desktop: "desktop two", "next desktop", "switch to the third desktop" ---
    # "workspace" is the same thing under another name; a bare "space" is too common a word, so it needs a verb
    m = re.fullmatch(
        rf"(?:{_GOV}\s+)?(?:the\s+)?(?:(?:(?P<ord>{_ORD}|{_ORD_NUM})|(?P<rel>next|previous|prior|last|first|left|right))"
        rf"\s+(?P<noun>{_GO_NOUN})|(?P<noun2>{_GO_NOUN})\s+(?:number\s+)?(?:(?P<num>{_NUM})|"
        rf"(?P<rel2>next|previous|last|first|left|right)))",
        t,
    )
    has_verb = re.match(rf"{_GOV}\s", t) is not None
    if m and re.fullmatch(r"spaces?", m.group("noun") or m.group("noun2")) and not has_verb:
        m = None  # "space two", "next space": too ordinary a phrase without a verb
    if m and m.group("num") in ("to", "too", "for") and not has_verb:
        m = None  # "desktop to" / "desktop for" with no verb is speech-to-text noise or a sentence, not "desktop two"
    if m:
        if m.group("ord"):
            which = _ord_which(m.group("ord"))
            return ("goto_desktop", {"which": which}) if which else None
        rel = m.group("rel") or m.group("rel2")
        if rel:
            return "goto_desktop", {"which": _REL[rel]}
        which = _which_num(m.group("num"))
        if which:
            return "goto_desktop", {"which": which}
    # --- list ---
    # plural only for "show": "show desktop" is the macOS feature that hides every window
    if re.fullmatch(r"(?:list|show|what|which|how many)\s+(?:(?:my|the|all|of)\s+)*desktops"
                    r"(?:\s+(?:do i have|am i on|am i in|are there|i have|is this|is it|are open))*", t) \
            or re.fullmatch(rf"(?:which|what)\s+{_DESK}(?:\s+(?:am i on|am i in|is this|is it))?", t):  # fmt: skip
        return "list_desktops", {}
    # --- add ---
    # "open desktop" alone is the Desktop folder, so "open" needs "a"/"another"/"new" to mean a new desktop
    if re.fullmatch(r"(?:(?:add|create|make)\s+(?:a\s+|another\s+|one\s+)?(?:new\s+)?desktop|"
                    r"(?:open|add|create|make)\s+(?:a\s+|another\s+|one\s+)(?:new\s+)?desktop|"
                    r"(?:open\s+)?new desktop)", t):
        return "add_desktop", {}
    # --- put each terminal on its own desktop: known words only, with a desktop, a noun and a "separately" marker ---
    words = t.split()
    idx = next((k for k, w in enumerate(words) if _NOUN_RE.fullmatch(w)), None)
    if idx is not None and any(re.fullmatch(_DESK, w) for w in words):
        noun = words[idx]
        name = words[idx - 1] if idx > 0 and words[idx - 1] not in _DESK_FILLER | _DESK_VERBS else None
        rest = [w for k, w in enumerate(words) if k != idx and not (name and k == idx - 1)]
        plural = noun.endswith("s") or bool({"each", "every", "one"} & set(words))
        app = _app_for(noun, name, installed)
        if (app is not None and plural and any(w in _DESK_MARKERS for w in rest)
                and all(re.fullmatch(_DESK, w) or w in _DESK_FILLER or w in _DESK_VERBS for w in rest)):  # fmt: skip
            return "spread_to_desktops", {"app": app}
    return None


def _ord_which(word: str) -> str | None:
    """"second" / "2nd" -> "2"."""
    return _which_num(str(_ORDINALS[word]) if word in _ORDINALS else word[:-2])


def _which_num(word: str | None) -> str | None:
    if not word:
        return None
    n = int(word) if word.isdigit() else _NUM_WORDS.get(word)
    return str(n) if n and 1 <= n <= MAX_DESKTOPS else None


# --- the controller ------------------------------------------------------------------------------------------------
class Desktops:
    """All desktop logic. Every method returns a Result and checks what it did by reading the layout again."""

    def __init__(self, backend: DesktopBackend, sleep: Callable[[float], None] = time.sleep,
                 clock: Callable[[], float] = time.monotonic):  # fmt: skip
        self.be = backend
        self._sleep = sleep
        self._clock = clock

    def _progress(self, msg: str) -> None:
        """A long command (spread takes tens of seconds) says what it is doing, so silence is not taken for a hang.
        Fixed text from this module only: never a window title."""
        if on_progress is None:
            return
        try:
            on_progress(msg)
        except Exception:  # noqa: BLE001, S110  a failing message must not stop the work halfway
            pass

    # -- reading
    def layout(self) -> Layout | None:
        try:
            return self.be.layout()
        except Exception:  # noqa: BLE001  a missing or changed private library must degrade to "cannot read", not crash
            return None

    def _ready(self) -> tuple[Layout | None, Result | None]:
        lay = self.layout()
        if lay is None or not lay.spaces:
            return None, Result(False, f"I cannot read the desktops on {where()}", "I cannot read the desktops.")
        if lay.displays > 1:
            return lay, Result(False, "desktops are only handled with one display for now: each display has its own "
                                      "set, so numbers would be ambiguous", "I only handle one display for now.")
        if lay.index == 0:
            return lay, Result(False, "I cannot tell which desktop is showing", "I cannot tell which desktop this is.")
        return lay, None

    def count_windows(self, bundle: str) -> int | None:
        """How many windows the app has on ANY desktop (minimised ones included); None if the backend cannot say."""
        counter = getattr(self.be, "count_windows", None)
        if counter is None:
            return None
        try:
            return int(counter(bundle))
        except Exception:  # noqa: BLE001
            return None

    def elsewhere(self, bundles: set[str] | None, name: str | None) -> list[tuple[int, Win]]:
        """(desktop number, window) for the app's windows on the OTHER desktops, numbered like the layout."""
        lay, bad = self._ready()
        if bad is not None or lay is None:
            return []
        try:
            raw = self.be.elsewhere(bundles, name)
        except Exception:  # noqa: BLE001
            return []
        return [(lay.index_of(s), w) for s, w in raw if lay.index_of(s) and lay.index_of(s) != lay.index]

    def desktop_of_wid(self, wid: int) -> int | None:
        """The desktop number (1-based, like the layout) a window id sits on; None if that cannot be told (several
        displays, a window on every desktop, a minimised one, or no SkyLight)."""
        lay, bad = self._ready()
        spaces_of = getattr(self.be, "_spaces_of_wid", None)
        if bad is not None or lay is None or spaces_of is None:
            return None
        try:
            spaces = list(spaces_of(int(wid)))
        except Exception:  # noqa: BLE001
            return None
        return (lay.index_of(spaces[0]) or None) if len(spaces) == 1 else None

    def wid_of(self, w: Win) -> int | None:
        """The CGWindowID of an Accessibility window (None: cannot tell)."""
        if isinstance(w.handle, int):
            return w.handle
        getter = getattr(self.be, "_wid", None)
        if getter is None:
            return None
        try:
            got = getter(w)
        except Exception:  # noqa: BLE001
            return None
        return int(got) if got else None

    # -- switching
    def _step(self, direction: int) -> bool:
        """One Control+Arrow, then wait until the active desktop is a different one. A press the system dropped (they
        are, mid-animation) is repeated once, but only after the wait proved the first one did not land. False: the
        desktop never changed."""
        for _attempt in range(2):
            before = self.layout()
            try:
                if before is None or not self.be.step(direction):
                    return False
            except Exception:  # noqa: BLE001  a failing key post is "the desktop did not change", never a crash
                return False
            waited = 0.0
            while waited <= STEP_WAIT_S:
                self._sleep(POLL_S)
                waited += POLL_S
                now = self.layout()
                if now is not None and now.active != before.active:
                    self._sleep(0.25)  # the slide animation: another press right now would be dropped
                    return True
        return False

    def go_to(self, number: int) -> Result:
        lay, bad = self._ready()
        if bad is not None or lay is None:
            return bad or Result(False, "no desktops")
        if not 1 <= number <= lay.count:
            return Result(False, f"there {'is' if lay.count == 1 else 'are'} only {lay.count} desktop"
                                 f"{'' if lay.count == 1 else 's'}", f"There {'is' if lay.count == 1 else 'are'} only "
                                 f"{lay.count}.")  # fmt: skip
        if number == lay.index:
            return Result(True, f"already on desktop {number}", f"Already on desktop {number}.")
        direction = 1 if number > lay.index else -1
        for _ in range(abs(number - lay.index)):
            if not self._step(direction):
                now = self.layout()
                at = now.index if now else 0
                return Result(False, f"the desktop did not change (stopped at desktop {at}); are the Mission Control "
                                     "shortcuts 'Move left/right a space' switched on in System Settings > Keyboard > "
                                     "Keyboard Shortcuts?", "The desktop did not change.")  # fmt: skip
        now = self.layout()
        if now is None or now.index != number:
            return Result(False, f"I ended on desktop {now.index if now else '?'}, not {number}",
                          "I did not get to that desktop.")  # fmt: skip
        return Result(True, f"desktop {number} of {lay.count}", f"Desktop {number}.")

    def goto(self, which: str) -> Result:
        w = which.strip().lower()
        lay, bad = self._ready()
        if bad is not None or lay is None:
            return bad or Result(False, "no desktops")
        if w == "next":
            if lay.index >= lay.count:
                return Result(False, "this is the last desktop", "This is the last desktop.")
            return self.go_to(lay.index + 1)
        if w == "previous":
            if lay.index <= 1:
                return Result(False, "this is the first desktop", "This is the first desktop.")
            return self.go_to(lay.index - 1)
        if w == "last":
            return self.go_to(lay.count)
        if w == "first":
            return self.go_to(1)
        if re.fullmatch(r"[0-9]{1,2}", w):
            return self.go_to(int(w))
        return Result(False, "which must be a number, next, previous, first or last")

    def describe(self) -> Result:
        lay, bad = self._ready()
        if bad is not None or lay is None:
            return bad or Result(False, "no desktops")
        return Result(True, f"{lay.count} desktop{'s' if lay.count != 1 else ''}; you are on desktop {lay.index}",
                      f"{lay.count} desktops. You are on desktop {lay.index}.")

    # -- adding
    def add(self) -> Result:
        lay, bad = self._ready()
        if bad is not None or lay is None:
            return bad or Result(False, "no desktops")
        if lay.count >= MAX_DESKTOPS:
            return Result(False, f"macOS allows {MAX_DESKTOPS} desktops", "That is the most macOS allows.")
        try:
            clicked = self.be.add_space()
        except Exception:  # noqa: BLE001
            return Result(False, "I could not open Mission Control", "I could not add a desktop.")
        if clicked is False:  # nothing was clicked, so there is nothing to wait for
            return Result(False, "Mission Control did not come up, so nothing was clicked; add a desktop by hand with "
                                 "Control+Up, then the + at the top right", "I could not add a desktop.")  # fmt: skip
        for _ in range(15):  # the new desktop appears with an animation
            self._sleep(0.15)
            now = self.layout()
            if now is not None and now.count == lay.count + 1:
                return Result(True, f"added desktop {now.count}", f"Added desktop {now.count}.")
        return Result(False, "no desktop was added (Mission Control may have moved its + button): add one by hand "
                             "with Control+Up, then the + at the top right", "I could not add a desktop.")  # fmt: skip

    # -- moving a window
    def move_window(self, w: Win, number: int) -> Result:
        """Take a window of the CURRENT desktop to desktop `number` by dragging it along. Verified by asking macOS which
        desktop the window is on afterwards. Ends on the target desktop, like the person who dragged it would."""
        lay, bad = self._ready()
        if bad is not None or lay is None:
            return bad or Result(False, "no desktops")
        if not 1 <= number <= lay.count:
            return Result(False, f"there are only {lay.count} desktops", f"There are only {lay.count}.")
        if number == lay.index:
            return Result(True, f"already on desktop {number}", f"It is already on desktop {number}.")
        target_id = lay.spaces[number - 1]
        direction = 1 if number > lay.index else -1
        moved = False
        early: Result | None = None
        try:  # drag_begin is inside the try: if it fails AFTER the mouse went down, the button is still released
            if not self.be.drag_begin(w):
                early = Result(False, "I could not safely grab that window's title bar (a tab or button is there, or "
                                      "it is full screen)", "I could not grab that window.")  # fmt: skip
            else:
                moved = True
                for _ in range(abs(number - lay.index)):
                    if not self._step(direction):
                        moved = False
                        break
                self._sleep(0.5)  # let the drop settle before the button goes up
        except Exception:  # noqa: BLE001  a failing mouse post is a failed move, never a crash of the voice loop
            early = Result(False, "something went wrong while dragging the window", "I could not move that window.")
        finally:
            released = self._release()  # ALWAYS: a mouse button left down would drag whatever is next
        if not released:  # said first, whatever else happened: the person has to know the button may still be down
            return Result(False, "I could not release the mouse button after dragging; click once anywhere to release "
                                 "it", "Click once to release the mouse.")  # fmt: skip
        if early is not None:
            return early
        self._sleep(0.5)
        if not moved:
            at = self.layout()
            where = f" (you are on desktop {at.index})" if at is not None and at.index else ""
            return Result(False, f"the desktop did not change while dragging{where}; the window may be on a desktop "
                                 "in between", "I could not move that window.")  # fmt: skip
        now = self.layout()
        if now is None or now.index != number:
            return Result(False, "the window did not follow to that desktop", "I could not move that window.")
        # the window is now on the active desktop: ask macOS, from there, where the window is (by the saved handle)
        for _ in range(8):
            if self._space_of(w) == target_id:
                return Result(True, f"moved to desktop {number}", f"Moved to desktop {number}.")
            self._sleep(0.15)
        return Result(False, f"macOS does not show the window on desktop {number}", "I could not move that window.")

    def _release(self) -> bool:
        """drag_end, but a failure is reported (False) instead of replacing the move's own result."""
        try:
            self.be.drag_end()
        except Exception:  # noqa: BLE001
            return False
        return True

    def _space_of(self, w: Win) -> int | None:
        try:
            return self.be.window_space(w)
        except Exception:  # noqa: BLE001  a changed private call reads as "cannot tell", never a crash
            return None

    def spread(self, wins: list[Win]) -> Result:
        """One window per desktop: the first stays, every other one gets a new desktop at the end. Ends on the desktop
        the user started on. Partial results are reported honestly."""
        lay, bad = self._ready()
        if bad is not None or lay is None:
            return bad or Result(False, "no desktops")
        capped = wins[:MAX_SPREAD]
        if len(capped) < 2:
            return Result(True, "there is only one window here, so there is nothing to spread",
                          "There is only one window.")
        need, _ = spread_plan(len(capped), lay.count, lay.index)
        if lay.count + need > MAX_DESKTOPS:
            return Result(False, f"that needs {lay.count + need} desktops and macOS allows {MAX_DESKTOPS}",
                          "That is more desktops than macOS allows.")  # fmt: skip
        home, base = lay.index, lay.count
        self._progress(f"Spreading {len(capped)} windows over {need} new desktops. This takes about "
                       f"{need * SPREAD_S_PER_WINDOW} seconds; please keep your hands off the mouse.")
        added = 0
        for _ in range(need):
            r = self.add()
            if not r.ok:
                break
            added += 1
        moved = 0
        placed_on: list[str] = []  # "iTerm2 window 2 -> desktop 4": app names from the OS (cleaned), never titles
        failure = "" if added == need else f"only {added} of {need} desktops could be added"
        if added:
            self._progress(f"Added {added} desktops. Moving the windows now.")
        for k, w in enumerate(capped[1:1 + added]):
            if (cur := self.layout()) is not None and cur.index != home and not self.go_to(home).ok:
                failure = failure or "I could not get back to the first desktop"
                break
            r = self.move_window(w, base + 1 + k)
            if not r.ok:
                failure = failure or r.text
                break
            moved += 1
            placed_on.append(f"{_app_label(w)}window {k + 2} to desktop {base + 1 + k}")
        back = self.go_to(home)  # leave the user where they were
        total = len(capped)
        placed = f"{moved + 1} of {total} windows are now on their own desktop"
        first = f"{_app_label(capped[0])}window 1 stays on desktop {home}"
        text = placed + (f": {first}; " + "; ".join(placed_on) if moved else "")
        if failure:
            text += f"; stopped: {failure}"
        if not back.ok:
            text += f"; I could not return to desktop {home}"
        ok = moved == total - 1 and back.ok
        return Result(ok, text, f"{moved + 1} windows on their own desktops." if ok else "Only some windows moved.")


def _app_label(w: Win) -> str:
    """The app's name for a progress line: printable characters only, short. Never the window title."""
    name = "".join(c for c in str(w.app or "") if c.isprintable())[:30].strip()
    return f"{name} " if name else ""


# --- the real backend ---------------------------------------------------------------------------------------------
_SKYLIGHT = "/System/Library/PrivateFrameworks/SkyLight.framework/SkyLight"
_APPSERVICES = "/System/Library/Frameworks/ApplicationServices.framework/ApplicationServices"
_FN = 0x800000  # the flag real arrow keys carry; the system shortcut for switching desktops matches on it
_CTRL = 0x40000
_KEY_LEFT, _KEY_RIGHT, _KEY_ESCAPE = 123, 124, 53
FRAME_TOLERANCE = 3


class MacDesktops:
    """SkyLight reads + Quartz events. Imported lazily, so the module (and the whole test suite) loads without pyobjc.
    Every call that could not work on this macOS raises, and the controller turns that into a plain failure."""

    def __init__(self, sleep: Callable[[float], None] = time.sleep):
        self._sleep = sleep
        self._sl: Any = None
        self._cid = 0
        self._grab: tuple[float, float] | None = None
        self._home_pointer: tuple[float, float] | None = None
        self._ax: Any = None

    # -- SkyLight (read-only)
    def _lib(self) -> Any:
        if self._sl is None:
            import ctypes

            sl = ctypes.CDLL(_SKYLIGHT)
            sl.CGSMainConnectionID.restype = ctypes.c_int
            sl.CGSCopyManagedDisplaySpaces.restype = ctypes.c_void_p
            sl.CGSCopyManagedDisplaySpaces.argtypes = [ctypes.c_int]
            sl.CGSCopySpacesForWindows.restype = ctypes.c_void_p
            sl.CGSCopySpacesForWindows.argtypes = [ctypes.c_int, ctypes.c_int, ctypes.c_void_p]
            self._cid = sl.CGSMainConnectionID()
            self._sl = sl
        return self._sl

    @staticmethod
    def _release(ptr: int) -> None:
        import ctypes
        import ctypes.util

        cf = ctypes.CDLL(ctypes.util.find_library("CoreFoundation"))
        cf.CFRelease.argtypes = [ctypes.c_void_p]
        cf.CFRelease(ptr)

    def layout(self) -> Layout | None:
        import objc

        sl = self._lib()
        ptr = sl.CGSCopyManagedDisplaySpaces(self._cid)
        if not ptr:
            return None
        try:
            displays = list(objc.objc_object(c_void_p=ptr))
            if not displays:
                return None
            main = next((d for d in displays if str(d.get("Display Identifier", "")) == "Main"), displays[0])
            spaces = tuple(int(s["ManagedSpaceID"]) for s in main["Spaces"])
            return Layout(spaces, int(main["Current Space"]["ManagedSpaceID"]), len(displays))
        finally:
            self._release(ptr)

    def _spaces_of_wid(self, wid: int) -> list[int]:
        import objc
        from Foundation import NSArray, NSNumber

        sl = self._lib()
        arr = NSArray.arrayWithObject_(NSNumber.numberWithInt_(int(wid)))
        ptr = sl.CGSCopySpacesForWindows(self._cid, 7, objc.pyobjc_id(arr))  # 7: every desktop, whatever its kind
        if not ptr:
            return []
        try:
            return [int(x) for x in objc.objc_object(c_void_p=ptr)]
        finally:
            self._release(ptr)

    # -- windows: CGWindowID of an Accessibility window, and the windows on the other desktops
    def _ax_windows(self) -> Any:
        if self._ax is None:
            from .windows import AXWindows

            self._ax = AXWindows()
        return self._ax

    def _wid(self, w: Win) -> int | None:
        if isinstance(w.handle, int):
            return w.handle  # came from the window list: already a CGWindowID
        import ctypes

        import objc

        try:
            fn = ctypes.CDLL(_APPSERVICES)._AXUIElementGetWindow
            fn.argtypes = [ctypes.c_void_p, ctypes.POINTER(ctypes.c_uint32)]
            fn.restype = ctypes.c_int32
            out = ctypes.c_uint32(0)
            if fn(objc.pyobjc_id(w.handle), ctypes.byref(out)) == 0 and out.value:
                return int(out.value)
        except (AttributeError, OSError):
            pass
        return self._wid_by_frame(w)

    def _wid_by_frame(self, w: Win) -> int | None:
        """Fallback when the private AX call is gone: the one on-screen window of that app with the same frame."""
        import Quartz

        hits = []
        for info in Quartz.CGWindowListCopyWindowInfo(Quartz.kCGWindowListOptionOnScreenOnly, Quartz.kCGNullWindowID):
            b = info.get("kCGWindowBounds") or {}
            if (info.get("kCGWindowLayer") == 0 and str(info.get("kCGWindowOwnerName", "")) == w.app
                    and abs(int(b.get("X", -9)) - w.rect.x) <= FRAME_TOLERANCE
                    and abs(int(b.get("Y", -9)) - w.rect.y) <= FRAME_TOLERANCE
                    and abs(int(b.get("Width", -9)) - w.rect.w) <= FRAME_TOLERANCE):  # fmt: skip
                hits.append(int(info["kCGWindowNumber"]))
        return hits[0] if len(hits) == 1 else None

    def count_windows(self, bundle: str) -> int:
        """The app's real windows on every desktop, minimised ones too (a new window raises this by one)."""
        import Quartz
        from AppKit import NSRunningApplication

        n = 0
        for info in Quartz.CGWindowListCopyWindowInfo(Quartz.kCGWindowListOptionAll, Quartz.kCGNullWindowID) or []:
            b = info.get("kCGWindowBounds") or {}
            if info.get("kCGWindowLayer") != 0 or int(b.get("Width", 0)) < 120 or int(b.get("Height", 0)) < 60:
                continue
            app = NSRunningApplication.runningApplicationWithProcessIdentifier_(int(info["kCGWindowOwnerPID"]))
            if app is not None and str(app.bundleIdentifier() or "") == bundle:
                n += 1
        return n

    def window_space(self, w: Win) -> int | None:
        wid = self._wid(w)
        spaces = self._spaces_of_wid(wid) if wid else []
        return spaces[0] if len(spaces) == 1 else None

    def elsewhere(self, bundles: set[str] | None, name: str | None) -> list[tuple[int, Win]]:
        import Quartz
        from AppKit import NSRunningApplication

        lay = self.layout()
        active = lay.active if lay else None
        out: list[tuple[int, Win]] = []
        for info in Quartz.CGWindowListCopyWindowInfo(Quartz.kCGWindowListOptionAll, Quartz.kCGNullWindowID) or []:
            b = info.get("kCGWindowBounds") or {}
            if (info.get("kCGWindowLayer") != 0 or float(info.get("kCGWindowAlpha", 1)) <= 0
                    or int(b.get("Width", 0)) < 120 or int(b.get("Height", 0)) < 60):  # fmt: skip
                continue  # menu-bar items, shadows, tool strips
            app = NSRunningApplication.runningApplicationWithProcessIdentifier_(int(info["kCGWindowOwnerPID"]))
            if app is None or app.activationPolicy() != 0:
                continue
            bundle, label = str(app.bundleIdentifier() or ""), str(app.localizedName() or "")
            if (bundles is not None and bundle not in bundles) or (name is not None and label.lower() != name.lower()):
                continue
            wid = int(info["kCGWindowNumber"])
            spaces = self._spaces_of_wid(wid)
            if len(spaces) != 1 or spaces[0] == active:
                continue  # minimised or on every desktop, or right here
            rect = Rect(round(b["X"]), round(b["Y"]), round(b["Width"]), round(b["Height"]))
            out.append((spaces[0], Win(label, bundle, clean_title(info.get("kCGWindowName", "")), rect, handle=wid)))
        return out

    # -- Quartz events
    @staticmethod
    def _key(code: int, flags: int) -> None:
        """Press and release. A key-up that still carries Control leaves Control logically held in the system input
        state, and every mouse event made afterwards is then a Control-click (a window drag silently stops working).
        So a modified press ends with one flag-free release."""
        import Quartz

        def post(down: bool, fl: int) -> None:
            ev = Quartz.CGEventCreateKeyboardEvent(None, code, down)
            Quartz.CGEventSetFlags(ev, fl)
            Quartz.CGEventPost(Quartz.kCGHIDEventTap, ev)

        post(True, flags)
        try:
            time.sleep(0.03)
        finally:  # an interrupt between down and up must not leave the key or its modifier held
            post(False, flags)
            if flags:
                post(False, 0)
        time.sleep(0.03)

    def step(self, direction: int) -> bool:
        self._key(_KEY_RIGHT if direction > 0 else _KEY_LEFT, _CTRL | _FN)
        return True

    @staticmethod
    def _mouse(kind: int, pt: tuple[float, float]) -> None:
        import Quartz

        ev = Quartz.CGEventCreateMouseEvent(None, kind, pt, Quartz.kCGMouseButtonLeft)
        Quartz.CGEventSetFlags(ev, 0)  # explicit: a stuck Control must never turn this into a Control-click
        Quartz.CGEventPost(Quartz.kCGHIDEventTap, ev)

    @staticmethod
    def _pointer() -> tuple[float, float]:
        import Quartz

        p = Quartz.CGEventGetLocation(Quartz.CGEventCreate(None))
        return float(p.x), float(p.y)

    def _title_bar_point(self, w: Win) -> tuple[float, float] | None:
        """A point on THIS window's title bar that is plain window surface: the Accessibility element under it must be
        the window itself with this window's frame. A tab, a button, a text area or another window there: refuse."""
        import ApplicationServices as AS

        ax = self._ax_windows()
        pos, size = ax._get(w.handle, "AXPosition"), ax._get(w.handle, "AXSize")  # noqa: SLF001
        if pos is None or size is None:
            return None
        ok1, p = AS.AXValueGetValue(pos, AS.kAXValueCGPointType, None)
        ok2, s = AS.AXValueGetValue(size, AS.kAXValueCGSizeType, None)
        if not (ok1 and ok2) or s.width < 200 or s.height < 80:
            return None
        sysw = AS.AXUIElementCreateSystemWide()
        for frac in (0.5, 0.65, 0.35, 0.8):
            x, y = p.x + s.width * frac, p.y + 10
            err, hit = AS.AXUIElementCopyElementAtPosition(sysw, x, y, None)
            if err != 0 or hit is None or ax._get(hit, "AXRole") != "AXWindow":  # noqa: SLF001
                continue
            hp, hs = ax._get(hit, "AXPosition"), ax._get(hit, "AXSize")  # noqa: SLF001
            if hp is None or hs is None:
                continue
            _, q = AS.AXValueGetValue(hp, AS.kAXValueCGPointType, None)
            _, z = AS.AXValueGetValue(hs, AS.kAXValueCGSizeType, None)
            if (abs(q.x - p.x) <= FRAME_TOLERANCE and abs(q.y - p.y) <= FRAME_TOLERANCE
                    and abs(z.width - s.width) <= FRAME_TOLERANCE):  # fmt: skip
                return float(x), float(y)
        return None

    def drag_begin(self, w: Win) -> bool:
        import Quartz

        ax = self._ax_windows()
        if not ax.focus(w):  # raised and in front first: the title bar must not be under another window
            return False
        self._sleep(0.35)
        pt = self._title_bar_point(w)
        if pt is None:
            return False
        self._home_pointer = self._pointer()
        self._mouse(Quartz.kCGEventMouseMoved, pt)
        self._sleep(0.12)
        self._mouse(Quartz.kCGEventLeftMouseDown, pt)
        self._grab = pt
        self._sleep(0.12)
        self._mouse(Quartz.kCGEventLeftMouseDragged, (pt[0] + 6, pt[1] + 2))  # the move that turns a click into a drag
        self._grab = (pt[0] + 6, pt[1] + 2)
        self._sleep(0.15)
        return True

    def drag_end(self) -> None:
        import Quartz

        home, self._home_pointer = self._home_pointer, None
        try:
            if self._grab is not None:
                self._mouse(Quartz.kCGEventLeftMouseUp, self._grab)
                self._grab = None  # only once the up was posted: a later drag_end tries the release again
        finally:  # a failed mouse-up still puts the pointer back (a warp posts no mouse event)
            if home is not None:
                Quartz.CGWarpMouseCursorPosition(home)

    @staticmethod
    def _owner_bundle_at(pt: tuple[float, float]) -> str:
        """Bundle id of the app whose Accessibility element is under the point ("" if none): while Mission Control is
        showing, that is the Dock; otherwise it is whatever window is there."""
        import ApplicationServices as AS
        from AppKit import NSRunningApplication

        err, hit = AS.AXUIElementCopyElementAtPosition(AS.AXUIElementCreateSystemWide(), pt[0], pt[1], None)
        if err != 0 or hit is None:
            return ""
        perr, pid = AS.AXUIElementGetPid(hit, None)
        app = NSRunningApplication.runningApplicationWithProcessIdentifier_(int(pid)) if perr == 0 and pid else None
        return str(app.bundleIdentifier() or "") if app is not None else ""

    def add_space(self) -> bool:
        """Mission Control, then a click on its "+" (top right of the strip), then Escape. The strip only shows the
        button once the pointer is near it, so the pointer is moved there first. The click is sent ONLY when the point
        under the pointer belongs to the Dock (Mission Control is really up): otherwise it would land in the front app.
        The mouse button is released in every case. The caller counts the desktops. False: nothing was clicked."""
        import subprocess

        import Quartz

        bounds = Quartz.CGDisplayBounds(Quartz.CGMainDisplayID())
        w, h = float(bounds.size.width), float(bounds.size.height)
        before = self._pointer()
        plus = (w - 27.0, h * 0.10)
        pressed = False
        clicked = False
        shown = False  # did Mission Control come up? Escape goes to the front app otherwise (vim, a terminal agent)
        subprocess.run(["open", "-a", "Mission Control"], check=False, timeout=10)  # noqa: S607
        try:
            self._sleep(1.2)
            self._mouse(Quartz.kCGEventMouseMoved, (w - 200.0, 60.0))
            self._sleep(0.4)
            self._mouse(Quartz.kCGEventMouseMoved, plus)
            for _ in range(10):  # Mission Control takes a moment to appear
                if self._dock_at(plus):
                    break
                self._sleep(0.25)
            else:  # no click anywhere; Escape only if something of Mission Control is up (the middle is the Dock's too)
                shown = self._mission_control_up(w, h)
                return False
            shown = True
            self._sleep(0.2)
            self._mouse(Quartz.kCGEventLeftMouseDown, plus)
            pressed = True
            self._sleep(0.08)
            self._mouse(Quartz.kCGEventLeftMouseUp, plus)
            pressed = False
            clicked = True
            self._sleep(1.2)
        except Exception:
            # something failed halfway (a hit test, a mouse post): Mission Control may well be up, so look again before
            # deciding about Escape; the error itself still reaches the caller
            shown = shown or self._mission_control_up(w, h)
            raise
        finally:
            if pressed:
                self._mouse(Quartz.kCGEventLeftMouseUp, plus)  # never leave the button down
            if shown:
                self._key(_KEY_ESCAPE, 0)  # leave Mission Control (never an Escape into the app in front)
            self._sleep(0.8)
            Quartz.CGWarpMouseCursorPosition(before)
        return clicked

    def _dock_at(self, pt: tuple[float, float]) -> bool:
        """Is the Dock (which draws Mission Control) under the point? A failing hit test reads as no."""
        try:
            return self._owner_bundle_at(pt) == "com.apple.dock"
        except Exception:  # noqa: BLE001
            return False

    def _mission_control_up(self, w: float, h: float, tries: int = 4) -> bool:
        """Mission Control can come up late, after the "+" poll gave up: look at the middle of the screen a few more
        times, so it is not left open. Only a positive answer sends Escape, which in any other app (vim, a terminal
        agent) would do something."""
        for k in range(tries):
            if self._dock_at((w / 2, h / 2)):
                return True
            if k < tries - 1:
                self._sleep(0.25)
        return False


def mission_control_shortcuts_on() -> bool | None:
    """Are the system shortcuts "Move left/right a space" (Control+Left/Right) switched on? None: cannot tell. They are
    on by default, and switching desktops here is those very keys."""
    import plistlib
    from pathlib import Path

    try:
        data = plistlib.loads((Path.home() / "Library/Preferences/com.apple.symbolichotkeys.plist").read_bytes())
        keys = data.get("AppleSymbolicHotKeys", {})
    except (OSError, plistlib.InvalidFileException, ValueError):
        return None
    flags = [bool(keys.get(str(k), {}).get("enabled", True)) for k in (79, 81)]  # 79 left a space, 81 right a space
    return all(flags)
