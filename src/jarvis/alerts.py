"""Agent alerts: hear when a Claude Code or codex session needs you, and bring that terminal forward by voice.

Two halves, joined by one owner-only file of short JSON lines (~/.local/state/jarvis/alerts.jsonl):

* The hook (`jarvis notify-hook claude|codex`), run by Claude Code's Notification/Stop hooks and codex's `notify`.
  It keeps ONLY {kind, tty, project, time}: the kind from a fixed map, the tty from a walk up the parent processes
  (hooks have no terminal of their own), the project as a strict basename of the working folder. Message text, titles,
  session ids and transcripts are never stored. It always exits 0 and prints nothing: a Claude Stop hook that exits 2
  or prints a decision would change what Claude does.
* The watcher (in `jarvis --listen`): reads new lines, checks that claude/codex really runs in front on that tty,
  dedupes and rate-limits, and speaks a FIXED sentence ("Terminal 2 needs your permission."). Nothing from a payload
  is ever spoken. "jarvis, go to the waiting one" (tools.focus_waiting) only selects and focuses that tab: no keys, no
  approvals.
"""

from __future__ import annotations

import json
import os
import queue
import re
import stat
import subprocess
import sys
import threading
import time
from collections import deque
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

ALERTS_PATH = Path.home() / ".local" / "state" / "jarvis" / "alerts.jsonl"
SOURCES = ("claude", "codex")
KINDS = ("permission", "done", "idle")
MAX_INPUT = 4 * 1024 * 1024  # a Stop payload carries the last assistant message (often > 64 KB); bigger is dropped
MAX_LINE = 256  # bytes per line in the file, newline included
MAX_FILE = 64 * 1024  # the hook stops writing past this; the watcher rotates the file once it has read it all
MAX_WALK = 8  # parent processes looked at to find the terminal
TTY_RE = re.compile(r"ttys\d{1,4}", re.ASCII)
PROJ_RE = re.compile(r"[\w.-]{1,40}", re.ASCII)
PS_BIN = "/bin/ps"  # absolute: a hook runs with whatever PATH Claude or codex has

# (source, event) -> kind. Anything not listed is dropped.
CLAUDE_KINDS = {("Notification", "permission_prompt"): "permission", ("Notification", "idle_prompt"): "idle",
                ("Notification", "agent_completed"): "done", ("Stop", None): "done"}  # fmt: skip
CODEX_KINDS = {"agent-turn-complete": "done"}


def _uid() -> int:
    return os.getuid()


def default_ps(pid: int) -> str | None:
    """`ps -o ppid=,tty=,comm= -p PID` (one row), or None."""
    try:
        cp = subprocess.run([PS_BIN, "-o", "ppid=,tty=,comm=", "-p", str(int(pid))], capture_output=True, text=True,
                            timeout=2, check=False)  # fmt: skip
    except (OSError, subprocess.SubprocessError, ValueError):
        return None
    return cp.stdout if cp.returncode == 0 else None


def find_tty(ps: Callable[[int], str | None], start: int) -> str | None:
    """Walk up from `start` (the hook's parent) at most MAX_WALK processes; the first ttyNNN we meet is the
    terminal the agent runs in. Anything that is not exactly `ttys` + 1-4 digits is not a tty."""
    pid, seen = start, set()
    for _ in range(MAX_WALK):
        if pid <= 1 or pid in seen:
            return None
        seen.add(pid)
        out = ps(pid)
        if not out:
            return None
        rows = out.strip().splitlines()
        f = rows[0].split(None, 2) if len(rows) == 1 else []
        if len(f) < 2 or not f[0].isdigit():
            return None
        if TTY_RE.fullmatch(f[1]):
            return f[1]
        pid = int(f[0])
    return None


