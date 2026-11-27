"""Screen control on Linux through AT-SPI (the accessibility bus), behind the same interface as screen/ax.py.

`AtspiScreen` implements what ScreenController needs from a backend: `frontmost`, `snapshot`, `press`, `focus`,
`select`, `click_at`, `element_at`, `owner_pid`. Roles are mapped to the macOS AX names the policy and matcher already
use (Button, CheckBox, TextField with subrole SecureTextField, ...), so the policy, trust, confirmation codes and
password refusal apply unchanged.

Honest limits (documented in `jarvis doctor`):
  - A control is activated only through its AT-SPI action (the same call a screen reader makes). `element_at` answers
    None and `click_at` answers False: Jarvis never injects a blind pointer click here. A control with no usable
    action is reported as "could not click", not clicked.
  - Qt, Electron and some GTK apps only publish their tree when accessibility is on (GNOME: Settings > Accessibility,
    or `gsettings set org.gnome.desktop.interface toolkit-accessibility true`; Qt: QT_LINUX_ACCESSIBILITY_ALWAYS_ON=1).
    An app that publishes nothing reads as "no controls".
  - On Wayland, control positions are whatever the toolkit reports (often window-relative): matching by name and by
    order works; "top left" style positions may be off.
  - xterm and other plain-X programs have no accessibility tree: they cannot be clicked by label.

PyGObject and libatspi are system packages (apt: python3-gi gir1.2-atspi-2.0 at-spi2-core), not pip dependencies.
Everything returned is untrusted text from another program.
"""

from __future__ import annotations

import re
import time
from typing import Any

from ..screen.elements import (
    CLICKABLE_ROLES,
    FOCUSABLE_ROLES,
    ROW_ROLES,
    Element,
    Snapshot,
    clean_label,
)

_A: Any = None
_A_ERR = ""

# AT-SPI role nick -> AX-style role (without the "AX" prefix). Anything else is not a control Jarvis acts on.
ROLE_MAP = {
    "push-button": "Button", "toggle-button": "Button", "button": "Button",
    "check-box": "CheckBox", "check-menu-item": "MenuItem", "radio-button": "RadioButton",
    "radio-menu-item": "MenuItem", "menu-item": "MenuItem", "tearoff-menu-item": "MenuItem",
    "link": "Link", "page-tab": "Tab", "combo-box": "ComboBox",
    "entry": "TextField", "password-text": "TextField", "spin-button": "TextField", "terminal": "TextArea",
    "text": "TextArea", "document-text": "TextArea", "document-web": "TextArea", "document-frame": "TextArea",
    "table-row": "Row", "list-item": "Row", "tree-item": "OutlineRow", "table-cell": "Cell",
}  # fmt: skip
_DIALOG_NICKS = frozenset({"dialog", "alert", "file-chooser", "color-chooser", "font-chooser", "input-method-window"})
_WINDOW_NICKS = frozenset({"frame", "window", "dialog", "alert", "file-chooser", "color-chooser", "font-chooser"})
_PRESS_ACTIONS = frozenset({"click", "press", "activate", "toggle", "check", "uncheck", "select", "jump", "push",
                            "open", "expand or contract", "clicked"})  # fmt: skip
_IDENT_BAD = re.compile(r"[^a-z0-9._-]")
MAX_ELEMENTS, MAX_NODES, MAX_DEPTH, BUDGET_S = 600, 4000, 40, 1.5


def ident(name: str) -> str:
    """An app id safe as a trust key: lower case [a-z0-9._-]."""
    return _IDENT_BAD.sub("-", (name or "").strip().lower())[:64]


def _load() -> Any:
    global _A, _A_ERR
    if _A is not None:
        return _A
    if _A_ERR:
        raise ImportError(_A_ERR)
    try:
        import gi

        gi.require_version("Atspi", "2.0")
        from gi.repository import Atspi

        Atspi.init()
    except Exception as e:  # noqa: BLE001  gi missing, typelib missing, or the bus cannot be reached
        _A_ERR = f"{type(e).__name__}: {str(e)[:80]}"
        raise ImportError(_A_ERR) from e
    _A = Atspi
    return _A


def availability(A: Any = None) -> tuple[bool, str]:
    """(usable, reason). Usable means the registry answers; it does not mean every app publishes a tree."""
    try:
        a = A or _load()
        d = a.get_desktop(0)
        if d is None or d.get_child_count() < 0:
            return False, "the accessibility bus has no registry (is at-spi2-core running?)"
        return True, ""
    except ImportError as e:
        return False, f"python3-gi / gir1.2-atspi-2.0 missing or the bus is unreachable ({e})"
    except Exception as e:  # noqa: BLE001
        return False, f"AT-SPI did not answer ({type(e).__name__})"


# --- small safe adapters over the binding (each returns a neutral value on any failure) ------------------------------
def _nick(role: Any) -> str:
    return str(getattr(role, "value_nick", role) or "").lower().replace("_", "-")


def _role(acc: Any) -> str:
    try:
        return _nick(acc.get_role())
    except Exception:  # noqa: BLE001
        return ""


