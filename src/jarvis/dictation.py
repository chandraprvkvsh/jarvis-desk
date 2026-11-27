"""Dictation: turn spoken utterances into typing actions, with a few spoken editing commands.

Pure logic, no OS calls: a `Typer` (see typers.py) performs the actions. That keeps the grammar testable
without Accessibility permission and lets the same session drive any backend.

Spoken commands inside dictation (matched case-insensitively). To keep ordinary sentences literal ("a new line of
credit", "delete that file") the editing commands count only when set off by punctuation or the utterance edge, which
is what a short pause produces; "stop typing" is recognised anywhere, since a false stop is harmless:
  "new line", "new paragraph"   -> Return once / twice (in a terminal: a space each, never a key)
  "scratch that", "delete that" -> undo the last thing typed in this session (backspaces)
  "stop typing", "stop dictation", "end dictation" -> leave dictation (works mid-utterance: text before it is typed)
Everything else is typed literally. Parakeet already adds punctuation and capitals, so there are no "comma"/"period"
words: "period" must stay typeable as a word.
"""

from __future__ import annotations

import re
import unicodedata
from dataclasses import dataclass
from typing import Protocol

from .windows import shell_text

_COMMANDS = {
    "new line": "newline",
    "new paragraph": "paragraph",
    "scratch that": "scratch",
    "delete that": "scratch",
    "stop typing": "stop",
    "stop dictation": "stop",
    "stop dictating": "stop",
    "end dictation": "stop",
}
_PHRASES = "|".join(sorted(map(re.escape, _COMMANDS), key=len, reverse=True))
_COMMAND_RE = re.compile(rf"\b({_PHRASES})\b[.,!?;:]*", re.I)

# Spoken ways to start dictation. A bare word starts a session; "type <text>" types that text once.
_START_BARE = re.compile(r"^(?:please )?(?:start |begin )?(?:typing|dictation|dictate|type)[.!?]?$", re.I)
_TYPE_THIS = re.compile(r"^(?:please )?type (?P<text>.+)$", re.I)
_PUNCT = ".,!?;:"
_LEADING_PUNCT = re.compile(r"^[\s.,!?;:]+")


@dataclass(frozen=True)
class Action:
    kind: str  # "type" | "key" | "backspace" | "stop"
    text: str = ""  # for "type": the text; for "key": the key name
    count: int = 0  # for "backspace"


def grapheme_len(s: str) -> int:
    """Approximate number of user-perceived characters, i.e. how many Delete presses remove `s`.

    Counts code points except combining marks, variation selectors, skin-tone modifiers and ZWJ sequences, and pairs
    regional indicators (flags). "Backspace by len(s)" would over-delete on emoji and accents.
    """
    n, after_zwj, flags = 0, False, 0
    for ch in s:
        cp = ord(ch)
        if 0x1F1E6 <= cp <= 0x1F1FF:
            flags += 1
            if flags % 2 == 0:
                continue
        else:
            flags = 0
        if cp == 0x200D:
            after_zwj = True
            continue
        extend = (
            unicodedata.category(ch) in ("Mn", "Me")
            or 0xFE00 <= cp <= 0xFE0F
            or 0x1F3FB <= cp <= 0x1F3FF
            or 0xE0020 <= cp <= 0xE007F
        )
        if extend or after_zwj:
            after_zwj = False
            continue
        n += 1
    return n


def _set_off(utterance: str, m: re.Match[str]) -> bool:
    """Is the command phrase isolated by punctuation or the start/end of the utterance?"""
    before = utterance[: m.start()].rstrip()
    after = utterance[m.end() :].strip()
    return (not before or before[-1] in _PUNCT) and (not after or m.group(0)[-1] in _PUNCT)


def _capitalize_first(text: str) -> str:
    for i, ch in enumerate(text):
        if ch.isalpha():
            return text[:i] + ch.upper() + text[i + 1 :]
        if ch.isdigit():
            break
    return text


class Typer(Protocol):
    def type_text(self, text: str) -> None: ...

    def press(self, key: str) -> None: ...

    def backspace(self, count: int) -> None: ...

    # Optional (not part of the protocol): `focused_element_role(self) -> str | None`. Typers without it, or that
    # return None, simply get no element-level focus check.


