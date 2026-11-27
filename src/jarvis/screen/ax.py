"""The macOS Accessibility backend: read the front window's controls, press one, test what is under a point.

Needs the Accessibility permission (the same one dictation needs). Everything it returns is untrusted text from
another program. Reads are bounded in time, depth and count, because a web page can hold tens of thousands of nodes
and an app that hangs must not hang the assistant."""

from __future__ import annotations

import atexit
import contextlib
import os
import re
import signal
import threading
import time
import unicodedata
from typing import Any

from .elements import (
    CLICKABLE_ROLES,
    DIALOG_ROLES,
    FOCUSABLE_ROLES,
    ROW_ROLES,
    SECURE_SUBROLES,
    Element,
    Snapshot,
    clean_label,  # fmt: skip
)

_ATTRS = ["AXRole", "AXSubrole", "AXTitle", "AXDescription", "AXValue", "AXHelp", "AXIdentifier", "AXPosition",
          "AXSize", "AXEnabled", "AXChildren", "AXPlaceholderValue"]  # fmt: skip
# Chrome adds this hint to image labels once accessibility is on; it would push "logo" below the match floor.
_CHROME_HINT = re.compile(r"\.?\s*To get missing image descriptions, open the context menu\.?", re.I)
# Chromium builds a web page's Accessibility tree only when a client asks (observed on Chrome 156: it ignores
# AXManualAccessibility, honours AXEnhancedUserInterface, and takes about 2.3 s the first time).
_CHROMIUM = ("com.google.chrome", "com.brave.browser", "com.microsoft.edgemac", "com.operasoftware.opera",
             "org.chromium.chromium", "company.thebrowser.browser", "com.vivaldi.vivaldi")  # fmt: skip
_ELECTRON_FRAMEWORK = "Contents/Frameworks/Electron Framework.framework"
WEB_TREE_WAIT_S = 4.0
_CHROMIUM_PREFIXES = ("com.google.chrome", "com.microsoft.edgemac", "com.brave.browser", "com.vivaldi.vivaldi",
                      "com.operasoftware.opera", "org.chromium.", "company.thebrowser.",
                      "ai.perplexity.comet")  # fmt: skip


def is_chromium(bundle: str) -> bool:
    """Chrome, Edge, Brave, Arc, Dia, Comet ...: also their Beta, Dev and Canary builds."""
    b = bundle.lower()
    return b in _CHROMIUM or b.startswith(_CHROMIUM_PREFIXES)
# a web link is often just a container of text; so is a table row, and the safety policy must read it (a row whose
# cells say "Delete account" is not harmless just because the row itself has no title)
_LABEL_FROM_CHILDREN = (CLICKABLE_ROLES - {"MenuBarItem"}) | ROW_ROLES
MAX_ROW_ELEMENTS = 200  # rows and cells kept per read: a spreadsheet must not use up the element cap
AX_CANNOT_COMPLETE = -25204  # kAXErrorCannotComplete: the app is not answering within the messaging timeout
MAX_MENUBAR_ITEMS = 40
MENU_BUDGET_S = 0.5
FULL_TEXT_MAX = 600  # the safety policy reads this many characters of every name source of a control
_CHILD_TEXT_CHARS = 600
_CHILD_FANOUT = 16  # children looked at per level when collecting static text
# The traffic-light buttons have no title, so a spoken "close window" could never reach them and "the first button"
# would reach them with no name to check. Give them fixed names (the policy then asks before a close).
_WINDOW_BUTTONS = {"CloseButton": "Close window", "MinimizeButton": "Minimize window", "ZoomButton": "Zoom window",
                   "FullScreenButton": "Full screen"}  # fmt: skip
_GENERIC = frozenset({"Group", "Unknown", "GenericContainer"})  # wrappers (labelled or not): not a "level"
_FRAME_UNRELIABLE = frozenset({"Window", "Application"})  # their frames are not a reason to skip the contents
_IDENT_WORDS = re.compile(r"[A-Z]?[a-z0-9]+|[A-Z]+(?![a-z])")


