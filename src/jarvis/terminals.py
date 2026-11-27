"""Spoken tab and pane commands ("next tab", "tab three", "new tab", "split", "next pane", "close tab").

Pure grammar, no Mac calls. The router turns a match into the router-only tool `tab_nav`, which looks at the front app
and picks the shortcut: Terminal and iTerm2 from keys.TERMINAL_NAV, browsers their usual tab shortcuts (Chrome keeps
its AppleScript for new and close), anything else is refused. Whole utterance only, so "next tab is slow" or "split
the bill" stay ordinary speech for the model."""

from __future__ import annotations

import re

# Actions tab_nav understands. "tab" carries a number from 1 to 9.
ACTIONS = frozenset({"next_tab", "prev_tab", "tab", "new_tab", "split", "split_vertical", "split_horizontal",
                     "next_pane", "prev_pane", "close_pane", "close_tab"})  # fmt: skip
# Safe without the wake word (the open window): they only change which tab is showing.
AMBIENT_ACTIONS = frozenset({"next_tab", "prev_tab", "tab"})

_NUMS = {"one": 1, "two": 2, "to": 2, "too": 2, "three": 3, "four": 4, "for": 4, "five": 5, "six": 6, "seven": 7,
         "eight": 8, "nine": 9}  # fmt: skip
_ORDS = {"first": 1, "second": 2, "third": 3, "fourth": 4, "fifth": 5, "sixth": 6, "seventh": 7, "eighth": 8,
         "ninth": 9}  # fmt: skip
_NUM = r"[1-9]|" + "|".join(_NUMS)
_ORD = "|".join(_ORDS)
_GO = r"(?:(?:go|switch|jump|move|change) (?:to )?|show |open )?"  # not "select": "select the first tab" is a click
_THIS = r"(?:this |current |that )?"
_NEXT = r"(?:next|following)"
_PREV = r"(?:previous|prior)"  # not "last": "last tab" can mean the rightmost one

_RULES: list[tuple[re.Pattern[str], str]] = [
    (re.compile(rf"{_GO}{_NEXT} tab|tab (?:right|forward)"), "next_tab"),
    (re.compile(rf"{_GO}{_PREV} tab|tab (?:left|back)"), "prev_tab"),
    (re.compile(r"(?:open )?(?:a )?new tab"), "new_tab"),
    (re.compile(rf"close {_THIS}tab"), "close_tab"),
    (re.compile(r"split(?: (?:this |current )?(?:pane|terminal))? (?:vertically|vertical|side by side)"
                r"|(?:vertical|vertically) split"), "split_vertical"),
    (re.compile(r"split(?: (?:this |current )?(?:pane|terminal))? (?:horizontally|horizontal)"
                r"|(?:horizontal|horizontally) split"), "split_horizontal"),
    (re.compile(r"split(?: (?:this |current )?(?:pane|terminal))?|new (?:pane|split)"), "split"),
    (re.compile(rf"{_GO}{_NEXT} (?:pane|split)"), "next_pane"),
    (re.compile(rf"{_GO}{_PREV} (?:pane|split)"), "prev_pane"),
    (re.compile(rf"close {_THIS}(?:pane|split(?: pane)?)"), "close_pane"),
]
_TAB_N = re.compile(rf"{_GO}(?:tab (?:number )?(?P<num>{_NUM})|(?P<ord>{_ORD}) tab)")


def parse_tab_command(t: str) -> tuple[str, int] | None:
    """Normalised utterance -> (action, n) or None. n is the tab number for "tab", else 0."""
    t = " ".join(t.split())
    if not t or len(t.split()) > 6:
        return None
    m = _TAB_N.fullmatch(t)
    if m:
        num, ordw = m.group("num"), m.group("ord")
        n = _ORDS[ordw] if ordw else int(num) if num.isdigit() else _NUMS[num]
        return "tab", n
    for rx, action in _RULES:
        if rx.fullmatch(t):
            return action, 0
    return None
