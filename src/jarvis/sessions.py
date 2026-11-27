"""Terminal sessions: which Terminal.app / iTerm2 tab runs claude, codex or an idle shell.

Read-only probes, no pyobjc. Two sources only:
- AppleScript lists every tab (Terminal) or session (iTerm2) with its window id and tty. The window `id` is the macOS
  CGWindowID (checked on Terminal and current iTerm2), so a session maps to a desktop and an Accessibility window.
- One `ps -A` gives every process with its tty, process group, the tty's foreground group and `ucomm` (the executable's
  file name); a second `ps -p` gives `comm` of the foreground processes.

Trust: window titles, iTerm2 variables and badges are set by programs (escape sequences), so nothing here reads them.
`comm` is argv[0], which a program can set to anything, so "claude"/"codex" is only a HINT for choosing which window to
focus. The one decision that matters for safety, "is it safe to press Return here", needs every foreground process's
`ucomm` to be a known shell AND the group leader's `comm` to be one; any failure reads as "not known".

Values reach AppleScript only as argv items. Every script first checks the app is running (telling it anything would
launch it). Nothing here types, presses keys, activates an app or opens a window.
"""

from __future__ import annotations

import re
import subprocess
import time
import unicodedata
from collections.abc import Callable
from dataclasses import dataclass, replace
from pathlib import Path

Runner = Callable[[list[str]], "subprocess.CompletedProcess[str]"]

TIMEOUT_S = 3.0
TERMINAL = "com.apple.Terminal"
ITERM = "com.googlecode.iterm2"
APPS = {TERMINAL: "Terminal", ITERM: "iTerm2"}
SHELLS = frozenset({"zsh", "bash", "fish", "sh", "dash", "ksh", "tcsh", "csh"})
AGENTS = ("claude", "codex")  # the kinds a spoken command can ask for
KINDS = frozenset({*AGENTS, "shell", "other", "unknown"})
KIND_WORDS = {"claude": "Claude", "codex": "Codex", "shell": "shell", "other": "other", "unknown": "unknown"}
MAX_SESSIONS = 64  # lines read from one app's list; more is dropped
MAX_LABELS = 32
MAX_PS_PIDS = 256

_WID = re.compile(r"\d{1,10}")
_TTY_DEV = re.compile(r"/dev/(ttys\d{3,4})")
_TTY = re.compile(r"ttys\d{3,4}")
_GUID = re.compile(r"[0-9A-Fa-f-]{36}")
_INDEX = re.compile(r"\d{1,3}")

# --- AppleScript (argv only; each one checks the app is running first) ------------------------------------------
LIST_SCRIPTS = {
    TERMINAL: """if application id "com.apple.Terminal" is not running then return ""
set TAB_ to character id 9
set LF_ to character id 10
set out to ""
tell application id "com.apple.Terminal"
	repeat with w in windows
		set wid to id of w
		set ti to 0
		repeat with t in tabs of w
			set ti to ti + 1
			set out to out & "T" & TAB_ & wid & TAB_ & ti & TAB_ & (tty of t) & LF_
		end repeat
	end repeat
end tell
return out""",
    ITERM: """if application id "com.googlecode.iterm2" is not running then return ""
set TAB_ to character id 9
set LF_ to character id 10
set out to ""
tell application id "com.googlecode.iterm2"
	repeat with w in windows
		set wid to id of w
		set ti to 0
		repeat with t in tabs of w
			set ti to ti + 1
			repeat with s in sessions of t
				set out to out & "I" & TAB_ & wid & TAB_ & ti & TAB_ & (id of s) & TAB_ & (tty of s) & LF_
			end repeat
		end repeat
	end repeat
end tell
return out""",
}
FRONT_TTY_SCRIPTS = {
    TERMINAL: """if application id "com.apple.Terminal" is not running then return ""
tell application id "com.apple.Terminal" to get tty of selected tab of front window""",
    ITERM: """if application id "com.googlecode.iterm2" is not running then return ""
tell application id "com.googlecode.iterm2" to get tty of current session of current window""",
}
# Select a tab/session inside its window. No `activate`: bringing the window forward is done (and verified) through
# Accessibility by the caller.
SELECT_SCRIPTS = {
    TERMINAL: """on run argv
	if application id "com.apple.Terminal" is not running then return "gone"
	set wid to (item 1 of argv) as integer
	set ty to item 2 of argv
	tell application id "com.apple.Terminal"
		if not (exists window id wid) then return "gone"
		repeat with t in tabs of window id wid
			if (tty of t) is ty then
				set selected of t to true
				return "ok"
			end if
		end repeat
	end tell
	return "gone"
end run""",
    ITERM: """on run argv
	if application id "com.googlecode.iterm2" is not running then return "gone"
	set sid to item 1 of argv
	tell application id "com.googlecode.iterm2"
		repeat with w in windows
			repeat with t in tabs of w
				repeat with s in sessions of t
					if (id of s) is sid then
						select t
						select s
						return "ok"
					end if
				end repeat
			end repeat
		end repeat
	end tell
	return "gone"
end run""",
}

