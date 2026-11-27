"""Mac control tools. Each is a typed, validated function; the LLM never gets a shell or raw AppleScript.

Values reach AppleScript only as `argv` items, never spliced into script text, so a spoken or
page-supplied string cannot change what the script does.
"""

from __future__ import annotations

import json
import os
import re
import secrets
import shlex
import subprocess
import time
import unicodedata
from collections import deque
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from typing import Any
from urllib.parse import quote, urlparse

from . import platform as plat
from .config import DEFAULT_WAKE
from .desktops import Desktops
from .typers import (
    TERMINALS,
    accessibility_trusted,
    frontmost_bundle,
    secure_input_on,
)
from .windows import MAX_WINDOWS, Rect, Win, layout_spread, layout_tile, order_windows, screen_index

Runner = Callable[[list[str]], "subprocess.CompletedProcess[str]"]

# Used with fullmatch ("$" would let a trailing newline through). Must not start with "-": it would parse as an option.
_APP_NAME = re.compile(r"\w[\w .&+'-]{0,63}")
_CONTROL = re.compile(r"[\x00-\x09\x0b-\x1f\x7f-\x9f]")
_BROWSER = "Google Chrome"

# Spoken site names -> URL. Checked before app names so "open gmail" opens the site.
BUILTIN_SITES = {
    "gmail": "https://mail.google.com/",
    "outlook": "https://outlook.office.com/mail/",
    "google calendar": "https://calendar.google.com/",
    "calendar": "https://calendar.google.com/",
    "google drive": "https://drive.google.com/",
    "drive": "https://drive.google.com/",
    "google docs": "https://docs.google.com/document/",
    "docs": "https://docs.google.com/document/",
    "google sheets": "https://docs.google.com/spreadsheets/",
    "sheets": "https://docs.google.com/spreadsheets/",
    "google maps": "https://www.google.com/maps",
    "maps": "https://www.google.com/maps",
    "youtube": "https://www.youtube.com/",
    "github": "https://github.com/",
    "google": "https://www.google.com/",
    "linkedin": "https://www.linkedin.com/",
    "claude": "https://claude.ai/",
    "chatgpt": "https://chatgpt.com/",
    "twitter": "https://x.com/",
    "reddit": "https://www.reddit.com/",
    "hacker news": "https://news.ycombinator.com/",
    "stack overflow": "https://stackoverflow.com/",
    "whatsapp": "https://web.whatsapp.com/",
}
SITES_FILE = Path.home() / ".config" / "jarvis" / "sites.json"  # {"jira": "https://acme.atlassian.net/jira", ...}


