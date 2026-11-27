#!/usr/bin/env python3
"""Real-Mac verification: measure macOS-only behaviour the tests cannot (skipped hardware tests) as PASS / FAIL / SKIP.

    .venv/bin/python scripts/verify_mac.py --yes --wait 5 --report

Opt-in and guarded. It refuses to start unless you pass --yes AND the screen is unlocked AND the keyboard and mouse
have been idle for 45 s (--wait N polls for that up to N minutes). It opens its OWN Terminal (and iTerm2, only if
iTerm2 is already running) windows, presses tab shortcuts and types one echo line into them, and closes exactly those
windows by their AppleScript window id: never Cmd+W, never a window it did not open. After every check it stops at
the first safety anomaly: a modifier key left held, the number of desktops changed, a new screenshot file, a window
it did not open gone, a window of its own left open, or the screen locked. It never starts claude or codex (`sleep 30`
stands in for "a program runs here"), never keeps audio, and writes a report only with --report (owner-only, under
~/.local/state/jarvis/, numbers, tty names and fixed markers only: no window titles, no terminal text).

Do not touch the keyboard or mouse while it runs (about a minute). Every check is independent; --only 1,4 runs some.
"""

from __future__ import annotations

import argparse
import contextlib
import datetime as dt
import json
import os
import platform
import re
import shlex
import shutil
import signal
import subprocess
import sys
import tempfile
import time
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path
from types import SimpleNamespace
from typing import Any

TERMINAL = "com.apple.Terminal"
ITERM = "com.googlecode.iterm2"
APP = {TERMINAL: "Terminal", ITERM: "iTerm2"}
MIN_IDLE_S = 45.0
WAIT_POLL_S = 5.0
REPORT_DIR = Path.home() / ".local" / "state" / "jarvis"
MARK_OK = "jarvis-verify-ok"
MARK_SECRET = "jarvis-verify-secret"  # noqa: S105  not a password; put in the hook's payload; must never reach alerts.jsonl
STAND_IN = "sleep 30"  # "a program, not a shell, runs here"; claude and codex are never started
REPO = Path(__file__).resolve().parent.parent
PASS, FAIL, SKIP, NOT_RUN = "PASS", "FAIL", "SKIP", "NOT RUN"
TOUCHED = "You touched the Mac; stopped."
ACTIVITY_SLACK_S = 0.25  # HID idle may lag our own clock by this much after one of our own synthetic keys


class SafetyStop(Exception):
    """A safety rule was hit: stop everything (after cleanup)."""


class NotFront(Exception):
    """Our own window is not the front window: nothing is pressed or typed."""


@dataclass
class Result:
    num: int
    name: str
    status: str = NOT_RUN
    measured: dict[str, Any] = field(default_factory=dict)
    note: str = ""
    stop: str = ""  # a safety stop raised by the check or by its cleanup


# --- report hygiene: numbers, booleans and a few fixed kinds of token only -------------------------------------------
_SAFE_KEY = re.compile(r"[a-z0-9_]{1,40}")
_SAFE_STR = re.compile(r"ttys\d{3,4}|jarvis-verify-[a-z]{1,12}|[a-z0-9_+\-.]{1,40}")


def clean_value(v: Any) -> Any:
    if v is None or isinstance(v, bool | int | float):
        return v
    if isinstance(v, str):
        return v if _SAFE_STR.fullmatch(v) else "[dropped]"
    if isinstance(v, list | tuple):
        return [clean_value(x) for x in list(v)[:20]]
    return "[dropped]"


def clean_measured(m: dict[str, Any]) -> dict[str, Any]:
    return {k: clean_value(v) for k, v in m.items() if isinstance(k, str) and _SAFE_KEY.fullmatch(k)}


# --- the safety gates --------------------------------------------------------------------------------------------
def gate_problems(yes: bool, locked: bool | None, idle_s: float | None, min_idle: float = MIN_IDLE_S) -> list[str]:
    """Why the harness must not start now (empty: it may). Unknown lock or idle state counts as a problem."""
    why = []
    if not yes:
        why.append("--yes was not given: this takes the keyboard for about a minute and opens and closes its own "
                   "terminal windows. Read the plan above, then run again with --yes.")
    if locked is None or locked:
        why.append("the screen is locked (or its state cannot be read): unlock the Mac first.")
    if idle_s is None or idle_s < min_idle:
        seen = "unknown" if idle_s is None else f"{idle_s:.0f} s"
        why.append(f"the keyboard and mouse were used recently (idle {seen}, needs {min_idle:.0f} s): leave the Mac "
                   "alone, or pass --wait 5 to wait up to five minutes for that.")
    return why


def wait_for_idle(mac: Any, minutes: float, sleep: Callable[[float], None] = time.sleep,
                  clock: Callable[[], float] = time.monotonic, out: Callable[[str], None] = print) -> bool:
    """Poll until unlocked and idle >= MIN_IDLE_S, at most `minutes`. True when ready."""
    deadline = clock() + max(0.0, minutes) * 60
    told = False
    while True:
        if not gate_problems(True, mac.locked(), mac.idle_s()):
            return True
        if clock() >= deadline:
            return False
        if not told:
            out(f"waiting up to {minutes:g} min for the Mac to be unlocked and idle for {MIN_IDLE_S:.0f} s ...")
            told = True
        sleep(WAIT_POLL_S)