AUTOMATION_SPOKEN = {TERMINAL: "Allow Automation for Terminal in System Settings, then say it again.",
                     ITERM: "Allow Automation for iTerm2 in System Settings, then say it again."}  # fmt: skip
TIMEOUT_SPOKEN = "If a permission question is open, click Allow, then say it again."
ERROR_SPOKEN = "The terminal did not answer. Say it again."
_DENIED = re.compile(r"\((?:-1743|-1744)\)|not authori[sz]ed", re.IGNORECASE)
_CLOSED_MIDWAY = re.compile(r"\(-1719\)")  # a window closed during the loop (not -1728: that is not transient)


APP_PATHS = {
    TERMINAL: (Path("/System/Applications/Utilities/Terminal.app"), Path("/Applications/Utilities/Terminal.app")),
    ITERM: (Path("/Applications/iTerm.app"), Path.home() / "Applications" / "iTerm.app"),
}


def default_installed(bundle: str) -> bool:
    """Is the app where macOS (Terminal) or its installer (iTerm2) puts it? A missing app is simply absent: asking
    it anything fails to compile (-1728), which is not an error worth reporting. iTerm2 kept somewhere else counts as
    not installed (documented)."""
    return any(p.is_dir() for p in APP_PATHS.get(bundle, ()))


def default_runner(argv: list[str]) -> subprocess.CompletedProcess[str]:
    return subprocess.run(argv, capture_output=True, text=True, timeout=TIMEOUT_S, check=False)


@dataclass(frozen=True)
class Session:
    app: str  # "Terminal" | "iTerm2"
    bundle: str
    window_id: int  # == CGWindowID
    key: str  # iTerm2: the session's GUID; Terminal: f"{window_id}:{tty}" (tabs have no id)
    tab_index: int
    tty: str  # "ttys003"
    kind: str = "unknown"  # claude | codex | shell | other | unknown (claude/codex: a hint, see the module notes)
    label: str = ""  # the phrase of your command that opened it (memory only, never from a title)


@dataclass(frozen=True)
class ProbeError:
    bundle: str
    code: str  # denied | timeout | error
    text: str
    spoken: str


@dataclass(frozen=True)
class Probe:
    sessions: list[Session]
    errors: list[ProbeError]


@dataclass(frozen=True)
class FrontShell:
    """What runs in the front tab of a terminal now."""

    tty: str
    pgid: int  # the foreground process group (0: none)
    kind: str

    @property
    def idle(self) -> bool:
        return self.kind == "shell"


def _base(comm: str) -> str:
    return comm.strip().rsplit("/", 1)[-1].lstrip("-")


def parse_list(bundle: str, out: str) -> list[Session]:
    """One app's list output -> sessions. Exact field count and formats per line; a bad line is dropped."""
    got: list[Session] = []
    for line in (out or "").splitlines()[:MAX_SESSIONS]:
        f = line.split("\t")
        if bundle == TERMINAL and len(f) == 4 and f[0] == "T":
            _, wid, ti, dev = f
            guid = ""
        elif bundle == ITERM and len(f) == 5 and f[0] == "I":
            _, wid, ti, guid, dev = f
            if not _GUID.fullmatch(guid):
                continue
        else:
            continue
        m = _TTY_DEV.fullmatch(dev)
        if not _WID.fullmatch(wid) or not _INDEX.fullmatch(ti) or m is None:
            continue
        tty = m.group(1)
        key = guid if bundle == ITERM else f"{wid}:{tty}"
        got.append(Session(APPS[bundle], bundle, int(wid), key, int(ti), tty))
    return got


@dataclass(frozen=True)
class _Proc:
    tty: str
    pid: int
    pgid: int
    tpgid: int
    ucomm: str
    ppid: int = 0
    parent: str = ""  # the parent's ucomm ("" when the parent is not in the ps output)