def project_of(cwd: Any) -> str | None:
    """The working folder's last part, if it is a plain name: ASCII letters, digits, `_ . -`, 1-40 characters, not
    only dots. Anything else (control characters, spaces, look-alike letters) is no project."""
    if not isinstance(cwd, str) or len(cwd) > 4096:
        return None
    name = cwd.rstrip("/").rsplit("/", 1)[-1]
    if not PROJ_RE.fullmatch(name) or not name.strip("."):
        return None
    return name


def kind_of_payload(source: str, data: Any) -> str | None:
    if not isinstance(data, dict):
        return None
    if source == "claude":
        event, ntype = data.get("hook_event_name"), data.get("notification_type")
        if not isinstance(event, str) or not (ntype is None or isinstance(ntype, str)):
            return None
        return CLAUDE_KINDS.get((event, ntype if event == "Notification" else None))
    if source == "codex":
        t = data.get("type")
        return CODEX_KINDS.get(t) if isinstance(t, str) else None
    return None


def event_line(source: str, kind: str, tty: str | None, proj: str | None, ts: float) -> bytes | None:
    row = {"v": 1, "src": source, "kind": kind, "tty": tty, "proj": proj, "ts": round(float(ts), 1)}
    line = (json.dumps(row, separators=(",", ":"), ensure_ascii=True) + "\n").encode("ascii")
    return line if len(line) <= MAX_LINE else None


def _own_dir(d: Path) -> bool:
    """Make `d` (mode 0700) if needed; True only if it is a real directory (not a symlink) owned by us."""
    try:
        d.mkdir(parents=True, exist_ok=True, mode=0o700)
        st = os.lstat(d)
    except OSError:
        return False
    if not stat.S_ISDIR(st.st_mode) or st.st_uid != _uid():
        return False
    if stat.S_IMODE(st.st_mode) != 0o700:
        os.chmod(d, 0o700, follow_symlinks=False)
    return True


def append_line(path: Path, line: bytes) -> bool:
    """One write, O_APPEND, never through a symlink, never into someone else's file, never past MAX_FILE."""
    if not _own_dir(path.parent):
        return False
    flags = os.O_WRONLY | os.O_APPEND | os.O_CREAT | os.O_NOFOLLOW | os.O_NONBLOCK  # NONBLOCK: a FIFO cannot hang us
    fd = os.open(path, flags, 0o600)
    try:
        st = os.fstat(fd)
        if not stat.S_ISREG(st.st_mode) or st.st_uid != _uid() or st.st_size + len(line) > MAX_FILE:
            return False
        if stat.S_IMODE(st.st_mode) != 0o600:
            os.fchmod(fd, 0o600)
        return os.write(fd, line) == len(line)
    finally:
        os.close(fd)


def _read_bounded(stdin: Any) -> bytes | None:
    if stdin is None:
        return None
    src = getattr(stdin, "buffer", stdin)
    data = src.read(MAX_INPUT + 1)
    if isinstance(data, str):
        data = data.encode("utf-8", "replace")
    return data if data is not None and len(data) <= MAX_INPUT else None


def hook_main(source: str, argv: list[str], stdin: Any, ps: Callable[[int], str | None] | None = None,
              clock: Callable[[], float] = time.time, path: Path | None = None, ppid: int | None = None) -> int:
    """`jarvis notify-hook claude|codex`. Always returns 0 and writes nothing to stdout, whatever it is given."""
    try:
        if source not in SOURCES:
            return 0
        if source == "claude":
            raw = _read_bounded(stdin)
        else:  # codex passes the JSON as the last argument
            raw = argv[-1].encode("utf-8", "replace") if argv and len(argv[-1]) <= MAX_INPUT else None
        if not raw:
            return 0
        try:
            data = json.loads(raw)
        except (ValueError, RecursionError):
            return 0
        kind = kind_of_payload(source, data)
        if kind is None:
            return 0
        proj = project_of(data.get("cwd"))
        del data, raw  # nothing else from the payload is used
        tty = find_tty(ps or default_ps, os.getppid() if ppid is None else ppid)
        line = event_line(source, kind, tty, proj, clock())
        if line is not None:
            append_line(path or ALERTS_PATH, line)
    except Exception:  # noqa: BLE001, S110  a hook must never fail, block or talk: Claude would act on it
        pass
    return 0


