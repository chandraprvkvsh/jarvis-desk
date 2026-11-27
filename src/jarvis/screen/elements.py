"""What is on the screen, as data. Every string here was written by another program or web page, so it is untrusted."""

from __future__ import annotations

import re
import unicodedata
from dataclasses import dataclass, field
from functools import lru_cache
from typing import Any

# Accessibility roles (without the "AX" prefix) that a spoken "click" may act on, and ones that can only be focused.
CLICKABLE_ROLES = frozenset({
    "Button", "CheckBox", "RadioButton", "MenuItem", "MenuBarItem", "MenuButton", "PopUpButton", "Link",
    "DisclosureTriangle", "Tab",
})  # fmt: skip
FOCUSABLE_ROLES = frozenset({"TextField", "TextArea", "ComboBox", "SearchField"})
SECURE_SUBROLES = frozenset({"SecureTextField"})
# a role or subrole that marks a question box (the last two are how Chromium reports ARIA dialogs)
DIALOG_ROLES = frozenset({"Sheet", "Dialog", "SystemDialog", "Drawer", "ApplicationDialog", "ApplicationAlertDialog"})
# Table and list rows and cells. Not clickable by name: only a position ("the second row") reaches them, and acting on
# one SELECTS it (AXSelected) instead of pressing it. See resolve._by_position and ScreenController._execute.
ROW_ROLES = frozenset({"Row", "OutlineRow", "Cell"})
ROW_ONLY_ROLES = frozenset({"Row", "OutlineRow"})

MAX_LABEL = 80


def clean_label(text: object) -> str:
    """One line, no control or invisible characters, bounded. A page can put anything in a label."""
    if not isinstance(text, str):
        return ""
    kept = "".join(c for c in text if unicodedata.category(c)[0] != "C" or c in "\t\n")
    return re.sub(r"\s+", " ", kept).strip()[:MAX_LABEL]


_CONFUSABLE = str.maketrans({  # letters from other alphabets that look like Latin ones
    "а": "a", "е": "e", "о": "o", "р": "p", "с": "c", "у": "y", "х": "x", "ѕ": "s", "і": "i", "ј": "j", "һ": "h",
    "ԁ": "d", "ӏ": "l", "ɡ": "g", "ո": "n", "ս": "u", "ν": "v", "ο": "o", "ρ": "p", "τ": "t", "ι": "i", "κ": "k",
    "α": "a", "ε": "e", "η": "n", "μ": "u", "χ": "x", "ɑ": "a", "ᴅ": "d", "ꜱ": "s",
    # Latin letters with a stroke or hook: NFKD does not take them apart, and they pass for the plain letter
    "ł": "l", "Ł": "l", "ø": "o", "Ø": "o", "đ": "d", "Đ": "d", "ð": "d", "Ð": "d", "ƒ": "f", "Ƒ": "f", "ħ": "h",
    "Ħ": "h", "ŧ": "t", "Ŧ": "t", "ı": "i", "ĸ": "k", "ɫ": "l", "ƀ": "b", "ɨ": "i", "ɍ": "r", "ȿ": "s", "ʋ": "v",
    "ß": "ss", "æ": "ae", "Æ": "ae", "œ": "oe", "Œ": "oe", "þ": "th", "Þ": "th",
})  # fmt: skip


@lru_cache(maxsize=8192)  # the same labels are folded again for every command and every re-check
def fold(text: str) -> str:
    """Compare form for the safety checks: compatibility-normalised, accents and invisible characters gone, look-alike
    letters mapped to Latin, lower case. A page can spell "Send" with a Cyrillic "е"; this still reads "send"."""
    t = unicodedata.normalize("NFKD", text)
    t = "".join(" " if unicodedata.category(c) == "Cc" else c for c in t if unicodedata.category(c) not in ("Mn", "Cf"))
    return t.translate(_CONFUSABLE).lower()


def safe_words(text: str, limit: int = 30) -> str:
    """Letters, digits and spaces only: the form in which a screen label may be spoken aloud."""
    return re.sub(r"\s+", " ", re.sub(r"[^A-Za-z0-9 ]", " ", text)).strip()[:limit]


@dataclass(frozen=True)
class Element:
    role: str
    label: str = ""
    aliases: tuple[str, ...] = ()  # other names for it: description, identifier words, help text
    frame: tuple[int, int, int, int] = (0, 0, 0, 0)  # x, y, width, height in screen points (top-left origin)
    actions: tuple[str, ...] = ()
    enabled: bool = True
    subrole: str = ""
    full_text: str = ""  # all names, untruncated: the policy reads this, so a long label cannot hide a risky word
    in_web: bool = False  # inside a web page's content (not the browser's own toolbar and tabs)
    in_dialog: bool = False  # inside a sheet, dialog or alert: whatever it says, pressing it answers a question
    clipped: bool = False  # its names were longer than the read cap, so a risky word may sit beyond what was read
    handle: Any = field(default=None, compare=False, repr=False)  # the backend's own reference; never shown

    @property
    def center(self) -> tuple[int, int]:
        x, y, w, h = self.frame
        return x + w // 2, y + h // 2

    @property
    def key(self) -> tuple[str, str]:
        return self.role, self.label.lower()

    def names(self) -> tuple[str, ...]:
        return tuple(n for n in (self.label, *self.aliases) if n)


@dataclass
class Snapshot:
    app: str
    bundle: str
    window: str
    window_frame: tuple[int, int, int, int]
    elements: list[Element]
    pid: int = 0
    truncated: bool = False  # the read stopped early: budget, element cap, depth, or the app stopped answering
    secure_input: bool = False
    has_password_field: bool = False  # a SecureTextField was seen while walking the window (even if it was not listed)
    dialog: bool = False  # the window itself is a dialog, system dialog or sheet