# --- the harness ---------------------------------------------------------------------------------------------------
class Harness:
    def __init__(self, mac: Any, out: Callable[[str], None] = print, sleep: Callable[[float], None] = time.sleep,
                 clock: Callable[[], float] = time.monotonic):
        self.mac, self.out, self.sleep, self.clock = mac, out, sleep, clock
        self.owned: dict[str, set[int]] = {TERMINAL: set(), ITERM: set()}
        self.leftover: list[str] = []  # own windows that would not close
        self.baseline: dict[str, Any] = {}
        self._cleanups: list[Callable[[], None]] = []
        self.watch_activity = True  # off only for check 9, which moves the mouse itself
        self._quiet_since = clock()  # the user has not touched the Mac since this moment (on `clock`)
        mac.on_synthetic = self._note_synthetic  # the real Toolbox's own keys (Cmd+N) are ours, not the user's

    # windows ---------------------------------------------------------------------------------------------------
    def _adopt(self, bundle: str, wid: int) -> None:
        self.owned[bundle].add(wid)
        self._cleanups.append(lambda b=bundle, w=wid: self.close_own(b, w))

    def open_own(self, bundle: str) -> tuple[int, str]:
        """A new window of `bundle` through jarvis's own new-window script. Only the window the script itself names
        is ours: it must be new and (when the tabs can be read) hold the tty the script returned. Any other window
        that appeared meanwhile (you, or a window restore) is never touched; if ours cannot be told apart, stop."""
        before = self.mac.window_ids(bundle)
        try:
            got = self.mac.new_window(bundle)
        except Exception:
            if self.mac.window_ids(bundle) - before:
                raise SafetyStop(f"a new {APP[bundle]} window appeared but its id could not be read; touched none of "
                                 "the new windows (close it yourself)") from None
            raise
        new = self.mac.window_ids(bundle) - before
        if got is None or got[0] not in new:
            raise SafetyStop(f"could not tell which new {APP[bundle]} window is ours; touched none of the "
                             f"{len(new)} new window(s) (close them yourself)")
        try:
            ttys = self.mac.window_ttys(bundle, got[0])
        except Exception:  # noqa: BLE001  the id came from the script that made it, and it is new: that is enough
            ttys = [got[1]]
        if got[1] not in ttys:
            raise SafetyStop(f"the new {APP[bundle]} window's tty does not match; touched none of the new windows")
        self._adopt(bundle, got[0])
        return got

    def adopt_new(self, bundle: str, before: set[int]) -> list[int]:
        """After a keyboard new-window: exactly one new window is ours. None: the shortcut did not work. More than one:
        we cannot tell which, so none is touched and the run stops."""
        new = sorted(self.mac.window_ids(bundle) - before)
        if len(new) > 1:
            raise SafetyStop(f"Cmd+N left {len(new)} new {APP[bundle]} windows, not exactly one; touched none of them "
                             "(close the extra ones yourself)")
        for wid in new:
            self._adopt(bundle, wid)
        return new

    def close_own(self, bundle: str, wid: int) -> None:
        """Close one of OUR windows by id. Refuses any other window. Our `sleep` on its ttys is stopped first so
        the app has no running-process question to ask."""
        if wid not in self.owned.get(bundle, set()):
            raise SafetyStop(f"refused to close {APP.get(bundle, bundle)} window {wid}: this harness did not open it")
        if wid not in self.mac.window_ids(bundle):
            self.owned[bundle].discard(wid)
            return
        try:  # best effort: the window is closed even when its ttys cannot be read
            for tty in self.mac.window_ttys(bundle, wid):
                self.mac.stop_stand_in(tty)
        except Exception:  # noqa: BLE001, S110
            pass
        self.mac.close_window(bundle, wid)
        for _ in range(30):
            if wid not in self.mac.window_ids(bundle):
                self.owned[bundle].discard(wid)
                return
            self.sleep(0.1)
        self.leftover.append(f"{APP[bundle]} window {wid}")

    def ensure_front(self, bundle: str, wid: int, tries: int = 20) -> None:
        for _ in range(tries):
            if self.mac.frontmost() == bundle and self.mac.front_window(bundle) == wid:
                return
            self.sleep(0.1)
        raise NotFront(f"own {APP[bundle]} window was not in front")

    def press(self, bundle: str, wid: int, spec: str) -> None:
        """One chord into OUR front window: the user must not have come back, our window must be in front right
        before the key, and still in front right after it (else the key may have gone elsewhere: stop)."""
        if wid not in self.owned[bundle]:
            raise SafetyStop("refused to press keys: the front window is not ours")
        touched = self.user_activity()
        if touched:
            raise SafetyStop(touched)
        self.ensure_front(bundle, wid)
        self.mac.press(spec)
        self._note_synthetic()
        if self.mac.frontmost() != bundle or self.mac.front_window(bundle) != wid:
            raise SafetyStop(f"the front window changed while {spec} was pressed, so it may have reached another "
                             "window; stopped")
        self.sleep(0.4)

    def _note_synthetic(self) -> None:
        self._quiet_since = self.clock()

    def user_activity(self) -> str:
        """TOUCHED when the mouse moved from where it was at the start, or the keyboard/mouse were used more
        recently than our own last synthetic key (HID idle shorter than the time since then). "" otherwise."""
        if not self.watch_activity:
            return ""
        if self.mac.mouse_pos() != self.baseline.get("mouse"):
            return TOUCHED
        idle = self.mac.idle_s()
        if idle is None or idle + ACTIVITY_SLACK_S < self.clock() - self._quiet_since:
            return TOUCHED
        return ""

    def session_of(self, bundle: str, tty: str) -> Any:
        probe = self.mac.sessions()
        return next((s for s in probe.sessions if s.bundle == bundle and s.tty == tty), None)

    # running one check ------------------------------------------------------------------------------------------
    def cleanup(self) -> list[str]:
        """Run every queued cleanup, newest first; each one is tried even when another fails. A refused close
        (SafetyStop) is raised after all of them ran, never dropped."""
        failed, stops = [], []
        while self._cleanups:
            fn = self._cleanups.pop()
            try:
                fn()
            except SafetyStop as e:
                stops.append(str(e))
            except Exception as e:  # noqa: BLE001
                failed.append(type(e).__name__)
        if stops:
            raise SafetyStop("; ".join(stops))
        return failed

    def run_check(self, num: int, name: str, fn: Callable[[Result], None]) -> Result:
        res = Result(num, name)
        try:
            fn(res)
            if res.status == NOT_RUN:
                res.status = PASS
        except NotFront as e:
            res.status, res.note = FAIL, f"{e}; nothing was pressed there"
        except SafetyStop as e:
            res.status, res.stop = FAIL, str(e)
        except Exception as e:  # noqa: BLE001  the class only: a message could quote terminal text
            res.status, res.note = FAIL, f"error: {type(e).__name__}"
        finally:  # also on Ctrl+C
            try:
                failed = self.cleanup()
            except SafetyStop as e:
                failed, res.status = [], FAIL
                res.stop = "; ".join(x for x in (res.stop, str(e)) if x)
            if failed:
                res.note = (res.note + "; " if res.note else "") + f"cleanup errors: {', '.join(failed)}"
        return res

    # safety ----------------------------------------------------------------------------------------------------
    def take_baseline(self) -> None:
        self.baseline = {"desktops": self.mac.desktop_count(), "shots": self.mac.screenshots(),
                         "foreign": {b: self.mac.window_ids(b) for b in (TERMINAL, ITERM) if self.mac.running(b)},
                         "mouse": self.mac.mouse_pos()}
        idle = self.mac.idle_s()
        self._quiet_since = self.clock() - (idle if idle is not None else 0.0)

    def anomalies(self) -> list[str]:
        bad = []
        touched = self.user_activity()
        if touched:
            bad.append(touched)
        if self.mac.locked() is not False:
            bad.append("the screen locked")
        if self.mac.held_modifiers():
            bad.append("a modifier key is still held (press and release Shift, Control, Option and Command)")
        if self.mac.desktop_count() != self.baseline.get("desktops"):
            bad.append("the number of desktops changed")
        if self.mac.screenshots() - self.baseline.get("shots", set()):
            bad.append("a new screenshot file appeared")
        for bundle, ids in self.baseline.get("foreign", {}).items():
            if ids - self.mac.window_ids(bundle):
                bad.append(f"a {APP[bundle]} window this harness did not open is gone")
        if self.leftover:
            bad.append(f"own window(s) left open: {', '.join(self.leftover)} (close them by hand)")
        if any(self.owned.values()):
            bad.append("an own window was not closed")
        return bad

    # the checks -------------------------------------------------------------------------------------------------
    def c1_new_window(self, r: Result) -> None:
        if not self.mac.installed(TERMINAL):
            r.status, r.note = SKIP, "Terminal not installed"
            return
        wid, tty = self.open_own(TERMINAL)
        s = self.session_of(TERMINAL, tty)
        r.measured.update(script_window_id_ok=wid > 0, script_tty=tty, listed_by_probe=bool(s and s.window_id == wid))
        before = self.mac.window_ids(TERMINAL)
        kb = None
        try:
            kb = self.mac.toolbox()._open_terminal_window(SimpleNamespace(bundle=TERMINAL, app="terminal"))
        finally:
            new = self.adopt_new(TERMINAL, before)
        r.measured.update(keyboard_new_window=kb is None and len(new) == 1, keyboard_new_windows=len(new))
        if self.mac.running(ITERM):
            iw, it = self.open_own(ITERM)
            r.measured.update(iterm_window_id_ok=iw > 0, iterm_tty=it)
        else:
            r.measured["iterm"] = "skipped-not-running"
        ok = r.measured["script_window_id_ok"] and r.measured["listed_by_probe"] and r.measured["keyboard_new_window"]
        r.status = PASS if ok and r.measured.get("iterm_window_id_ok", True) else FAIL

    def c2_probe_kinds(self, r: Result) -> None:
        wid, tty = self.open_own(TERMINAL)
        self.sleep(0.5)
        idle = self.session_of(TERMINAL, tty)
        self.mac.run_in(TERMINAL, wid, STAND_IN)
        self.sleep(1.0)
        busy = self.session_of(TERMINAL, tty)
        r.measured.update(idle_kind=idle.kind if idle else None, stand_in_kind=busy.kind if busy else None)
        r.status = PASS if r.measured == {"idle_kind": "shell", "stand_in_kind": "other"} else FAIL

    def c3_focus(self, r: Result) -> None:
        wa, ta = self.open_own(TERMINAL)
        wb, _ = self.open_own(TERMINAL)  # now in front
        self.ensure_front(TERMINAL, wb)
        s = self.session_of(TERMINAL, ta)
        if s is None:
            raise RuntimeError("the probe did not list the window")
        failed, _ = self.mac.toolbox()._bring_session(s, self.clock() + 8.0)
        self.sleep(0.3)
        r.measured.update(bring_ok=failed is None, front_tty_matches=self.mac.front_tty(TERMINAL) == ta,
                          front_window_matches=self.mac.front_window(TERMINAL) == wa)
        r.note = "tab select + window focus + front-tty check of one own window, same desktop; kind matching untested"
        r.status = PASS if all(r.measured.values()) else FAIL

    def _tab_chords(self, r: Result, bundle: str, wid: int, chords: list[tuple[str, int]]) -> None:
        """Cmd+T, then each (chord, expected selected tab); read back over AppleScript; close only the extra tab."""
        n0, _ = self.mac.tabs(bundle, wid)
        self.press(bundle, wid, "cmd+t")
        n1, sel = self.mac.tabs(bundle, wid)
        r.measured["new_tab"] = n1 == n0 + 1 and sel == n1
        worked = []
        for spec, want in chords:
            self.press(bundle, wid, spec)
            got = self.mac.tabs(bundle, wid)[1]
            r.measured[_key(spec)] = got == want
            worked.append(got == want)
        if n1 > n0:  # the extra tab is inside our own window, so closing that window removes it in any case
            closed = self.mac.close_tab(bundle, wid, n1)
            self.sleep(0.4)
            r.measured["close_extra_tab_by_applescript"] = bool(closed) and self.mac.tabs(bundle, wid)[0] == n0
            if self.mac.tabs(bundle, wid)[0] > n0 and self.mac.select_tab(bundle, wid, n1):
                self.mac.run_in(bundle, wid, "exit")  # its own idle shell ends; the tab goes with it (profile allowing)
                self.sleep(0.6)
                r.measured["close_extra_tab_by_exit"] = self.mac.tabs(bundle, wid)[0] == n0
        r.measured["tabs_before"], r.measured["tabs_after_new"] = n0, n1
        r.status = PASS if r.measured["new_tab"] and all(worked) else FAIL

    def c4_terminal_tabs(self, r: Result) -> None:
        wid, _ = self.open_own(TERMINAL)
        self.ensure_front(TERMINAL, wid)
        self._tab_chords(r, TERMINAL, wid, [("cmd+shift+leftbracket", 1), ("cmd+shift+rightbracket", 2), ("cmd+1", 1)])
        sel = self.mac.select_tab(TERMINAL, wid, 2) if self.mac.tabs(TERMINAL, wid)[0] >= 2 else None
        if sel is not None:
            r.measured["applescript_select_tab"] = sel and self.mac.tabs(TERMINAL, wid)[1] == 2

    def c5_iterm_tabs(self, r: Result) -> None:
        if not self.mac.installed(ITERM) or not self.mac.running(ITERM):
            r.status, r.note = SKIP, "iTerm2 not running (start it to include it; this never launches it)"
            return
        wid, _ = self.open_own(ITERM)
        self.ensure_front(ITERM, wid)
        self._tab_chords(r, ITERM, wid, [("cmd+shift+leftbracket", 1), ("cmd+shift+rightbracket", 2), ("cmd+1", 1),
                                         ("cmd+2", 2)])

    def c6_idle_return(self, r: Result) -> None:
        """The real `_shell_idle` gate on our own tab. The echo line itself goes in through AppleScript into OUR
        window id (`do script`), not as keystrokes: typing could reach your window if focus moved in the gap
        between the front check and the keys. So this measures the gate's decision, not the Return key event."""
        wid, tty = self.open_own(TERMINAL)
        self.ensure_front(TERMINAL, wid)
        self.sleep(0.5)
        tb = self.mac.toolbox()
        r.measured["gate_idle"] = tb._shell_idle(TERMINAL)
        r.measured["gate_read_own_tab"] = self.mac.front_tty(TERMINAL) == tty
        if r.measured["gate_idle"] is True and r.measured["gate_read_own_tab"]:
            self.mac.run_in(TERMINAL, wid, f"echo {MARK_OK}")
        self.sleep(0.8)
        r.measured["marker_ran"] = _ran(self.mac.contents(TERMINAL, wid), MARK_OK)
        self.mac.run_in(TERMINAL, wid, STAND_IN)
        self.sleep(1.0)
        self.ensure_front(TERMINAL, wid)
        r.measured["gate_with_stand_in"] = tb._shell_idle(TERMINAL)
        r.measured["gate_read_own_tab_again"] = self.mac.front_tty(TERMINAL) == tty
        self.mac.stop_stand_in(tty)
        m = r.measured
        ok = m["gate_idle"] is True and m["gate_read_own_tab"] and m["marker_ran"] \
            and m["gate_with_stand_in"] is False and m["gate_read_own_tab_again"]
        r.status = PASS if ok else FAIL

    def c7_alert_hook(self, r: Result) -> None:
        wid, tty = self.open_own(TERMINAL)
        home = Path(tempfile.mkdtemp(prefix="jarvis-verify-"))
        self._cleanups.append(lambda: shutil.rmtree(home, ignore_errors=True))
        exe = Path(sys.executable).parent / "jarvis"
        payload = json.dumps({"hook_event_name": "Notification", "notification_type": "permission_prompt",
                              "message": MARK_SECRET, "cwd": str(home)})
        line = (f"printf '%s' {shlex.quote(payload)} | HOME={shlex.quote(str(home))} {shlex.quote(str(exe))} "
                "notify-hook claude")
        self.mac.run_in(TERMINAL, wid, line)
        path = home / ".local" / "state" / "jarvis" / "alerts.jsonl"
        raw = b""
        for _ in range(50):
            if path.exists() and (raw := path.read_bytes()):
                break
            self.sleep(0.1)
        rows = [json.loads(x) for x in raw.splitlines() if x.strip()]
        r.measured.update(lines=len(rows), tty_matches=bool(rows) and rows[-1].get("tty") == tty,
                          kind=rows[-1].get("kind") if rows else None,
                          message_text_absent=MARK_SECRET.encode() not in raw)
        r.status = PASS if len(rows) == 1 and r.measured["tty_matches"] and r.measured["kind"] == "permission" \
            and r.measured["message_text_absent"] else FAIL

    def c8_mic(self, r: Result) -> None:
        got = self.mac.mic_probe(1.5)
        r.measured.update({k: got.get(k) for k in ("opened", "blocks", "any_nonzero", "closed")})
        r.status = PASS if got.get("opened") and got.get("blocks", 0) > 0 and got.get("closed") else FAIL
        if r.status == PASS and not got.get("any_nonzero"):
            r.note = "only exact zeros: a muted microphone or the wrong default input"

    def c9_desktops(self, r: Result) -> None:
        rc, summary = self.mac.desktop_tests()
        r.measured.update(pytest_rc=rc, summary=_summary_token(summary))
        r.note = summary[:120] if re.fullmatch(r"[0-9a-z ,.=]+", summary or "") else ""
        passed = bool(re.search(r"\d+ passed", summary or ""))
        r.status = FAIL if rc not in (0, 5) else PASS if rc == 0 and passed else SKIP  # all skipped: not measured

    CHECKS = [(1, "Terminal new window (window id + tty)", "c1_new_window"),
              (2, "sessions probe: shell vs other", "c2_probe_kinds"),
              (3, "focus a session + front-tty check", "c3_focus"),
              (4, "Terminal tab chords", "c4_terminal_tabs"),
              (5, "iTerm2 tab chords", "c5_iterm_tabs"),
              (6, "idle-shell gate (shell vs program)", "c6_idle_return"),
              (7, "alert hook end to end (temp HOME)", "c7_alert_hook"),
              (8, "microphone open/close", "c8_mic"),
              (9, "desktops integration tests", "c9_desktops")]  # fmt: skip

    def run_all(self, only: set[int] | None, desktops: bool) -> tuple[list[Result], list[str]]:
        results = [Result(n, name) for n, name, _ in self.CHECKS]
        self.take_baseline()
        stop: list[str] = []
        for res, (num, name, meth) in zip(results, self.CHECKS, strict=True):
            if only and num not in only:
                res.status, res.note = SKIP, "not selected"
                continue
            if num == 9 and not desktops:
                res.status, res.note = SKIP, "pass --desktops to include it"
                continue
            if stop:
                continue
            if self.mac.locked() is not False:
                stop = ["the screen locked"]
                continue
            touched = self.user_activity()
            if touched:
                stop = [touched]
                continue
            if num == 9:
                self.watch_activity = False  # the desktop tests move the mouse themselves
            self.out(f"[{num}] {name} ...")
            done = self.run_check(num, name, getattr(self, meth))
            res.status, res.measured, res.note = done.status, clean_measured(done.measured), done.note
            if done.stop:
                res.note = (res.note + "; " if res.note else "") + done.stop
                stop = [done.stop]
                continue
            stop = self.anomalies()
            if stop:
                res.note = (res.note + "; " if res.note else "") + "SAFETY: " + "; ".join(stop)
        return results, stop


