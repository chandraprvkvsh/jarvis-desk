"""Audio cues, spoken failures, optional spoken replies, and an activity log. All local; nothing leaves the Mac.

What is heard: a cue for everything; a FAILED command's own fixed line ("Answer keys are off. Run: ...") by default, so
a refusal is not just a Basso sound; successes are spoken only with --speak; --quiet turns all of it off. Only lines our
code wrote are ever spoken (never page or window titles, URLs or what the model said), and the same failure line at
most once per FAILURE_REPEAT_S seconds."""

from __future__ import annotations

import json
import os
import re
import stat
import subprocess
import time
from collections.abc import Callable
from pathlib import Path
from typing import Any

SOUNDS = Path("/System/Library/Sounds")
CUES = {  # event -> (system sound, seconds the mic is muted so we don't hear ourselves)
    "awake": ("Pop", 0.45),
    "ok": ("Tink", 0.35),
    "error": ("Basso", 0.7),
    "nothing": ("Funk", 0.4),  # understood, but no action was taken
    "start_typing": ("Glass", 0.8),
    "stop_typing": ("Bottle", 0.7),
    "waiting": ("Purr", 0.8),  # a Claude/codex terminal needs you (alerts)
}
LOG_PATH = Path.home() / ".local" / "state" / "jarvis" / "activity.jsonl"
FAILURE_REPEAT_S = 10.0  # the same failure line is spoken at most once in this many seconds (a loop must not nag)