def _name(acc: Any) -> str:
    try:
        return str(acc.get_name() or "")
    except Exception:  # noqa: BLE001
        return ""


def _desc(acc: Any) -> str:
    try:
        return str(acc.get_description() or "")
    except Exception:  # noqa: BLE001
        return ""


def _children(acc: Any, limit: int = 200) -> list[Any]:
    try:
        n = min(int(acc.get_child_count()), limit)
    except Exception:  # noqa: BLE001
        return []
    out = []
    for i in range(max(0, n)):
        try:
            c = acc.get_child_at_index(i)
        except Exception:  # noqa: BLE001, S112
            continue
        if c is not None:
            out.append(c)
    return out


def _has(A: Any, acc: Any, state: str) -> bool:
    try:
        return bool(acc.get_state_set().contains(getattr(A.StateType, state)))
    except Exception:  # noqa: BLE001
        return False


def _pid(acc: Any) -> int:
    try:
        return max(0, int(acc.get_process_id()))
    except Exception:  # noqa: BLE001
        return 0


def _extents(A: Any, acc: Any) -> tuple[int, int, int, int] | None:
    try:
        r = A.Component.get_extents(acc, A.CoordType.SCREEN)
        return int(r.x), int(r.y), int(r.width), int(r.height)
    except Exception:  # noqa: BLE001
        return None


def _actions(A: Any, acc: Any) -> list[tuple[int, str]]:
    try:
        n = int(A.Action.get_n_actions(acc))
    except Exception:  # noqa: BLE001
        return []
    out = []
    for i in range(min(n, 8)):
        try:
            out.append((i, str(A.Action.get_action_name(acc, i) or "").lower()))
        except Exception:  # noqa: BLE001, S112
            continue
    return out


def _app_and_windows(A: Any) -> list[tuple[Any, Any]]:
    out = []
    try:
        desktop = A.get_desktop(0)
    except Exception:  # noqa: BLE001
        return out
    for app in _children(desktop, 100):
        for win in _children(app, 50):
            if _role(win) in _WINDOW_NICKS:
                out.append((app, win))
    return out


def _active(A: Any) -> tuple[Any, Any] | None:
    for app, win in _app_and_windows(A):
        if _has(A, win, "ACTIVE"):
            return app, win
    return None


# --- the front app, focus and the password guard -------------------------------------------------------------------
def active_app(A: Any = None) -> tuple[str, str, int] | None:
    """(name, app id, pid) of the app owning the active window, or None when unknown (callers refuse)."""
    try:
        a = A or _load()
    except ImportError:
        return None
    got = _active(a)
    if got is None:
        return None
    app, win = got
    name = clean_label(_name(app)) or clean_label(_name(win))
    if not name:
        return None
    return name, ident(_name(app) or _name(win)), _pid(app) or _pid(win)


def _find_focused(A: Any, root: Any, deadline: float) -> Any | None:
    stack = [(root, 0)]
    seen = 0
    while stack and seen < MAX_NODES and time.monotonic() < deadline:
        node, depth = stack.pop()
        seen += 1
        if _has(A, node, "FOCUSED") and _role(node) not in _WINDOW_NICKS:
            return node
        if depth < MAX_DEPTH:
            stack.extend((c, depth + 1) for c in reversed(_children(node)))
    return None


def focus_state(A: Any = None) -> tuple[str, str]:
    """("password" | "normal" | "none" | "unknown", detail). `unknown`: AT-SPI is not usable. `none`: it is, but no
    accessible control has focus (a program that publishes no tree). Callers refuse typing on password/unknown, and on
    none except in terminals."""
    try:
        a = A or _load()
        got = _active(a)
    except ImportError as e:
        return "unknown", str(e)
    except Exception as e:  # noqa: BLE001
        return "unknown", type(e).__name__
    if got is None:
        return "none", "no active accessible window"
    focused = _find_focused(a, got[1], time.monotonic() + 0.8)
    if focused is None:
        return "none", "no focused accessible control"
    return ("password", "") if _role(focused) == "password-text" else ("normal", "")


def ax_role_of(nick: str) -> str | None:
    if nick == "password-text":
        return "AXTextField/AXSecureTextField"
    mapped = ROLE_MAP.get(nick)
    return f"AX{mapped}" if mapped else (f"AX{nick.title().replace('-', '')}" if nick else None)


def focused_role(A: Any = None) -> str | None:
    """The focused control's role in the AX spelling the dictation guard reads; None when it cannot be told."""
    try:
        a = A or _load()
        got = _active(a)
        if got is None:
            return None
        focused = _find_focused(a, got[1], time.monotonic() + 0.8)
    except Exception:  # noqa: BLE001
        return None
    return ax_role_of(_role(focused)) if focused is not None else None