# --- the watcher (in `jarvis --listen`) -------------------------------------------------------------------------
ROTATE_AT = MAX_FILE // 2  # once everything up to here is read, the file is moved to alerts.jsonl.1
MAX_PER_TICK = 20  # alerts looked at per poll; the rest wait for the next one
MAX_READ = MAX_FILE  # bytes read per poll
STALE_S = 120.0  # older events are not news
FUTURE_S = 5.0  # a clock a little ahead is fine; further ahead is not a real event
DEDUPE_S = 30.0  # the same (terminal, kind) again within this is ignored
IDLE_AFTER_DONE_S = 120.0  # Claude's idle_prompt about 60 s after a turn ended says the same thing again
SPEAK_EVERY_S = 20.0  # at most one spoken alert in this many seconds, over all terminals
PER_HOUR = 6  # spoken alerts per terminal per hour
CUE_EVERY_S = 5.0  # a cue for an alert over the spoken limit, at most this often
WAITING_TTL_S = 30 * 60.0  # "go to the waiting one" forgets alerts older than this
MAX_WAITING = 16
# "tell claude" is refused while that tty may be at a permission prompt. Focusing it or having it in front does NOT
# clear this (you may not have answered yet): only a later done/idle event from the same tty, or this long.
PERMISSION_TTL_S = 10 * 60.0
ERROR_STREAK = 3  # the watcher's restart advice is printed after this many failures of one class in a row
SPEAK_WITHIN_S = 60.0  # a line that could not be said for this long (you were talking or dictating) is dropped
VERBS = {"permission": "needs your permission", "done": "is done", "idle": "is waiting"}
NAMES = {"claude": "Claude", "codex": "Codex"}


@dataclass(frozen=True)
class Alert:
    src: str  # claude | codex
    kind: str  # permission | done | idle
    tty: str | None
    proj: str | None
    ts: float


def parse_line(raw: bytes) -> Alert | None:
    """One line of the file -> Alert, only if it has exactly the format the hook writes. Forged extras, other
    versions, wrong types or values outside the fixed sets: None."""
    if len(raw) >= MAX_LINE:
        return None
    try:
        d = json.loads(raw, parse_constant=lambda c: None)  # NaN / Infinity are not times
    except (ValueError, UnicodeDecodeError, RecursionError):
        return None
    if not isinstance(d, dict) or set(d) != {"v", "src", "kind", "tty", "proj", "ts"}:
        return None
    v, src, kind, tty, proj, ts = (d[k] for k in ("v", "src", "kind", "tty", "proj", "ts"))
    if type(v) is not int or v != 1 or src not in SOURCES or kind not in KINDS:
        return None
    if not (tty is None or (isinstance(tty, str) and TTY_RE.fullmatch(tty))):
        return None
    if not (proj is None or project_of(proj) == proj):
        return None
    if type(ts) not in (int, float) or not 0 < ts < 1e11:
        return None
    return Alert(src, kind, tty, proj, float(ts))


def spoken_line(a: Alert, n: int | None, project: str | None) -> str:
    """The ONLY sentences alerts say: a number, a fixed word set, and your own name for the project (or nothing)."""
    verb = VERBS[a.kind]
    if n is not None:
        return f"Terminal {n}, {project}, {verb}." if project else f"Terminal {n} {verb}."
    who = f"A {NAMES[a.src]} session"
    return f"{who} in {project} {verb}." if project else f"{who} {verb}."