def _key(spec: str) -> str:
    return re.sub(r"[^a-z0-9]+", "_", spec.lower()).strip("_")


def _ran(contents: str, marker: str) -> bool:
    """Did the echo run? Its OUTPUT is a line that is exactly the marker (the typed line also holds `echo `)."""
    return any(line.strip() == marker for line in (contents or "").splitlines())


def _summary_token(s: str) -> str:
    m = re.search(r"(\d+) passed", s or "")
    return f"{m.group(1)}-passed" if m else "no-pass-count"


# --- output -------------------------------------------------------------------------------------------------------
def table(results: list[Result]) -> str:
    rows = [f"{'#':>2}  {'check':42}  {'result':7}  measured"]
    for r in results:
        meas = ", ".join(f"{k}={v}" for k, v in clean_measured(r.measured).items())
        rows.append(f"{r.num:>2}  {r.name:42}  {r.status:7}  {meas}" + (f"  ({r.note})" if r.note else ""))
    return "\n".join(rows)


def readme_summary(results: list[Result], when: str, macos: str) -> str:
    lines = [f"Observed on macOS by scripts/verify_mac.py ({when}, macOS {macos}):"]
    for r in results:
        if r.status in (PASS, FAIL):
            ok = [k for k, v in r.measured.items() if v is True]
            bad = [k for k, v in r.measured.items() if v is False]
            extra = (f" worked: {', '.join(ok)}." if ok else "") + (f" did not: {', '.join(bad)}." if bad else "")
            lines.append(f"- {r.name}: {r.status}.{extra}")
    skipped = [r.name for r in results if r.status in (SKIP, NOT_RUN)]
    if skipped:
        lines.append(f"- not measured this run: {'; '.join(skipped)}.")
    return "\n".join(lines)