def is_secure_role(role: str | None) -> bool:
    """True for a focused-element description ("AXTextField/AXSecureTextField") that is a password field."""
    return bool(role) and "SecureTextField" in role  # type: ignore[operator]


def element_kind(role: str | None) -> str | None:
    """The role without its subrole: a search field becoming a plain text field is not a focus move, a text field
    becoming a button is."""
    return role.split("/", 1)[0] if role else None


def start_request(utterance: str) -> tuple[bool, str]:
    """Does this utterance start dictation? Returns (starts, text_to_type_now).

    "type" / "start typing" / "dictate" -> (True, "")      begin a session
    "type hello there"                  -> (True, "hello there") begin a session and type it
    anything else                       -> (False, "")
    """
    u = utterance.strip()
    if _START_BARE.match(u):
        return True, ""
    m = _TYPE_THIS.match(u)
    if m:
        return True, m.group("text").strip()
    return False, ""


class DictationSession:
    """Feed it utterances; it returns the actions to perform. Tracks what it typed so "scratch that" can undo it."""

    def __init__(self) -> None:
        self.active = False
        self._chunks: list[tuple[str, int]] = []  # (kind, characters typed); kind in {"text", "return"}
        self._at_line_start = True
        self.shell = False  # at a shell prompt: no sentence capital or full stop, "dash" -> "-" (windows.shell_text)

    def begin(self, shell: bool = False) -> None:
        self.active = True
        self.shell = shell
        self._chunks.clear()
        self._at_line_start = True

    def feed(self, utterance: str) -> list[Action]:
        actions: list[Action] = []
        pos = 0
        for m in _COMMAND_RE.finditer(utterance):
            cmd = _COMMANDS[m.group(1).lower()]
            if cmd != "stop" and not _set_off(utterance, m):
                continue  # part of an ordinary sentence: leave it as typed text
            self._text(utterance[pos : m.start()], actions, before_command=True)
            pos = m.end()
            if cmd == "newline":
                self._return(1, actions)
            elif cmd == "paragraph":
                self._return(2, actions)
            elif cmd == "scratch":
                self._scratch(actions)
            else:
                self.active = False
                actions.append(Action("stop"))
                return actions
        self._text(utterance[pos:], actions)
        return actions

    # ------------------------------------------------------------------------------------------------
    def _text(self, raw: str, actions: list[Action], before_command: bool = False) -> None:
        text = _LEADING_PUNCT.sub("", raw).strip()  # drop punctuation left over from a removed command phrase
        if before_command:
            text = text.rstrip(",;:").rstrip()  # the recogniser adds a comma before a command phrase: not meant
        if not text:
            return
        if self.shell:
            text = shell_text(text)
            if not text:
                return
        elif self._at_line_start:
            text = _capitalize_first(text)  # after "new line" / "scratch that" the recogniser leaves it lowercase
        out = text if self._at_line_start else " " + text  # utterances are separate chunks: join with one space
        self._chunks.append(("text", grapheme_len(out)))
        self._at_line_start = False
        actions.append(Action("type", out))

    def _return(self, n: int, actions: list[Action]) -> None:
        for _ in range(n):
            self._chunks.append(("return", 1))
            # At a shell prompt a Return runs the line, so "new line" is a space there and no key action exists at all.
            # QuartzTyper.press also turns Return into a space in a terminal: two layers, each tested on its own.
            actions.append(Action("type", " ") if self.shell else Action("key", "return"))
        self._at_line_start = True

    def _scratch(self, actions: list[Action]) -> None:
        if not self._chunks:
            return
        _, n = self._chunks.pop()
        actions.append(Action("backspace", count=n))
        # back at a line start if nothing is left, or the last thing still there is a Return
        self._at_line_start = not self._chunks or self._chunks[-1][0] == "return"


def perform(actions: list[Action], typer: Typer) -> None:
    for a in actions:
        if a.kind == "type":
            typer.type_text(a.text)
        elif a.kind == "key":
            typer.press(a.text)
        elif a.kind == "backspace":
            typer.backspace(a.count)