def get_sites(path: Path | None = None) -> dict[str, str]:
    """Built-in sites plus the user's own shortcuts (which win). Bad entries are skipped, never fatal."""
    sites = dict(BUILTIN_SITES)
    try:
        data = json.loads((path or SITES_FILE).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return sites
    if isinstance(data, dict):
        for name, url in data.items():
            if isinstance(name, str) and isinstance(url, str) and name.strip():
                try:
                    sites[re.sub(r"\s+", " ", name.strip().lower())] = check_url(url)
                except ValueError:
                    continue
    return sites


# Every script first checks Chrome is running: `tell application` would otherwise launch it as a side effect.
_ACTIVATE_TAB = """on run argv
  set q to item 1 of argv
  if application "Google Chrome" is not running then return "not found"
  tell application "Google Chrome"
    repeat with w in windows
      set i to 0
      repeat with t in tabs of w
        set i to i + 1
        if (title of t) contains q or (URL of t) contains q then
          set active tab index of w to i
          set index of w to 1
          activate
          return "ok:" & (title of t)
        end if
      end repeat
    end repeat
  end tell
  return "not found"
end run"""

_FOCUS_URL = """on run argv
  set wantText to item 1 of argv
  set wantHow to item 2 of argv
  if application "Google Chrome" is not running then return "none"
  tell application "Google Chrome"
    repeat with w in windows
      set i to 0
      repeat with t in tabs of w
        set i to i + 1
        set u to URL of t
        set hostHit to wantHow is "host" and (u starts with ("https://" & wantText & "/") or ¬
          u starts with ("http://" & wantText & "/") or u is ("https://" & wantText) or u is ("http://" & wantText))
        set prefixHit to wantHow is "prefix" and u starts with wantText
        if hostHit or prefixHit then
          set active tab index of w to i
          set index of w to 1
          activate
          return "ok"
        end if
      end repeat
    end repeat
  end tell
  return "none"
end run"""

_LIST_TABS = """if application "Google Chrome" is not running then return ""
tell application "Google Chrome"
  set out to ""
  repeat with w in windows
    repeat with t in tabs of w
      set out to out & (title of t) & linefeed
    end repeat
  end repeat
  return out
end tell"""


# Folders the assistant may open in Finder. A fixed list: a spoken or model-supplied path is never used.
FOLDERS = {
    "downloads": Path.home() / "Downloads",
    "documents": Path.home() / "Documents",
    "desktop": Path.home() / "Desktop",
    "pictures": Path.home() / "Pictures",
    "movies": Path.home() / "Movies",
    "music": Path.home() / "Music",
    "home": Path.home(),
    "applications": Path("/Applications"),
}
# What "what can I say" answers, by the app in front. Each line fits agent.MAX_REPLY_LINE (120) with a wake word of up
# to HELP_WAKE_ROOM characters: longer replies are cut there. show_help drops whole items if a longer wake word would
# not fit, so a line is never cut mid-word. "{wake}" is the wake word (HandsFree sets it); HELP_TEXT uses the default.
_HELP = {
    "": "Say {wake}, then: open an app or site; next tab; desktop two; terminal two; press command s; my commands.",
    "terminal": "In a terminal say {wake}, then: interrupt; press escape; switch to the codex terminal; new terminal "
                "window.",
    "browser": "In the browser say {wake}, then: open a site; switch to the gmail tab; new tab; reload; go back; "
               "scroll down.",
    "desktop": "Say {wake}, then: desktop two; next desktop; list desktops; new desktop; move this window to desktop "
               "three.",
    "tab": "Say {wake}, then: next tab; tab three; new tab; close tab; split; next pane; close pane. Terminal and "
           "iTerm2 too.",
    "window": "Say {wake}, then: left half; right half; maximize; restore window; minimize window; hide slack.",
    "edit": "Say {wake}, then: cut that; redo; select line (control Line: click line); "
            "delete previous three words; again.",
}


# The same lines for Linux: the real chord (Command is sent as Ctrl there) and nothing that does not run there (tab and
# pane switching, terminal keys and new terminal windows are built on macOS AppleScript and say "not available").
_HELP_LINUX = {
    "": "Say {wake}, then: open an app or site; desktop two; press ctrl s; left half; my commands.",
    "terminal": "Terminal keys and new windows are not available on Linux yet. Say {wake}, then: open an app; list "
                "windows.",
    "browser": "In the browser say {wake}, then: open a site; press ctrl t; press ctrl r; scroll down.",
    "tab": "Tab and pane commands are not available on Linux yet. Say {wake}, then: press ctrl t; press ctrl w.",
}


def _help_text(kind: str) -> str:
    """The help line for a topic: the macOS text as it always was, or its Linux counterpart (same topic otherwise)."""
    if plat.is_macos():
        return _HELP[kind]
    return _HELP_LINUX.get(kind, _HELP[kind])


HELP_WAKE_ROOM = 12  # "hey jarvis"
NO_NEW_WINDOW = "no new terminal window appeared"
# Said when the terminal did not answer the AppleScript in time: on the first run macOS asks about Automation and the
# script waits for that answer. The window may still appear, so check before saying it again.
AUTOMATION_TIMEOUT_SPOKEN = "No answer. Allow any Automation prompt, check windows, then retry."
# AppleScript was not allowed (Automation) AND the keyboard fallback could not type (no Accessibility): nothing ran.
NO_AUTOMATION_NO_TYPING_SPOKEN = "Nothing ran. Allow Automation or Accessibility in System Settings."
HELP_TEXT = _HELP[""].format(wake="jarvis")
MY_COMMANDS_SPOKEN = 160  # the spoken summary of "list my commands"; the printed list is complete
KEY_PENDING_S = 12.0  # how long "say jarvis, confirm 4" stays open for a key press
SESSION_DEADLINE_S = 8.0  # "switch to the claude terminal" gives up after this long (the terminals have 3 s timeouts)
KEYS_PER_MIN = 30  # real key presses allowed in any 60 seconds: replayed audio or a loop cannot type forever
MAX_REPEAT = 10  # "press tab three times", "delete previous ten words", "do that again": never more than this at once
# What "do that again" may repeat: router commands that only move around or edit text in the front app (each tool
# re-checks the app and the key policy every time). Never opens, closes, runs, types, tells, sends or confirms.
REPEATABLE = frozenset({"scroll", "press_keys", "edit_text", "tab_nav", "click", "repeat_click"})
_TAB_REPEATABLE = frozenset({"next_tab", "prev_tab", "next_pane", "prev_pane"})
# Text editing outside dictation. Option chords and Command-arrows are refused in terminals (keys.TERMINAL_NAV).
EDIT_ACTIONS: dict[str, tuple[tuple[str, ...], bool, str]] = {  # action -> (chords, may repeat, what it does)
    "select_prev_word": (("opt+shift+left",), True, "Selected the previous word"),
    "select_next_word": (("opt+shift+right",), True, "Selected the next word"),
    "delete_prev_word": (("opt+delete",), True, "Deleted the previous word"),
    "line_end": (("cmd+right",), False, "End of line"),
    "line_start": (("cmd+left",), False, "Start of line"),
    "select_line": (("cmd+left", "cmd+shift+right"), False, "Selected the line"),
}
# In a browser Command-Left/Right go back/forward a PAGE when no text field has focus (a form could be lost), so the
# line moves there use Control-A / Control-E, the macOS text-field bindings that do nothing outside a field
# (UNVERIFIED beyond the macOS versions checked), and "select line" is refused.
EDIT_DELETES = frozenset({"delete_prev_word"})
EDIT_IN_BROWSER: dict[str, tuple[str, ...] | None] = {"line_start": ("ctrl+a",), "line_end": ("ctrl+e",),
                                                      "select_line": None}  # fmt: skip
NO_FRONT_WINDOW = "No window is in front, so I did nothing."
def _keys_nav() -> dict[str, dict[str, str]]:
    from .screen import keys

    return keys.TERMINAL_NAV


AGAIN_S = 60.0  # "do that again" works for this long after the command it repeats (a repeat does not renew it)
_TEXT_ROLES = frozenset({"AXTextArea", "AXTextField", "AXComboBox", "AXTextField/AXSearchField"})
# Never pressed by count and never repeated by "again": deleting, making new things (a note, a tab, a split, a closed
# tab brought back) and Space (it presses the focused button, which skips the click confirms).
_NO_COUNT_KEYS = frozenset({"delete", "forwarddelete", "space"})
_NO_COUNT_SPECS = frozenset(
    {"cmd+n", "cmd+d", "cmd+shift+n", "cmd+t", "cmd+shift+t", "cmd+shift+d"}
    | {spec for table in _keys_nav().values() for name, spec in table.items()
       if name.startswith(("new_", "split"))})
_SNAPPED_MAX = 16  # windows whose size before a snap is remembered for "restore window"
_CHROME_BUNDLE = "com.google.Chrome"
_TERMINALS_LOWER = frozenset(t.lower() for t in TERMINALS)
# One-liners on Chrome's front window. Each first checks Chrome is running (telling it anything would launch it).
_CHROME_ACTIONS = {
    "new": """if application "Google Chrome" is not running then return "none"
tell application "Google Chrome"
  if (count of windows) = 0 then make new window
  tell front window to make new tab at end of tabs
  activate
end tell
return "ok"
""",
    "close": """if application "Google Chrome" is not running then return "none"
tell application "Google Chrome" to close active tab of front window
return "ok"
""",
    "reload": """if application "Google Chrome" is not running then return "none"
tell application "Google Chrome" to reload active tab of front window
return "ok"
""",
    "back": """if application "Google Chrome" is not running then return "none"
tell application "Google Chrome" to go back active tab of front window
return "ok"
""",
}
_VOLUME_GET = "output volume of (get volume settings)"
_NUMBER_WORDS = {"zero": 0, "ten": 10, "twenty": 20, "thirty": 30, "forty": 40, "fifty": 50, "sixty": 60,
                 "seventy": 70, "eighty": 80, "ninety": 90, "hundred": 100}  # fmt: skip


def _access_help() -> str:
    return plat.access_help()


def default_runner(argv: list[str]) -> subprocess.CompletedProcess[str]:
    return subprocess.run(argv, capture_output=True, text=True, timeout=15, check=False)


def repeat_count(times: str) -> int | None:
    """"" -> 1; "1".."10" -> that number; anything else (0, 11, -1, words) -> None, and the caller does nothing."""
    t = str(times).strip()
    if not t:
        return 1
    return int(t) if re.fullmatch(r"[1-9]\d?", t) and int(t) <= MAX_REPEAT else None


def clean(text: str) -> str:
    """Strip control characters (ANSI escapes etc.), invisible format characters (bidi overrides, zero-width) and
    Unicode line separators from text that came from outside, e.g. tab titles. A plain newline is kept."""
    return "".join(c for c in _CONTROL.sub("", text) if unicodedata.category(c) not in ("Cf", "Zl", "Zp"))


# AppleScript-based tools that always answer "not available" on Linux: the model is not offered them there.
LINUX_UNAVAILABLE = frozenset({
    "chrome_tab", "list_tabs", "switch_tab", "tab_nav", "terminal_key", "new_terminal_window",
    "terminal_sessions", "tell_agent", "focus_session",
})


@dataclass
class ToolResult:
    ok: bool
    text: str
    untrusted: bool = False  # True when `text` carries page/app content that must be treated as data
    spoken: str = ""  # a fixed line built by our code (never screen text) that is safe to speak even if `untrusted`
    model_text: str | None = None  # what the model may see instead of `text` (None: `text`); set for private windows
    listing: bool = False  # a numbered list: printed in full (every line), never cut to its first line

    def __post_init__(self) -> None:
        # "Accessibility access" is a macOS permission. Elsewhere the same refusal keeps its meaning but not its words.
        if self.text.startswith("I need Accessibility access") or self.spoken.startswith("I need Accessibility access"):
            if not plat.is_macos():
                self.text = re.sub(r"^I need Accessibility access to [a-z ]+\. ", "", self.text)
                if self.spoken.startswith("I need Accessibility access"):
                    self.spoken = plat.access_spoken()


@dataclass
class Tool:
    name: str
    description: str
    parameters: dict[str, Any]
    fn: Callable[..., ToolResult]
    llm_visible: bool = True  # False: only the deterministic router may call it (destructive, explicit-only actions)
    returns_data: bool = False  # the model must read the result to answer (e.g. list_tabs): needs a follow-up turn
    confirm: bool = False  # always ask the user first
    outward: bool = False  # can carry data out; asked first once untrusted content is in the conversation

    def schema(self) -> dict[str, Any]:
        return {
            "type": "function",
            "function": {"name": self.name, "description": self.description, "parameters": self.parameters},
        }


def _obj(props: dict[str, Any], required: list[str]) -> dict[str, Any]:
    return {"type": "object", "properties": props, "required": required, "additionalProperties": False}


_AWS_IPV6_METADATA = "fd00:ec2::254"
_METADATA_HOSTS = frozenset({
    "metadata.google.internal", "metadata", "instance-data", _AWS_IPV6_METADATA,
    "100.100.100.200", "192.0.0.192",  # Alibaba Cloud, Oracle Cloud
})  # fmt: skip


def _normalise_host(host: str) -> str:
    """Spell a host the way a browser will before it connects: percent-decoded, NFKC (full-width and ideographic dots
    become ASCII), lower-case, no trailing dot. The browser, not this function, makes the connection, so the check must
    see the same host the browser will."""
    import unicodedata
    from urllib.parse import unquote

    h = unicodedata.normalize("NFKC", unquote(host)).lower()
    h = "".join(c for c in h if unicodedata.category(c) != "Cf")  # soft hyphen, zero-width space: browsers skip them
    return h.replace("\u3002", ".").strip("[]").rstrip(".")


def _ipv4_from_numeric_host(host: str) -> int | None:
    """inet_aton rules: 1-4 dot-separated parts, each decimal, octal (leading 0) or hex (0x); the last part fills the
    remaining bytes. Returns None if the host is not numeric-looking. Raises ValueError if it looks numeric but is not
    a valid address, which the caller treats as "do not open"."""
    labels = host.split(".")
    if not all(re.fullmatch(r"0x[0-9a-f]*|[0-9]+", lb) for lb in labels) or len(labels) > 4:
        return None  # ("0x" alone is zero, as in a browser)
    nums = [int(lb, 16) if lb.startswith("0x") and len(lb) > 2 else 0 if lb == "0x" else
            int(lb, 8) if len(lb) > 1 and lb[0] == "0" else int(lb) for lb in labels]  # fmt: skip
    *head, last = nums
    if any(n > 255 for n in head) or last >= 256 ** (5 - len(nums)):
        raise ValueError("not a valid IPv4 address")
    value = 0
    for n in head:
        value = (value << 8) | n
    return (value << (8 * (5 - len(nums)))) | last if head else last


def _is_link_local_or_metadata(host: str) -> bool:
    """169.254.0.0/16 and the other cloud metadata addresses, in every spelling a browser accepts: dotted, decimal,
    octal, hex, mixed, percent-encoded, full-width dots, mapped IPv6. A numeric-looking host that cannot be parsed is
    refused."""
    import ipaddress

    host = _normalise_host(host)
    if host in _METADATA_HOSTS:
        return True
    try:
        as_int = _ipv4_from_numeric_host(host)
        ip = ipaddress.ip_address(as_int) if as_int is not None else ipaddress.ip_address(host)
    except ValueError:
        # Numeric-looking but unparseable (e.g. "08.0.0.1"): refuse rather than guess what a browser would do.
        return bool(re.fullmatch(r"(?:0x[0-9a-f]*|[0-9]+)(?:\.(?:0x[0-9a-f]*|[0-9]+)){0,3}", host))
    candidates = [ip]
    if ip.version == 6:  # an IPv4 address can hide inside an IPv6 one in several ways: check each
        n = int(ip)
        candidates += [
            ipaddress.ip_address(n & 0xFFFFFFFF),  # low 32 bits: mapped, compatible, NAT64 (64:ff9b::/96, local-use)
            ipaddress.ip_address((n >> 80) & 0xFFFFFFFF),  # 6to4: 2002:AABB:CCDD::
        ]
    return any(c.is_link_local or str(c) in _METADATA_HOSTS for c in candidates)


def check_url(url: str) -> str:
    p = urlparse(url)
    if p.scheme not in ("https", "http") or not p.netloc:
        raise ValueError("only http(s) URLs are allowed")
    if "\\" in url:  # Chrome reads "\" as "/", Python does not: "http://169.254.169.254\\@good.com" means two things
        raise ValueError("backslashes in URLs are not opened")
    if "@" in p.netloc or p.username is not None:
        raise ValueError("URLs with a user name or password are not opened")  # https://good.example@evil.example
    host = _normalise_host(p.hostname or "")
    if not host.isascii():
        raise ValueError("internationalised host names are not opened (use the punycode form)")
    # Only hosts made of expected characters. Anything else (control characters, spaces, %-scopes on IPv6, odd Unicode)
    # is something a browser may read differently from this code, so it is refused rather than guessed at.
    if not re.fullmatch(r"[0-9a-f:.]+" if ":" in host else r"[a-z0-9._-]+", host):
        raise ValueError("this host name has characters that are not opened")
    if _is_link_local_or_metadata((p.hostname or "").lower()):
        raise ValueError("link-local and metadata addresses are not opened")
    return url


@dataclass
class _KeyPending:
    """A key press waiting for "jarvis, confirm <digit>": what, which app it was asked in, and until when."""

    chord: Any  # screen.keys.Chord
    code: str
    bundle: str
    expires: float


class Toolbox:
    def __init__(self, runner: Runner = default_runner, dry_run: bool = False, frontmost=frontmost_bundle,
                 screen: Any = None, key_sender: Callable[[Any], None] | None = None,
                 front_app: Callable[[], tuple[str, str] | None] | None = None, secure=secure_input_on,
                 trusted=accessibility_trusted, clock: Callable[[], float] = time.monotonic,
                 trust: Any = None, windows: Any = None, sleep: Callable[[float], None] = time.sleep,
                 desktops: Any = None, typer: Any = None, sessions: Any = None, alerts: Any = None,
                 focus_role: Callable[[], str | None] | None = None, activity_log: Any = None,
                 wall_clock: Callable[[], float] = time.time):  # fmt: skip
        self.run = runner
        self.dry_run = dry_run
        self._frontmost = frontmost
        self._key_sender, self._front_app, self._secure, self._trusted = key_sender, front_app, secure, trusted
        self._clock = clock
        self._key_pending: _KeyPending | None = None
        self._key_times: deque[float] = deque()  # times of real key presses, for the per-minute limit
        self.llm: Any = None  # set by the Agent: the screen feature's model fallbacks use the same endpoint
        self._trust = trust  # a screen.trust.TrustStore: clicking and keys are opt-in per app. None: no such gate
        self._screen = screen  # a ScreenController; built on first use so the plain text path never imports pyobjc
        self._windows = windows  # a windows.WindowBackend; built on first use for the same reason
        self._desktops = desktops  # a desktops.Desktops controller; real one built on first use
        self._typer = typer  # a typers.Typer for custom `run` commands; the real one is built on first use
        self._sessions = sessions  # a sessions.SessionProbe; built on first use (3 s timeouts with the real runner)
        self.alerts = alerts  # an alerts.AlertBoard (the listener's watcher fills it); None: alerts are off
        self.focused_session: Any = None  # the sessions.Session the last focus_session brought forward (by process)
        self.focused_by_title = False  # the last focus_session could not read the terminals and matched a title
        self.title_bundles: frozenset[str] = frozenset()  # ... among the windows of these apps only (the unread ones)
        self._desktops_auto = windows is None and desktops is None  # tests that fake the windows get no real desktops
        self._sleep = sleep
        self._activity_log = activity_log  # a feedback.ActivityLog for "what did you do"; the real one when None
        self._wall_clock = wall_clock  # the log's timestamps are wall-clock time
        self.wake = DEFAULT_WAKE  # the wake word our prompts tell you to say; HandsFree sets the configured one
        self._focus_role = focus_role  # () -> AX role of the focused element or None; the real reader when not given
        # The last router command "do that again" may repeat: (tool, args, the app it ran in, when). Another app in
        # front, or AGAIN_S gone, and it is forgotten.
        self._last: tuple[str, dict[str, str], str, float] | None = None
        # (bundle, title) -> (before, the rect we set, the window's handle): the handle tells two windows with one
        # title apart
        self._snapped: dict[tuple[str, str], tuple[Rect, Rect, Any]] = {}
        self.tools: dict[str, Tool] = {t.name: t for t in self._build()}
        if not plat.is_macos():
            self._mark_macos_only()

    # Tools built on AppleScript (Chrome tabs, Terminal/iTerm2 sessions): not ported. Off macOS they answer "not
    # available" and do nothing, rather than failing in confusing ways or guessing.
    _MACOS_ONLY = ("chrome_tab", "list_tabs", "switch_tab", "tab_nav", "terminal_sessions", "focus_waiting",
                   "list_waiting", "tell_agent", "focus_session", "new_terminal_window", "terminal_key")

    def _mark_macos_only(self) -> None:
        def unavailable(name: str) -> Callable[..., ToolResult]:
            def fn(*a: Any, **k: Any) -> ToolResult:
                return self._unavailable(name)

            return fn

        for name in self._MACOS_ONLY:
            t = self.tools.get(name)
            if t is not None:
                t.fn = unavailable(name)

    _UNAVAILABLE_WORDS = {"tab_nav": "tab and pane switching"}

    @classmethod
    def _unavailable(cls, name: str) -> ToolResult:
        words = cls._UNAVAILABLE_WORDS.get(name, name.replace("_", " "))
        return ToolResult(False, f"{words} is not available on {plat.label()} yet",
                          spoken="That is not available on this system yet.")

    def model_may_call(self, tool: Tool) -> bool:
        """Router-only tools, and tools that always refuse on this platform, do not exist for the model."""
        return tool.llm_visible and not (plat.is_linux() and tool.name in LINUX_UNAVAILABLE)

    def schemas(self) -> list[dict[str, Any]]:
        """Tool definitions shown to the model. Router-only tools and tools unavailable here are not offered."""
        return [t.schema() for t in self.tools.values() if self.model_may_call(t)]

    def _launch(self, argv: list[str], ok_text: str) -> ToolResult:
        """Start a program that may keep running (an app, a browser). With the real runner it is detached, with no pipes
        to wait on: a launched program that outlives the helper (gio, xdg-open) must not look like a timeout. A test's
        fake runner is called as before."""
        if self.dry_run or self.run is not default_runner:
            return self._exec(argv, ok_text)
        try:
            proc = subprocess.Popen(argv, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,  # noqa: S603
                                    stderr=subprocess.PIPE, start_new_session=True)
        except OSError as e:
            return ToolResult(False, f"command failed: {type(e).__name__}")
        try:
            _, err = proc.communicate(timeout=3)
        except subprocess.TimeoutExpired:  # still running: it started and is now the user's program
            return ToolResult(True, ok_text)
        if proc.returncode != 0:
            return ToolResult(False, (err.decode("utf-8", "replace") or "command failed").strip()[:200])
        return ToolResult(True, ok_text)

    def _sender(self) -> Callable[[Any], None]:
        """The function that presses a chord: a test's fake, else this platform's (Quartz or xdotool/ydotool)."""
        if self._key_sender is not None:
            return self._key_sender
        if plat.is_linux():
            from .linux.typer import send_chord

            return send_chord
        from .screen import keys

        return keys.send

    def _exec(self, argv: list[str], ok_text: str) -> ToolResult:
        if self.dry_run:
            return ToolResult(True, f"[dry-run] {' '.join(argv[:3])} ...")
        try:
            cp = self.run(argv)
        except (OSError, subprocess.TimeoutExpired) as e:
            return ToolResult(False, f"command failed: {type(e).__name__}")
        if cp.returncode != 0:
            return ToolResult(False, (cp.stderr or "command failed").strip()[:200])
        return ToolResult(True, ok_text)

    # --- tools -------------------------------------------------------------------------------
    def open_app(self, name: str) -> ToolResult:
        if not _APP_NAME.fullmatch(name):
            return ToolResult(False, "invalid app name")
        if plat.is_linux():
            argv = plat.make_launcher().app_argv(name)
            if argv is None and name.strip().lower() == "finder":  # macOS word for the file manager: xdg-open's default
                from .linux.launch import folder_argv

                return self._launch(folder_argv(Path.home()), "opened the file manager")
            if argv is None and self.dry_run:
                return ToolResult(True, f"[dry-run] open {name}")
            if argv is None:
                return ToolResult(False, f"{clean(name)} is not an installed application I can open here",
                                  spoken="I can't find that app.")
            return self._launch(argv, f"opened {name}")
        return self._exec(["open", "-a", name], f"opened {name}")

    def _focus_existing(self, url: str) -> bool:
        """Focus an already-open tab for `url` instead of opening a duplicate. Any failure means "not found"."""
        p = urlparse(url)
        root = p.path in ("", "/") and not p.query
        needle, mode = (p.netloc, "host") if root else (url.split("#")[0], "prefix")
        try:
            cp = self.run(["osascript", "-e", _FOCUS_URL, "--", needle, mode])
        except (OSError, subprocess.TimeoutExpired):
            return False
        return cp.returncode == 0 and cp.stdout.strip() == "ok"

    @property
    def screen(self) -> Any:
        if self._screen is None:
            from .screen.controller import ScreenController
            from .screen.overlay import make_highlighter

            show = not self.dry_run and os.environ.get("JARVIS_SCREEN_HIGHLIGHT", "1") != "0"
            backend = plat.make_screen_backend() if plat.is_linux() else None
            if backend is not None and getattr(backend, "off", False):
                self._screen = backend  # AT-SPI is not available here: every screen command says so, nothing clicks
                return self._screen
            self._screen = ScreenController(backend, self.llm, dry_run=self.dry_run,
                                            highlight=make_highlighter(show), audit=self._audit,
                                            vision=os.environ.get("JARVIS_SCREEN_VISION") == "1", trust=self._trust,
                                            capture=plat.make_capture())
        return self._screen

    @staticmethod
    def _screen_result(r: Any) -> ToolResult:
        """A controller result as a tool result. From a sensitive window the model gets a fixed line, not the labels or
        the confirmation code, which the user reads and hears here."""
        safe = None
        if getattr(r, "private", False):
            safe = "Done." if r.ok else "That did not happen; the user has been told what to do."
        return ToolResult(r.ok, r.text, untrusted=True, spoken=r.spoken, model_text=safe)

    @staticmethod
    def _audit(info: dict[str, Any]) -> None:
        """One line per real screen action in the activity log: the app, the control's role and the kind of action,
        never its label (that is screen text)."""
        from .feedback import ActivityLog

        keep = {k: info[k] for k in ("app", "role", "action", "confirmed") if k in info}
        ActivityLog().record("screen_action", **keep)

    def click(self, target: str) -> ToolResult:
        """Click the control in the front window that `target` names or points at ("send", "the second option")."""
        self._key_pending = None  # one question at a time: a click question replaces a key question
        r = self.screen.click(target)
        return self._screen_result(r)

    def _screen_is_off(self) -> bool:
        """True under --no-screen: the stand-in has no backend, so nothing may reach for one."""
        return self._screen is not None and getattr(self._screen, "off", False)

    def _off(self) -> ToolResult:
        text = getattr(self._screen, "off_text", None)
        if text:  # a backend that cannot run here says why (Linux without AT-SPI)
            return ToolResult(False, text, spoken="Clicking by label is not available here.")
        return ToolResult(False, "Screen control is switched off (--no-screen).", spoken="Screen control is off.")

    def scroll(self, direction: str, amount: str = "small", times: str = "") -> ToolResult:
        """Scroll the front window (`times` in a row, at most MAX_REPEAT). Router-only; refused in denied apps like
        click; every scroll is judged again."""
        from .screen import scroll as scrolling

        n = repeat_count(times)
        if n is None:
            return self._too_many()
        if self._screen_is_off():
            return self._off()

        gate = getattr(self.screen, "require_trust", None)
        for _ in range(n):
            r = scrolling.scroll(self.screen.backend, direction, amount, dry_run=self.dry_run, trust=gate)
            if not r.ok:
                break
        return ToolResult(r.ok, r.text, spoken=r.spoken)

    @staticmethod
    def _too_many() -> ToolResult:
        return ToolResult(False, f"I repeat at most {MAX_REPEAT} times (and at least once), so I did nothing.",
                          spoken=f"At most {MAX_REPEAT} times. I did nothing.")  # fmt: skip

    def read_screen(self) -> ToolResult:
        """List up to 12 clickable names. Screen text: untrusted, printed only; the spoken line is fixed."""
        from .screen.scroll import read_controls

        if self._screen_is_off():
            return self._off()
        r = read_controls(self.screen.backend, trust=getattr(self.screen, "require_trust", None))
        return ToolResult(r.ok, r.text, untrusted=True, spoken=r.spoken)

    def repeat_click(self) -> ToolResult:
        """Click the last clicked control again, if the screen controller supports it."""
        rep = getattr(self.screen, "repeat", None)
        if rep is None:
            return ToolResult(False, "I can't repeat a click yet.", spoken="I can't repeat a click yet.")
        r = rep()
        return self._screen_result(r)

    # --- keyboard shortcuts ---------------------------------------------------------------------------------
    def _front(self) -> tuple[str, str]:
        """(app name, bundle id) of the front app; ("", "") when unknown, which the policy refuses."""
        if self._front_app is not None:
            return self._front_app() or ("", "")
        bundle = self._frontmost() or ""
        name = ""
        try:
            fa = plat.front_app()
            if fa is not None and (not bundle or fa[1] == bundle):
                name, bundle = fa[0], fa[1]
        except Exception:  # noqa: BLE001, S110  the name is only an extra for the deny-list; the bundle id counts
            pass
        return name, bundle

    @staticmethod
    def _keys_fail(text: str, spoken: str, untrusted: bool = False) -> ToolResult:
        return ToolResult(False, text, untrusted=untrusted, spoken=spoken)

    @staticmethod
    def _terminal_nav_ok(chord: Any, app: tuple[str, str]) -> bool:
        """A denied app may still take this chord: only Terminal or iTerm2 (by bundle id) and only a navigation
        shortcut from keys.TERMINAL_NAV. The user's own JARVIS_SCREEN_DENY / JARVIS_SCREEN_APPS still win."""
        from .screen import keys

        if chord is None or not keys.nav_allowed(chord, app[1]):
            return False
        return Toolbox._user_lists_allow(app)

    @staticmethod
    def _terminal_key_ok(chord: Any, app: tuple[str, str]) -> bool:
        """Terminal.app or iTerm2 may also take ctrl+c and escape, and the keys the user allowed with `jarvis
        terminal-keys allow` (keys.TERMINAL_KEYS_OPTIONAL). The user's own deny / allow lists still win."""
        from .screen import keys

        if chord is None or not keys.terminal_key_allowed(chord, app[1]):
            return False
        return Toolbox._user_lists_allow(app)

    @staticmethod
    def _terminal_refusal(chord: Any, app: tuple[str, str]) -> ToolResult:
        """Why this key is not pressed in this terminal, in words that say what would work instead."""
        from .screen import keys

        name = clean(app[0]) or "this terminal"
        if app[1].strip().lower() not in keys.TERMINAL_KEY_APPS:
            verdict = keys.Verdict("allow") if plat.is_macos() else keys.assess(chord, app[0], app[1])
            if verdict.kind != "allow" and verdict.reason:  # Linux: the key policy's own reason is the accurate one
                other = (f"I do not press {chord.spoken} in {name}: {clean(verdict.reason)}.",
                         "Not that key in a terminal.")
            else:
                other = (f"I do not press keys in terminals on this computer, such as {name}.",
                         "I do not press keys in terminals.")
            return Toolbox._keys_fail(
                plat.pick(f"I only press keys in Terminal and iTerm2, not in {name}.", other[0]),
                plat.pick("I only press keys in Terminal and iTerm2.", other[1]), untrusted=True)  # fmt: skip
        if chord.spec in keys.TERMINAL_KEYS_OPTIONAL:  # "yes" is the 1 key: name the switch, not the digit
            allow = "return,1" if chord.spec in ("return", "1") else chord.spec
            return Toolbox._keys_fail(f"{chord.spoken.capitalize()} is off in terminals, because it can approve a "
                                      f"prompt. To allow it: jarvis terminal-keys allow {allow}",
                                      f"Answer keys are off. Run: jarvis terminal-keys allow {allow}.")  # fmt: skip
        mine = sorted(keys.load_terminal_keys())
        extra = f", {', '.join(mine)}" if mine else ""
        return Toolbox._keys_fail(f"In a terminal I only press control c, escape{extra} and the tab and pane "
                                  f"shortcuts, not {chord.spoken}.",
                                  "Not in a terminal. Say control c, escape, or next tab.")

    @staticmethod
    def _user_lists_allow(app: tuple[str, str]) -> bool:
        from .screen import policy

        name, bid = policy._app_name(app[0]), policy.fold(app[1]).strip()
        extra = policy._env_list("JARVIS_SCREEN_DENY")
        if name in extra or bid in extra:
            return False
        if not policy._env_set("JARVIS_SCREEN_APPS"):
            return True
        return bool({name, bid} & policy._env_list("JARVIS_SCREEN_APPS"))

    def _keys_gate(self, chord: Any = None) -> tuple[tuple[str, str], ToolResult | None]:
        """The checks that apply to every key press, asked or confirmed: the same app deny-list as click (a terminal's
        own navigation shortcuts excepted, see keys.TERMINAL_NAV), then Accessibility, then secure input (a password
        field has focus: no keys go anywhere)."""
        from .screen import policy

        if plat.is_linux():
            self.screen  # noqa: B018  build it now: a stand-in (no AT-SPI) must switch every key press off, too
        if self._screen is not None and not hasattr(self._screen, "backend"):  # --no-screen stand-in: all off
            return ("", ""), self._keys_fail("Screen control is switched off.", "Screen control is off.")
        app = self._front()
        why = policy.app_refusal(*app)
        if why and not self._terminal_nav_ok(chord, app) and not self._terminal_key_ok(chord, app):
            if chord is not None and app[1].strip().lower() in _TERMINALS_LOWER \
                    and not policy._env_set("JARVIS_SCREEN_APPS"):
                return app, self._terminal_refusal(chord, app)  # say what does work in a terminal
            return app, self._keys_fail(clean(why) + ".", "Not in this app.", untrusted=True)  # the name is the OS's
        gate = getattr(self.screen, "require_trust", None)
        ask = gate(*app) if gate is not None else None
        if ask is not None:  # the user has not allowed this app yet: one spoken question, then it is remembered
            return app, self._keys_fail(ask.text, ask.spoken)
        if not self._trusted():
            return app, self._keys_fail(_access_help(), "I need Accessibility access to press keys.")
        if self._secure():
            return app, self._keys_fail("A password field has focus (secure input is on), so I won't press keys.",
                                        "A password field has focus, so I did nothing.")  # fmt: skip
        return app, None

    def _keys_deliver(self, chord: Any) -> ToolResult:
        now = self._clock()
        while self._key_times and now - self._key_times[0] >= 60.0:
            self._key_times.popleft()
        if len(self._key_times) >= KEYS_PER_MIN:
            return self._keys_fail(f"Too many key presses: the limit is {KEYS_PER_MIN} a minute.",
                                   "Too many key presses. Wait a minute.")  # fmt: skip
        try:
            self._sender()(chord)
        except Exception:  # noqa: BLE001  a failing Quartz must never crash the voice loop
            return self._keys_fail("I couldn't press the keys.", "I couldn't press the keys.")
        self._key_times.append(now)
        return ToolResult(True, f"Pressed {chord.spoken}.", spoken=f"Pressed {chord.spoken}.")

    def press_keys(self, chord: str, times: str = "") -> ToolResult:
        """Press a keyboard shortcut in the front app. Router-only. Allowlisted keys, the click deny-list, no keys in
        secure input; risky chords (quit, close window, delete, Return that could submit) need a spoken confirm.
        `times` (2..MAX_REPEAT): only a chord that needs no confirm, never Return and never a terminal key."""
        from .screen import keys

        c = keys.parse_chord(chord)
        if c is None:
            return self._keys_fail("I don't know that key combination.", "I don't know that key.")
        n = repeat_count(times)
        if n is None:
            return self._too_many()
        if n > 1:
            return self._press_many((c,), n, c.spoken)
        if self.dry_run:  # judged by the chord alone: a rehearsal reads no app and posts no event
            v = keys.assess(c)
            if v.kind == "refuse":
                return self._keys_fail(f"[dry-run] would refuse {c.spoken}: {v.reason}.", "I won't press that.")
            ask = " (would ask to confirm)" if v.kind == "confirm" else ""
            return ToolResult(True, f"[dry-run] press {c.spoken}{ask}")
        return self._press(c)

    _TERMINAL_KEY_WORDS = {"ctrl+c": "Interrupting (control c)", "escape": "Escape", "return": "Return"}

    def terminal_key(self, key: str, or_click: str = "") -> ToolResult:
        """A key for the program in the front terminal: ctrl+c ("interrupt"), escape, and, only if the user allowed
        them, return and 1-9 (answers to a prompt). Router-only: the model can neither see nor call this. Terminal.app
        and iTerm2 only; with another app in front, `or_click` is clicked instead ("press one" was always a click)."""
        from .screen import keys

        k = key.strip().lower()
        c = keys.terminal_chord(k)
        if c is None:
            return self._keys_fail("That is not a key I press in a terminal.", "I don't know that key.")
        if self.dry_run:
            return ToolResult(True, f"[dry-run] press {c.spoken} in the front terminal")
        name, bundle = self._front()
        if bundle.strip().lower() not in keys.TERMINAL_KEY_APPS:
            if or_click.strip():
                return self.click(or_click)
            what = self._TERMINAL_KEY_WORDS.get(k, f"Pressing {c.spoken}")
            if bundle.strip().lower() in _TERMINALS_LOWER:
                return self._keys_fail(f"{what} works in Terminal and iTerm2 only, not in {clean(name) or 'this app'}.",
                                       "Only in Terminal or iTerm2.", untrusted=True)  # fmt: skip
            return self._keys_fail(f"{what} works only when Terminal or iTerm2 is the front app.",
                                   "No terminal in front. Say next terminal first.")  # fmt: skip
        return self._press(c, expect=bundle)

    def _press(self, c: Any, expect: str = "") -> ToolResult:
        """The live part of press_keys. `expect`: the bundle id the caller chose this chord for (tab_nav); if another
        app is in front by the time the gate reads it, nothing is pressed."""
        from .screen import keys

        locked = getattr(self._screen, "locked", None)
        if locked is not None and locked():  # repeated wrong codes pause key questions too
            return self._keys_fail("Too many wrong codes, so key presses are paused for a moment.",
                                   "Too many wrong codes. Wait a moment.")  # fmt: skip
        app, failed = self._keys_gate(c)
        if failed is not None:
            return failed
        if expect and app[1].strip().lower() != expect.strip().lower():
            return self._keys_fail("Another app came to the front, so I pressed nothing.",
                                   "The app changed, so I did nothing.")  # fmt: skip
        if c.spec in keys.TERMINAL_KEYS_OPTIONAL and app[1].strip().lower() in keys.TERMINAL_KEY_APPS:
            why = self._focus_problem(self._typer if self._typer is not None else plat.make_typer())
            if why:  # e.g. a "close this window?" sheet: Return or a digit would answer IT, not the prompt you meant
                return self._keys_fail(f"I pressed nothing: {why}.", "Something else has focus, so I did nothing.")
        v = keys.assess(c, *app)
        if v.kind == "refuse":
            return self._keys_fail(f"I won't press {c.spoken}: {v.reason}.", "I won't press that.")
        if v.kind == "confirm":
            code = str(secrets.randbelow(9) + 1)
            self._key_pending = _KeyPending(c, code, app[1], self._clock() + KEY_PENDING_S)
            if self._screen is not None and getattr(self._screen, "pending", None) is not None:
                self._screen.pending = None  # one question at a time
            say = f"{self.wake}, confirm {code}" if self.wake else f"confirm {code}"
            return self._keys_fail(f"Press {c.spoken}? ({v.reason}). Say '{say}'.",
                                   f"Press {c.spoken}? Say {say}.")  # fmt: skip
        return self._keys_deliver(c)

    @staticmethod
    def _never_counted(c: Any, may_delete: bool = False) -> str | None:
        """Why this chord is never pressed several times, whatever app is in front (so a rehearsal can say it too)."""
        from .screen import keys

        if c.key == "return":
            return "I never press Return more than once"
        if (c.key in _NO_COUNT_KEYS and not may_delete) or c.spec in _NO_COUNT_SPECS:
            return f"I never repeat {c.spoken}: it deletes, presses a button or makes something new"
        if c.spec in keys.TERMINAL_KEYS_ALWAYS or c.spec in keys.TERMINAL_KEYS_OPTIONAL:
            return f"I never repeat {c.spoken}: it reaches the program in a terminal"
        return None

    @classmethod
    def _repeat_refusal(cls, c: Any, app: tuple[str, str], may_delete: bool = False) -> str | None:
        """Why this chord is not pressed several times in a row in this app; None when it may be."""
        from .screen import keys

        why = cls._never_counted(c, may_delete)
        if why:
            return why
        if keys.assess(c, *app).kind != "allow":
            return f"I only repeat keys that need no confirm, and {c.spoken} needs one here"
        return None

    def _press_many(self, chords: tuple[Any, ...], n: int, label: str, expect: str = "",
                    may_delete: bool = False) -> ToolResult:
        """Press `chords` in order, `n` times. Every chord must be one _repeat_refusal allows in the front app, judged
        before anything is pressed; each press then goes through _press (the gate, the per-minute cap) and stops the
        moment one fails or another app comes to the front."""
        if self.dry_run:  # judged by the chords alone: a rehearsal reads no app and posts no event
            for c in chords:
                why = self._never_counted(c, may_delete)
                if why:
                    return self._keys_fail(f"[dry-run] would refuse: {why}.", "I won't repeat that.")
            return ToolResult(True, f"[dry-run] press {label} {n} times")
        app = self._front()
        if expect and expect.strip().lower() != app[1].strip().lower():  # (the tab_nav / edit_text caller's app)
            return self._keys_fail("Another app came to the front, so I pressed nothing.",
                                   "The app changed, so I did nothing.")  # fmt: skip
        for c in chords:
            why = self._repeat_refusal(c, app, may_delete)
            if why:
                return self._keys_fail(f"{why}, so I pressed nothing.", "I won't repeat that.")
        done = 0
        for _ in range(n):
            for c in chords:
                res = self._press(c, expect=app[1])
                if not res.ok:
                    if done == 0:
                        return res
                    return self._keys_fail(f"Stopped after {done} of {n}: {res.text}", f"Stopped after {done}.",
                                           untrusted=res.untrusted)  # fmt: skip
            done += 1
        times = "" if n == 1 else f" {n} times"
        return ToolResult(True, f"Pressed {label}{times}.", spoken=f"Pressed {label}{times}.")

    def _read_focus_role(self) -> str | None:
        """AX role (and subrole) of the focused element; None when unknown, which counts as not a text field."""
        try:
            getter = self._focus_role
            if getter is None:
                from .typers import focused_element_role as getter
            return getter()
        except Exception:  # noqa: BLE001  unknown, never an error
            return None

    def edit_text(self, action: str, times: str = "1") -> ToolResult:
        """Move or select by word or line, or delete words, in the front app (EDIT_ACTIONS). Router-only. Refused in a
        terminal, where Option chords and Command-arrows would reach the shell. Deleting in a mail app asks first and
        is then never repeated."""
        from .screen import keys

        a = action.strip().lower()
        if a not in EDIT_ACTIONS:
            return self._keys_fail("I don't know that edit.", "I don't know that edit.")
        specs, may_repeat, label = EDIT_ACTIONS[a]
        n = repeat_count(times or "1")
        if n is None:
            return self._too_many()
        if n > 1 and not may_repeat:
            return self._keys_fail("That is done once, so I did nothing.", "Only once. I did nothing.")
        if self.dry_run:
            return ToolResult(True, f"[dry-run] {label.lower()} ({n}x)")
        name, bundle = self._front()
        if bundle.strip().lower() in _TERMINALS_LOWER:
            return self._keys_fail(f"Text editing keys are off in {clean(name) or 'terminals'}: they would reach the "
                                   "shell.", "Not in a terminal: these keys would reach the shell.",
                                   untrusted=True)  # fmt: skip
        if keys.app_kind(name, bundle) == "browser" and a in EDIT_IN_BROWSER:
            specs = EDIT_IN_BROWSER[a]
            if specs is None:
                return self._keys_fail("Not in a browser: Command-Left could go back a page.",
                                       "Not in a browser: it could go back a page.")  # fmt: skip
        chords = tuple(keys.parse_chord(s) for s in specs)
        if any(c is None for c in chords):  # every table entry parses (a test checked); never press something else
            return self._keys_fail("I don't know that key combination.", "I don't know that key.")
        if a in EDIT_DELETES and n > 1 and self._read_focus_role() not in _TEXT_ROLES:
            # In a list (the notes list, Finder) Option-Delete deletes the items, not words: by count only in text.
            return self._keys_fail("I won't delete more than once by count here.",
                                   "I won't delete more than once by count here.")  # fmt: skip
        if n == 1 and len(chords) == 1:
            res = self._press(chords[0], expect=bundle)
        else:
            res = self._press_many(chords, n, label.lower(), expect=bundle, may_delete=a in EDIT_DELETES)
        if res.ok:
            many = f" ({n} times)" if n > 1 else ""
            return ToolResult(True, f"{label}{many}.", spoken=f"{label}.")
        return res

    # --- "do that again" -------------------------------------------------------------------------------------------
    def remember(self, name: str, args: dict[str, Any], ok: bool, from_llm: bool = False) -> None:
        """Called by the Agent after every tool call. Keeps the call only if it was a router command that worked and
        that repeat_last may repeat; anything else (an open, a close, a model's step, a failure) forgets it, so
        "again" never reaches past the command you just gave."""
        if name == "repeat_last":
            return
        self._last = None
        if ok and not from_llm and self._repeatable(name, args):
            try:
                self._last = (name, dict(args), self._front()[1].strip().lower(), self._clock())
            except Exception:  # noqa: BLE001  no front app readable: nothing to anchor "again" to
                self._last = None

    @staticmethod
    def _repeatable(name: str, args: dict[str, Any]) -> bool:
        from .screen import keys

        if name not in REPEATABLE:
            return False
        if name == "tab_nav":
            return str(args.get("action", "")) in _TAB_REPEATABLE
        if name == "edit_text":
            a = str(args.get("action", ""))
            return a not in EDIT_DELETES and EDIT_ACTIONS.get(a, ((), False, ""))[1]
        if name == "press_keys":
            c = keys.parse_chord(str(args.get("chord", "")))
            return c is not None and c.key != "return" and c.spec not in keys.TERMINAL_KEYS_ALWAYS \
                and c.spec not in keys.TERMINAL_KEYS_OPTIONAL and c.key not in _NO_COUNT_KEYS \
                and c.spec not in _NO_COUNT_SPECS
        return True

    def repeat_last(self, times: str = "1") -> ToolResult:
        """"Do that again": the last router command once more (`times` over), if it is one of REPEATABLE. Router-only.
        A click goes through repeat_click (never a control that needs a confirm) and only once at a time. The repeated
        call is judged again from scratch: the app in front, the key policy, the per-minute cap."""
        n = repeat_count(times or "1")
        if n is None:
            return self._too_many()
        last = self._last
        if last is None or not self._repeatable(last[0], last[1]):
            self._last = None
            return ToolResult(False, "There is nothing I can safely repeat.", spoken="Nothing to repeat.")
        name, args, bundle, since = last
        try:
            here = self._front()[1].strip().lower()
        except Exception:  # noqa: BLE001
            here = ""
        if here != bundle or self._clock() - since > AGAIN_S:  # another app, or too long ago: forgotten for good
            self._last = None
            return ToolResult(False, "That was too long ago, or in another app, so I repeated nothing.",
                              spoken="Nothing to repeat.")  # fmt: skip
        if name in ("click", "repeat_click"):
            if n > 1:
                return ToolResult(False, "I repeat a click one at a time, so I did nothing.",
                                  spoken="One click at a time.")  # fmt: skip
            return self.repeat_click()
        total = n * (repeat_count(str(args.get("times", ""))) or 1)
        if total > MAX_REPEAT:
            return self._too_many()
        call = {**args, "times": str(total)}
        return self.tools[name].fn(**call)

    def _answer_keys(self, p: _KeyPending, text: str) -> ToolResult | None:
        from .screen.controller import _CANCEL, _CONFIRM_CODE, code_form

        if self._clock() > p.expires:
            return None
        locked = getattr(self._screen, "locked", None)
        if locked is not None and locked():  # the lock also kills a key question that was open when it engaged
            return self._keys_fail("Too many wrong codes, so key presses are paused for a moment.",
                                   "Too many wrong codes. Wait a moment.")  # fmt: skip
        t = code_form(" ".join(re.sub(r"[^a-z0-9 ]+", " ", text.lower()).split()))
        if t in _CANCEL:
            return ToolResult(True, "Cancelled.", spoken="Cancelled.")
        m = _CONFIRM_CODE.match(t)
        if m is None:
            return None  # not an answer: a new command, and the question is already dropped
        if m.group(1) != p.code:  # a bare or wrong "confirm" cancels, and the code is never repeated
            note = getattr(self._screen, "_note_wrong_code", None)
            if note is not None:  # the same lockout as for click codes
                note()
            return self._keys_fail("Cancelled: wrong code.", "Cancelled: wrong code.")
        app, failed = self._keys_gate(p.chord)  # everything is checked again: the app or the focus may have changed
        if failed is not None:
            return failed
        if app[1] != p.bundle:
            return self._keys_fail("Another app is in front, so I dropped the question.",
                                   "The app changed, so I did nothing.")  # fmt: skip
        return self._keys_deliver(p.chord)

    @property
    def has_pending(self) -> bool:
        return self._key_pending is not None or (self._screen is not None and self._screen.pending is not None)

    def would_answer(self, text: str) -> bool:
        """Is this a reply to a pending click question? Only then is it handled locally without the model."""
        from .screen.controller import is_answer_shape

        return self.has_pending and is_answer_shape(text)

    def answer_pending(self, text: str) -> ToolResult | None:
        """A reply to a click or key question ("confirm", "two", "cancel"), or None if nothing is pending or it is not
        one."""
        kp, self._key_pending = self._key_pending, None  # any reply, answer or not, closes a key question
        if kp is not None:
            self._last = None  # a confirmed action is never what "again" repeats
            return self._answer_keys(kp, text)
        if self._screen is None or self._screen.pending is None:
            return None
        self._last = None
        r = self._screen.answer(text)
        return None if r is None else self._screen_result(r)

    # --- windows: list, focus and arrange (several terminals across several screens) ---------------------------
    def _win_backend(self) -> Any:
        if self._windows is None:
            self._windows = plat.make_window_backend()
        return self._windows

    @staticmethod
    def _win_target(app: str) -> tuple[set[str] | None, str | None, str] | None:
        """(bundle ids, app name, plural noun for messages); (None, None, ...) is the front app. None: bad name."""
        a = app.strip()
        if a.lower() in ("terminal", "terminals"):
            return set(TERMINALS), None, "terminal windows"
        if not a:
            return None, None, "windows"
        if not _APP_NAME.fullmatch(a):
            return None
        return None, a, f"{clean(a)} windows"

    def _win_set(self, app: str) -> tuple[list[Win], list[Rect], str] | ToolResult:
        target = self._win_target(app)
        if target is None:
            return ToolResult(False, "that is not an app name I can use")
        if self.dry_run:
            return ToolResult(True, f"[dry-run] windows of {app or 'the front app'}")
        be = self._win_backend()
        if not be.trusted():
            return self._no_windows(be, "move windows")
        bundles, name, noun = target
        screens = be.screens()
        wins = order_windows(be.windows(bundles, name), screens)[:MAX_WINDOWS]
        return wins, screens, noun

    @staticmethod
    def _none_open(noun: str) -> ToolResult:
        """No windows matched. On Wayland that usually means they are native Wayland windows, which the X tools cannot
        see, so say that instead of claiming nothing is open."""
        if plat.current().is_wayland:
            return ToolResult(False, f"I can't see any {noun} here: on this Wayland desktop only X (XWayland) windows "
                              "can be listed, and native Wayland windows are invisible to me",
                              spoken=f"I can't see any {noun} on this Wayland desktop.")
        return ToolResult(False, f"no {noun} are open on this desktop", spoken=f"No {noun} are open.")

    @staticmethod
    def _no_windows(be: Any, what: str) -> ToolResult:
        """The window backend is not usable. macOS: Accessibility (the original text). Elsewhere the cause is named: the
        tools are missing, there is no X display, or this is Wayland, where native windows are out of reach."""
        if plat.is_macos():
            return ToolResult(False, f"I need Accessibility access to {what}. " + _access_help(),
                              spoken="I need Accessibility access to do that.")
        return Toolbox._x_refusal(getattr(be, "blocker", None), f"I cannot {what}")

    @staticmethod
    def _x_refusal(blocker: Callable[[], tuple[str, str, str]] | None, lead: str) -> ToolResult:
        code, why, hint = blocker() if blocker is not None else ("ok", "", "")
        if code == "ok":
            why = "the window manager did not answer"
        return ToolResult(False, f"{lead} here: {why}" + (f". Fix: {hint}" if hint else "") + ".",
                          spoken="I can't reach the windows here.")

    # --- desktops (macOS Spaces) -------------------------------------------------------------------------------
    def _desk(self) -> Desktops | None:
        if self._desktops is None and self._desktops_auto:
            self._desktops = plat.make_desktop_controller(self._sleep)
        return self._desktops

    def _desk_ready(self) -> tuple[Desktops | None, ToolResult | None]:
        """The controller, or the reason there is none. Switching posts key events, which needs Accessibility."""
        ctl = self._desk()
        if ctl is None:
            return None, ToolResult(False, "desktop control is not available here", spoken="I cannot do that here.")
        if plat.is_linux():  # wmctrl switches desktops: no input control is involved, so none is asked for
            lay = ctl.layout()
            if lay is None or not lay.spaces:
                return None, self._x_refusal(getattr(getattr(ctl, "be", None), "blocker", None),
                                             "I cannot read the desktops")
            return ctl, None
        if not self._trusted():
            return None, ToolResult(False, "I need Accessibility access to switch desktops. " + _access_help(),
                                    spoken="I need Accessibility access to do that.")
        return ctl, None

    @staticmethod
    def _desk_result(r: Any) -> ToolResult:
        return ToolResult(r.ok, r.text, spoken=r.spoken)

    def goto_desktop(self, which: str = "next") -> ToolResult:
        """Switch to a desktop: its number, next, previous, first or last. Control+Arrow, checked after every step."""
        w = which.strip().lower()
        if w not in ("next", "previous", "first", "last") and not re.fullmatch(r"[0-9]{1,2}", w):
            return ToolResult(False, "which must be a number, next, previous, first or last")
        if self.dry_run:
            return ToolResult(True, f"[dry-run] go to desktop {w}")
        ctl, bad = self._desk_ready()
        return bad if bad is not None else self._desk_result(ctl.goto(w))  # type: ignore[union-attr]

    def list_desktops(self) -> ToolResult:
        if self.dry_run:
            return ToolResult(True, "[dry-run] list desktops")
        ctl, bad = self._desk_ready()
        return bad if bad is not None else self._desk_result(ctl.describe())  # type: ignore[union-attr]

    def add_desktop(self) -> ToolResult:
        """Add a desktop (Mission Control's + button), then check that there is one more."""
        if self.dry_run:
            return ToolResult(True, "[dry-run] add a desktop")
        ctl, bad = self._desk_ready()
        return bad if bad is not None else self._desk_result(ctl.add())  # type: ignore[union-attr]

    def spread_to_desktops(self, app: str = "terminals") -> ToolResult:
        """Give each window of the app its own desktop: the first stays, the others each get a new desktop."""
        got = self._win_set(app)
        if isinstance(got, ToolResult):
            return got
        if self.dry_run:
            return ToolResult(True, f"[dry-run] spread {app or 'the front app'} over desktops")
        ctl, bad = self._desk_ready()
        if bad is not None:
            return bad
        wins, _, noun = got
        if not wins:
            return self._none_open(noun)
        return self._desk_result(ctl.spread(wins))  # type: ignore[union-attr]

    def move_to_desktop(self, which: str = "next") -> ToolResult:
        """Move the front window to a desktop (number, next, previous, first, last) and follow it there."""
        w = which.strip().lower()
        if w not in ("next", "previous", "first", "last") and not re.fullmatch(r"[0-9]{1,2}", w):
            return ToolResult(False, "which must be a number, next, previous, first or last")
        if self.dry_run:
            return ToolResult(True, f"[dry-run] move the front window to desktop {w}")
        ctl, bad = self._desk_ready()
        if bad is not None:
            return bad
        be = self._win_backend()
        if not be.trusted():
            return self._no_windows(be, "move windows")
        wins = be.windows(None, None)
        win = next((x for x in wins if x.focused and not x.minimized), None)  # never a guess: only the focused window
        lay = ctl.layout()  # type: ignore[union-attr]
        if lay is None:
            return ToolResult(False, f"I cannot read the desktops on {plat.where()}",
                              spoken="I cannot read the desktops.")
        if win is None:
            return ToolResult(False, "there is no focused window to move", spoken="There is no window to move.")
        number = {"next": lay.index + 1, "previous": lay.index - 1, "first": 1, "last": lay.count}.get(w)
        number = int(w) if number is None else number
        return self._desk_result(ctl.move_window(win, number))  # type: ignore[union-attr]

    def _windows_elsewhere(self, app: str) -> list[tuple[int, Win]]:
        """(desktop number, window) for the app's windows on OTHER desktops; empty when desktops are not available."""
        target = self._win_target(app)
        ctl = self._desk()
        if target is None or ctl is None or self.dry_run:
            return []
        bundles, name, _ = target
        if bundles is None and name is None:  # "the front app": other desktops hold other apps' windows, not its own
            return []
        return ctl.elsewhere(bundles, name)

    def _global_windows(self, app: str, here: list[Win], screens: list[Rect]) -> list[tuple[int, Win, bool]]:
        """Every window of the app on every desktop: (desktop number, window, is on this desktop), in desktop order,
        then reading order. `here` is already in reading order."""
        ctl = self._desk()
        others = self._windows_elsewhere(app)
        lay = ctl.layout() if ctl is not None and others else None
        if not others or lay is None:
            return [(lay.index if lay else 1, w, True) for w in here]
        by_desk: dict[int, list[Win]] = {lay.index: [w for w in here if not w.minimized]}  # CG cannot see minimised
        for d, w in others:
            by_desk.setdefault(d, []).append(w)
        out: list[tuple[int, Win, bool]] = []
        for d in sorted(by_desk):
            ordered = by_desk[d] if d == lay.index else order_windows(by_desk[d], screens)
            out.extend((d, w, d == lay.index) for w in ordered)
        return out[:MAX_WINDOWS]

    def list_windows(self, app: str = "") -> ToolResult:
        """List the windows of an app ("terminals" = every terminal app; empty = the front app), numbered in reading
        order, desktop by desktop. Titles come from other programs: printed, never spoken."""
        got = self._win_set(app)
        if isinstance(got, ToolResult):
            return got
        wins, screens, noun = got
        entries = self._global_windows(app, wins, screens)
        multi = len({d for d, _, _ in entries}) > 1
        if not entries:
            return self._none_open(noun)
        lines = []
        for i, (d, w, here) in enumerate(entries, 1):
            where = f"desktop {d}" if multi else f"screen {screen_index(w.rect, screens) + 1}"
            if multi and here:
                where += f", screen {screen_index(w.rect, screens) + 1}"
            lines.append(f"{i}: {clean(w.app)} - {w.title or '(untitled)'} [{where}]" + (" *" if w.focused else ""))
        if multi:
            spoken = f"{len(entries)} {noun} on {len({d for d, _, _ in entries})} desktops."
        else:
            spoken = f"{len(entries)} {noun} on {len(screens)} screen{'s' if len(screens) != 1 else ''}."
        return ToolResult(True, "\n".join(lines), untrusted=True, spoken=spoken, listing=True)

    @staticmethod
    def _pick(which: str, n: int, cur: int, noun: str) -> int | ToolResult:
        """Index of the window to focus: next, previous, first, last, or a 1-based number. Or the reason it is bad."""
        if which == "next":
            return (cur + 1) % n
        if which == "previous":
            return (cur - 1) % n if cur >= 0 else n - 1
        if which == "first":
            return 0
        if which == "last":
            return n - 1
        idx = int(which) - 1
        if not 0 <= idx < n:
            return ToolResult(False, f"there {'is' if n == 1 else 'are'} only {n} {noun[:-1] if n == 1 else noun}",
                              spoken=f"There {'is' if n == 1 else 'are'} only {n}.")
        return idx

    @staticmethod
    def _by_title(needle: str, entries: list[tuple[int, Win, bool]], noun: str) -> int | ToolResult:
        """The one window whose title (or app name) holds every spoken word ("codex", "claude code"), or why not. Only
        a single match counts; several are listed by number so you can say which. Titles are printed, never spoken."""
        words = [x for x in re.sub(r"[^a-z0-9.+-]+", " ", needle.lower()).split() if x]
        if not words:
            return ToolResult(False, "say part of the window's title", spoken="Say part of the title.")
        hay = [re.sub(r"\s+", " ", f"{w.title} {w.app}".lower()) for _, w, _ in entries]
        hits = [i for i, h in enumerate(hay)  # whole words: "code" is not "codex"
                if all(re.search(rf"(?<![a-z0-9]){re.escape(x)}(?![a-z0-9])", h) for x in words)]
        said = clean(" ".join(words))[:40]
        if len(hits) == 1:
            return hits[0]
        if not hits:
            return ToolResult(False, f"no {noun[:-1] if noun.endswith('s') else noun} has '{said}' in its title "
                                     f"(say 'list terminals' to see them)",
                              spoken="No window matches that. Say list terminals.")
        nums = ", ".join(str(i + 1) for i in hits[:-1]) + f" and {hits[-1] + 1}"
        word = "terminal" if "terminal" in noun else "window"  # a bare "two" is not a command: "terminal two" is
        return ToolResult(False, f"{len(hits)} {noun} match '{said}': numbers {nums}; say '{word} <number>'",
                          spoken=f"{len(hits)} match. Say {word}, then the number.")

    def focus_window(self, app: str = "", which: str = "next", title: str = "") -> ToolResult:
        """Bring one window to the front: next, previous, first, last, its number in reading order, or the one window
        whose title holds `title`. With the app's windows on several desktops the numbering runs desktop by desktop,
        and a window on another desktop is reached by switching there first."""
        return self._focus_window(app, which, title)

    def _focus_window(self, app: str, which: str, title: str, only: frozenset[str] | None = None) -> ToolResult:
        """focus_window; `only`: consider just the windows of these bundle ids (the title fallback of focus_session)."""
        w = which.strip().lower()
        if w not in ("next", "previous", "first", "last") and not re.fullmatch(r"[0-9]{1,2}", w):
            return ToolResult(False, "which must be next, previous, first, last or a number")
        if len(title) > 60:
            return ToolResult(False, "that title is too long")
        got = self._win_set(app)
        if isinstance(got, ToolResult):
            return got
        wins, screens, noun = got
        entries = self._global_windows(app, wins, screens)
        if only is not None:
            entries = [e for e in entries if e[1].bundle in only]
        if not entries:
            return self._none_open(noun)
        n = len(entries)
        cur = next((i for i, (_, x, here) in enumerate(entries) if here and x.focused), -1)
        idx = self._by_title(title, entries, noun) if title.strip() else self._pick(w, n, cur, noun)
        if isinstance(idx, ToolResult):
            return idx
        desk, target, here = entries[idx]
        multi = len({d for d, _, _ in entries}) > 1
        if not here:  # another desktop: go there, then take that desktop's windows as Accessibility now sees them
            ctl = self._desk()
            r = ctl.go_to(desk) if ctl is not None else None
            if r is None or not r.ok:
                return ToolResult(False, r.text if r else "desktop control is not available here",
                                  spoken=(r.spoken if r else "I cannot do that here."))
            arrived = self._win_set(app)
            there = [x for x in arrived[0] if not x.minimized and (only is None or x.bundle in only)] \
                if not isinstance(arrived, ToolResult) else []
            if not there:
                return ToolResult(False, f"no {noun} showed up on desktop {desk}", spoken="I could not find it there.")
            if title.strip():  # by title: find it again by its title there, never by position (the order can differ)
                again = self._by_title(title, [(desk, x, True) for x in there], noun)
                if isinstance(again, ToolResult):
                    return ToolResult(False, f"that window was not where I expected on desktop {desk}, so I focused "
                                             "nothing", spoken="I could not find it there.")  # fmt: skip
                target = there[again]
            else:
                local = sum(1 for d, _, _ in entries[:idx] if d == desk)  # its place among that desktop's windows
                target = there[min(local, len(there) - 1)]
        be = self._win_backend()
        if not be.focus(target):
            return ToolResult(False, "I could not bring that window to the front", spoken="I could not do that.")
        for _ in range(12):  # the app needs a moment to become frontmost; typing right after must land in it
            if be.front_bundle() == target.bundle:
                break
            self._sleep(0.05)
        else:
            return ToolResult(False, "that window did not come to the front",
                              spoken="That window did not come forward.")
        on = f" (desktop {desk})" if multi else ""
        return ToolResult(True, f"window {idx + 1} of {n}: {clean(target.app)}{on}", spoken=f"Window {idx + 1} of {n}.")

    # --- terminal sessions: which Terminal/iTerm2 tab runs claude or codex (sessions.py) ------------------------------
    def _sess(self) -> Any:
        if self._sessions is None:
            from .sessions import SessionProbe

            self._sessions = SessionProbe(None if self.run is default_runner else self.run, clock=self._clock)
        return self._sessions

    def _wid_of(self, w: Win) -> int | None:
        ctl = self._desk()
        if ctl is not None:
            return ctl.wid_of(w)
        return w.handle if isinstance(w.handle, int) else None

    @staticmethod
    def _session_order(s: Any) -> tuple:
        from .sessions import session_order

        return session_order(s)  # stable: the AppleScript order follows the window stack

    def terminal_sessions(self, kind: str = "") -> ToolResult:
        """List the Terminal and iTerm2 tabs and what runs in each (claude, codex, a shell, another program).
        Router-only, read-only. Printed in full; the spoken line is built from counts and fixed words only."""
        from .sessions import AGENTS, KIND_WORDS

        k = kind.strip().lower()
        if k and k not in AGENTS:
            return ToolResult(False, "kind must be claude or codex")
        if self.dry_run:
            return ToolResult(True, f"[dry-run] list the {k or 'terminal'} sessions")
        probe = self._sess().sessions()
        if probe.errors and not probe.sessions:
            e = probe.errors[0]
            return ToolResult(False, f"I could not read the terminals: {e.text}", spoken=e.spoken)
        rows = sorted((s for s in probe.sessions if not k or s.kind == k), key=self._session_order)
        not_read = "".join(f"; not read: {e.text}" for e in probe.errors)
        if not rows:
            what = f"{KIND_WORDS[k]} terminal" if k else "Terminal or iTerm2 tab"
            spoken = probe.errors[0].spoken if probe.errors else \
                f"No {KIND_WORDS[k]} terminal found. Say list terminals." if k else "No terminal tabs found."
            return ToolResult(False, f"no {what} found{not_read}", spoken=spoken)
        ctl = self._desk()
        lines = []
        for i, s in enumerate(rows, 1):
            d = ctl.desktop_of_wid(s.window_id) if ctl is not None else None
            label = f", jarvis '{clean(s.label)}'" if s.label else ""
            lines.append(f"{i}: {s.app} window {s.window_id} tab {s.tab_index} {s.tty}: {KIND_WORDS[s.kind]}{label}"
                         + (f" [desktop {d}]" if d else ""))
        if not_read:
            lines.append(not_read.lstrip("; "))
        n = len(rows)
        if k:
            spoken = f"{KIND_WORDS[k]} is in {n} terminal{'s' if n != 1 else ''}."
        else:
            counts = [f"{c} {KIND_WORDS[x]}" for x in AGENTS if (c := sum(s.kind == x for s in rows))]
            spoken = f"{n} terminal tab{'s' if n != 1 else ''}" + (f": {', '.join(counts)}." if counts else ".")
        return ToolResult(True, "\n".join(lines), spoken=spoken, listing=True)

    def focus_session(self, kind: str, which: str = "") -> ToolResult:
        """Bring the Terminal/iTerm2 tab that runs claude or codex to the front: the one, or with several the next one
        after the tab in front ("next claude"), or "the other" of exactly two. "here" (for "type into the codex
        terminal"): the tab in front if it runs that program, else the only one, else refused. Router-only; it only
        selects and focuses (nothing is typed). A window on another desktop is reached by switching there first. Only
        when the terminals cannot be read (no Automation permission, no answer) is the old title match used instead,
        and said so. Afterwards `focused_session` is the tab brought forward by process (None otherwise) and
        `focused_by_title` says whether the title match was used."""
        from .sessions import AGENTS, APPS, KIND_WORDS

        self.focused_session, self.focused_by_title, self.title_bundles = None, False, frozenset()
        k, w = kind.strip().lower(), which.strip().lower()
        if k not in AGENTS:
            return ToolResult(False, "kind must be claude or codex")
        if w not in ("", "next", "previous", "other", "here"):
            return ToolResult(False, "which must be next, previous, other or here")
        if self.dry_run:
            return ToolResult(True, f"[dry-run] focus the {k} terminal")
        deadline = self._clock() + SESSION_DEADLINE_S  # the whole command, however slowly the terminals answer
        probe = self._sess().sessions(until=deadline)
        name = KIND_WORDS[k]
        matches = sorted((s for s in probe.sessions if s.kind == k), key=self._session_order)
        if not matches and probe.errors:  # the lookup failed (for one app or both): the title match, said as such
            if self._clock() > deadline:
                return self._too_slow()
            unread = frozenset(e.bundle for e in probe.errors)  # "": the processes could not be read, so no app was
            unread = frozenset(APPS) if "" in unread else unread
            r = self._session_by_title(k, probe.errors[0], unread)
            self.focused_by_title, self.title_bundles = r.ok, (unread if r.ok else frozenset())
            return r
        if not matches:
            return ToolResult(False, f"no {name} terminal found in Terminal or iTerm2 (say 'list terminals' to see the "
                                     "windows)", spoken=f"No {name} terminal found. Say list terminals.")
        if self._clock() > deadline:
            return self._too_slow()
        n = len(matches)
        front = -1
        if n > 1:
            fb = self._frontmost() or ""
            ftty = self._sess().front_tty(fb) if fb in APPS else None
            front = next((i for i, s in enumerate(matches) if ftty and s.bundle == fb and s.tty == ftty), -1)
        if w == "other":
            if n != 2:
                return ToolResult(False, f"'the other {k}' needs exactly two {name} terminals; there are {n}",
                                  spoken=f"There are {n} {name} terminals. Say next {k}.")
            if front < 0:
                return ToolResult(False, f"neither {name} terminal is in front, so 'the other' means nothing",
                                  spoken=f"Neither is in front. Say next {k}.")
            idx = 1 - front
        elif w == "here":
            if front < 0 and n > 1:
                return ToolResult(False, f"there are {n} {name} terminals and none is in front",
                                  spoken=f"There are {n} {name} terminals. Say next {k} first.")
            idx = max(front, 0)
        elif w == "previous":
            idx = (front - 1) % n if front >= 0 else n - 1
        else:
            idx = (front + 1) % n if front >= 0 else 0
        failed, desk = self._bring_session(matches[idx], deadline)
        if failed is not None:
            return failed
        s = matches[idx]
        self.focused_session = s
        on = f" (desktop {desk})" if desk else ""
        return ToolResult(True, f"{name} terminal {idx + 1} of {n}: {s.app} window {s.window_id} tab {s.tab_index}{on}",
                          spoken=f"{name} terminal {idx + 1} of {n}." if n > 1 else f"{name} terminal.")

    def focus_waiting(self) -> ToolResult:
        """"go to the waiting one": bring the newest terminal an agent alert came from to the front. Router-only, wake
        word required. It re-checks that claude/codex still runs in front on that tty, then only selects and focuses
        the tab (the same path as focus_session). It never presses a key and never answers the agent's question."""
        from .alerts import NAMES

        board = self.alerts
        if board is None:
            return ToolResult(False, "agent alerts are off in this session (--no-alerts or JARVIS_ALERTS=off)",
                              spoken="Alerts are off.")
        w = board.newest()
        if w is None:
            return ToolResult(False, "no terminal is waiting for you", spoken="Nothing is waiting.")
        if self.dry_run:
            return ToolResult(True, f"[dry-run] focus the waiting {w.src} terminal")
        if w.tty is None:
            board.resolve(None, w.src)
            return ToolResult(False, "that alert did not say which terminal it came from",
                              spoken="I can't tell which window it is.")
        deadline = self._clock() + SESSION_DEADLINE_S
        probe = self._sess().sessions(until=deadline)
        s = next((x for x in probe.sessions if x.tty == w.tty and x.kind == w.src), None)
        if s is None:
            if probe.errors and not probe.sessions:
                e = probe.errors[0]
                return ToolResult(False, f"I could not read the terminals: {e.text}", spoken=e.spoken)
            board.resolve(w.tty)
            return ToolResult(False, f"{w.tty} no longer runs {w.src} in front, so I focused nothing",
                              spoken="That terminal is not waiting any more.")
        if self._clock() > deadline:
            return self._too_slow()
        failed, desk = self._bring_session(s, deadline)
        if failed is not None:
            return failed
        board.resolve(w.tty)
        on = f" (desktop {desk})" if desk else ""
        return ToolResult(True, f"the waiting {NAMES[w.src]} terminal: {s.app} window {s.window_id} tab {s.tab_index}"
                                f"{on}", spoken=f"{NAMES[w.src]} terminal.")  # fmt: skip

    def list_waiting(self) -> ToolResult:
        """"what's waiting": the terminals agent alerts came from that you have not looked at. Read-only."""
        from .alerts import NAMES, VERBS

        board = self.alerts
        if board is None:
            return ToolResult(False, "agent alerts are off in this session", spoken="Alerts are off.")
        items = board.entries()
        if not items:
            return ToolResult(True, "nothing is waiting", spoken="Nothing is waiting.")
        lines = [f"{f'Terminal {w.n}' if w.n else 'A terminal'}: {NAMES[w.src]} {VERBS[w.kind]} "
                 f"({w.tty or 'terminal unknown'}{', ' + w.proj if w.proj else ''})" for w in reversed(items)]
        n = len(items)
        spoken = "1 terminal is waiting." if n == 1 else f"{n} terminals are waiting."
        return ToolResult(True, "\n".join(lines), spoken=spoken, listing=True)

    @staticmethod
    def tell_text(raw: str) -> str:
        """What "tell claude <text>" may type: every kind of whitespace (newlines, tabs, Unicode line separators) is one
        space, control and invisible format characters (bidi overrides, zero-width) are dropped, at most
        MAX_TELL_CHARS. Ordinary punctuation stays as said; no shell rewrites ("dash" stays the word)."""
        from .sessions import MAX_TELL_CHARS

        t = " ".join(clean(" ".join(str(raw).split())).split())
        return t[:MAX_TELL_CHARS].rstrip()

    def tell_agent(self, kind: str, text: str, typer: Any = None) -> ToolResult:
        """"jarvis, tell claude <text>": type the text ONCE into the Terminal/iTerm2 session running claude (or codex)
        and press nothing. Router-only and hidden from the model; handsfree calls it, after the wake word only.

        The session is chosen by process only (sessions.py), never by a window title: the tab in front if it runs that
        agent, else the only one of that kind, else refused. Refused too while an alert says that agent is waiting on
        a permission prompt (typed letters could answer it). Immediately before typing, the front app must be that
        terminal and its front tab must still run that agent on that tty."""
        from .sessions import AGENTS, ANSWER_LIKE_SPOKEN, APPS, KIND_WORDS, TELL_MIN_WORDS, answer_like

        k = kind.strip().lower()
        if k not in AGENTS:
            return ToolResult(False, "kind must be claude or codex")
        name = KIND_WORDS[k]
        body = self.tell_text(text)
        if len(re.findall(r"\w+", body)) < TELL_MIN_WORDS:
            return ToolResult(False, f"say at least {TELL_MIN_WORDS} words after 'tell {k}'",
                              spoken=f"Say tell {k}, then what to type.")
        if answer_like(body):  # "yes ...", "2 ...", "/clear", "! rm": could answer a menu or run a command
            return ToolResult(False, "that starts like an answer to a prompt or a command, so I typed nothing",
                              spoken=ANSWER_LIKE_SPOKEN)
        if self.dry_run:
            return ToolResult(True, f"[dry-run] type {len(body)} characters into the {name} terminal (no Return)")
        if not self._trusted():  # the same checks as a typed `run` command, before anything moves
            return ToolResult(False, _access_help(), spoken="I need Accessibility access to type.")
        if self._secure():
            return ToolResult(False, "a password field has focus (secure input is on), so I typed nothing",
                              spoken="A password field has focus, so I did nothing.")
        typer = typer if typer is not None else (self._typer if self._typer is not None else plat.make_typer())
        problem = typer.ready()
        if problem:
            return ToolResult(False, problem, spoken="I cannot type right now.")
        deadline = self._clock() + SESSION_DEADLINE_S
        probe = self._sess().sessions(until=deadline)
        matches = sorted((s for s in probe.sessions if s.kind == k), key=self._session_order)
        if not matches:  # never the title match: a title is whatever a program wrote there
            if probe.errors:
                e = probe.errors[0]
                return ToolResult(False, f"I could not read the terminals, so I typed nothing: {e.text}",
                                  spoken=e.spoken)
            return ToolResult(False, f"no {name} terminal found in Terminal or iTerm2, so I typed nothing",
                              spoken=f"No {name} terminal found. Say list terminals.")
        fb = self._frontmost() or ""
        ftty = self._sess().front_tty(fb) if fb in APPS else None
        target = next((s for s in matches if ftty and s.bundle == fb and s.tty == ftty), None)
        if target is None:
            if len(matches) != 1:
                return ToolResult(False, f"there are {len(matches)} {name} terminals and none is in front, so I typed "
                                         "nothing", spoken=f"There are {len(matches)} {name} terminals. Say next {k} "
                                                           "first.")  # fmt: skip
            target = matches[0]
        board = self.alerts  # the guard record: focusing the tab or looking at it does not clear it
        pending = getattr(board, "permission_pending", None)
        if pending is not None and pending(k, target.tty):
            return ToolResult(False, f"{name} may be at a permission prompt there (an alert said so and nothing since "
                                     "says it was answered), so I typed nothing",
                              spoken="It may be at a permission prompt. Answer it first.")
        if self._clock() > deadline:
            return self._too_slow()
        if not (fb == target.bundle and ftty == target.tty):
            failed, _desk = self._bring_session(target, deadline)
            if failed is not None:
                return failed
        why = self._focus_problem(typer)
        if why:
            return ToolResult(False, f"{why}, so I typed nothing", spoken="I did not type, something else has focus.")
        front = self._frontmost()  # the last look, right before the keys go out
        shell = self._sess().front_shell(front) if front in TERMINALS and front == target.bundle else None
        if shell is None or shell.kind != k or shell.tty != target.tty:
            return ToolResult(False, f"the front terminal is not that {name} session any more, so I typed nothing",
                              spoken="The front terminal changed, so I typed nothing.")
        typer.type_text(body)  # once; no key is pressed, ever: you read it and press Return yourself
        return ToolResult(True, f"typed {len(body)} characters into the {name} terminal ({target.app} {target.tty}); "
                                "press Return yourself", spoken=f"Typed into {name}. Press Return yourself.")

    def _session_by_title(self, k: str, err: Any, unread: frozenset[str]) -> ToolResult:
        """The title match, only among the windows of the apps whose tabs could not be read: a window title is whatever
        a program wrote there, so the windows of an app that WAS read (and runs no such program) never count."""
        r = self._focus_window("terminals", "next", k, only=unread)
        if r.ok:
            return ToolResult(True, f"{err.text}; I matched by title instead: {r.text}",
                              spoken=f"I matched by title. {r.spoken}".strip())
        spoken = err.spoken if err.code == "denied" else r.spoken  # the permission is the thing to fix first
        return ToolResult(False, f"{err.text}; by title: {r.text}", untrusted=r.untrusted, spoken=spoken)

    @staticmethod
    def _too_slow() -> ToolResult:
        return ToolResult(False, f"the terminals took longer than {SESSION_DEADLINE_S:.0f} s to answer, so I stopped",
                          spoken="The terminals were too slow. Say it again.")

    def _bring_session(self, s: Any, deadline: float) -> tuple[ToolResult | None, int | None]:
        """Its desktop first (when elsewhere), then select the tab, then focus its window through Accessibility, then
        check the front app AND the front tab's tty. (None, desktop number) when it is in front. If anything fails
        after switching desktop, you are put back on the desktop you started from."""
        ctl = self._desk()
        desk = ctl.desktop_of_wid(s.window_id) if ctl is not None else None
        lay = ctl.layout() if ctl is not None and desk else None
        home = 0
        if desk and lay is not None and desk != lay.index:
            if not self._trusted():
                return ToolResult(False, "I need Accessibility access to switch desktops. " + _access_help(),
                                  spoken="I need Accessibility access to do that."), None
            if self._clock() > deadline:
                return self._too_slow(), None
            r = ctl.go_to(desk)  # type: ignore[union-attr]
            if not r.ok:  # never focus something on the wrong desktop
                return ToolResult(False, r.text, spoken=r.spoken), None
            home = lay.index
        failed = self._select_and_focus(s, deadline)
        if failed is not None and home and ctl is not None:
            back = ctl.go_to(home)  # do not leave you stranded on the other desktop
            if not back.ok:
                failed = ToolResult(False, f"{failed.text}; and I could not go back to desktop {home}",
                                    spoken=f"{failed.spoken} Say desktop {home}.")
        return failed, (desk if failed is None else None)

    def _select_and_focus(self, s: Any, deadline: float) -> ToolResult | None:
        cannot = ToolResult(False, "I could not bring that terminal to the front",
                            spoken="I could not bring it forward.")
        probe = self._sess()
        if self._clock() > deadline:
            return self._too_slow()
        got = probe.select(s)
        if got == "gone":  # closed or moved since the list: look once more by its key
            if self._clock() > deadline:
                return self._too_slow()
            again = next((x for x in probe.sessions(until=deadline).sessions
                          if x.bundle == s.bundle and x.key == s.key), None)
            got = probe.select(again) if again is not None and self._clock() <= deadline else "gone"
        if got != "ok":
            return ToolResult(False, "that terminal tab is gone or could not be selected",
                              spoken="That terminal is gone. Say list terminals.")
        if self._clock() > deadline:
            return self._too_slow()
        be = self._win_backend()
        if not be.trusted():
            return self._no_windows(be, "bring a window forward")
        win = next((x for x in be.windows({s.bundle}, None) if self._wid_of(x) == s.window_id), None)
        if win is None or not be.focus(win):
            return cannot
        for _ in range(12):
            if be.front_bundle() == s.bundle:
                break
            self._sleep(0.05)
        else:
            return cannot
        for _ in range(3):  # the right app is in front: is the right TAB?
            if self._clock() > deadline:
                return self._too_slow()
            if probe.front_tty(s.bundle) == s.tty:
                return None
            self._sleep(0.1)
        return cannot

    def _front_window(self) -> tuple[Any, Win | None, ToolResult | None]:
        """(backend, the front app's focused window, None) or a refusal. No focused window: nothing is guessed."""
        be = self._win_backend()
        if not be.trusted():
            return be, None, self._no_windows(be, "move windows")
        front = next((w for w in be.windows(None, None) if w.focused and not w.minimized), None)
        if front is None:
            return be, None, ToolResult(False, NO_FRONT_WINDOW, spoken=NO_FRONT_WINDOW)
        return be, front, None

    def snap_window(self, where: str) -> ToolResult:
        """Front window to the left or right half of its screen, the whole usable screen ("full"), or back to the size
        it had before the first snap ("restore"). Router-only. Through Accessibility, as arrange_windows does: no key
        is sent, so it works the same in a terminal and nothing can reach a shell."""
        w = where.strip().lower()
        if w not in ("left", "right", "full", "restore"):
            return ToolResult(False, "where must be left, right, full or restore")
        if self.dry_run:
            return ToolResult(True, f"[dry-run] snap the front window: {w}")
        be, front, failed = self._front_window()
        if failed is not None:
            return failed
        key = (front.bundle, front.title)
        saved = self._snapped.get(key)
        if w == "restore":
            if saved is None:
                return ToolResult(False, "I have not resized this window, so there is nothing to restore.",
                                  spoken="Nothing to restore.")  # fmt: skip
            same = [x for x in be.windows(None, None) if x.bundle == front.bundle and x.title == front.title]
            known = front.handle is not None and saved[2] is not None
            if (known and saved[2] != front.handle) or (len(same) > 1 and not known):
                # Only the window that was snapped is put back, never a namesake or a new window with the same title.
                return ToolResult(False, "Two windows have the same title, so I cannot tell which one to restore.",
                                  spoken="Two windows have the same title. I restored nothing.")  # fmt: skip
            screens = be.screens()
            cx, cy = saved[0].x + saved[0].w // 2, saved[0].y + saved[0].h // 2
            if screens and not any(s.x <= cx < s.x + s.w and s.y <= cy < s.y + s.h for s in screens):
                self._snapped.pop(key, None)  # e.g. a display that was unplugged: do not put it off every screen
                return ToolResult(False, "Its old place is on no screen now, so there is nothing sensible to restore.",
                                  spoken="Its old place is gone. I restored nothing.")  # fmt: skip
            ok = be.move(front, saved[0])
            if ok:
                self._snapped.pop(key, None)
            return ToolResult(ok, "restored the window" if ok else "the window would not move (full screen?)",
                              spoken="Restored." if ok else "The window would not move.")  # fmt: skip
        screens = be.screens()
        if not screens:
            return ToolResult(False, "I cannot read the screen layout", spoken="I cannot read the screens.")
        s = screens[screen_index(front.rect, screens)]
        half = s.w // 2
        rect = {"left": Rect(s.x, s.y, half, s.h), "right": Rect(s.x + half, s.y, s.w - half, s.h), "full": s}[w]
        # Left half, then right half, then restore: back to the size from before the FIRST snap, unless the window was
        # moved by hand since (then its current place is the one to come back to).
        same_window = saved is not None and (saved[2] is None or saved[2] == front.handle)
        before = saved[0] if saved is not None and same_window and saved[1] == front.rect else front.rect
        ok = be.move(front, rect)
        if ok:
            self._snapped.pop(key, None)
            self._snapped[key] = (before, rect, front.handle)
            while len(self._snapped) > _SNAPPED_MAX:
                self._snapped.pop(next(iter(self._snapped)))
        said = {"left": "Left half.", "right": "Right half.", "full": "Maximized."}[w]
        return ToolResult(ok, said if ok else "the window would not move (full screen?)",
                          spoken=said if ok else "The window would not move.")  # fmt: skip

    def minimize_window(self) -> ToolResult:
        """Minimize the front window to the Dock (reversible). Router-only."""
        if self.dry_run:
            return ToolResult(True, "[dry-run] minimize the front window")
        be, front, failed = self._front_window()
        if failed is not None:
            return failed
        fn = getattr(be, "minimize", None)
        ok = bool(fn(front)) if fn is not None else False
        return ToolResult(ok, "minimized the window" if ok else "the window would not minimize",
                          spoken="Minimized." if ok else "It would not minimize.")  # fmt: skip

    def hide_app(self, name: str = "") -> ToolResult:
        """Hide a running app by name, or the front app (""), like Command-H but without a key. Reversible: switching
        to the app shows it again. Router-only. Never quits anything."""
        n = name.strip()
        if n and not _APP_NAME.fullmatch(n):
            return ToolResult(False, "invalid app name")
        if self.dry_run:
            return ToolResult(True, f"[dry-run] hide {n or 'the front app'}")
        fn = getattr(self._win_backend(), "hide_app", None)
        got = fn(n) if fn is not None else False
        who = clean(n) or "the front app"
        if got is None:
            return ToolResult(False, f"{who} is not running, so there is nothing to hide.", spoken="It is not running.")
        return ToolResult(bool(got), f"hid {who}" if got else f"{who} would not hide",
                          spoken="Hidden." if got else "It would not hide.")  # fmt: skip

    def arrange_windows(self, app: str = "", mode: str = "auto") -> ToolResult:
        """Lay the windows out: "spread" one per screen (more windows than screens share a screen, tiled), "tile" in a
        grid on one screen, "auto" = spread when there are several screens, tile otherwise."""
        m = mode.strip().lower()
        if m not in ("auto", "spread", "tile"):
            return ToolResult(False, "mode must be auto, spread or tile")
        got = self._win_set(app)
        if isinstance(got, ToolResult):
            return got
        wins, screens, noun = got
        if not wins:
            return self._none_open(noun)
        if not screens:
            return ToolResult(False, "I cannot read the screen layout", spoken="I cannot read the screens.")
        if m == "auto":
            m = "spread" if len(screens) > 1 else "tile"
        if m == "spread":
            rects = layout_spread(len(wins), screens)
        else:
            home = next((x for x in wins if x.focused), wins[0])
            rects = layout_tile(len(wins), screens[screen_index(home.rect, screens)])
        be = self._win_backend()
        failed = sum(not be.move(w, r) for w, r in zip(wins, rects, strict=True))
        per = [sum(screen_index(r, screens) == i for r in rects) for i in range(len(screens))]
        counts = ", ".join(str(c) for c in per)
        where = f" across {len(screens)} screens ({counts})" if m == "spread" and len(screens) > 1 else ""
        text = f"arranged {len(wins) - failed} of {len(wins)} {noun}{where}"
        note = f"; {failed} could not be moved (full screen?)" if failed else ""
        said = "Some windows would not move." if failed else f"Arranged {len(wins)} windows."
        return ToolResult(failed == 0, text + note, spoken=said)

    # --- custom commands: the user's own phrases (commands.json) ---------------------------------------------------
    def run_custom(self, name: str, loose: str = "", soft: str = "", project: str = "",
                   phrased: str = "") -> ToolResult:
        """Run one of the user's own commands by its phrase. Router-only: the model can neither see nor call this, so
        nothing a web page says can make it type a command. `soft`: said after open/start/launch ("open codex"): an
        exact match, run like one; only the open window treats it differently (it needs the wake word). `phrased`: a
        new-window run entry said another common way ("new claude"): also exact, also wake word only. `project`: the
        NAME of one of your project entries ("claude in jarvis"); its folder is read from your file now."""
        from . import custom as cm

        mine = cm.load()
        c = mine.get(" ".join(str(name).lower().split()))
        if c is None or c.kind == "project":
            return ToolResult(False, "that custom command does not exist any more", spoken="I don't have that command.")
        if loose and c.kind == "run" and c.enter:  # only a near miss was heard: never press Return on a guess
            return ToolResult(False, f"I heard something close to '{c.phrase}'; say it exactly to run it",
                              spoken="Say that command exactly.")
        if project:
            return self._custom_in_project(c, project, mine, bool(loose))
        if c.kind == "keys":
            return self._custom_keys(c)
        if c.kind == "open":
            if c.value.lower().startswith(("http://", "https://")):
                return self.open_url(c.value)
            return self.open_folder(c.value) if c.value.lower() in FOLDERS else self.open_app(c.value)
        return self._custom_run(self._auto_app(c))

    def _custom_in_project(self, c: Any, project: str, mine: dict, loose: bool) -> ToolResult:
        """ "claude in jarvis": the run entry's line, started in the project's folder in a new window. The folder
        comes from your file (never from speech) and is checked again now; it is shell-quoted into `cd -- <folder> &&`,
        and the line goes the usual new-window way (AppleScript argv, never inside script text)."""
        from dataclasses import replace

        from . import custom as cm

        if loose:  # a near miss never picks a folder or runs anything there
            return ToolResult(False, f"I heard something close to '{c.phrase}'; say it exactly to run it",
                              spoken="Say that command exactly.")
        if c.kind != "run" or c.where != "new" or not c.projects:
            return ToolResult(False, f"'{c.phrase}' does not start in a project (it needs \"projects\": true)",
                              spoken="That command does not take a project.")
        p = mine.get(" ".join(str(project).lower().split()))
        if p is None or p.kind != "project":
            return ToolResult(False, "that project is not in your commands file any more, so I ran nothing",
                              spoken="I don't know that project.")
        try:
            folder = cm.project_dir(p.value)
        except ValueError as e:
            return ToolResult(False, f"project '{p.phrase}': {e}, so I ran nothing",
                              spoken="That project's folder is not there, so I did nothing.")
        line = f"cd -- {shlex.quote(folder)} && {c.value}"
        return self._custom_run(self._auto_app(replace(c, value=line)))

    def _auto_app(self, c: Any) -> Any:
        """"app": "auto" -> the terminal app in front if one is, else $JARVIS_TERMINAL (a terminal name), else iTerm2
        if it is installed, else Terminal."""
        from dataclasses import replace

        from . import custom as cm

        if c.app != cm.AUTO:
            return c
        by_bundle = {b: k for k, b in cm.TERMINAL_APPS.items() if k != "iterm2"}
        app = by_bundle.get(self._frontmost() or "")
        if app is None:
            env = os.environ.get("JARVIS_TERMINAL", "").strip().lower()
            app = env if env in cm.TERMINAL_APPS else None
        if app is None:
            app = "iterm" if any(p.exists() for p in cm.ITERM_PATHS) else "terminal"
        return replace(c, app=app)

    def _custom_keys(self, c: Any) -> ToolResult:
        """Each shortcut goes through press_keys: the deny-list, the confirm questions and the key cap apply."""
        last = ToolResult(True, "")
        for i, spec in enumerate(c.chords):
            if i:
                self._sleep(0.15)
            last = self.press_keys(spec)
            if not last.ok:  # refused, or a confirm question is open: the rest of the sequence is not pressed
                return last
        text = f"[dry-run] press {', '.join(c.chords)}" if self.dry_run else f"pressed {', '.join(c.chords)}"
        return ToolResult(True, text, spoken=last.spoken)

    def _press_return(self) -> None:
        from .screen import keys

        chord = keys.parse_chord("return")
        self._sender()(chord)

    def _terminal_windows(self, bundle: str) -> int:
        """The app's windows on EVERY desktop when the desktop backend can count them (Accessibility alone only sees
        this desktop, which made a terminal whose windows sit on another desktop look as if it had none)."""
        ctl = self._desk()
        counted = ctl.count_windows(bundle) if ctl is not None else None
        return counted if counted is not None else len(self._win_backend().windows({bundle}, None))

    def _open_terminal_window(self, c: Any) -> ToolResult | None:
        """Bring up a NEW window of the terminal app and wait until it exists and is in front. None: it is ready."""
        from .screen import keys

        be = self._win_backend()
        if not be.trusted():
            return ToolResult(False, "I need Accessibility access to open a terminal window. " + _access_help(),
                              spoken="I need Accessibility access to do that.")
        before = self._terminal_windows(c.bundle)
        try:
            self.run(["open", "-b", c.bundle])
        except (OSError, subprocess.TimeoutExpired):
            return ToolResult(False, "I could not open the terminal app", spoken="I could not open the terminal.")
        for _ in range(30):  # the app has to become the front app before a new-window shortcut can reach it
            if self._frontmost() == c.bundle:
                break
            self._sleep(0.1)
        else:
            return ToolResult(False, "the terminal did not come to the front", spoken="The terminal did not come up.")
        if before == 0:  # not running (or no windows at all): a fresh launch may open its own window; give it a moment
            for _ in range(15):
                if self._terminal_windows(c.bundle) > 0:
                    break
                self._sleep(0.1)
        if self._terminal_windows(c.bundle) <= before or before > 0:
            self._sender()(keys.parse_chord("cmd+n"))  # a running app is always asked for one more
        for _ in range(30):
            if self._terminal_windows(c.bundle) > before:
                return None
            self._sleep(0.1)
        return ToolResult(False, NO_NEW_WINDOW, spoken="No new terminal window opened.")

    _CONTROL_KINDS = frozenset({"AXButton", "AXSheet", "AXRadioButton", "AXCheckBox", "AXPopUpButton", "AXMenuItem",
                                "AXMenuButton", "AXDisclosureTriangle", "AXLink", "AXSegmentedControl"})

    @classmethod
    def _focus_problem(cls, typer: Any) -> str | None:
        """Why text or a Return must not go to the focused element (a password field, or a button or sheet such as a
        "close window with a running process?" prompt, where Return would press its default button). None: fine or
        unknown (unknown is allowed, as for dictation)."""
        from .dictation import element_kind, is_secure_role

        getter = getattr(typer, "focused_element_role", None)
        role = getter() if callable(getter) else None
        if is_secure_role(role):
            return "a password field has focus"
        if element_kind(role) in cls._CONTROL_KINDS:
            return "a button or dialog has focus instead of the terminal"
        return None

    # A new window that runs the line: the line is argv item 1, never part of the script text, so no quoting or
    # injection is possible; the app is activated only once its window exists. The script returns which window and tab
    # it made (inside `try`: reading that can never fail the command, which has already run), so "which terminals are
    # running claude" can name the command that opened it.
    _NEW_WINDOW_RUN = {
        "com.apple.Terminal": 'on run argv\ntell application id "com.apple.Terminal"\n'
                              'set t to do script (item 1 of argv)\nset info to ""\ntry\nset ty to tty of t\n'
                              'repeat with w in windows\nrepeat with x in tabs of w\n'
                              'if (tty of x) is ty then set info to ((id of w) as text) & (character id 9) & ty\n'
                              'end repeat\nend repeat\nend try\n'
                              'activate\nend tell\nreturn info\nend run',
        "com.googlecode.iterm2": 'on run argv\ntell application id "com.googlecode.iterm2"\n'
                                 'set w to (create window with default profile)\n'
                                 'tell current session of w to write text (item 1 of argv)\nset info to ""\ntry\n'
                                 'set s to current session of w\n'
                                 'set info to ((id of w) as text) & (character id 9) & (id of s) & (character id 9) & '
                                 '(tty of s)\nend try\n'
                                 'activate\nend tell\nreturn info\nend run',
    }  # fmt: skip
    # Errors that mean the script never ran (no permission to send Apple events, or it did not compile): only then is
    # typing tried instead, so a command is never started twice.
    _NOT_SENT = re.compile(r"\((?:-1743|-1744|-2740|-2741)\)|not authori[sz]ed|syntax error", re.IGNORECASE)

    def _script_new_window(self, c: Any, label: str) -> tuple[ToolResult | None, str]:
        """Run the line in a new Terminal/iTerm2 window through AppleScript. (result, ""), or (None, why) when the
        script was not run at all and the keyboard path should be used instead."""
        try:
            cp = self.run(["osascript", "-e", self._NEW_WINDOW_RUN[c.bundle], "--", c.value])
        except OSError:
            return None, "osascript could not start; "
        except subprocess.TimeoutExpired:  # a permission dialog may be up: the window may or may not exist now
            return ToolResult(False, f"{label} did not answer in time (is a permission question open?); look at its "
                                     "windows before saying it again",
                              spoken=AUTOMATION_TIMEOUT_SPOKEN), ""
        if cp.returncode == 0:
            self._remember_session(c, cp.stdout or "")
            return ToolResult(True, f"ran the command in a new {label} window", spoken="Running it."), ""
        err = cp.stderr or ""
        if self._NOT_SENT.search(err):
            return None, f"jarvis may not control {label} (System Settings > Privacy & Security > Automation); "
        code = re.search(r"\((-?\d{1,6})\)", err)  # the error number only: the message could quote the command
        return ToolResult(False, f"{label} refused the command (AppleScript error {code.group(1) if code else '?'}); "
                                 "look at its windows before saying it again",
                          spoken="The terminal refused it. Check its windows, then say it again."), ""

    def _remember_session(self, c: Any, out: str) -> None:
        """Note which tab the new window is, under your phrase (memory only). A return it cannot read changes
        nothing: the command has already run and is never run again."""
        from .sessions import parse_new_window

        try:
            key = parse_new_window(c.bundle, out)
            if key:
                self._sess().memory.remember(c.bundle, key, str(getattr(c, "phrase", "") or ""))
        except Exception:  # noqa: BLE001, S110  a label is a nicety; it must never turn a run into a failure
            pass

    def front_session(self) -> Any:
        """What runs in the front tab of the front app (sessions.FrontShell: tty, process group, kind), or None when
        the front app is not Terminal/iTerm2 or that cannot be told. Read-only."""
        return self._shell_state(self._frontmost() or "")

    def _shell_state(self, bundle: str) -> Any:
        """What runs in the front tab of Terminal/iTerm2 (sessions.FrontShell), or None when that cannot be told."""
        from .sessions import APPS

        if bundle not in APPS:
            return None
        try:
            return self._sess().front_shell(bundle)
        except Exception:  # noqa: BLE001  unknown is "do not press Return", never a crash
            return None

    def _shell_idle(self, bundle: str) -> bool | None:
        """True: the foreground process of the front tab is a known shell (every foreground executable a shell, and the
        group leader too). False: a program runs there (claude, vim, python). None: cannot tell (another terminal, no
        permission, ps failed). Terminal's `busy` and iTerm2's `is at shell prompt` no longer decide this."""
        st = self._shell_state(bundle)
        return None if st is None else st.idle

    def _same_shell(self, bundle: str, before: Any) -> bool:
        """After typing: still the same tab, the same foreground process group, and still a shell."""
        now = self._shell_state(bundle)
        return before is not None and now is not None and now.idle and now.tty == before.tty \
            and now.pgid == before.pgid

    def _idle_unknown_spoken(self, bundle: str) -> str:
        """Why Return was not pressed, with what to do, from the last probe error (fixed lines only)."""
        err = getattr(self._sessions, "last_error", None)
        code = getattr(err, "code", "")
        if code == "denied":
            name = "iTerm2" if bundle == "com.googlecode.iterm2" else "Terminal"
            return f"Typed it. Press Return yourself, or allow Automation for {name}."
        if code == "timeout":
            return "Typed it. Press Return yourself; check for a permission question."
        return "Typed it. Press Return to run it."

    def _custom_run(self, c: Any) -> ToolResult:
        """Run (enter, new window of Terminal/iTerm2: through AppleScript) or type the command line into a terminal
        that is verified to be in front; press Return only if the entry says so, and only after checking again. A
        Return is never pressed anywhere else, nor is text typed anywhere else."""
        from .custom import APP_LABEL

        label = APP_LABEL.get(c.app, "terminal")
        where = f"a new {label} window" if c.where == "new" else "the terminal in front"
        if self.dry_run:
            return ToolResult(True, f"[dry-run] type {c.value!r} in {where}" + (" and press Return" if c.enter else ""))
        note = ""
        if c.enter and c.where == "new" and c.bundle in self._NEW_WINDOW_RUN:
            done, note = self._script_new_window(c, label)
            if done is not None:
                return done
        r = self._custom_type(c, where)
        if not note:
            return r
        if r.ok:  # the keyboard path did the work: say so
            return ToolResult(True, f"{note}so I typed it instead; {r.text}", spoken=r.spoken)
        # never claim it was typed. No Accessibility either: nothing was typed, so say which permissions to give.
        # Otherwise the keyboard path's own words say how far it got ("typed it, but did not press Return").
        if not self._trusted():
            return ToolResult(False, f"nothing ran: {note}and typing needs Accessibility ({r.text})",
                              spoken=NO_AUTOMATION_NO_TYPING_SPOKEN)
        return ToolResult(False, f"{note}then the keyboard path: {r.text}", spoken=r.spoken)

    def _custom_type(self, c: Any, where: str) -> ToolResult:
        """The keyboard path: type into the verified terminal; Return only in a new window or an idle shell."""
        if not self._trusted():
            return ToolResult(False, _access_help(), spoken="I need Accessibility access to type.")
        if self._secure():
            return ToolResult(False, "A password field has focus (secure input is on), so I typed nothing.",
                              spoken="A password field has focus, so I did nothing.")
        typer = self._typer if self._typer is not None else plat.make_typer()
        problem = typer.ready()
        if problem:
            return ToolResult(False, problem, spoken="I cannot type right now.")
        if c.where == "new":
            failed = self._open_terminal_window(c)
            if failed is not None and failed.text == NO_NEW_WINDOW:  # the command was never typed: say so
                return ToolResult(False, f"{NO_NEW_WINDOW}, so I typed nothing", spoken=failed.spoken)
            if failed is not None:
                return failed
        front = self._frontmost()
        if front not in TERMINALS or (c.where == "new" and front != c.bundle):
            return ToolResult(False, "no terminal is in front, so I typed nothing",
                              spoken="There is no terminal in front, so I typed nothing.")
        why = self._focus_problem(typer)
        if why:
            return ToolResult(False, f"{why}, so I typed nothing", spoken="I did not type, something else has focus.")
        check = c.enter and c.where == "front"
        shell = self._shell_state(front) if check else None  # what is in the foreground of the front tab NOW
        idle = (None if shell is None else shell.idle) if check else True  # a new window is a fresh shell
        typer.type_text(c.value)
        if not c.enter:
            return ToolResult(True, f"typed the command in {where}; press Return to run it",
                              spoken="Typed it. Press Return to run it.")
        if idle is not True:  # Return into a running program (claude, vim, a prompt) would answer it, not run this
            state = "a program, not a shell, is running there" if idle is False else \
                "I cannot tell whether its shell is idle"
            return ToolResult(True, f"typed the command in {where}, but {state}, so press Return yourself",
                              spoken="Typed it. Press Return to run it." if idle is False
                              else self._idle_unknown_spoken(front))
        self._sleep(0.15)
        why = self._focus_problem(typer)
        if self._frontmost() != front or self._secure() or why:  # something took the focus while typing: no Return
            return ToolResult(False, "typed it, but the front app or focus changed, so I did not press Return",
                              spoken="I typed it but did not press Return.")
        if check and not self._same_shell(front, shell):  # another tab, or a program started meanwhile: no Return
            return ToolResult(False, "typed it, but the program in that terminal changed, so I did not press Return",
                              spoken="I typed it but did not press Return.")
        self._press_return()
        return ToolResult(True, f"typed the command in {where} and pressed Return", spoken="Running it.")

    def _help_kind(self) -> str:
        from .screen import keys

        try:
            bundle = self._frontmost() or ""
        except Exception:  # noqa: BLE001  help must answer even when the front app cannot be read
            return ""
        if bundle in TERMINALS:
            return "terminal"
        return "browser" if keys.app_kind("", bundle) == "browser" else ""

    def show_help(self, topic: str = "") -> ToolResult:
        """One short line: what can be said, for the app in front (a terminal, a browser, anything else) or a topic
        ("help with desktops"). Router-only; reads only which app is in front."""
        t = topic.strip().lower()
        kind = t if t and t in _HELP else self._help_kind()
        text = _help_text(kind)
        if not self.wake:  # --no-wake: just speak
            text = text.replace(" say {wake}, then:", ":").replace("Say {wake}, then:", "Say:")
        text = text.format(wake=self.wake)
        from .agent import MAX_REPLY_LINE

        while len(text) > MAX_REPLY_LINE and "; " in text:  # a very long wake word: drop whole items, never cut a word
            text = text.rsplit("; ", 1)[0] + "."
        return ToolResult(True, text)

    def what_did_you_do(self) -> ToolResult:
        """One short line about the last few commands, from the activity log. Router-only and read-only: no key, no
        window, no command, no write. Only fixed words (history.PHRASES) are said, never arguments or typed text."""
        from . import history
        from .feedback import ActivityLog

        ok, text = history.answer(self._activity_log or ActivityLog(), self._wall_clock())
        return ToolResult(ok, text, spoken=text)

    def list_my_commands(self) -> ToolResult:
        """Your own phrases (commands.json), never what they run or type. Router-only. All of them are printed; a short
        summary is spoken."""
        from . import custom as cm

        loaded = cm.load()
        mine = sorted(p for p, c in loaded.items() if c.kind != "project")
        projects = sorted(p for p, c in loaded.items() if c.kind == "project")
        if not mine:
            return ToolResult(True, "You have no commands of your own yet. Add one with: jarvis command add --help",
                              spoken="You have no commands of your own yet.")
        lines = [f"{i}: {clean(p)}" for i, p in enumerate(mine, 1)]
        head = f"You have {len(mine)} command{'s' if len(mine) != 1 else ''}: "
        spoken = head
        for k, p in enumerate(mine):
            piece = ("" if k == 0 else ", ") + clean(p)
            if len(spoken) + len(piece) + 5 > MY_COMMANDS_SPOKEN:
                spoken += " and more"
                break
            spoken += piece
        if projects:  # names only, never their folders
            lines.append(f"Projects (say: <command> in <project>): {', '.join(clean(p) for p in projects)}")
        return ToolResult(True, "\n".join([head.rstrip(": ") + ":", *lines]), spoken=spoken[:MY_COMMANDS_SPOKEN] + ".",
                          listing=True)

    _NEW_WINDOW_APPS = {"terminal": "com.apple.Terminal", "iterm": "com.googlecode.iterm2"}

    def new_terminal_window(self, app: str = "") -> ToolResult:
        """Open a new window of Terminal or iTerm2 (empty app: the one in front, else Terminal). Router-only; nothing is
        typed into it."""
        a = app.strip().lower()
        if a and a not in self._NEW_WINDOW_APPS:
            return ToolResult(False, "app must be terminal or iterm")
        if not a:
            front = (self._frontmost() or "").lower()
            a = next((k for k, b in self._NEW_WINDOW_APPS.items() if b.lower() == front), "terminal")
        label = "iTerm2" if a == "iterm" else "Terminal"
        if self.dry_run:
            return ToolResult(True, f"[dry-run] open a new {label} window")
        from types import SimpleNamespace

        failed = self._open_terminal_window(SimpleNamespace(bundle=self._NEW_WINDOW_APPS[a], app=a, where="new",
                                                          value="", enter=False))
        if failed is not None:
            return failed
        return ToolResult(True, f"opened a new {label} window", spoken="New terminal window.")

    def open_folder(self, name: str) -> ToolResult:
        """Open one of a fixed set of folders (Downloads, Documents, Desktop, ...) in Finder."""
        key = name.strip().lower()
        path = FOLDERS.get(key)
        if path is None:
            return ToolResult(False, f"unknown folder; choose from: {', '.join(sorted(FOLDERS))}")
        if plat.is_linux():
            from .linux.launch import folder_argv

            if not path.is_dir():
                return ToolResult(False, f"the {key} folder does not exist on this computer")
            return self._launch(folder_argv(path), f"opened the {key} folder")
        return self._exec(["open", str(path)], f"opened the {key} folder")

    def open_url(self, url: str) -> ToolResult:
        """Open an http(s) URL in Chrome, or focus the tab if that site is already open (root URLs match the host)."""
        try:
            check_url(url)
        except ValueError as e:
            return ToolResult(False, str(e))
        if plat.is_linux():  # the default browser; there is no tab to look for (that is AppleScript on Chrome)
            from .linux.launch import url_argv

            return self._launch(url_argv(url), f"opened {url}")
        if not self.dry_run and self._focus_existing(url):
            return ToolResult(True, f"switched to the existing tab for {urlparse(url).netloc}")
        return self._exec(["open", "-a", _BROWSER, url], f"opened {url}")

    def list_tabs(self) -> ToolResult:
        if self.dry_run:
            return ToolResult(True, "[dry-run] list tabs")
        try:
            cp = self.run(["osascript", "-e", _LIST_TABS])
        except (OSError, subprocess.TimeoutExpired) as e:
            return ToolResult(False, f"command failed: {type(e).__name__}")
        if cp.returncode != 0:
            return ToolResult(False, (cp.stderr or "failed").strip()[:200])
        titles = [clean(ln) for ln in cp.stdout.splitlines() if ln.strip()]
        return ToolResult(True, "\n".join(titles[:50]) or "no tabs", untrusted=True)

    def switch_tab(self, query: str) -> ToolResult:
        query = query.strip()
        if not query or len(query) > 100:
            return ToolResult(False, "invalid tab query")
        if self.dry_run:
            return ToolResult(True, f"[dry-run] switch tab '{query}'")
        try:
            cp = self.run(["osascript", "-e", _ACTIVATE_TAB, "--", query])
        except (OSError, subprocess.TimeoutExpired) as e:
            return ToolResult(False, f"command failed: {type(e).__name__}")
        out = cp.stdout.strip()
        if cp.returncode != 0:
            return ToolResult(False, (cp.stderr or "failed").strip()[:200])
        if out.startswith("ok:"):
            return ToolResult(True, f"switched to tab: {clean(out[3:])}", untrusted=True)
        return ToolResult(False, f"no tab matching '{query}'")

    def draft_email(self, to: str, subject: str, body: str) -> ToolResult:
        """Open a Gmail compose window pre-filled. Never sends: the user presses Send.

        A spoken name with no "@" ("Bob") leaves the recipient blank for the user to fill in. Anything with "@"
        must be one clean address: lists or odd strings are refused rather than guessed at.
        """
        to = to.strip()
        note = ""
        if to and "@" not in to:
            note = f" (recipient '{clean(to)[:40]}' is not an email address; left blank)"
            to = ""
        elif to and not re.fullmatch(r"[^\s@,;]+@[^\s@,;]+\.[^\s@,;]+", to):
            return ToolResult(False, "invalid recipient address")
        url = (
            "https://mail.google.com/mail/?view=cm&fs=1"
            f"&to={quote(to)}&su={quote(subject[:200])}&body={quote(body[:4000])}"
        )
        if plat.is_linux():
            from .linux.launch import url_argv

            res = self._launch(url_argv(url), "opened Gmail draft (not sent)")
        else:
            res = self._exec(["open", "-a", _BROWSER, url], "opened Gmail draft (not sent)")
        res.text += note if res.ok else ""
        return res

    # --- volume (no permission needed) ----------------------------------------------------------------------
    def _osa(self, script: str) -> tuple[bool, str]:
        try:
            cp = self.run(["osascript", "-e", script])
        except (OSError, subprocess.TimeoutExpired) as e:
            return False, f"command failed: {type(e).__name__}"
        return cp.returncode == 0, (cp.stdout if cp.returncode == 0 else cp.stderr or "failed").strip()[:200]

    def _volume_now(self) -> int | None:
        ok, out = self._osa(_VOLUME_GET)
        return int(out) if ok and out.isdigit() else None

    def set_volume(self, level: str) -> ToolResult:
        """Set output volume to 0-100 (also accepts a number word such as "fifty")."""
        word = level.strip().lower().rstrip("%")
        n = _NUMBER_WORDS.get(word, int(word) if re.fullmatch(r"[0-9]{1,3}", word) else None)  # ASCII digits only
        if n is None or not 0 <= n <= 100:
            return ToolResult(False, "volume must be a number from 0 to 100")
        if self.dry_run:
            return ToolResult(True, f"[dry-run] volume {n}")
        if plat.is_linux():
            from .linux.volume import LinuxVolume

            ok, out = LinuxVolume(self.run).set(n)
        else:
            ok, out = self._osa(f"set volume output volume {n}\nset volume without output muted")
        return ToolResult(ok, f"volume {n}%" if ok else out)

    def volume_step(self, delta: str) -> ToolResult:
        """Change volume by a signed amount in percent, e.g. "10" or "-10"."""
        if not re.fullmatch(r"[+-]?\d{1,3}", delta.strip()):
            return ToolResult(False, "delta must be a whole number like 10 or -10")
        if self.dry_run:
            return ToolResult(True, f"[dry-run] volume {delta}")
        if plat.is_linux():
            from .linux.volume import LinuxVolume

            now = LinuxVolume(self.run).get()
        else:
            now = self._volume_now()
        if now is None:
            return ToolResult(False, "could not read the current volume")
        return self.set_volume(str(max(0, min(100, now + int(delta)))))

    def mute(self, state: str = "on") -> ToolResult:
        """Mute ("on") or unmute ("off") the output."""
        s = state.strip().lower()
        if s not in ("on", "off"):
            return ToolResult(False, "state must be on or off")
        if self.dry_run:
            return ToolResult(True, f"[dry-run] mute {s}")
        if plat.is_linux():
            from .linux.volume import LinuxVolume

            ok, out = LinuxVolume(self.run).mute(s == "on")
        else:
            ok, out = self._osa("set volume with output muted" if s == "on" else "set volume without output muted")
        return ToolResult(ok, ("muted" if s == "on" else "unmuted") if ok else out)

    # --- Chrome tab controls ----------------------------------------------------------------------------------
    def _chrome(self, action: str) -> ToolResult:
        script = _CHROME_ACTIONS.get(action)
        if script is None:
            return ToolResult(False, "action must be new, reload or back")
        if self.dry_run:
            return ToolResult(True, f"[dry-run] chrome {action}")
        if self._frontmost() != _CHROME_BUNDLE:  # "reload" said while in another app must not touch Chrome
            return ToolResult(False, "Chrome is not the front app, so I left it alone")
        ok, out = self._osa(script)
        if ok and out == "ok":
            return ToolResult(True, f"{action} tab done")
        return ToolResult(False, "Chrome is not running" if ok else out)

    def chrome_tab(self, action: str) -> ToolResult:
        """new | reload | back, on Chrome's front window. Only when Chrome is the app you are using."""
        action = action.strip().lower()
        if action == "close":  # deliberately not available here: "close tab" is the spoken tab_nav command
            return ToolResult(False, "closing tabs is only available as an explicit spoken command")
        return self._chrome(action)

    # Tab shortcuts every common Mac browser takes (Chrome, Safari, Firefox, Edge, Brave, Arc ...). Not panes.
    _BROWSER_TABS = {"next_tab": "ctrl+tab", "prev_tab": "ctrl+shift+tab", "new_tab": "cmd+t", "close_tab": "cmd+w",
                     **{f"tab_{n}": f"cmd+{n}" for n in range(1, 10)}}  # fmt: skip
    _TAB_WORDS = {"next_tab": "Next tab", "prev_tab": "Previous tab", "new_tab": "New tab", "close_tab": "Close tab",
                  "split": "Split", "split_vertical": "Split", "split_horizontal": "Split", "next_pane": "Next pane",
                  "prev_pane": "Previous pane", "close_pane": "Close pane", "new_window": "New window"}  # fmt: skip

    def tab_nav(self, action: str, n: str = "", times: str = "") -> ToolResult:
        """Tabs and panes in the front app. Router-only. Terminal and iTerm2: their own navigation shortcuts
        (keys.TERMINAL_NAV); Chrome: AppleScript for new and close, shortcuts otherwise; other browsers: their tab
        shortcuts; any other app: nothing. Every press goes through _press: the gate, the confirm codes, the cap."""
        from .screen import keys
        from .terminals import ACTIONS

        if not plat.is_macos():  # built on AppleScript and macOS key tables: say so, never pretend (even in a dry run)
            return self._unavailable("tab_nav")
        a = action.strip().lower()
        if a not in ACTIONS:
            return ToolResult(False, "unknown tab action")
        count = repeat_count(times)
        if count is None:
            return self._too_many()
        if count > 1 and a not in _TAB_REPEATABLE:  # new, close and split are never repeated
            return self._keys_fail("I only repeat next and previous tab or pane, so I did nothing.",
                                   "I won't repeat that.")  # fmt: skip
        key = a
        if a == "tab":
            if not re.fullmatch(r"[1-9]", n.strip()):
                return ToolResult(False, "the tab number must be 1 to 9")
            key = f"tab_{n.strip()}"
        if self.dry_run:
            return ToolResult(True, f"[dry-run] {key.replace('_', ' ')}")
        name, bundle = self._front()
        b = bundle.strip().lower()
        table = keys.TERMINAL_NAV.get(b)
        label = f"Tab {n.strip()}" if a == "tab" else self._TAB_WORDS[a]
        if table is not None:
            spec = table.get(key) or (table.get("split") if a.startswith("split") else None)
            if spec is None:
                what = "pane" if "pane" in a else "tab"
                return self._keys_fail(f"{clean(name) or 'This terminal'} has no shortcut to {label.lower()} "
                                       f"(no {what} switching there).", "I can't do that in this terminal.",
                                       untrusted=True)  # fmt: skip
        elif b == _CHROME_BUNDLE.lower() and a in ("new_tab", "close_tab"):
            return self._chrome("new" if a == "new_tab" else "close")  # the shipped Chrome path, unchanged
        elif keys.app_kind(name, bundle) == "browser" and key in self._BROWSER_TABS:
            spec = self._BROWSER_TABS[key]
        else:
            return self._keys_fail("I don't know tabs or panes in this app.", "I don't know tabs in this app.")
        c = keys.parse_chord(spec)
        if c is None:  # every table entry parses (a test checks); never press something else instead
            return self._keys_fail("I don't know that key combination.", "I don't know that key.")
        res = self._press(c, expect=bundle) if count == 1 else self._press_many((c,), count, c.spoken, expect=bundle)
        if res.ok:
            many = f" {count} times" if count > 1 else ""
            return ToolResult(True, f"{label}{many} (pressed {c.spoken}).", spoken=f"{label}{many}.")
        return res

    def _build(self) -> list[Tool]:
        return [
            Tool("open_app", plat.pick("Open or focus a macOS application by name, e.g. 'Google Chrome', 'Notes'.",
                          "Open or focus an application by name, e.g. 'Firefox', 'Files'."),
                 _obj({"name": {"type": "string"}}, ["name"]), self.open_app, outward=True),
            Tool("show_help", "List what the assistant can do.", _obj({"topic": {"type": "string"}}, []),
                 self.show_help, llm_visible=False),
            Tool("what_did_you_do", "Say what the last few commands were (explicit spoken command only).",
                 _obj({}, []), self.what_did_you_do, llm_visible=False),
            Tool("list_my_commands", "List the user's own spoken phrases (explicit spoken command only).",
                 _obj({}, []), self.list_my_commands, llm_visible=False),
            Tool("terminal_key", "A key for the front terminal (explicit spoken command only).",
                 _obj({"key": {"type": "string"}, "or_click": {"type": "string"}}, ["key"]), self.terminal_key,
                 llm_visible=False),
            Tool("new_terminal_window", "Open a new terminal window (explicit spoken command only).",
                 _obj({"app": {"type": "string"}}, []), self.new_terminal_window, llm_visible=False),
            Tool("open_folder", plat.pick("Open a folder in Finder (downloads, documents, desktop, pictures, ...).",
                          "Open a folder in the file manager (downloads, documents, desktop, pictures, ...)."),
                 _obj({"name": {"type": "string", "enum": sorted(FOLDERS)}}, ["name"]), self.open_folder, outward=True),
            Tool("open_url",
                 plat.pick("Open an http(s) URL in Google Chrome.", "Open an http(s) URL in the default browser."),
                 _obj({"url": {"type": "string"}}, ["url"]), self.open_url, outward=True),
            Tool("set_volume", plat.pick("Set the Mac output volume to a percentage from 0 to 100.",
                          "Set the system output volume to a percentage from 0 to 100."),
                 _obj({"level": {"type": "string", "description": "0-100"}}, ["level"]), self.set_volume),
            Tool("volume_step", "Raise or lower the output volume by a signed percentage, e.g. '10' or '-10'.",
                 _obj({"delta": {"type": "string"}}, ["delta"]), self.volume_step),
            Tool("mute", plat.pick("Mute ('on') or unmute ('off') the Mac output.",
                          "Mute ('on') or unmute ('off') the system output."),
                 _obj({"state": {"type": "string", "enum": ["on", "off"]}}, ["state"]), self.mute),
            Tool("chrome_tab", "In the front Chrome window: open a new tab, reload the current tab, or go back.",
                 _obj({"action": {"type": "string", "enum": ["new", "reload", "back"]}}, ["action"]),
                 self.chrome_tab, outward=True),
            Tool("tab_nav", "Tabs and panes in the front app (explicit spoken command only).",
                 _obj({"action": {"type": "string"}, "n": {"type": "string"}, "times": {"type": "string"}},
                      ["action"]), self.tab_nav,
                 llm_visible=False),
            Tool("list_tabs", "List titles of open Google Chrome tabs.", _obj({}, []), self.list_tabs,
                 returns_data=True),
            Tool("click",
                 "Click a button, link, checkbox, menu item or option in the front app's window by the name it shows "
                 "or its position, e.g. 'send', 'the second option'. Asks the user to confirm risky ones.",
                 _obj({"target": {"type": "string"}}, ["target"]), self.click, outward=True),
            Tool("scroll", "Scroll the front window up or down (explicit spoken command only).",
                 _obj({"direction": {"type": "string", "enum": ["up", "down"]},
                       "amount": {"type": "string", "enum": ["small", "page", "large", "end"]},
                       "times": {"type": "string"}}, ["direction"]),
                 self.scroll, llm_visible=False),
            Tool("read_screen", "List clickable controls in the front window (explicit spoken command only).",
                 _obj({}, []), self.read_screen, llm_visible=False),
            Tool("press_keys", "Press a keyboard shortcut in the front app (explicit spoken command only).",
                 _obj({"chord": {"type": "string", "description": "e.g. cmd+s"}, "times": {"type": "string"}},
                      ["chord"]), self.press_keys, llm_visible=False),
            Tool("edit_text", "Select or delete by word, move by line (explicit spoken command only).",
                 _obj({"action": {"type": "string"}, "times": {"type": "string"}}, ["action"]), self.edit_text,
                 llm_visible=False),
            Tool("repeat_last", "Repeat the last safe spoken command (explicit spoken command only).",
                 _obj({"times": {"type": "string"}}, []), self.repeat_last, llm_visible=False),
            Tool("snap_window", "Snap the front window left, right, full or back (explicit spoken command only).",
                 _obj({"where": {"type": "string"}}, ["where"]), self.snap_window, llm_visible=False),
            Tool("minimize_window", "Minimize the front window (explicit spoken command only).",
                 _obj({}, []), self.minimize_window, llm_visible=False),
            Tool("hide_app", "Hide an app or the front app (explicit spoken command only).",
                 _obj({"name": {"type": "string"}}, []), self.hide_app, llm_visible=False),
            Tool("repeat_click", "Click the last clicked control again (explicit spoken command only).",
                 _obj({}, []), self.repeat_click, llm_visible=False),
            Tool("list_windows",
                 "List the windows of an app, numbered. app: 'terminals' for every terminal app, an app name, or empty "
                 "for the front app.", _obj({"app": {"type": "string"}}, []), self.list_windows, returns_data=True),
            Tool("focus_window",
                 "Bring one window to the front. app: 'terminals', an app name, or empty for the front app. which: "
                 "next, previous, first, last, or the window number from list_windows. title: optional words from the "
                 "window's title; then the one window that has them is picked.",
                 _obj({"app": {"type": "string"}, "which": {"type": "string"}, "title": {"type": "string"}},
                      ["which"]), self.focus_window),
            Tool("terminal_sessions", "List what runs in each terminal tab (explicit spoken command only).",
                 _obj({"kind": {"type": "string"}}, []), self.terminal_sessions, llm_visible=False),
            Tool("focus_waiting", "Bring the terminal an agent alert came from forward (explicit spoken command only).",
                 _obj({}, []), self.focus_waiting, llm_visible=False),
            Tool("list_waiting", "List the terminals agent alerts came from (explicit spoken command only).",
                 _obj({}, []), self.list_waiting, llm_visible=False),
            Tool("tell_agent", "Type text once into the claude or codex terminal (explicit spoken command only).",
                 _obj({"kind": {"type": "string"}, "text": {"type": "string"}}, ["kind", "text"]), self.tell_agent,
                 llm_visible=False),
            Tool("focus_session", "Bring the claude or codex terminal forward (explicit spoken command only).",
                 _obj({"kind": {"type": "string"}, "which": {"type": "string"}}, ["kind"]), self.focus_session,
                 llm_visible=False),
            Tool("arrange_windows",
                 "Arrange the windows of an app. mode 'spread' puts one window on each screen (extra windows share a "
                 "screen, tiled), 'tile' makes a grid on one screen, 'auto' picks. app: 'terminals', an app name, or "
                 "empty for the front app.",
                 _obj({"app": {"type": "string"}, "mode": {"type": "string", "enum": ["auto", "spread", "tile"]}}, []),
                 self.arrange_windows),
            Tool("goto_desktop",
                 plat.pick("Switch to another macOS desktop (Space): its number, or next, previous, first, last.",
                          "Switch to another virtual desktop (workspace): its number, or next, previous, first, last."),
                 _obj({"which": {"type": "string"}}, ["which"]), self.goto_desktop),
            Tool("list_desktops", "Say how many desktops there are and which one is showing.", _obj({}, []),
                 self.list_desktops, returns_data=True),
            Tool("add_desktop", "Add a desktop (explicit spoken command only).", _obj({}, []), self.add_desktop,
                 llm_visible=False),
            Tool("spread_to_desktops",
                 "Give each window of an app its own new desktop (explicit spoken command only). app: 'terminals'.",
                 _obj({"app": {"type": "string"}}, []), self.spread_to_desktops, llm_visible=False),
            Tool("move_to_desktop", "Move the front window to another desktop (explicit spoken command only).",
                 _obj({"which": {"type": "string"}}, ["which"]), self.move_to_desktop, llm_visible=False),
            Tool("run_custom", "Run one of the user's own voice commands (explicit spoken command only).",
                 _obj({"name": {"type": "string"}, "loose": {"type": "string"}, "soft": {"type": "string"},
                       "project": {"type": "string"}, "phrased": {"type": "string"}}, ["name"]),
                 self.run_custom,
                 llm_visible=False),
            Tool("switch_tab", "Focus the Chrome tab whose title or URL contains the query.",
                 _obj({"query": {"type": "string"}}, ["query"]), self.switch_tab, outward=True),
            Tool("draft_email",
                 "Open a pre-filled Gmail compose window. It is only a draft; the user sends it themselves.",
                 _obj({"to": {"type": "string"}, "subject": {"type": "string"}, "body": {"type": "string"}},
                      ["subject", "body"]),
                 self.draft_email, outward=True),
        ]