def _clean_full(text: str) -> str:
    """Like clean_label (one line, no control or invisible characters) but with no length cut. Runs of whitespace
    collapse, so padding cannot push a word out of the FULL_TEXT_MAX window."""
    kept = "".join(c for c in text if unicodedata.category(c)[0] != "C" or c in "\t\n")
    return re.sub(r"\s+", " ", kept).strip()


def _compose_flag(parts: list[str], cap: int = FULL_TEXT_MAX) -> tuple[str, bool]:
    """Join the name sources, longest cut first when the total is over `cap`, so one huge source cannot crowd out a
    short one (a risky word in AXHelp must survive a 5,000-character AXTitle). Returns (the joined text, whether
    anything was cut off); the caller treats a cut name as suspicious."""
    parts = [p for p in dict.fromkeys(parts) if p]
    dropped = len(parts) > 100  # sources past the 100th are not read at all: that is a cut too
    parts = parts[:100]
    if len(" ".join(parts)) <= cap:
        return " ".join(parts), dropped
    left, take = max(cap - (len(parts) - 1), 0), [0] * len(parts)
    for k, i in enumerate(sorted(range(len(parts)), key=lambda i: len(parts[i]))):
        take[i] = min(len(parts[i]), left // (len(parts) - k))
        left -= take[i]
    return " ".join(p[:t] for p, t in zip(parts, take, strict=True) if t)[:cap], True


def _is_electron(pid: int) -> bool:
    """Is this an Electron app (Slack, VS Code, Notion ...)? They build their page tree on request, like Chromium."""
    try:
        from AppKit import NSRunningApplication

        app = NSRunningApplication.runningApplicationWithProcessIdentifier_(pid)
        url = app.bundleURL() if app is not None else None
        return bool(url is not None and os.path.isdir(os.path.join(str(url.path()), _ELECTRON_FRAMEWORK)))
    except Exception:  # noqa: BLE001
        return False


def _api() -> Any:
    import ApplicationServices as AS

    return AS


def trusted() -> bool:
    try:
        return bool(_api().AXIsProcessTrusted())
    except Exception:  # noqa: BLE001  the framework is missing (not macOS, or the extra is not installed)
        return False


def _focused_pid() -> int | None:
    """The process that owns keyboard focus, asked of the Accessibility system itself. NSWorkspace's frontmost app is a
    cached value that only a run loop refreshes, and this process has none: it kept answering the PREVIOUS app for
    seconds after a window switch (observed behaviour)."""
    try:
        AS = _api()
        system = AS.AXUIElementCreateSystemWide()
        AS.AXUIElementSetMessagingTimeout(system, 0.5)
        err, app = AS.AXUIElementCopyAttributeValue(system, "AXFocusedApplication", None)
        if err != 0 or app is None:
            return None
        err, pid = AS.AXUIElementGetPid(app, None)
        return int(pid) if err == 0 and pid else None
    except Exception:  # noqa: BLE001  not trusted, or not macOS: the caller falls back
        return None


def frontmost_app() -> tuple[str, str, int] | None:
    try:
        from AppKit import NSRunningApplication, NSWorkspace

        pid = _focused_pid()
        app = NSRunningApplication.runningApplicationWithProcessIdentifier_(pid) if pid else None
        if app is None:  # no Accessibility answer: fall back to the (possibly stale) workspace value
            app = NSWorkspace.sharedWorkspace().frontmostApplication()
        return (str(app.localizedName() or ""), str(app.bundleIdentifier() or ""), int(app.processIdentifier()))
    except Exception:  # noqa: BLE001
        return None


class AXScreen:
    def __init__(self, budget_s: float = 1.5, max_elements: int = 600, max_depth: int = 32, timeout_s: float = 0.7,
                 max_raw_depth: int = 120):  # fmt: skip
        self.budget_s, self.max_elements, self.max_depth, self.timeout_s = budget_s, max_elements, max_depth, timeout_s
        self.max_raw_depth = max_raw_depth  # hard stop on nesting of any kind: generic groups are free up to here
        self._enabled: dict[int, tuple[Any, dict[str, bool]]] = {}  # pid -> (app, switch -> value it had); restore()
        self._old_handlers: dict[int, Any] = {}
        self._kids_cut = False  # set by _child_texts when it left text unread
        self._saw_web = False
        self._hung = False  # the app answered a read with -25204 during this snapshot
        self._secure = False  # a SecureTextField was seen during the current walk
        self._probed: set[int] = set()  # apps already tried for a web tree: a small native window is asked only once

    def frontmost(self) -> tuple[str, str, int] | None:
        return frontmost_app()

    # --- reading -------------------------------------------------------------------------------------------
    def _expired(self, deadline: float | None) -> bool:
        """True once the walk must stop: the deadline passed, or the app told us it is not answering."""
        return self._hung or (deadline is not None and time.monotonic() > deadline)

    def _values_of(self, el: Any, attrs: list[str]) -> dict[str, Any]:
        AS = _api()
        err, vals = AS.AXUIElementCopyMultipleAttributeValues(el, attrs, 0, None)
        if err == AX_CANNOT_COMPLETE:  # the app is not answering: every further read would cost a full timeout
            self._hung = True
        if err != 0 or vals is None:
            return {}
        out: dict[str, Any] = {}
        for name, v in zip(attrs, vals, strict=False):
            if v is None or "AXError" in type(v).__name__ or (hasattr(AS, "AXValueGetType") and self._is_error(v)):
                continue
            out[name] = v
        return out

    def _values(self, el: Any) -> dict[str, Any]:
        return self._values_of(el, _ATTRS)

    @staticmethod
    def _is_error(v: Any) -> bool:
        AS = _api()
        try:
            return AS.AXValueGetType(v) == AS.kAXValueAXErrorType
        except Exception:  # noqa: BLE001  not an AXValue at all: an ordinary string, number or list
            return False

    @staticmethod
    def _frame(v: dict[str, Any]) -> tuple[int, int, int, int] | None:
        AS = _api()
        if "AXPosition" not in v or "AXSize" not in v:
            return None
        ok1, p = AS.AXValueGetValue(v["AXPosition"], AS.kAXValueCGPointType, None)
        ok2, s = AS.AXValueGetValue(v["AXSize"], AS.kAXValueCGSizeType, None)
        return (round(p.x), round(p.y), round(s.width), round(s.height)) if ok1 and ok2 else None

    @staticmethod
    def _outside(frame: tuple[int, int, int, int] | None, win: tuple[int, int, int, int] | None) -> bool:
        """True when a real (non-empty) frame has no overlap with the window. A 0x0 or missing frame is never
        'outside': some web containers report nothing yet hold visible children."""
        if frame is None or win is None or not win[2] or not win[3] or frame[2] <= 0 or frame[3] <= 0:
            return False
        fx, fy, fw, fh = frame
        wx, wy, ww, wh = win
        return fx + fw <= wx or fx >= wx + ww or fy + fh <= wy or fy >= wy + wh

    def _child_texts(self, children: Any, depth: int, deadline: float | None, limit: int = _CHILD_TEXT_CHARS,
                     _used: list[int] | None = None) -> list[str]:  # fmt: skip
        """Static text under a control, in document order, uncapped per item but bounded in total. Every read checks
        the deadline and stops on an app that stopped answering."""
        used = _used if _used is not None else [0]
        found: list[str] = []
        kids = list(children)
        if len(kids) > _CHILD_FANOUT:
            self._kids_cut = True  # children past the 16th are never read: the name is incomplete
        for c in kids[:_CHILD_FANOUT]:
            if self._expired(deadline) or used[0] >= limit:
                self._kids_cut = True
                break
            cv = self._values_of(c, ["AXRole", "AXValue", "AXChildren"])
            if cv.get("AXRole") == "AXStaticText" and isinstance(cv.get("AXValue"), str):
                text = _clean_full(cv["AXValue"])
                if text:
                    found.append(text)
                    used[0] += len(text)
            if cv.get("AXChildren") and not self._expired(deadline):
                if depth > 1:
                    found += self._child_texts(cv["AXChildren"], depth - 1, deadline, limit, used)
                else:
                    self._kids_cut = True  # something sits below the last level read: the name may be incomplete
        return found

    def _text_below(self, children: list[Any], depth: int, deadline: float | None = None) -> str:
        """The first static text under a control (a web link is often just a container of text)."""
        found = self._child_texts(children, depth, deadline)
        return clean_label(found[0]) if found else ""

    def _names(self, v: dict[str, Any], el: Any, role: str, deadline: float | None = None
               ) -> tuple[str, tuple[str, ...], str, bool]:  # fmt: skip
        """(label, aliases, full_text, clipped). Label and aliases are short, for matching; full_text keeps EVERY name
        source untruncated (up to FULL_TEXT_MAX) because the safety policy reads it: a risky word must not be able
        to hide behind the 80-character label cut or in a source that the label did not use."""
        raw: list[str] = []
        for key in ("AXTitle", "AXDescription", "AXHelp", "AXPlaceholderValue"):
            if isinstance(v.get(key), str):
                raw.append(_clean_full(_CHROME_HINT.sub("", v[key])))
        names = [clean_label(_CHROME_HINT.sub("", v[k])) if isinstance(v.get(k), str) else ""
                 for k in ("AXTitle", "AXDescription", "AXPlaceholderValue", "AXHelp")]  # fmt: skip
        val = v.get("AXValue")
        secure = str(v.get("AXSubrole", "")).removeprefix("AX") in SECURE_SUBROLES
        if isinstance(val, str) and not secure:  # never copy the content of a password field
            raw.append(_clean_full(val))
            if role in ("Button", "MenuItem", "CheckBox", "RadioButton", "Tab", "Link"):
                names.append(clean_label(val))
        kids: list[str] = []
        self._kids_cut = False
        if role in _LABEL_FROM_CHILDREN:
            kids = self._child_texts(v.get("AXChildren") or [], 3, deadline)
            raw += kids
            if not any(names) and kids:
                names.append(clean_label(kids[0]))
        ident = v.get("AXIdentifier")
        if isinstance(ident, str) and not _clean_full(ident).startswith("_NS"):  # "AllClear" is a name; "_NS:42" is not
            words = " ".join(_IDENT_WORDS.findall(_clean_full(ident)))
            raw.append(words)
            if clean_label(ident):
                names.append(" ".join(_IDENT_WORDS.findall(clean_label(ident))))
        names = [n for n in dict.fromkeys(names) if n]
        label, aliases = (names[0], tuple(names[1:])) if names else ("", ())
        full, clipped = _compose_flag(raw)
        return label, aliases, full, clipped or self._kids_cut

    def _label(self, v: dict[str, Any], el: Any, role: str, depth: int,
               deadline: float | None = None) -> tuple[str, tuple[str, ...]]:  # fmt: skip
        label, aliases, _, _ = self._names(v, el, role, deadline)
        return label, aliases

    def _walk(self, el: Any, out: list[Element], deadline: float, depth: int = 0, in_web: bool = False,
              win: tuple[int, int, int, int] | None = None, in_dialog: bool = False,
              levels: int = 0) -> bool:  # fmt: skip
        """Depth-first read. Returns True when it stopped early (budget, caps, or an app that stopped answering).
        `levels` counts only meaningful nesting: web pages wrap a control in dozens of empty groups, and those do not
        use up max_depth (in testing, a control 40 groups deep was not found). `depth` is the hard cap on any
        nesting."""
        if (levels > self.max_depth or depth > self.max_raw_depth or len(out) >= self.max_elements
                or self._expired(deadline)):  # fmt: skip
            return True
        v = self._values(el)
        if self._hung:
            return True
        role = str(v.get("AXRole", "")).removeprefix("AX")
        frame = self._frame(v)
        if role == "WebArea":
            in_web = self._saw_web = True
        subrole = str(v.get("AXSubrole", "")).removeprefix("AX")
        if subrole in SECURE_SUBROLES:
            self._secure = True
        if role in DIALOG_ROLES or subrole in DIALOG_ROLES:
            in_dialog = True  # everything below a sheet, dialog or alert answers its question
        # A subtree whose frame lies wholly outside the window (a scrolled-out row, a page below the fold) is neither
        # read nor counted: a long list must not use up the budget or the cap before its visible rows.
        if depth > 0 and role not in _FRAME_UNRELIABLE and self._outside(frame, win):
            return False
        # Controls scrolled out of view are not counted against the cap: a long page must not hide its visible ones.
        shown = frame is not None and frame[2] > 0 and frame[3] > 0 and (
            win is None or not win[2] or (win[0] <= frame[0] + frame[2] // 2 <= win[0] + win[2]
                                          and win[1] <= frame[1] + frame[3] // 2 <= win[1] + win[3]))  # fmt: skip
        row_room = role not in ROW_ROLES or sum(1 for e in out if e.role in ROW_ROLES) < MAX_ROW_ELEMENTS
        if role in CLICKABLE_ROLES | FOCUSABLE_ROLES | ROW_ROLES and shown and row_room:
            label, aliases, full, clipped = self._names(v, el, role, deadline)
            if self._expired(deadline):  # a half-read label must not become an element
                return True
            if not label and subrole in _WINDOW_BUTTONS:
                label = _WINDOW_BUTTONS[subrole]
            err, acts = _api().AXUIElementCopyActionNames(el, None)
            if err == AX_CANNOT_COMPLETE:
                self._hung = True
                return True
            out.append(Element(role, label, aliases, frame, tuple(str(a).removeprefix("AX") for a in (acts or ())),
                               bool(v.get("AXEnabled", True)), subrole, full_text=full, in_web=in_web,
                               in_dialog=in_dialog, clipped=clipped, handle=el))  # fmt: skip
        stopped = False
        next_levels = levels if role in _GENERIC else levels + 1  # labelled landmark groups wrap pages just as deep
        for child in v.get("AXChildren") or []:
            stopped = self._walk(child, out, deadline, depth + 1, in_web, win, in_dialog, next_levels) or stopped
            if stopped and (len(out) >= self.max_elements or self._expired(deadline)):
                break
        return stopped

    def snapshot(self) -> Snapshot | None:
        if not trusted():
            return None
        front = frontmost_app()
        if front is None:
            return None
        name, bundle, pid = front
        AS = _api()
        app = AS.AXUIElementCreateApplication(pid)
        AS.AXUIElementSetMessagingTimeout(app, self.timeout_s)
        self._hung = False
        err, win = AS.AXUIElementCopyAttributeValue(app, "AXFocusedWindow", None)
        if err == AX_CANNOT_COMPLETE:
            return Snapshot(name, bundle, "", (0, 0, 0, 0), [], pid, truncated=True)
        if err != 0 or win is None:
            err, win = AS.AXUIElementCopyAttributeValue(app, "AXMainWindow", None)
        if err != 0 or win is None:
            return Snapshot(name, bundle, "", (0, 0, 0, 0), [], pid, truncated=err == AX_CANNOT_COMPLETE)
        wv = self._values(win)
        frame = self._frame(wv) or (0, 0, 0, 0)
        elements: list[Element] = []
        self._saw_web = False
        self._secure = False
        truncated = self._walk(win, elements, time.monotonic() + self.budget_s, win=frame)
        secure = self._secure
        sparse = len(elements) < 15 or (is_chromium(bundle) and not self._saw_web)
        # Probe once per app: a Chrome settings page has no web area, ever, and without this every snapshot of a
        # small dialog would wait WEB_TREE_WAIT_S for nothing.
        if sparse and not self._hung and pid not in self._probed:
            self._probed.add(pid)
            # Only Chromium and Electron build their page tree on request; any other app is left exactly as it was
            if is_chromium(bundle) or _is_electron(pid):
                self._enable_web(app, pid, bundle)  # an app that builds its page tree only once asked to
                if not self._hung:
                    self._saw_web = False
                    self._secure = False
                    retry: list[Element] = []
                    retry_truncated = self._walk(win, retry, time.monotonic() + self.budget_s, win=frame)
                    secure = secure or self._secure
                    if len(retry) >= len(elements) or self._saw_web:  # >=: the mode switch can stale old refs
                        elements, truncated = retry, retry_truncated
        menu_truncated = False
        err, menubar = (0, None) if self._hung else AS.AXUIElementCopyAttributeValue(app, "AXMenuBar", None)
        if err == AX_CANNOT_COMPLETE:
            self._hung = True
        if err == 0 and menubar is not None and not self._hung:
            # the menu bar has its own small budget: the walk may have used all of its own
            menu_deadline = time.monotonic() + min(self.budget_s, MENU_BUDGET_S)
            items = list(self._values(menubar).get("AXChildren") or [])
            for n, item in enumerate(items):
                if n >= MAX_MENUBAR_ITEMS or self._expired(menu_deadline):
                    menu_truncated = True
                    break
                iv = self._values(item)
                f = self._frame(iv)
                if f and not self._hung:
                    label, aliases = self._label(iv, item, "MenuBarItem", 0, menu_deadline)
                    elements.append(Element("MenuBarItem", label, aliases, f, ("Press",), True, "", handle=item))
        stopped_early = truncated or menu_truncated or self._hung
        win_subrole = str(wv.get("AXSubrole", "")).removeprefix("AX")
        return Snapshot(name, bundle, clean_label(wv.get("AXTitle")), frame, elements, pid, stopped_early,
                        has_password_field=secure, dialog=win_subrole in DIALOG_ROLES)  # fmt: skip

    def _enable_web(self, app: Any, pid: int, bundle: str = "") -> None:
        """Ask the app to build its web accessibility tree, then wait (bounded) until a page area appears. Chromium
        honours AXEnhancedUserInterface (and ignores the manual one); Electron honours AXManualAccessibility. Only the
        one switch the app listens to is set, and the value it had is kept so restore() puts it back, not just False."""
        AS = _api()
        attr = "AXEnhancedUserInterface" if is_chromium(bundle) else "AXManualAccessibility"
        err, old = AS.AXUIElementCopyAttributeValue(app, attr, None)
        was_on = bool(old) if err == 0 else False
        AS.AXUIElementSetAttributeValue(app, attr, True)
        if pid not in self._enabled:
            self._enabled[pid] = (app, {})
        self._enabled[pid][1].setdefault(attr, was_on)  # the first value seen is the user's own
        if len(self._enabled) == 1 and not self._old_handlers:
            atexit.register(self.restore)
            self._hook_signals()
        deadline = time.monotonic() + WEB_TREE_WAIT_S
        while time.monotonic() < deadline:
            err, win = AS.AXUIElementCopyAttributeValue(app, "AXFocusedWindow", None)
            probe: list[Element] = []
            self._saw_web = False
            if err == 0 and win is not None:
                self._walk(win, probe, time.monotonic() + 0.4)
            if self._saw_web or self._hung:
                return
            time.sleep(0.1)

    def _hook_signals(self) -> None:
        """atexit does not run when the process is killed by SIGTERM or SIGHUP: undo the switches first, then let the
        signal do what it would have done. (A SIGKILL cannot be caught; `jarvis doctor` says how to reset by hand.)"""
        if threading.current_thread() is not threading.main_thread():
            return

        def handler(signum: int, frame: Any) -> None:
            self.restore()
            previous = self._old_handlers.get(signum, signal.SIG_DFL)
            signal.signal(signum, previous if callable(previous) or previous in (signal.SIG_IGN,) else signal.SIG_DFL)
            os.kill(os.getpid(), signum)

        for sig in (signal.SIGTERM, signal.SIGHUP):
            with contextlib.suppress(Exception):
                self._old_handlers[int(sig)] = signal.signal(sig, handler)

    def restore(self) -> None:
        """Put the web accessibility switches back to the values they had. They cost the browser CPU and memory while
        on, and stay on until reset or the browser restarts, so this runs when the assistant exits."""
        AS = _api()
        for app, original in list(self._enabled.values()):
            for attr, was_on in original.items():
                with contextlib.suppress(Exception):  # the app may have quit already
                    AS.AXUIElementSetAttributeValue(app, attr, was_on)
        self._enabled.clear()

    # --- acting --------------------------------------------------------------------------------------------
    def press(self, e: Element) -> bool:
        AS = _api()
        return AS.AXUIElementPerformAction(e.handle, "AXPress") == 0

    def select(self, e: Element) -> bool:
        """Select a table or list row (or cell): what a click on it does, without moving the mouse."""
        AS = _api()
        return AS.AXUIElementSetAttributeValue(e.handle, "AXSelected", True) == 0

    def focus(self, e: Element) -> bool:
        AS = _api()
        return AS.AXUIElementSetAttributeValue(e.handle, "AXFocused", True) == 0

    def click_at(self, x: int, y: int) -> bool:
        import Quartz

        old = Quartz.CGEventGetLocation(Quartz.CGEventCreate(None))
        for kind in (Quartz.kCGEventLeftMouseDown, Quartz.kCGEventLeftMouseUp):
            ev = Quartz.CGEventCreateMouseEvent(None, kind, (x, y), Quartz.kCGMouseButtonLeft)
            Quartz.CGEventPost(Quartz.kCGHIDEventTap, ev)
            time.sleep(0.03)
        Quartz.CGWarpMouseCursorPosition(old)  # put the pointer back where the user left it
        return True

    def owner_pid(self, e: Element) -> int | None:
        """The process that owns a control (None when the system will not say)."""
        try:
            err, pid = _api().AXUIElementGetPid(e.handle, None)
            return int(pid) if err == 0 and pid else None
        except Exception:  # noqa: BLE001
            return None

    def element_at(self, x: int, y: int, pid: int) -> Element | None:
        """The control under a point, as the system sees it. Used to check that nothing is covering the target.

        Asked of the SYSTEM-WIDE element, not of the app: an app-scoped hit test only ever looks inside that app, so
        a notification banner, a floating panel or another app's window sitting on top of the target would go
        unnoticed and the click would land on it. `pid` is kept for the caller's signature; a control owned by
        another process comes back as itself, so the caller's label/frame comparison fails and it refuses to click."""
        AS = _api()
        system = AS.AXUIElementCreateSystemWide()
        AS.AXUIElementSetMessagingTimeout(system, self.timeout_s)
        err, el = AS.AXUIElementCopyElementAtPosition(system, float(x), float(y), None)
        if err != 0 or el is None:
            return None
        v = self._values(el)
        frame = self._frame(v)
        if frame is None:
            return None
        label, aliases = self._label(v, el, str(v.get("AXRole", "")).removeprefix("AX"), 0)
        return Element(str(v.get("AXRole", "")).removeprefix("AX"), label, aliases, frame, (), True,
                       str(v.get("AXSubrole", "")).removeprefix("AX"), handle=el)