PS_ALL = ["ps", "-A", "-o", "tty=,pid=,ppid=,pgid=,tpgid=,ucomm="]


def parse_ps_all(out: str, ttys: set[str] | None) -> dict[str, list[_Proc]]:
    """`ps -A -o tty=,pid=,ppid=,pgid=,tpgid=,ucomm=` -> the FOREGROUND processes of each wanted tty (pgid ==
    tpgid), each with its parent's executable name. `ttys` None: every terminal tty ("ttys003")."""
    rows: list[tuple[str, int, int, int, int, str]] = []
    ucomm_of: dict[int, str] = {}
    for line in (out or "").splitlines():
        f = line.split(None, 5)
        if len(f) != 6 or not all(x.isdigit() for x in f[1:5]):
            continue
        ucomm_of[int(f[1])] = f[5].strip()
        if (f[0] in ttys) if ttys is not None else (_TTY.fullmatch(f[0]) is not None):
            rows.append((f[0], int(f[1]), int(f[2]), int(f[3]), int(f[4]), f[5].strip()))
    fg: dict[str, list[_Proc]] = {}
    for tty, pid, ppid, pgid, tpgid, ucomm in rows:
        p = _Proc(tty, pid, pgid, tpgid, ucomm, ppid=ppid, parent=ucomm_of.get(ppid, ""))
        if p.tpgid > 0 and p.pgid == p.tpgid:
            fg.setdefault(p.tty, []).append(p)
    return fg


def parse_ps_comm(out: str) -> dict[int, str]:
    comms: dict[int, str] = {}
    for line in (out or "").splitlines():
        f = line.strip().split(None, 1)
        if len(f) == 2 and f[0].isdigit():
            comms[int(f[0])] = _base(f[1])
    return comms


def _leader(procs: list[_Proc]) -> _Proc:
    return next((p for p in procs if p.pid == p.tpgid), min(procs, key=lambda p: p.pid))


def kind_of(procs: list[_Proc], comms: dict[int, str] | None) -> str:
    """shell only if EVERY foreground process's executable (ucomm) is a shell, the leader's comm is one too, AND the
    leader is the tab's login shell: its parent is `login` (Terminal and iTerm2 both start the tab's shell from
    `login`, as observed on recent macOS and current iTerm2). A shell started from another shell (`bash deploy.sh`
    waiting on `read`, a nested `zsh`, `zsh -c ...`) or with an unknown parent is "unknown": typed, you press Return.
    claude/codex from comm (argv[0]): the leader's, else any foreground member's. Nothing in front: unknown."""
    if not procs:
        return "unknown"
    if comms is None:
        return "unknown"
    lead = _leader(procs)
    lead_comm = comms.get(lead.pid, "")
    if all(_base(p.ucomm) in SHELLS for p in procs) and lead_comm in SHELLS:
        return "shell" if lead.parent == "login" else "unknown"
    if lead_comm in AGENTS:
        return lead_comm
    for p in sorted(procs, key=lambda p: p.pid):
        if comms.get(p.pid, "") in AGENTS:
            return comms[p.pid]
    return "other"


class SessionMemory:
    """Labels for sessions jarvis opened ("claude help"), in memory for this run only, at most MAX_LABELS."""

    def __init__(self) -> None:
        self._labels: dict[tuple[str, str], str] = {}

    def remember(self, bundle: str, key: str, label: str) -> None:
        if not key or bundle not in APPS:
            return
        self._labels.pop((bundle, key), None)
        self._labels[(bundle, key)] = label[:60]
        while len(self._labels) > MAX_LABELS:
            self._labels.pop(next(iter(self._labels)))

    def label(self, bundle: str, key: str) -> str:
        return self._labels.get((bundle, key), "")

    def prune(self, bundle: str, live: set[str]) -> None:
        for b, k in [x for x in self._labels if x[0] == bundle and x[1] not in live]:
            del self._labels[(b, k)]

    def __len__(self) -> int:
        return len(self._labels)


def parse_new_window(bundle: str, out: str) -> str:
    """The key of the session a new-window script made, from its return ("" when it cannot be read)."""
    f = (out or "").strip().split("\t")
    if bundle == TERMINAL and len(f) == 2 and _WID.fullmatch(f[0]) and (m := _TTY_DEV.fullmatch(f[1])):
        return f"{f[0]}:{m.group(1)}"
    if bundle == ITERM and len(f) == 3 and _WID.fullmatch(f[0]) and _GUID.fullmatch(f[1]) and _TTY_DEV.fullmatch(f[2]):
        return f[1]
    return ""