# --- the screen backend ----------------------------------------------------------------------------------------------
class AtspiScreen:
    def __init__(self, A: Any = None, budget_s: float = BUDGET_S, max_elements: int = MAX_ELEMENTS):
        self._a = A
        self.budget_s, self.max_elements = budget_s, max_elements
        self._secure = False

    @property
    def A(self) -> Any:
        if self._a is None:
            self._a = _load()
        return self._a

    def frontmost(self) -> tuple[str, str, int] | None:
        return active_app(self.A)

    def snapshot(self) -> Snapshot | None:
        A = self.A
        got = _active(A)
        if got is None:
            return None
        app, win = got
        name = clean_label(_name(app)) or "unknown app"
        frame = _extents(A, win) or (0, 0, 0, 0)
        wrole = _role(win)
        dialog = wrole in _DIALOG_NICKS or _has(A, win, "MODAL")
        out: list[Element] = []
        self._secure = False
        self._nodes = 0
        stopped = self._walk(win, out, time.monotonic() + self.budget_s, 0, dialog)
        return Snapshot(name, ident(_name(app) or name), clean_label(_name(win)), frame, out, _pid(app) or _pid(win),
                        stopped, has_password_field=self._secure, dialog=dialog)

    def _label(self, acc: Any, role: str) -> tuple[str, tuple[str, ...], str, bool]:
        parts = [p for p in (_name(acc), _desc(acc)) if p]
        for c in _children(acc, 8):  # a label inside a button or link
            if _role(c) in ("label", "static", "text") and _name(c):
                parts.append(_name(c))
        full = " ".join(" ".join(parts).split())[:600]
        label = clean_label(_name(acc)) or clean_label(parts[-1] if parts else "")
        aliases = tuple(a for a in (clean_label(_desc(acc)),) if a and a != label)
        return label, aliases, full, len(" ".join(parts)) > 600

    def _walk(self, acc: Any, out: list[Element], deadline: float, depth: int, in_dialog: bool) -> bool:
        A = self.A
        if (depth > MAX_DEPTH or self._nodes >= MAX_NODES or len(out) >= self.max_elements
                or time.monotonic() > deadline):
            return True
        self._nodes += 1
        nick = _role(acc)
        if nick == "password-text":
            self._secure = True
        if nick in _DIALOG_NICKS:
            in_dialog = True
        mapped = ROLE_MAP.get(nick)
        if mapped in CLICKABLE_ROLES | FOCUSABLE_ROLES | ROW_ROLES and _has(A, acc, "SHOWING"):
            if mapped == "TextArea" and not _has(A, acc, "EDITABLE"):
                mapped = None  # read-only text (a label, a document) is not something to focus
        else:
            mapped = None
        if mapped is not None:
            frame = _extents(A, acc)
            if frame is not None and frame[2] > 0 and frame[3] > 0:
                label, aliases, full, clipped = self._label(acc, mapped)
                acts = _actions(A, acc)
                press = next((i for i, n in acts if n in _PRESS_ACTIONS), None)
                out.append(Element(mapped, label, aliases, frame, ("Press",) if press is not None else (),
                                   _has(A, acc, "ENABLED") or _has(A, acc, "SENSITIVE"),
                                   "SecureTextField" if nick == "password-text" else "", full_text=full,
                                   in_dialog=in_dialog, clipped=clipped, handle=(acc, press)))
        stopped = False
        for c in _children(acc):
            stopped = self._walk(c, out, deadline, depth + 1, in_dialog) or stopped
            if stopped and (len(out) >= self.max_elements or time.monotonic() > deadline):
                break
        return stopped

    # acting: only through the control's own accessibility action or focus call
    def press(self, e: Element) -> bool:
        try:
            acc, idx = e.handle
            return idx is not None and bool(self.A.Action.do_action(acc, idx))
        except Exception:  # noqa: BLE001
            return False

    def focus(self, e: Element) -> bool:
        try:
            return bool(self.A.Component.grab_focus(e.handle[0]))
        except Exception:  # noqa: BLE001
            return False

    def select(self, e: Element) -> bool:
        return False  # rows are not selected through AT-SPI here; the caller then reports "could not click"

    def click_at(self, x: int, y: int) -> bool:
        return False  # never a blind pointer click on this platform

    def element_at(self, x: int, y: int, pid: int) -> Element | None:
        return None  # no hit test: the controller then only acts on a control that has its own press action

    def owner_pid(self, e: Element) -> int | None:
        try:
            return _pid(e.handle[0]) or None
        except Exception:  # noqa: BLE001
            return None


class UnavailableScreen:
    """Stand-in when AT-SPI cannot be used: every screen command says so and nothing is read, clicked or guessed."""

    pending = None
    off = True

    def __init__(self, reason: str):
        self.off_text = ("Clicking by label is not available on this session "
                         f"({reason}). Install at-spi2-core, python3-gi and gir1.2-atspi-2.0.")

    def _result(self) -> Any:
        from ..screen.controller import ScreenResult

        return ScreenResult(False, self.off_text, "Clicking by label is not available here.")

    def click(self, target: str) -> Any:
        return self._result()

    def repeat(self) -> Any:
        return self._result()

    def answer(self, text: str) -> Any:
        return None


def make_screen_backend() -> Any:
    ok, why = availability()
    return AtspiScreen() if ok else UnavailableScreen(why)