def project_names() -> dict[str, str]:
    """Your project commands -> {name to match (lower case): the name to say}. A project matches by its phrase or by
    its folder's name, and is said by its phrase: the spoken word is always yours, never the hook's."""
    try:
        from . import custom

        mine = custom.load()
    except Exception:  # noqa: BLE001  a broken commands file must not stop alerts
        return {}
    out: dict[str, str] = {}
    for phrase, c in mine.items():
        if c.kind == "project":
            out[phrase.lower()] = phrase
            out.setdefault(os.path.basename(c.value.rstrip("/")).lower(), phrase)
    return out


def parse_quiet(raw: str) -> tuple[int, int] | None:
    """JARVIS_ALERT_QUIET="22-08": hours (local) when alerts are printed, not heard."""
    m = re.fullmatch(r"\s*(\d{1,2})\s*-\s*(\d{1,2})\s*", raw or "")
    if not m:
        return None
    a, b = int(m.group(1)), int(m.group(2))
    return (a, b) if a < 24 and b < 24 and a != b else None


def in_quiet(quiet: tuple[int, int] | None, hour: int) -> bool:
    if quiet is None:
        return False
    a, b = quiet
    return a <= hour < b if a < b else hour >= a or hour < b


def alerts_disabled(env: Any = None) -> bool:
    env = os.environ if env is None else env
    return str(env.get("JARVIS_ALERTS", "")).strip().lower() in ("off", "0", "no", "false")


@dataclass(frozen=True)
class Notice:
    """What the listener shows (`text`, always) and says (`line`, a template; "" = not spoken)."""

    alert: Alert | None
    text: str
    line: str = ""
    cue: bool = True
    at: float | None = None  # when the watcher made it (time.monotonic); None: when the speaker took it


@dataclass(frozen=True)
class Waiting:
    src: str
    kind: str
    tty: str | None
    n: int | None
    proj: str | None
    at: float


class AlertBoard:
    """The terminals that asked for you and have not been looked at: newest last, one per terminal, bounded.
    Shared between the watcher thread and "go to the waiting one" (the listener thread), so it is locked."""

    def __init__(self, clock: Callable[[], float] = time.time):
        self._clock = clock
        self._lock = threading.Lock()
        self._items: list[Waiting] = []
        self._perm: dict[tuple[str, str | None], float] = {}  # (src, tty) -> when its permission prompt was seen

    def note(self, a: Alert) -> None:
        """The permission guard, kept apart from what is spoken or listed: a permission event marks its tty, a later
        done/idle event from the same tty clears it. resolve() (focus, tab in front) never touches it."""
        with self._lock:
            if a.kind == "permission":
                self._perm[(a.src, a.tty)] = self._clock()
                while len(self._perm) > MAX_WAITING:
                    self._perm.pop(next(iter(self._perm)))
            else:
                self._perm.pop((a.src, a.tty), None)

    def permission_pending(self, src: str, tty: str | None) -> bool:
        """May `src` on `tty` be sitting at a permission prompt? An alert without a tty counts for every tab."""
        now = self._clock()
        with self._lock:
            self._perm = {k: t for k, t in self._perm.items() if now - t <= PERMISSION_TTL_S}
            return (src, tty) in self._perm or (src, None) in self._perm

    def add(self, a: Alert, n: int | None) -> None:
        self.note(a)
        w = Waiting(a.src, a.kind, a.tty, n, a.proj, self._clock())
        with self._lock:
            self._items = [x for x in self._items if not (x.tty == a.tty and (a.tty or x.src == a.src))]
            self._items.append(w)
            del self._items[:-MAX_WAITING]

    def entries(self) -> list[Waiting]:
        now = self._clock()
        with self._lock:
            self._items = [x for x in self._items if now - x.at <= WAITING_TTL_S]
            return list(self._items)

    def newest(self) -> Waiting | None:
        got = self.entries()
        return got[-1] if got else None

    def resolve(self, tty: str | None, src: str = "") -> None:
        with self._lock:
            self._items = [x for x in self._items if not (x.tty == tty and (tty or x.src == src))]