class SessionProbe:
    def __init__(self, runner: Runner | None = None, memory: SessionMemory | None = None,
                 installed: Callable[[str], bool] | None = None, clock: Callable[[], float] = time.monotonic):
        self.run = runner or default_runner
        self.installed = installed or default_installed
        self.clock = clock
        self._until: float | None = None
        self.memory = memory if memory is not None else SessionMemory()
        self.last_error: ProbeError | None = None  # the newest AppleScript failure, for a spoken next step

    def _osa(self, bundle: str, script: str, *args: str) -> tuple[str | None, ProbeError | None]:
        out, err = self._osa_once(bundle, script, *args)
        self.last_error = err
        return out, err

    def _osa_once(self, bundle: str, script: str, *args: str) -> tuple[str | None, ProbeError | None]:
        argv = ["osascript", "-e", script, *(["--", *args] if args else [])]
        app = APPS.get(bundle, "the terminal")
        for attempt in range(2):
            try:
                cp = self.run(argv)
            except subprocess.TimeoutExpired:
                return None, ProbeError(bundle, "timeout", f"{app} did not answer in time (is a permission question "
                                                            "open?)", TIMEOUT_SPOKEN)  # fmt: skip
            except OSError:
                return None, ProbeError(bundle, "error", "osascript could not start", ERROR_SPOKEN)
            if cp.returncode == 0:
                return cp.stdout or "", None
            err = cp.stderr or ""
            if _DENIED.search(err):
                why = f"jarvis may not control {app} (System Settings > Privacy & Security > Automation)"
                return None, ProbeError(bundle, "denied", why, AUTOMATION_SPOKEN[bundle])
            if not (_CLOSED_MIDWAY.search(err) and attempt == 0) or self._late():  # a window closed mid-loop: once more
                break
        code = re.search(r"\((-?\d{1,6})\)", cp.stderr or "")
        return None, ProbeError(bundle, "error", f"{app} answered with AppleScript error "
                                                 f"{code.group(1) if code else '?'}", ERROR_SPOKEN)  # fmt: skip

    def _ps(self, argv: list[str]) -> str | None:
        try:
            cp = self.run(argv)
        except (OSError, subprocess.TimeoutExpired):
            return None
        return cp.stdout if cp.returncode == 0 else None

    def _foreground(self, ttys: set[str] | None) -> tuple[dict[str, list[_Proc]], dict[int, str] | None] | None:
        """Foreground processes per tty and their comm; None when ps failed (every kind is then unknown)."""
        out = self._ps(PS_ALL)
        if out is None:
            return None
        fg = parse_ps_all(out, ttys)
        pids = sorted({p.pid for procs in fg.values() for p in procs})[:MAX_PS_PIDS]
        if not pids:
            return fg, {}
        out2 = self._ps(["ps", "-o", "pid=,comm=", "-p", ",".join(str(p) for p in pids)])
        return fg, (parse_ps_comm(out2) if out2 is not None else None)

    def foreground_kinds(self) -> dict[str, str] | None:
        """What runs in front on every terminal tty, from ps only (no AppleScript): {"ttys003": "claude", ...}.
        None when ps failed. claude/codex is a hint (argv[0]), as everywhere in this module."""
        fgc = self._foreground(None)
        if fgc is None:
            return None
        fg, comms = fgc
        return {tty: kind_of(procs, comms) for tty, procs in fg.items()}

    def _late(self) -> bool:
        return self._until is not None and self.clock() > self._until

    def sessions(self, until: float | None = None) -> Probe:
        """Every tab of both apps. `until` (on `clock`): past it, nothing more is asked (a slow app is reported as a
        timeout, ps is skipped and kinds are unknown)."""
        self._until = until
        try:
            return self._sessions()
        finally:
            self._until = None

    def _sessions(self) -> Probe:
        found: list[Session] = []
        errors: list[ProbeError] = []
        for bundle in (TERMINAL, ITERM):
            if not self.installed(bundle):  # absent: nothing to list, and no error
                continue
            if self._late():
                errors.append(ProbeError(bundle, "timeout", f"no time left to ask {APPS[bundle]}", TIMEOUT_SPOKEN))
                continue
            out, err = self._osa(bundle, LIST_SCRIPTS[bundle])
            if err is not None:
                errors.append(err)
                continue
            got = parse_list(bundle, out or "")
            self.memory.prune(bundle, {s.key for s in got})
            found.extend(got)
        if not found:
            return Probe([], errors)
        late = self._late()
        if late:  # no time left for ps: every kind is unknown, and that is said
            errors.append(ProbeError("", "timeout", "no time left to read the processes", TIMEOUT_SPOKEN))
        fgc = None if late else self._foreground({s.tty for s in found})
        out: list[Session] = []
        for s in found:
            if fgc is None:
                kind = "unknown"
            else:
                fg, comms = fgc
                if s.tty not in fg:
                    continue  # its tty is gone (closed since the list): skip it
                kind = kind_of(fg[s.tty], comms)
            out.append(replace(s, kind=kind, label=self.memory.label(s.bundle, s.key)))
        return Probe(out, errors)

    def front_tty(self, bundle: str) -> str | None:
        """The tty of the selected tab of the app's front window ("ttys003"), or None."""
        script = FRONT_TTY_SCRIPTS.get(bundle)
        if script is None:
            return None
        out, err = self._osa(bundle, script)
        if err is not None or out is None:
            return None
        m = _TTY_DEV.fullmatch(out.strip())
        return m.group(1) if m else None

    def front_shell(self, bundle: str) -> FrontShell | None:
        """What runs in the front tab of Terminal/iTerm2. None: cannot tell (another app, no permission, ps failed)."""
        tty = self.front_tty(bundle)
        if tty is None:
            return None
        fgc = self._foreground({tty})
        if fgc is None:
            return None
        fg, comms = fgc
        procs = fg.get(tty, [])
        if not procs or comms is None:
            return None
        return FrontShell(tty, procs[0].tpgid, kind_of(procs, comms))

    def select(self, s: Session) -> str:
        """Select the tab/session inside its window: "ok", "gone", or "error"."""
        args = (s.key,) if s.bundle == ITERM else (str(s.window_id), f"/dev/{s.tty}")
        out, err = self._osa(s.bundle, SELECT_SCRIPTS[s.bundle], *args)
        if err is not None or out is None:
            return "error"
        return "ok" if out.strip() == "ok" else "gone"