class Feedback:
    def __init__(self, enabled: bool = True, speak: bool = False, popen=subprocess.Popen, clock=time.monotonic,
                 failures: bool = True, backend: Any = "env"):
        # backend: a linux_voice.LinuxFeedbackBackend, None (the macOS afplay/say path), or "env": Linux with
        # JARVIS_TTS_ENGINE / JARVIS_CUE_PLAYER set uses the Linux backend; everything else is unchanged.
        if backend == "env":
            from .linux_voice import feedback_backend

            backend = feedback_backend()
        self._linux = backend
        # enabled=False (--quiet): nothing at all. speak (--speak): every reply. failures: failed commands' own lines.
        self.enabled, self.speak, self.failures = enabled, speak, failures
        self._failed_at: dict[str, float] = {}
        self._popen, self._clock = popen, clock
        self._muted_until = 0.0
        self._proc: Any = None
        self._ended_at = 0.0

    def muted(self) -> bool:
        """True while a cue or spoken reply is playing (until the process actually exits, plus a short tail), so the
        listener cannot hear the assistant. A time estimate alone is not enough: speech can run far longer."""
        if self._proc is not None:
            poll = getattr(self._proc, "poll", None)
            if poll is not None and poll() is None:
                return True
            if self._ended_at == 0.0:
                self._ended_at = self._clock()
            if self._clock() < self._ended_at + 0.4:
                return True
        return self._clock() < self._muted_until

    def _play(self, argv: list[str], seconds: float) -> None:
        self._muted_until = max(self._muted_until, self._clock() + seconds)
        try:
            self._proc = self._popen(argv, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
            self._ended_at = 0.0
        except OSError:
            pass

    def _play_say(self, text: str, seconds: float) -> None:
        """Speak one already-sanitized line: `say` on macOS, the configured engine on Linux (none: silence)."""
        if self._linux is None:
            self._play(["say", "--", text], seconds)
            return
        self._muted_until = max(self._muted_until, self._clock() + seconds)
        try:
            proc = self._linux.start_say(text, self._popen)
        except OSError:
            return
        if proc is not None:
            self._proc, self._ended_at = proc, 0.0

    def cue(self, name: str) -> None:
        if not self.enabled or name not in CUES:
            return
        sound, seconds = CUES[name]
        if self._linux is not None:
            argv = self._linux.cue_argv(name)
            if argv is not None:
                self._play(argv, seconds)
            return
        self._play(["afplay", str(SOUNDS / f"{sound}.aiff")], seconds)

    def say(self, text: str) -> None:
        if not (self.enabled and self.speak) or not text.strip():
            return
        text = speakable_text(text)
        if not text:
            return
        self._play_say(text, 0.6 + 0.45 * len(text.split()))  # rough floor; muted() waits for the process

    def say_failure(self, text: str) -> None:
        """A failed command's fixed line (from our code, never outside text): heard by default, not only with --speak,
        so a refusal says what to do next. The same line is not repeated within FAILURE_REPEAT_S seconds."""
        if not (self.enabled and (self.speak or self.failures)) or not text.strip():
            return
        line = speakable_text(text)
        if not line:
            return
        now = self._clock()
        self._failed_at = {k: t for k, t in self._failed_at.items() if now - t < FAILURE_REPEAT_S}
        if line in self._failed_at:
            return
        self._failed_at[line] = now
        self._play_say(line, 0.6 + 0.45 * len(line.split()))

    def say_alert(self, text: str) -> None:
        """An agent alert's fixed template ("Terminal 2 is done."): heard unless --quiet, like a failure line. The
        rate limits live in the watcher (alerts.py)."""
        if not self.enabled:
            return
        line = speakable_text(text)
        if line:
            self._play_say(line, 0.6 + 0.45 * len(line.split()))


_SAY_DIRECTIVES = re.compile(r"\[\[.*?\]\]")  # `say` obeys embedded commands such as [[slnc 6000]]
_URLISH = re.compile(r"https?://\S+|\b[\w-]+(?:\.[\w-]+)+/\S*")


def speakable_text(text: str) -> str:
    """What may be read aloud: no embedded `say` directives, no URLs, no option-like leading dash, one short line."""
    text = text.replace("\x00", "")[:600]  # bound the work: the regexes below are not meant for megabyte inputs
    t = _SAY_DIRECTIVES.sub(" ", text.splitlines()[0] if text else "")
    t = _URLISH.sub(" link ", t).replace("[[", " ").replace("]]", " ")
    t = re.sub(r"^[\s-]+", "", re.sub(r"\s+", " ", t))  # all leading dashes and spaces, e.g. "- - x" -> "x"
    return t[:160]


MAX_LOG_BYTES = 1_000_000
READ_TAIL_BYTES = 262_144  # `recent` reads only the end of a file: a few thousand entries, never the whole megabyte


class ActivityLog:
    """JSON lines, owner-only, rotated at 1 MB (one old file kept). Records WHAT happened, not what you said: tool
    names, counts, and for ordinary commands a short copy of the command. Email commands are recorded as
    "[email command]" and dictated text is NEVER written, because both can contain anything."""

    def __init__(self, path: Path | None = None, clock: Callable[[], float] = time.time):
        self.path, self._clock = path or LOG_PATH, clock  # resolved at call time so tests can redirect LOG_PATH

    def record(self, kind: str, **fields: Any) -> None:
        try:
            self.path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
            os.chmod(self.path.parent, 0o700)  # also tightens a directory that already existed
            try:
                if self.path.stat().st_size > MAX_LOG_BYTES:
                    os.replace(self.path, self.path.with_suffix(".jsonl.1"))
            except OSError:
                pass
            fd = os.open(self.path, os.O_WRONLY | os.O_CREAT | os.O_APPEND | os.O_NOFOLLOW, 0o600)
            with os.fdopen(fd, "a", encoding="utf-8") as f:
                f.write(json.dumps({"ts": round(self._clock(), 2), "kind": kind, **fields}, ensure_ascii=False) + "\n")
        except OSError:
            pass  # logging must never break voice control

    def _tail(self, path: Path) -> list[Any] | None:
        """The parsed JSON objects in the last READ_TAIL_BYTES of one file. None: it exists but cannot be read, or is
        not a plain file or holds no readable entry at all. A file that does not exist is simply empty."""
        try:
            # no link is followed, and O_NONBLOCK: opening a FIFO for reading would otherwise wait for a writer forever
            fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
        except FileNotFoundError:
            return []
        except OSError:
            return None
        try:
            with os.fdopen(fd, "rb") as f:
                size = os.fstat(f.fileno()).st_size
                if not stat.S_ISREG(os.fstat(f.fileno()).st_mode):
                    return None
                f.seek(max(0, size - READ_TAIL_BYTES))
                data = f.read(READ_TAIL_BYTES)
        except OSError:  # includes a directory where the file should be
            return None
        lines = data.decode("utf-8", "replace").splitlines()
        if size > READ_TAIL_BYTES:
            lines = lines[1:]  # the first line of a tail is cut in the middle
        found: list[Any] = []
        for ln in lines:
            try:
                obj = json.loads(ln)
            except (ValueError, RecursionError):  # not JSON, or nested too deeply to parse: skip the line
                continue
            if isinstance(obj, dict):
                found.append(obj)
        return found if found or not data.strip() else None

    def recent(self, limit: int, skip_tools: frozenset[str] = frozenset()) -> list[dict[str, Any]] | None:
        """The last `limit` "command" entries, oldest first. Entries whose calls are all in `skip_tools` are left out.
        [] when there is no log or nothing in it; None when the log cannot be read. Read-only; never writes."""
        got: list[dict[str, Any]] = []
        for path in (self.path, self.path.with_suffix(".jsonl.1")):  # the rotated file only when this one is short
            found = self._tail(path)
            if found is None:
                if path == self.path:
                    return None
                continue  # an unreadable OLD file only means less history
            mine = [e for e in found if e.get("kind") == "command" and not _only(e.get("calls"), skip_tools)]
            got = mine + got
            if len(got) >= limit:
                break
        return got[-limit:] if limit > 0 else []


def _only(calls: Any, names: frozenset[str]) -> bool:
    if not (names and isinstance(calls, list) and calls):
        return False
    return all(isinstance(c, str) and c in names for c in calls)  # a call that is not a string cannot be hashed