def report_doc(results: list[Result], stop: list[str], when: str, macos: str) -> dict[str, Any]:
    return {"v": 1, "when": when, "macos": clean_value(macos), "stopped": bool(stop),
            "checks": [{"num": r.num, "status": r.status, "measured": clean_measured(r.measured)} for r in results]}


def write_report(doc: dict[str, Any], directory: Path | None = None) -> Path:
    """Owner-only (0600) in an owner-only directory; never through a symlink; a new file each run."""
    directory = directory or REPORT_DIR
    directory.mkdir(parents=True, exist_ok=True, mode=0o700)
    if directory.is_symlink() or directory.stat().st_uid != os.getuid():
        raise OSError("the report folder is not a plain folder of yours")
    os.chmod(directory, 0o700)
    path = directory / f"verify-mac-{doc['when'].replace(':', '')}.json"
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600)
    with os.fdopen(fd, "w") as f:
        json.dump(doc, f, indent=1)
        f.write("\n")
    return path


def plan_text(desktops: bool, iterm_running: bool) -> str:
    return "\n".join([
        "This will, on THIS Mac:",
        "  - open its own Terminal windows (launching Terminal if it is not running) and close exactly those, by id",
        "  - " + ("open its own iTerm2 windows too and close exactly those" if iterm_running
                  else "leave iTerm2 alone (it is not running; it is never launched)"),
        "  - press Cmd+N once (jarvis's keyboard new-window path), and Cmd+T, Cmd+Shift+[ / ], Cmd+1, Cmd+2 only "
        "while its own window is in front",
        f"  - ask the idle-shell gate about its own tab; send `echo {MARK_OK}` and `{STAND_IN}` there by AppleScript",
        "    (claude and codex are never started)",
        "  - run `jarvis notify-hook claude` once with a temporary HOME (your alerts file is not touched)",
        "  - open the microphone for 1.5 s (nothing is recorded or kept)",
        "  - " + ("run tests/test_desktops_integration.py (adds and removes desktops, uses TextEdit and the mouse)"
                  if desktops else "not touch desktops (pass --desktops for that)"),
        "It stops at the first safety problem, and as soon as you touch the keyboard or mouse.",
    ])  # fmt: skip


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    p = argparse.ArgumentParser(prog="verify_mac.py", description="Measure jarvis's real-Mac behaviour (opt-in).")
    p.add_argument("--yes", action="store_true", help="really run (without it: print the plan and why not, do nothing)")
    p.add_argument("--wait", type=float, default=0.0, metavar="MIN",
                   help="wait up to MIN minutes for the Mac to be unlocked and idle 45 s")
    p.add_argument("--report", action="store_true", help="write a JSON report under ~/.local/state/jarvis/ (0600)")
    p.add_argument("--only", default="", help="comma-separated check numbers, e.g. 1,4")
    p.add_argument("--desktops", action="store_true", help="also run the desktop integration tests (check 9)")
    a = p.parse_args(argv)
    try:
        a.only_set = {int(x) for x in a.only.split(",") if x.strip()} or None
    except ValueError:
        p.error("--only takes check numbers like 1,4")
    if a.only_set and not a.only_set <= set(range(1, 10)):
        p.error("--only: checks are numbered 1 to 9")
    if a.wait < 0 or a.wait > 60:
        p.error("--wait: 0 to 60 minutes")
    return a