def session_order(s: Session) -> tuple:
    """The order sessions are listed and numbered in ("list terminal sessions"): stable, follows the window stack."""
    return s.bundle, s.window_id, s.tab_index, s.key


# --- spoken grammar (pure) ----------------------------------------------------------------------------------------
_KIND = r"(?P<k>claude(?: code)?|codex)"
_NOUN = r"(?:terminal|terminal window|session|one)"
_FOCUS_VERB = r"(?:switch to|go to|change to|jump to|take me to|bring up|focus(?: on)?|show me)"
_FOCUS_FORMS = (
    (re.compile(rf"{_FOCUS_VERB} {_KIND} {_NOUN}"), ""),
    (re.compile(rf"{_KIND} (?:terminal|session)"), ""),  # "the codex terminal" (normalised: "codex terminal")
    (re.compile(rf"(?:{_FOCUS_VERB} )?other {_KIND}(?: {_NOUN})?"), "other"),
    (re.compile(rf"(?:{_FOCUS_VERB} )?next {_KIND}(?: {_NOUN})?"), "next"),
    (re.compile(rf"(?:{_FOCUS_VERB} )?previous {_KIND}(?: {_NOUN})?"), "previous"),
)
_LIST_FORMS = (
    re.compile(rf"which terminals? (?:is|are) (?:running )?{_KIND}(?: running| in)?"),
    re.compile(rf"which terminals? (?:has|have) {_KIND}(?: running| open| in it)?"),
    re.compile(rf"where (?:is|s) {_KIND} running"),
    re.compile(rf"(?:list|show) {_KIND} (?:terminals|sessions)"),
)
# "go to the waiting one", "the one that is waiting": the newest terminal an agent alert came from (alerts.py). The
# whole utterance only; "the waiting room", "the one that is waiting for you" are not it.
_WAITING_NOUN = r"(?:one|terminal|session)"
_WAITING_FOCUS = re.compile(rf"(?:{_FOCUS_VERB} )?(?:waiting {_WAITING_NOUN}|{_WAITING_NOUN} (?:that is|that s|thats|"
                            r"which is) waiting)")
