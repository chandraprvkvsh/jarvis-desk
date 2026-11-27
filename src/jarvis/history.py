"""'What did you do': a short, read-only account of the last few commands, from the activity log.

Privacy rule: the sentence is built ONLY from fixed words. Each logged tool NAME is looked up in PHRASES; a name that is
not there (a damaged or edited log) becomes "a command". Arguments, the logged copy of what was heard, typed text, URLs
and window titles are never read into the output, so nothing the log could hold can be spoken or printed by this."""

from __future__ import annotations

import math
import sys
import time
from typing import Any

from .feedback import ActivityLog

# tool name -> (what I did, what I tried to do): plain phrases, "I <past>" / "I tried to <base>"
PHRASES: dict[str, tuple[str, str]] = {
    "open_app": ("opened an app", "open an app"),
    "open_folder": ("opened a folder", "open a folder"),
    "open_url": ("opened a website", "open a website"),
    "switch_tab": ("switched tabs", "switch tabs"),
    "chrome_tab": ("used a browser tab command", "use a browser tab command"),
    "tab_nav": ("moved between tabs or panes", "move between tabs or panes"),
    "list_tabs": ("listed your tabs", "list your tabs"),
    "set_volume": ("set the volume", "set the volume"),
    "volume_step": ("changed the volume", "change the volume"),
    "mute": ("muted or unmuted", "mute or unmute"),
    "scroll": ("scrolled", "scroll"),
    "click": ("clicked something", "click something"),
    "repeat_click": ("clicked something again", "click something again"),
    "read_screen": ("read what can be clicked", "read what can be clicked"),
    "press_keys": ("pressed keys", "press keys"),
    "edit_text": ("edited text", "edit text"),
    "repeat_last": ("repeated the last command", "repeat the last command"),
    "snap_window": ("moved a window", "move a window"),
    "minimize_window": ("minimized a window", "minimize a window"),
    "hide_app": ("hid an app", "hide an app"),
    "list_windows": ("listed your windows", "list your windows"),
    "focus_window": ("switched windows", "switch windows"),
    "arrange_windows": ("arranged windows", "arrange windows"),
    "goto_desktop": ("switched desktops", "switch desktops"),
    "list_desktops": ("listed your desktops", "list your desktops"),
    "add_desktop": ("added a desktop", "add a desktop"),
    "spread_to_desktops": ("spread terminals over desktops", "spread terminals over desktops"),
    "move_to_desktop": ("moved a window to another desktop", "move a window to another desktop"),
    "terminal_key": ("sent a key to a terminal", "send a key to a terminal"),
    "new_terminal_window": ("opened a terminal window", "open a terminal window"),
    "terminal_sessions": ("listed your terminal sessions", "list your terminal sessions"),
    "focus_session": ("switched to a terminal session", "switch to a terminal session"),
    "focus_waiting": ("went to the waiting terminal", "go to the waiting terminal"),
    "list_waiting": ("listed what is waiting", "list what is waiting"),
    "tell_agent": ("typed into an agent session", "type into an agent session"),
    "run_custom": ("ran one of your own commands", "run one of your own commands"),
    "draft_email": ("drafted an email", "draft an email"),
    "show_help": ("showed help", "show help"),
    "list_my_commands": ("listed your own commands", "list your own commands"),
    "what_did_you_do": ("said what I did", "say what I did"),
}
UNKNOWN = ("ran a command", "run a command")
# Entries with no tool calls (refused or typed into a window) carry one of these fixed markers in "heard". Only the
# marker itself is compared, never used in the output.
MARKERS = {
    "[type into a window]": ("typed into a window", "type into a window"),
    "[tell agent]": ("typed into an agent session", "type into an agent session"),
}
SELF = frozenset({"what_did_you_do"})
EMPTY = "I have not done anything yet that I can remember."
UNREADABLE = "I can't read my activity log."
LINE_BUDGET = 112  # the printed reply is cut at agent.MAX_REPLY_LINE (120): the time must not be what gets cut
MAX_ENTRIES = 3
HISTORY_LIMIT = 10


def _now() -> float:
    return time.time()


def ago(seconds: float) -> str:
    s = int(seconds)
    if s < 60:
        return "less than a minute ago"
    if s < 3600:
        n = s // 60
        return f"{n} minute{'s' if n != 1 else ''} ago"
    if s < 86400:
        n = s // 3600
        return f"{n} hour{'s' if n != 1 else ''} ago"
    n = s // 86400
    return f"{n} day{'s' if n != 1 else ''} ago"