def _private_dir(d: Path) -> bool:
    """A real folder (not a symlink), ours, and closed to everyone else."""
    try:
        st = os.lstat(d)
    except OSError:
        return False
    return stat.S_ISDIR(st.st_mode) and st.st_uid == _uid() and not stat.S_IMODE(st.st_mode) & 0o077


class AlertWatcher:
    """Reads new lines of the alerts file and decides what is said. poll() is called about once a second from a
    background thread; the terminals are only asked (ps, AppleScript) when a new alert arrived."""

    def __init__(self, path: Path | None = None, probe: Any = None, frontmost: Callable[[], str | None] | None = None,
                 clock: Callable[[], float] = time.time, projects: Callable[[], dict[str, str]] = project_names,
                 board: AlertBoard | None = None, quiet: tuple[int, int] | None = None,
                 hour: Callable[[], int] | None = None,
                 now: Callable[[], float] = time.monotonic):  # fmt: skip
        self.path = path or ALERTS_PATH
        if probe is None:
            from .sessions import SessionProbe

            probe = SessionProbe()
        if frontmost is None:
            from .typers import frontmost_bundle

            frontmost = frontmost_bundle
        self.probe, self.frontmost, self.clock, self.projects = probe, frontmost, clock, projects
        self.board = board if board is not None else AlertBoard(clock=clock)
        self.quiet, self.hour = quiet, hour or (lambda: time.localtime().tm_hour)
        self.now = now  # the speaker's clock: a Notice's age is measured from here, not from when it was taken
        self._offset: int | None = None  # None: not started (the first poll starts at the end of the file)
        self._problem = ""
        self._last: dict[tuple[str, str], float] = {}  # (terminal key, kind) -> when it was last accepted
        self._spoken_at = 0.0
        self._cued_at = 0.0
        self._per_hour: dict[str, deque[float]] = {}

    # --- the file -------------------------------------------------------------------------------------------------
    def _refuse(self, why: str) -> list[Notice]:
        if why == self._problem:
            return []
        self._problem = why
        return [Notice(None, f"alerts are paused: {self.path} {why}", cue=False)]

    def _check(self, st: os.stat_result) -> str:
        if stat.S_ISLNK(st.st_mode):
            return "is a symlink (remove it; jarvis makes a new one)"
        if not stat.S_ISREG(st.st_mode):
            return "is not a regular file"
        if st.st_uid != _uid():
            return "is not yours"
        if stat.S_IMODE(st.st_mode) & ~0o600:
            return "is readable or writable by others (it must be 0600)"
        return ""

    def _read(self) -> tuple[list[bytes], list[Notice]]:
        try:
            st = os.lstat(self.path)
        except FileNotFoundError:
            self._offset, self._problem = 0, ""  # created later by the hook: read it from the start
            return [], []
        except OSError:
            return [], []
        if not _private_dir(self.path.parent):
            return [], self._refuse("is in a folder that is not yours alone (it must be 0700)")
        why = self._check(st)
        if why:
            return [], self._refuse(why)
        try:
            fd = os.open(self.path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
        except OSError:
            return [], []
        try:
            fst = os.fstat(fd)
            if (fst.st_ino, fst.st_dev) != (st.st_ino, st.st_dev) or self._check(fst):
                return [], []  # swapped between the check and the open: try again next time
            self._problem = ""
            if self._offset is None:  # first look: what was there before the listener started is old news
                self._offset = fst.st_size
            if fst.st_size < self._offset:  # truncated or replaced: start again from the top
                self._offset = 0
            os.lseek(fd, self._offset, os.SEEK_SET)
            data = os.read(fd, min(fst.st_size - self._offset, MAX_READ))
        finally:
            os.close(fd)
        lines: list[bytes] = []
        used = 0
        valid = 0
        while used < len(data) and valid < MAX_PER_TICK:
            nl = data.find(b"\n", used)
            if nl < 0:
                if len(data) - used >= MAX_LINE:  # no newline in sight: garbage, skip it
                    used = len(data)
                break
            line = data[used:nl]
            used = nl + 1
            if line:
                lines.append(line)
                valid += parse_line(line) is not None
        self._offset += used
        self._rotate_if_done(fst.st_size)
        return lines, []

    def _rotate_if_done(self, size: int) -> None:
        if self._offset is not None and self._offset >= ROTATE_AT and self._offset >= size:
            try:
                os.replace(self.path, self.path.with_name(self.path.name + ".1"))
            except OSError:
                return
            self._offset = 0

    # --- deciding ---------------------------------------------------------------------------------------------------
    def poll(self) -> list[Notice]:
        lines, out = self._read()
        if not lines:
            return out
        now = self.clock()
        ctx: dict[str, Any] = {}
        for raw in lines:
            a = parse_line(raw)
            if a is None:
                continue
            n = self._consider(a, now, ctx)
            if n is not None:
                out.append(n)
        return out

    def _kinds(self, ctx: dict[str, Any]) -> dict[str, str] | None:
        if "kinds" not in ctx:
            try:
                ctx["kinds"] = self.probe.foreground_kinds()
            except Exception:  # noqa: BLE001
                ctx["kinds"] = None
        return ctx["kinds"]

    def _number(self, tty: str, ctx: dict[str, Any]) -> int | None:
        """The terminal's number in "list terminal sessions" (Terminal and iTerm2 tabs, in a stable order)."""
        if "sessions" not in ctx:
            from .sessions import session_order

            try:
                probe = self.probe.sessions(until=self.probe.clock() + 4.0)
                ctx["sessions"] = sorted(probe.sessions, key=session_order)
            except Exception:  # noqa: BLE001
                ctx["sessions"] = []
        return next((i for i, s in enumerate(ctx["sessions"], 1) if s.tty == tty), None)

    def _in_front(self, tty: str, ctx: dict[str, Any]) -> bool:
        if "front" not in ctx:
            from .sessions import APPS

            try:
                fb = self.frontmost() or ""
                ctx["front"] = self.probe.front_tty(fb) if fb in APPS else None
            except Exception:  # noqa: BLE001
                ctx["front"] = None
        return ctx["front"] == tty

    def _consider(self, a: Alert, now: float, ctx: dict[str, Any]) -> Notice | None:
        if now - a.ts > STALE_S or a.ts - now > FUTURE_S:
            return None
        key = a.tty or f"?{a.src}"
        if now - self._last.get((key, a.kind), -1e18) < DEDUPE_S:
            return None
        if a.kind == "idle" and now - self._last.get((key, "done"), -1e18) < IDLE_AFTER_DONE_S:
            return None
        kinds = self._kinds(ctx)
        if kinds is None:  # cannot see what runs where: say nothing rather than trust the line
            return None
        if (kinds.get(a.tty) != a.src) if a.tty else (a.src not in kinds.values()):
            return None  # that terminal does not run claude/codex in front (closed, exited, or a forged line)
        self._last[(key, a.kind)] = now
        if a.tty and self._in_front(a.tty, ctx):
            self.board.note(a)  # not spoken (you are looking at it), but the "tell claude" guard still holds
            self.board.resolve(a.tty)
            return None  # you are looking at it
        n = self._number(a.tty, ctx) if a.tty else None
        self.board.add(a, n)
        names = self.projects() if a.proj else {}
        project = names.get(a.proj.lower()) if a.proj else None
        line = spoken_line(a, n, project)
        where = ", ".join(x for x in (a.src, a.tty or "terminal unknown", a.proj or "") if x)
        text = f"{line} ({where})"
        if in_quiet(self.quiet, self.hour()):
            return Notice(a, text, "", cue=False, at=self.now())
        hour = self._per_hour.setdefault(key, deque())
        while hour and now - hour[0] >= 3600:
            hour.popleft()
        if now - self._spoken_at >= SPEAK_EVERY_S and len(hour) < PER_HOUR:
            self._spoken_at = now
            hour.append(now)
            return Notice(a, text, line, at=self.now())
        cue = now - self._cued_at >= CUE_EVERY_S
        if cue:
            self._cued_at = now
        return Notice(a, text, "", cue=cue, at=self.now())


class AlertSpeaker:
    """In the listener thread: takes a Notice, shows it, plays the cue, then (once the cue has finished and you are not
    talking or dictating) says its line. Never two sounds at once; the mic is muted while either plays (Feedback)."""

    def __init__(self, fb: Any, notices: queue.Queue, clock: Callable[[], float] = time.monotonic,
                 board: AlertBoard | None = None):
        self.fb, self.notices, self.clock, self.board = fb, notices, clock, board
        self._cur: Notice | None = None
        self._since = 0.0
        self._cued = False

    def _still_waiting(self, n: Notice) -> bool:
        if self.board is None or n.alert is None:
            return True
        a = n.alert
        return any(w.tty == a.tty and w.src == a.src and w.kind == a.kind for w in self.board.entries())

    def step(self, busy: bool) -> str | None:
        """Returns the text to show when a new notice is taken, else None."""
        shown = None
        if self._cur is None:
            try:
                self._cur = self.notices.get_nowait()
            except queue.Empty:
                return None
            at = self._cur.at
            self._since, self._cued, shown = (self.clock() if at is None else at), not self._cur.cue, self._cur.text
            if not self._cur.line and not self._cur.cue:
                self._cur = None
                return shown
        cur = self._cur
        if self.clock() - self._since > SPEAK_WITHIN_S or not self._still_waiting(cur):
            self._cur = None  # too old to be news (counted from when it happened), or you already looked at it
            return shown
        if busy or self.fb.muted():
            return shown
        if not self._cued:
            self.fb.cue("waiting")
            self._cued = True
            if not cur.line:
                self._cur = None
            return shown
        say = getattr(self.fb, "say_alert", None)
        if callable(say):
            say(cur.line)
        self._cur = None
        return shown


def _to_terminal(line: str) -> None:
    print(line, file=sys.stderr, flush=True)


@dataclass
class AlertService:
    """The watcher thread plus the speaker, as `jarvis --listen` runs them."""

    watcher: AlertWatcher
    speaker: AlertSpeaker
    stop: threading.Event = field(default_factory=threading.Event)
    interval_s: float = 1.0
    report: Callable[[str], None] = _to_terminal  # one line per kind of watcher error, class name only

    def start(self) -> AlertService:
        threading.Thread(target=self._run, name="jarvis-alerts", daemon=True).start()
        return self

    def _run(self) -> None:
        backlog: deque[Notice] = deque()  # taken from the file but not yet queued (the queue was full)
        reported: set[str] = set()
        streak, last = 0, ""  # the same error class this many ticks in a row: a one-off is not worth a restart
        while not self.stop.wait(self.interval_s):
            try:
                if not backlog:  # no new poll (the file offset stays put) until every notice taken so far is queued
                    backlog.extend(self.watcher.poll())
                streak, last = 0, ""
                while backlog:
                    self.speaker.notices.put_nowait(backlog[0])
                    backlog.popleft()
            except queue.Full:
                pass  # the rest stay in the backlog for the next tick
            except Exception as e:  # noqa: BLE001  alerts must never take the listener down, but must not fail unseen
                name = type(e).__name__  # never the message: it can hold a path or file contents
                streak, last = (streak + 1 if name == last else 1), name
                if streak >= ERROR_STREAK and name not in reported and len(reported) < 8:
                    reported.add(name)
                    try:
                        self.report(f"[alerts] watcher error {name}; restart jarvis --listen")
                    except Exception:  # noqa: BLE001, S110  a closed terminal must not end the thread either
                        pass

    def step(self, busy: bool) -> str | None:
        return self.speaker.step(busy)