def main(argv: list[str] | None = None, mac: Any = None, out: Callable[[str], None] = print,
         sleep: Callable[[float], None] = time.sleep, clock: Callable[[], float] = time.monotonic) -> int:
    args = parse_args(argv)
    if sys.platform != "darwin" and mac is None:
        out("verify_mac.py needs macOS.")
        return 2
    mac = mac or RealMac()
    out(plan_text(args.desktops, bool(mac.running(ITERM))))
    problems = gate_problems(args.yes, mac.locked(), mac.idle_s())
    if problems and args.yes and args.wait > 0 and wait_for_idle(mac, args.wait, sleep=sleep, clock=clock, out=out):
        problems = []
    if problems:
        out("Not starting:")
        for p in problems:
            out(f"  - {p}")
        return 2
    if mac.held_modifiers():
        out("Not starting: a modifier key is held right now. Press and release Shift, Control, Option and Command.")
        return 2
    h = Harness(mac, out=out, sleep=sleep, clock=clock)
    results, stop = h.run_all(args.only_set, args.desktops)
    when = dt.datetime.now(dt.UTC).strftime("%Y-%m-%dT%H:%M:%SZ")
    macos = mac.macos()
    out("")
    out(table(results))
    out("")
    out(readme_summary(results, when, macos))
    if stop:
        out(f"\nSTOPPED for safety: {'; '.join(stop)}")
        if any(TOUCHED in s for s in stop):
            left = h.leftover + [f"{APP[b]} window {w}" for b, ws in h.owned.items() for w in sorted(ws)]
            out(f"{TOUCHED} " + (f"Left open: {', '.join(left)}." if left else "Nothing was left open."))
    if args.report:
        out(f"report: {write_report(report_doc(results, stop, when, macos))}")
    return 1 if stop or any(r.status == FAIL for r in results) else 0