def _when(e: dict[str, Any], now: float) -> str:
    ts = e.get("ts")
    if isinstance(ts, bool) or not isinstance(ts, (int, float)):
        return ""
    try:
        if not math.isfinite(ts) or ts < 0 or ts > now:  # NaN, infinity, negative, or in the future: no time at all
            return ""
        return ago(now - ts)
    except (OverflowError, ValueError):  # an absurdly large integer
        return ""


def _groups(e: dict[str, Any], which: int) -> list[tuple[str, int]]:
    """The fixed phrases of one entry with consecutive repeats collapsed: [("opened a website", 3), ...]."""
    calls = e.get("calls")
    names = [c for c in calls if isinstance(c, str)] if isinstance(calls, list) else []
    if names:
        phrases = [PHRASES.get(n, UNKNOWN)[which] for n in names]
    else:
        heard = e.get("heard")
        phrases = [MARKERS.get(heard, UNKNOWN)[which] if isinstance(heard, str) else UNKNOWN[which]]
    out: list[tuple[str, int]] = []
    for p in phrases:
        if out and out[-1][0] == p:
            out[-1] = (p, out[-1][1] + 1)
        else:
            out.append((p, 1))
    return out


def _words(groups: list[tuple[str, int]], counts: bool = True) -> list[str]:
    return [p if n == 1 or not counts else f"{p} {n} times" for p, n in groups]


def _join(parts: list[str]) -> str:
    if len(parts) <= 2:
        return " and ".join(parts)
    return ", ".join(parts[:-1]) + " and " + parts[-1]


def _status(e: dict[str, Any]) -> str:
    if e.get("ok") is not True:
        return "failed"
    return "ok" if e.get("acted") is True else "no change"


def _piece(e: dict[str, Any], limit: int, detail: bool = True) -> str:
    """One entry in words. detail=False (the last resort for a long line): no counts and no "and more"."""
    status = _status(e)
    groups = _groups(e, 0 if status == "ok" else 1)
    text = _join(_words(groups, detail)[:limit]) + (" and more" if detail and len(groups) > limit else "")
    if status == "ok":
        return text
    return f"tried to {text}, but " + ("it failed" if status == "failed" else "nothing changed")


def summary(entries: list[dict[str, Any]], now: float) -> str:
    """One short line about the last 1-3 entries (oldest first in `entries`). Shortened, never cut mid-word. When even
    the shortest wording with counts is too long, the counts and "and more" go too: the time is never what is cut."""
    if not entries:
        return EMPTY
    when = _when(entries[-1], now)
    tail = f" That was {when}." if when else ""
    text = ""
    for detail, limits in ((True, (3, 2, 1)), (False, (1,))):
        for n in range(min(MAX_ENTRIES, len(entries)), 0, -1):
            for limit in limits:
                text = "Most recently I " + "; then ".join(_piece(e, limit, detail) for e in entries[-n:]) + "." + tail
                if len(text) <= LINE_BUDGET:
                    return text
    return text


def history_lines(entries: list[dict[str, Any]], now: float) -> list[str]:
    """`jarvis history`: one line per entry, oldest first: when, what (fixed phrases), ok / failed / no change."""
    lines = []
    for e in entries[-HISTORY_LIMIT:]:
        what = _join(_words(_groups(e, 1)))
        lines.append(f"{_when(e, now) or 'at an unknown time':<24} {what}  [{_status(e)}]")
    return lines


def entries_from(log: ActivityLog, limit: int = HISTORY_LIMIT) -> list[dict[str, Any]] | None:
    """The last `limit` commands, oldest first, without this feature's own entries. None: the log cannot be read."""
    return log.recent(limit, skip_tools=SELF)


def answer(log: ActivityLog, now: float) -> tuple[bool, str]:
    """(ok, the line) for "what did you do". Never raises, whatever the log holds."""
    try:
        got = entries_from(log)
        if got is None:
            return False, UNREADABLE
        return True, summary(got, now)
    except Exception:  # noqa: BLE001  a damaged log is "can't read", never a crash in the voice loop
        return False, UNREADABLE


def history_cli(args: list[str], log: ActivityLog | None = None) -> int:
    """`jarvis history`: read-only, never prints what was typed or said, never a traceback."""
    if args:
        print("usage: jarvis history", file=sys.stderr)
        return 2
    try:
        got = entries_from(log or ActivityLog())
        lines = None if got is None else history_lines(got, _now())
    except Exception:  # noqa: BLE001
        lines = None
    if lines is None:
        print(UNREADABLE)
        return 1
    print("\n".join(lines) if lines else "Nothing in the activity log yet.")
    return 0