_WAITING_LIST = re.compile(r"what (?:is|s) waiting|whats waiting|which terminals? (?:is|are) waiting")
_LIST_ALL = re.compile(r"what (?:is|s) running in terminals?|whats running in terminals?|list terminal sessions"
                       r"|(?:list|show) sessions")


def parse_session_command(t: str) -> tuple[str, dict[str, str]] | None:
    """Normalised utterance (router.normalize: no "the"/"my") -> (tool, args) or None. Whole utterance only."""
    t = " ".join(t.split())
    if not t or len(t.split()) > 8:
        return None
    for rx, which in _FOCUS_FORMS:
        m = rx.fullmatch(t)
        if m:
            args = {"kind": m.group("k").split()[0]}
            return "focus_session", ({**args, "which": which} if which else args)
    for rx in _LIST_FORMS:
        m = rx.fullmatch(t)
        if m:
            return "terminal_sessions", {"kind": m.group("k").split()[0]}
    if _LIST_ALL.fullmatch(t):
        return "terminal_sessions", {}
    if _WAITING_FOCUS.fullmatch(t):
        return "focus_waiting", {}
    if _WAITING_LIST.fullmatch(t):
        return "list_waiting", {}
    return None


# "jarvis, tell claude fix the failing test" / "ask codex, why is the build slow": type that text ONCE into the agent's
# session (tools.Toolbox.tell_agent). The whole utterance only; the text keeps its casing and punctuation. A full stop
# after the name is accepted too (the recogniser writes one after a short pause).
MAX_TELL_CHARS = 500
TELL_MIN_WORDS = 2
_TELL = re.compile(r"(?:tell|ask)\s+(?P<k>claude(?:\s+code)?|codex)\s*[,:.]?\s+(?P<text>\S.*)", re.I | re.S)


# A first word that could answer an agent's menu (Claude Code picks an option by digit; codex takes y/a/n) or a first
# character that starts a slash command, bash mode (!), memory (#) or help (?). Such text is refused, never typed.
ANSWER_WORDS = frozenset(
    "y yes yeah yep n no nope a always allow approve deny ok okay sure accept reject "
    "zero one two three four five six seven eight nine ten".split()
)
ANSWER_CHARS = "/!#?"
ANSWER_LIKE_SPOKEN = "That could answer a prompt. Start with another word."
# "tell claude ..." / "ask codex ..." at the start of a phrase: what parse_tell_command reads first, so a custom
# phrase of that shape can never run (`jarvis command add` says so).
TELL_PREFIX = re.compile(r"(?:tell|ask)\s+(?:claude|codex)\b", re.I)


def _visible(text: str) -> str:
    return "".join(c for c in text if unicodedata.category(c) not in ("Cc", "Cf", "Zl", "Zp")).strip()


def answer_like(text: str) -> bool:
    """Does the text start like an answer to a prompt or a command? First character in ANSWER_CHARS, a first word
    that starts with a digit (any script: "２", "3rd", "1."), or a first word in ANSWER_WORDS (case-insensitive)."""
    t = _visible(text)
    if not t:
        return False
    if t[0] in ANSWER_CHARS or t[0].isdigit():
        return True
    first = re.split(r"[\s,.;:!?]+", t, maxsplit=1)[0].lower()
    return first in ANSWER_WORDS


@dataclass(frozen=True)
class TellRequest:
    kind: str  # claude | codex
    text: str  # as heard (casing kept); cleaned again before typing
    problem: str = ""  # "" | "short" (under TELL_MIN_WORDS words) | "wake" (the wake word is inside it) | "answer"


def parse_tell_command(utterance: str, wake: str = "") -> TellRequest | None:
    """The text after the wake word -> TellRequest, or None when it is not that shape. A request with a `problem` is
    refused, never typed and never sent to the model: "tell claude mac open gmail" is two commands in one sentence."""
    m = _TELL.fullmatch((utterance or "").strip())
    if not m:
        return None
    kind = m.group("k").split()[0].lower()
    text = m.group("text").strip()
    if len(re.findall(r"\w+", text)) < TELL_MIN_WORDS:
        return TellRequest(kind, text, "short")
    w = " ".join(wake.lower().split())
    if w and re.search(rf"(?<!\w){re.escape(w)}(?!\w)", text, re.I):
        return TellRequest(kind, text, "wake")
    if answer_like(text):
        return TellRequest(kind, text, "answer")
    return TellRequest(kind, text)