def send_chord(chord: Any, quartz: Any = None, sleep: Callable[[float], None] = time.sleep) -> None:
    """keys.send, but a Ctrl+C (or anything) between key-down and key-up still releases the key and every modifier."""
    from jarvis.screen import keys

    c = keys.parse_chord(chord) if isinstance(chord, str) else chord
    q = quartz
    if q is None:
        import Quartz as q
    try:
        keys.send(c, quartz=q, sleep=sleep)
    except BaseException:
        with contextlib.suppress(Exception):
            ev = q.CGEventCreateKeyboardEvent(None, c.keycode, False)
            q.CGEventSetFlags(ev, 0)
            q.CGEventPost(q.kCGHIDEventTap, ev)
        with contextlib.suppress(Exception):
            ev = q.CGEventCreate(None)
            q.CGEventSetType(ev, q.kCGEventFlagsChanged)
            q.CGEventSetFlags(ev, 0)
            q.CGEventPost(q.kCGHIDEventTap, ev)
        raise


# --- the real Mac (nothing below runs in the unit tests) ------------------------------------------------------------
_LIST_IDS = 'if application id "{b}" is not running then return ""\ntell application id "{b}" to get id of every window'


class OsaError(RuntimeError):
    pass


class RealMac:  # pragma: no cover - needs a real, unlocked Mac
    def __init__(self) -> None:
        from jarvis.sessions import SessionProbe

        self.probe = SessionProbe()
        self.on_synthetic: Callable[[], None] | None = None

    def mouse_pos(self) -> tuple[float, float] | None:
        try:
            import Quartz

            p = Quartz.CGEventGetLocation(Quartz.CGEventCreate(None))
            return round(float(p.x), 1), round(float(p.y), 1)
        except Exception:  # noqa: BLE001
            return None

    def osa(self, script: str, *args: str, timeout: float = 10.0) -> str:
        argv = ["osascript", "-e", script, *(["--", *args] if args else [])]
        cp = subprocess.run(argv, capture_output=True, text=True, timeout=timeout, check=False)
        if cp.returncode != 0:
            code = re.search(r"\((-?\d{1,6})\)", cp.stderr or "")
            raise OsaError(code.group(1) if code else "?")
        return (cp.stdout or "").strip()

    # state, read-only
    def locked(self) -> bool | None:
        try:
            import Quartz

            d = Quartz.CGSessionCopyCurrentDictionary()
            return None if d is None else bool(d.get("CGSSessionScreenIsLocked", False))
        except Exception:  # noqa: BLE001
            return None

    def idle_s(self) -> float | None:
        try:
            out = subprocess.run(["ioreg", "-c", "IOHIDSystem", "-d", "4"], capture_output=True, text=True,
                                 timeout=5, check=False).stdout
            m = re.search(r'"HIDIdleTime" = (\d+)', out)
            return int(m.group(1)) / 1e9 if m else None
        except (OSError, subprocess.TimeoutExpired):
            return None

    def held_modifiers(self) -> int:
        import Quartz  # the same reading as tests/test_desktops_integration.py's _held_modifiers

        return Quartz.CGEventSourceFlagsState(Quartz.kCGEventSourceStateHIDSystemState) & 0x00FF0000

    def desktop_count(self) -> int | None:
        from jarvis.desktops import MacDesktops

        lay = MacDesktops().layout()
        return None if lay is None else lay.count

    def screenshots(self) -> set[str]:
        folder = Path.home() / "Desktop"
        try:
            loc = subprocess.run(["defaults", "read", "com.apple.screencapture", "location"], capture_output=True,
                                 text=True, timeout=5, check=False).stdout.strip()
            if loc:
                folder = Path(os.path.expanduser(loc))
        except (OSError, subprocess.TimeoutExpired):
            pass
        try:
            return {p.name for p in folder.iterdir() if p.name.startswith(("Screenshot", "Screen Shot",
                                                                            "Screen Recording"))}
        except OSError:
            return set()

    def macos(self) -> str:
        return platform.mac_ver()[0] or "unknown"

    def installed(self, bundle: str) -> bool:
        from jarvis.sessions import default_installed

        return default_installed(bundle)

    def running(self, bundle: str) -> bool:
        return self.osa(f'application id "{bundle}" is running') == "true"

    def frontmost(self) -> str | None:
        from jarvis.typers import frontmost_bundle

        return frontmost_bundle()

    def window_ids(self, bundle: str) -> set[int]:
        if not self.running(bundle):
            return set()
        out = self.osa(_LIST_IDS.format(b=bundle))
        return {int(x) for x in re.findall(r"\d+", out)}

    def front_window(self, bundle: str) -> int | None:
        what = "front window" if bundle == TERMINAL else "current window"
        try:
            return int(self.osa(f'tell application id "{bundle}" to get id of {what}'))
        except (OsaError, ValueError):
            return None

    def front_tty(self, bundle: str) -> str | None:
        return self.probe.front_tty(bundle)

    def sessions(self) -> Any:
        return self.probe.sessions()

    def window_ttys(self, bundle: str, wid: int) -> list[str]:
        return [s.tty for s in self.sessions().sessions if s.bundle == bundle and s.window_id == wid]

    def tabs(self, bundle: str, wid: int) -> tuple[int, int]:
        """(number of tabs, 1-based index of the selected one) of one window."""
        if bundle == TERMINAL:
            script = ('on run argv\nset wid to (item 1 of argv) as integer\ntell application id "com.apple.Terminal"\n'
                      'set n to count tabs of window id wid\nset sel to 0\nrepeat with i from 1 to n\n'
                      'if selected of tab i of window id wid then set sel to i\nend repeat\nend tell\n'
                      'return (n as text) & "," & (sel as text)\nend run')
        else:
            script = ('on run argv\nset wid to (item 1 of argv) as integer\n'
                      'tell application id "com.googlecode.iterm2"\nset w to window id wid\n'
                      'set cur to id of current session of w\nset n to count tabs of w\nset sel to 0\n'
                      'repeat with i from 1 to n\nif (id of current session of tab i of w) is cur then set sel to i\n'
                      'end repeat\nend tell\nreturn (n as text) & "," & (sel as text)\nend run')
        n, sel = self.osa(script, str(wid)).split(",")
        return int(n), int(sel)

    def select_tab(self, bundle: str, wid: int, index: int) -> bool:
        s = next((x for x in self.sessions().sessions if x.bundle == bundle and x.window_id == wid
                  and x.tab_index == index), None)
        return s is not None and self.probe.select(s) == "ok"

    def close_tab(self, bundle: str, wid: int, index: int) -> bool:
        """Close tab `index` of OUR window `wid` over AppleScript (the caller owns the window)."""
        app = "com.apple.Terminal" if bundle == TERMINAL else "com.googlecode.iterm2"
        try:
            self.osa(f'on run argv\ntell application id "{app}" to close tab ((item 2 of argv) as integer) of '
                     'window id ((item 1 of argv) as integer)\nend run', str(wid), str(index))
            return True
        except OsaError:
            return False

    def close_window(self, bundle: str, wid: int) -> None:
        self.osa(f'on run argv\ntell application id "{bundle}" to close window id ((item 1 of argv) as integer)\n'
                 'end run', str(wid))

    def new_window(self, bundle: str) -> tuple[int, str] | None:
        from jarvis.sessions import parse_new_window
        from jarvis.tools import Toolbox

        out = self.osa(Toolbox._NEW_WINDOW_RUN[bundle], "true")
        key = parse_new_window(bundle, out)
        f = out.split("\t")
        if not key or not f[0].isdigit():
            return None
        return int(f[0]), f[-1].removeprefix("/dev/")

    def run_in(self, bundle: str, wid: int, text: str) -> None:
        """Run a line in the selected tab of OUR window (AppleScript; no key events)."""
        if bundle == TERMINAL:
            self.osa('on run argv\ntell application id "com.apple.Terminal" to do script (item 2 of argv) in '
                     'selected tab of window id ((item 1 of argv) as integer)\nend run', str(wid), text)
        else:
            self.osa('on run argv\ntell application id "com.googlecode.iterm2" to tell current session of '
                     'window id ((item 1 of argv) as integer) to write text (item 2 of argv)\nend run', str(wid), text)

    def contents(self, bundle: str, wid: int) -> str:
        if bundle == TERMINAL:
            return self.osa('on run argv\ntell application id "com.apple.Terminal" to get history of selected tab of '
                            'window id ((item 1 of argv) as integer)\nend run', str(wid))
        return self.osa('on run argv\ntell application id "com.googlecode.iterm2" to get contents of current session '
                        'of window id ((item 1 of argv) as integer)\nend run', str(wid))

    def stop_stand_in(self, tty: str) -> None:
        """SIGTERM the `sleep` this harness started on OUR tty (nothing else, nothing on another tty)."""
        if not re.fullmatch(r"ttys\d{3,4}", tty):
            return
        out = subprocess.run(["ps", "-t", tty, "-o", "pid=,ucomm="], capture_output=True, text=True, timeout=5,
                             check=False).stdout
        for line in out.splitlines():
            f = line.split()
            if len(f) == 2 and f[1] == "sleep" and f[0].isdigit():
                with contextlib.suppress(OSError):
                    os.kill(int(f[0]), signal.SIGTERM)
        time.sleep(0.3)

    def press(self, spec: str) -> None:
        send_chord(spec)

    def _toolbox_key(self, chord: Any) -> None:
        send_chord(chord)
        if self.on_synthetic is not None:
            self.on_synthetic()

    def toolbox(self) -> Any:
        from jarvis.tools import Toolbox

        return Toolbox(key_sender=self._toolbox_key)

    def mic_probe(self, seconds: float) -> dict[str, Any]:
        import threading

        from jarvis.audio import BlockStream

        stop = threading.Event()
        timer = threading.Timer(seconds, stop.set)
        got = {"opened": False, "blocks": 0, "any_nonzero": False, "closed": False}
        timer.start()
        try:
            for b in BlockStream().blocks(stop):
                got["opened"] = True
                if b is not None:
                    got["blocks"] += 1
                    got["any_nonzero"] = got["any_nonzero"] or bool((b != 0).any())
            got["closed"] = True  # the generator's finally closed the stream; no sample was kept
        finally:
            timer.cancel()
        return got

    def desktop_tests(self) -> tuple[int, str]:
        cp = subprocess.run([sys.executable, "-m", "pytest", "-q", "-p", "no:cacheprovider",
                             "tests/test_desktops_integration.py"], cwd=REPO, capture_output=True, text=True,
                            timeout=600, check=False, env={**os.environ, "JARVIS_MACOS_TESTS": "1"})  # fmt: skip
        tail = [ln for ln in (cp.stdout or "").splitlines() if ln.strip()]
        return cp.returncode, (tail[-1] if tail else "")


if __name__ == "__main__":
    raise SystemExit(main())
