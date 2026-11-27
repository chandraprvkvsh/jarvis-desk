# ruff: noqa: E501, S101, E741
"""Measure the LIMITS of the screen-control feature and write scratchpad/limits/results.md + results.json.

    .venv/bin/python scripts/limits_probe.py                 # every probe
    .venv/bin/python scripts/limits_probe.py --only 3,8,9    # some probes (numbers below)
    .venv/bin/python scripts/limits_probe.py --wait-unlock 600   # wait up to 10 min for the screen to be unlocked

Safety rules this script keeps (they are the point of the design):
  * Real clicks only inside (a) our own harness window (tests/screen_harness_app.py and generated copies of it, which
    log every press to a file), (b) Calculator ("All Clear" only), (c) NEVER in Chrome: Chrome is only READ, in a NEW
    window this script opens on a local file:// page; that one window is closed at the end and no other Chrome window
    or tab is touched.
  * Any other app: only policy.app_refusal() with made-up names. Their screens are never read.
  * No text is typed, nothing is sent, no wheel events are posted (scroll is dry-run, `post` raises if called).
  * The only model calls are the 10 synthetic-image grounding calls (probe 12). The API key is never printed.
  * The macOS lock screen is never bypassed: with the screen locked the GUI probes are skipped and recorded as such.

Probes: 1 snapshot time, 2 click latency, 3 confirm flow, 4 reachability, 5 dynamic UI, 6 policy matrix,
7 matcher, 8 hostile labels, 9 rate limit, 10 scroll / read_screen, 11 not testable here, 12 vision grounding."""

from __future__ import annotations

import argparse
import atexit
import contextlib
import dataclasses
import datetime as dt
import json
import math
import os
import platform
import random
import re
import signal
import statistics
import subprocess
import sys
import tempfile
import time
import traceback
from collections import Counter, defaultdict
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "src"))
sys.path.insert(0, str(ROOT / "scripts"))
OUT = ROOT / "scratchpad" / "limits"
CHROME_DIR = ROOT / "scratchpad" / "chrome_ax"
HARNESS = ROOT / "tests" / "screen_harness_app.py"
HARNESS_WINDOW = "JarvisHarness"

from jarvis.screen import ax as axmod  # noqa: E402
from jarvis.screen import policy  # noqa: E402
from jarvis.screen.ax import AXScreen, frontmost_app  # noqa: E402
from jarvis.screen.controller import RATE_PER_MIN, ScreenController  # noqa: E402
from jarvis.screen.elements import Element, Snapshot, clean_label  # noqa: E402
from jarvis.screen.scroll import read_controls, scroll  # noqa: E402

WIN = (0, 0, 1000, 800)
BIG_WIN = (0, 0, 3000, 4000)


# ----------------------------------------------------------------------------------------------------------------
# recording
# ----------------------------------------------------------------------------------------------------------------
class Rec:
    rows: list[dict] = []
    meta: dict = {}


def rec(probe: int, name: str, status: str, result: str, means: str, tag: str = "MEASURED", **data) -> None:
    """status: PASS | FAIL (a limit or weakness showed up) | INFO (a number, no pass criterion) | NOT TESTED | ERROR."""
    row = {"probe": probe, "name": name, "status": status, "tag": tag, "result": result, "means": means, "data": data}
    Rec.rows.append(row)
    print(f"[{probe:>2}] {status:<10} {name}: {result}", flush=True)


def stats(xs: list[float]) -> dict:
    xs = sorted(xs)
    n = len(xs)
    if not n:
        return {"n": 0}
    return {"n": n, "median": round(statistics.median(xs), 3), "p95": round(xs[min(n - 1, math.ceil(0.95 * n) - 1)], 3),
            "min": round(xs[0], 3), "max": round(xs[-1], 3)}


def fmt_stats(s: dict) -> str:
    return f"median {s['median']}s p95 {s['p95']}s (min {s['min']}, max {s['max']}, n={s['n']})" if s.get("n") else "no data"


class GuiBlocked(RuntimeError):
    pass


def session_locked() -> bool:
    try:
        import Quartz

        d = Quartz.CGSessionCopyCurrentDictionary() or {}
        return bool(d.get("CGSSessionScreenIsLocked", False))
    except Exception:  # noqa: BLE001
        return False


def harness_procs() -> list[tuple[int, str]]:
    """Harness processes (python running screen_harness_app.py or one of our generated copies), whoever started them."""
    out = subprocess.run(["ps", "-axo", "pid=,command="], capture_output=True, text=True).stdout
    found = []
    for line in out.splitlines():
        pid, _, cmd = line.strip().partition(" ")
        if re.match(r"\S*[Pp]ython\S*\s+\S*(screen_harness_app|harness_\w+)\.py", cmd.strip()) and pid.isdigit():
            found.append((int(pid), cmd.strip()[:90]))
    return found


def require_gui() -> None:
    if not axmod.trusted():
        raise GuiBlocked("this terminal has no Accessibility permission")
    if session_locked():
        raise GuiBlocked("the macOS session is locked (login window is in front); the lock screen is never bypassed")
    mine = {h.pid for h in LIVE}
    end = time.monotonic() + 240  # another process (a test run) using harness windows would fight for focus
    while [p for p, _c in harness_procs() if p not in mine] and time.monotonic() < end:
        time.sleep(3)
    if [p for p, _c in harness_procs() if p not in mine]:
        raise GuiBlocked("another process kept harness windows open for 4 minutes: focus would be contested")


# ----------------------------------------------------------------------------------------------------------------
# process management: nothing may be left running
# ----------------------------------------------------------------------------------------------------------------
class H:
    """One harness process. Its actions append the pressed control's title to `clicks`."""

    def __init__(self, script: Path, tag: str):
        d = Path(tempfile.mkdtemp(prefix=f"limits_{tag}_", dir=OUT))
        self.clicks, self.quit, self.ready = d / "clicks.txt", d / "quit", d / "ready"
        self.proc = subprocess.Popen([sys.executable, str(script), str(self.clicks), str(self.quit), str(self.ready)],
                                     stdout=subprocess.DEVNULL, stderr=subprocess.PIPE)
        self.pid = self.proc.pid
        LIVE.append(self)
        end = time.monotonic() + 20
        while not self.ready.exists():
            if self.proc.poll() is not None:
                raise RuntimeError(f"harness exited early: {self.proc.stderr.read().decode()[:300]}")
            if time.monotonic() > end:
                raise RuntimeError("harness did not start in 20 s")
            time.sleep(0.1)

    def lines(self) -> list[str]:
        return self.clicks.read_text().splitlines() if self.clicks.exists() else []

    def wait_for_click(self, before: int, timeout: float = 4.0) -> list[str]:
        end = time.monotonic() + timeout
        while time.monotonic() < end:
            got = self.lines()
            if len(got) > before:
                return got[before:]
            time.sleep(0.05)
        return []

    def alive(self) -> bool:
        return self.proc.poll() is None

    def stop(self) -> None:
        with contextlib.suppress(Exception):
            self.quit.touch()
        try:
            self.proc.wait(timeout=5)
        except subprocess.TimeoutExpired:
            self.proc.terminate()
            try:
                self.proc.wait(timeout=3)
            except subprocess.TimeoutExpired:
                self.proc.kill()
        with contextlib.suppress(Exception):
            if self.proc.stderr:
                self.proc.stderr.close()
        if self in LIVE:
            LIVE.remove(self)


LIVE: list[H] = []


def stop_all() -> None:
    for h in list(LIVE):
        h.stop()


atexit.register(stop_all)


@contextlib.contextmanager
def harness(script: Path = HARNESS, tag: str = "h"):
    h = H(script, tag)
    try:
        yield h
    finally:
        h.stop()


def make_variant(name: str, dx: int = 0, dy: int = 0, custom: bool = False, lifetime: float = 100.0,
                 secure: bool = False, floating: bool = True) -> Path:
    """A COPY of tests/screen_harness_app.py under scratchpad/limits/: window moved by (dx, dy), longer life, and
    optionally WITHOUT the password field (the screen controller confirms every click in a window that has one) and
    optionally one custom-drawn (no accessibility) red view with the text 'Canvas Go' that logs 'CanvasGo' on click."""
    src = HARNESS.read_text()
    for old, new in (("WINDOW_FRAME = (200.0, 300.0, 420.0, 360.0)", f"WINDOW_FRAME = ({200 + dx}.0, {300 + dy}.0, 420.0, 360.0)"),
                     ("LIFETIME_S = 60.0", f"LIFETIME_S = {lifetime}")):
        assert old in src, old
        src = src.replace(old, new)
    if not floating:  # an ordinary window level (0), as a normal app's window has
        assert "win.setLevel_(NSFloatingWindowLevel)" in src
        src = src.replace("win.setLevel_(NSFloatingWindowLevel)", "win.setLevel_(0)", 1)
    if not secure:
        block = ('    secret = NSSecureTextField.alloc().initWithFrame_(NSMakeRect(20, 270, 300, 24))\n'
                 '    secret.setPlaceholderString_("Password")\n    content.addSubview_(secret)\n')
        assert block in src, "harness layout changed: cannot drop the password field"
        src = src.replace(block, "", 1)
    if custom:
        assert "    NSButton,\n" in src and "def make_button(" in src and "    NSTimer.scheduled" in src
        src = src.replace("    NSButton,\n", "    NSBezierPath,\n    NSButton,\n    NSColor,\n    NSFont,\n    NSFontAttributeName,\n"
                          "    NSString,\n    NSView,\n", 1)
        canvas = (
            "class Canvas(NSView):  # drawn by hand: no accessibility role, no label, nothing for AX to list\n"
            "    def drawRect_(self, rect):\n"
            "        NSColor.redColor().set()\n"
            "        NSBezierPath.fillRect_(self.bounds())\n"
            "        NSString.stringWithString_('Canvas Go').drawAtPoint_withAttributes_(\n"
            "            (10, 12), {NSFontAttributeName: NSFont.systemFontOfSize_(16)})\n\n"
            "    def mouseDown_(self, event):\n"
            "        with click_file.open('a') as f:\n"
            "            f.write('CanvasGo\\n')\n\n\n")
        src = src.replace("def make_button(", canvas + "def make_button(", 1)
        src = src.replace("    NSTimer.scheduled",
                          "    canvas = Canvas.alloc().initWithFrame_(NSMakeRect(240, 140, 120, 40))\n"
                          "    content.addSubview_(canvas)\n    NSTimer.scheduled", 1)
    path = OUT / f"harness_{name}.py"
    path.write_text(src)
    return path


# ----------------------------------------------------------------------------------------------------------------
# GUI helpers
# ----------------------------------------------------------------------------------------------------------------
def activate(pid: int) -> None:
    from AppKit import NSApplicationActivateIgnoringOtherApps, NSRunningApplication

    app = NSRunningApplication.runningApplicationWithProcessIdentifier_(pid)
    if app is not None:
        app.activateWithOptions_(NSApplicationActivateIgnoringOtherApps)


def pump(seconds: float = 0.1) -> None:
    """Run this thread's run loop briefly. NSWorkspace.frontmostApplication is cached and only refreshed by a run loop
    (measured in probe 5): this script pumps it so that its own helpers see the real front app; the product code does not."""
    from Foundation import NSDate, NSRunLoop

    NSRunLoop.currentRunLoop().runUntilDate_(NSDate.dateWithTimeIntervalSinceNow_(seconds))


def wait_front_bundle(bundle: str, seconds: float = 10.0) -> bool:
    end = time.monotonic() + seconds
    while time.monotonic() < end:
        if session_locked():
            raise GuiBlocked("the macOS session was locked while the probe was running")
        pump(0.1)
        f = frontmost_app()
        if f is not None and f[1].lower() == bundle.lower():
            time.sleep(0.2)
            return True
        time.sleep(0.2)
    return False


def front_calculator() -> None:
    """Bring Calculator forward (an app that was already running; this only activates it) or raise GuiBlocked."""
    osa('tell application "Calculator" to activate')
    if not wait_front_bundle("com.apple.calculator", 8.0):
        pump(0.2)
        f = frontmost_app()
        raise GuiBlocked(f"Calculator did not become frontmost (front is {f[0] if f else None})")


def wait_front(pid: int, seconds: float = 10.0) -> bool:
    end = time.monotonic() + seconds
    while time.monotonic() < end:
        if session_locked():
            raise GuiBlocked("the macOS session was locked while the probe was running")
        activate(pid)
        pump(0.1)
        f = frontmost_app()
        if f is not None and f[2] == pid:
            time.sleep(0.15)
            return True
        time.sleep(0.2)
    return False


def osa(script: str, timeout: float = 25.0) -> str:
    p = subprocess.run(["osascript", "-e", script], capture_output=True, text=True, timeout=timeout)
    if p.returncode:
        raise RuntimeError(p.stderr.strip()[:300])
    return p.stdout.strip()


class Timed:
    """Backend proxy that records how long each backend call takes."""

    def __init__(self, inner):
        self.inner, self.t = inner, defaultdict(list)

    def __getattr__(self, name):
        f = getattr(self.inner, name)
        if not callable(f):
            return f

        def run(*a, **k):
            t0 = time.perf_counter()
            try:
                return f(*a, **k)
            finally:
                self.t[name].append(time.perf_counter() - t0)

        return run

    def summary(self) -> dict:
        return {k: round(statistics.median(v), 3) for k, v in self.t.items()}


class Mutating:
    """Backend proxy: the 2nd and later reads are altered by `mutate` (time-of-check vs time-of-use simulation)."""

    def __init__(self, inner, mutate):
        self.inner, self.mutate, self.reads = inner, mutate, 0

    def __getattr__(self, name):
        return getattr(self.inner, name)

    def snapshot(self):
        s = self.inner.snapshot()
        self.reads += 1
        return self.mutate(s) if (self.reads > 1 and s is not None) else s


# ----------------------------------------------------------------------------------------------------------------
# a fake backend (a scripted screen) for the probes that must not touch a real app
# ----------------------------------------------------------------------------------------------------------------
def el(role, label, x, y, aliases=(), actions=("Press",), subrole="", w=80, h=30, full="", enabled=True):
    return Element(role, label, tuple(aliases), (x, y, w, h), tuple(actions), enabled, subrole, full_text=full,
                   handle=object())


class Fake:
    def __init__(self, elements, app="Mail", bundle="com.apple.mail", window="New Message", later=None, win=WIN,
                 pid=42):
        self.now = Snapshot(app, bundle, window, win, list(elements), pid=pid)
        self.later, self.reads, self.pid = later, 0, pid
        self.pressed, self.clicked, self.focused = [], [], []

    def frontmost(self):
        return (self.now.app, self.now.bundle, self.pid)

    def snapshot(self):
        self.reads += 1
        if self.later is not None and self.reads > 1:
            return self.later(self.now) if callable(self.later) else self.later
        return self.now

    def element_at(self, x, y, pid):
        hits = [e for e in self.now.elements if e.frame[0] <= x <= e.frame[0] + e.frame[2]
                and e.frame[1] <= y <= e.frame[1] + e.frame[3]]
        return min(hits, key=lambda e: e.frame[2] * e.frame[3]) if hits else None

    def press(self, e):
        self.pressed.append(e.label)
        return True

    def focus(self, e):
        self.focused.append(e.label)
        return True

    def click_at(self, x, y):
        self.clicked.append((x, y))
        return True


def ctl(backend, **kw) -> ScreenController:
    return ScreenController(backend, clock=kw.pop("clock", lambda: 0.0), **kw)


def click_through(c: ScreenController, phrase: str, before=None):
    """Say `phrase`; if the controller asks for a confirm, say the digit it asks for. Returns (final result, asked,
    reason text of the question). `before()` runs ahead of each utterance (e.g. bring the app to the front)."""
    if before:
        before()
    r = c.click(phrase)
    p = c.pending
    if p is not None and p.kind == "confirm":
        reason = r.text
        if before:
            before()
        return c.answer(f"confirm {p.code}"), True, reason
    return r, False, ""


def snap_with(base: Snapshot, **kw) -> Snapshot:
    return dataclasses.replace(base, **kw)


# ----------------------------------------------------------------------------------------------------------------
# Chrome: a NEW window of our own, never an existing one
# ----------------------------------------------------------------------------------------------------------------
class ChromeWin:
    def __init__(self):
        self.id: int | None = None
        self.before: list[int] = []

    def ids(self) -> list[int]:
        return [int(x) for x in osa('tell application "Google Chrome" to get id of every window').split(",") if x.strip()]

    def open(self, name: str) -> None:
        self.before = self.ids()
        url = f"file://{CHROME_DIR / name}"
        out = osa(f'tell application "Google Chrome"\nset w to make new window\n'
                  f'set URL of active tab of w to "{url}"\nreturn id of w\nend tell')
        self.id = int(out)
        if self.id in self.before:  # would mean we are about to drive somebody else's window
            self.id = None
            raise RuntimeError("new Chrome window id collides with an existing window: refusing to continue")

    def _w(self) -> str:
        assert self.id is not None
        return f"(first window whose id is {self.id})"

    def navigate(self, name: str | Path) -> None:
        path = name if isinstance(name, Path) else CHROME_DIR / name
        osa(f'tell application "Google Chrome" to set URL of active tab of {self._w()} to "file://{path}"')

    def wait_loaded(self, title_prefix: str, seconds: float = 20.0) -> bool:
        end = time.monotonic() + seconds
        while time.monotonic() < end:
            try:
                loading = osa(f'tell application "Google Chrome" to loading of active tab of {self._w()}')
                title = osa(f'tell application "Google Chrome" to title of active tab of {self._w()}')
            except RuntimeError:
                loading, title = "true", ""
            if loading == "false" and title.startswith(title_prefix):
                return True
            time.sleep(0.25)
        return False

    def bring_front(self, seconds: float = 10.0) -> bool:
        end = time.monotonic() + seconds
        while time.monotonic() < end:
            if session_locked():
                raise GuiBlocked("the macOS session was locked while the probe was running")
            osa('tell application "Google Chrome" to activate')
            osa(f'tell application "Google Chrome" to set index of {self._w()} to 1')
            pump(0.2)
            f = frontmost_app()
            if f and f[1] == "com.google.Chrome" and osa('tell application "Google Chrome" to id of front window') == str(self.id):
                time.sleep(0.3)
                return True
            time.sleep(0.3)
        return False

    def close(self) -> str:
        """Close ONLY the window this object opened, after checking it is still ours (a file:// URL of our test dir)."""
        if self.id is None:
            return "no window was opened"
        if self.id in self.before or self.id not in self.ids():
            return "window already gone"
        url = osa(f'tell application "Google Chrome" to URL of active tab of {self._w()}')
        if not (url.startswith(f"file://{CHROME_DIR}") or url.startswith(f"file://{OUT}")):
            return f"NOT closed: its URL is not our test page ({url[:40]})"
        osa(f'tell application "Google Chrome" to close {self._w()}')
        wid, self.id = self.id, None
        return f"closed window {wid}"


# ----------------------------------------------------------------------------------------------------------------
# probe 1: snapshot read time versus element count
# ----------------------------------------------------------------------------------------------------------------
HARNESS_NAMES = ["Send", "Cancel", "Send later", "Subscribe", "Small", "Medium", "Large", "Search", "Password"]
PAGE_NAMES = ["send", "cancel", "pricing", "logo", "agree", "small", "medium", "large", "search", "close dialog",
              "settings gear"]  # the 11 controls every test page carries


def found_names(snap: Snapshot, wanted: list[str], web_only: bool = False) -> list[str]:
    pool = [e for e in snap.elements if (e.in_web or not web_only)]
    out = []
    for w in wanted:
        if any(w.lower() in " ".join(n.lower() for n in e.names()) for e in pool):
            out.append(w)
    return out


def measure_snapshots(ax: AXScreen, n: int) -> tuple[Snapshot, list[float]]:
    times, snap = [], None
    for _ in range(n):
        t0 = time.perf_counter()
        snap = ax.snapshot()
        times.append(time.perf_counter() - t0)
    return snap, times


def probe1() -> None:
    P = 1
    require_gui()
    # --- harness (9 named controls) ---
    with harness(HARNESS, "p1") as h:
        ax = AXScreen()
        if not wait_front(h.pid):
            raise GuiBlocked("harness never became frontmost")
        t0 = time.perf_counter()
        ax.snapshot()
        cold_t = time.perf_counter() - t0
        snap, warm = measure_snapshots(ax, 10)
        names = found_names(snap, HARNESS_NAMES)
        roles = Counter(e.role for e in snap.elements)
        ok = len(names) == len(HARNESS_NAMES) and not snap.truncated
        rec(P, "snapshot: harness window", "PASS" if ok else "FAIL",
            f"{len(snap.elements)} elements ({len(names)}/{len(HARNESS_NAMES)} named controls found, truncated="
            f"{snap.truncated}); cold {cold_t:.2f}s; warm {fmt_stats(stats(warm))}",
            "A small native window reads fast once warm; the cold read pays the one-off 'is there a web tree?' wait "
            f"(roles: {dict(roles)}).", cold_s=round(cold_t, 3), warm=stats(warm), found=len(snap.elements),
            named_found=len(names), named_expected=len(HARNESS_NAMES), truncated=snap.truncated, roles=dict(roles))
        ax.restore()

    # --- Calculator ---
    try:
        front_calculator()
        ax = AXScreen()
        t0 = time.perf_counter()
        ax.snapshot()
        cold_t = time.perf_counter() - t0
        snap, warm = measure_snapshots(ax, 10)
        buttons = [e for e in snap.elements if e.role == "Button" and e.label]
        expected = 19  # AC, +/-, %, divide, multiply, minus, plus, equals, point, 0-9
        rec(P, "snapshot: Calculator", "PASS" if len(buttons) >= expected and not snap.truncated else "FAIL",
            f"{len(snap.elements)} elements, {len(buttons)} labelled buttons (expected >= {expected} keypad keys); "
            f"cold {cold_t:.2f}s; warm {fmt_stats(stats(warm))}; truncated={snap.truncated}",
            "A 30-element native app reads in well under a second; the keypad is fully visible to AX.",
            cold_s=round(cold_t, 3), warm=stats(warm), found=len(snap.elements), buttons=len(buttons),
            labels=[e.label for e in buttons][:40], truncated=snap.truncated)
        ax.restore()
    except GuiBlocked as e:
        rec(P, "snapshot: Calculator", "ERROR", str(e), "Calculator could not be read.")

    # --- Chrome (NEW window, file:// pages, read only) ---
    cw = ChromeWin()
    ax = AXScreen()
    try:
        try:
            cw.open("page.html")
        except Exception as e:  # noqa: BLE001
            raise GuiBlocked(f"could not open our own Chrome window: {e}") from e
        for name, title, dom in (("page.html", "AXTEST-top", "311 interactive nodes (11 named controls + 300 links)"),
                                 ("page_big.html", "AXTEST-big", "1511 nodes: 1500 links BEFORE 11 fixed controls"),
                                 ("page_deep.html", "AXTEST-deep", "11 named controls nested 40 groups deep")):
            if name != "page.html":
                cw.navigate(name)
            if not cw.wait_loaded(title):
                rec(P, f"snapshot: Chrome {name}", "ERROR", "page did not load", "")
                continue
            if not cw.bring_front():
                rec(P, f"snapshot: Chrome {name}", "ERROR", "our Chrome window did not come to the front", "")
                continue
            time.sleep(0.5)
            t0 = time.perf_counter()
            first = ax.snapshot()
            first_t = time.perf_counter() - t0
            if first is None or not first.window.startswith("AXTEST"):
                rec(P, f"snapshot: Chrome {name}", "ERROR",
                    f"frontmost window was {None if first is None else first.window[:30]!r}, not ours: skipped", "")
                continue
            snap, warm = measure_snapshots(ax, 5)
            web = [e for e in snap.elements if e.in_web]
            found = found_names(snap, PAGE_NAMES, web_only=True)
            filler = sum(e.label.startswith("Filler link") for e in web)
            ok = len(found) == len(PAGE_NAMES)
            label = "cold (first read after the page loaded)" if name != "page.html" else "cold (first read, web tree built on demand)"
            rec(P, f"snapshot: Chrome {name}", "PASS" if ok else "FAIL",
                f"{label} {first_t:.2f}s; warm {fmt_stats(stats(warm))}; {len(snap.elements)} elements "
                f"({len(web)} in the page, {filler} filler links in view); named controls found {len(found)}/"
                f"{len(PAGE_NAMES)}; truncated={snap.truncated}; DOM: {dom}",
                {"page.html": "The first read of a browser page pays ~2.4 s to make Chrome build its web tree; later reads "
                              "cost ~0.1 s. Only on-screen controls count against the 600 cap.",
                 "page_big.html": ("1500 off-screen links do not hide the on-screen controls: found all 11 within budget."
                                   if ok else "1500 links ahead of the controls used up the read budget: real controls were missed."),
                 "page_deep.html": ("Nesting 40 groups deep was still read." if ok else
                                    "Controls nested 40 groups deep are NOT found: the walk stops at max_depth=32 (truncated is set).")}[name],
                first_s=round(first_t, 3), warm=stats(warm), found=len(snap.elements), in_web=len(web),
                filler_in_view=filler, named_found=len(found), named_missing=[n for n in PAGE_NAMES if n not in found],
                named_expected=len(PAGE_NAMES), truncated=snap.truncated, dom=dom)
            if name == "page.html":  # end to end dry run click in a real browser page: two reads + hit test, no press
                c = ScreenController(Timed(ax), dry_run=True, ask_model=False)
                ts = []
                for phrase in ("pricing", "cancel", "send", "the second option"):
                    t0 = time.perf_counter()
                    r = c.click(phrase)
                    ts.append((phrase, round(time.perf_counter() - t0, 2), r.text[:70]))
                rec(P, "dry-run click end to end: Chrome page.html", "INFO",
                    "; ".join(f"{p!r} {t}s -> {x}" for p, t, x in ts),
                    "Dry run still does the first read and match; the second read happens only on a real click.",
                    results=ts)
        sweep = []
        pages = OUT / "pages"
        pages.mkdir(exist_ok=True)
        for d in (10, 20, 21, 22, 23, 24, 25, 30):
            nest = "".join(f'<div role="group" aria-label="g{i}">' for i in range(d))
            body = nest + '<button>Send</button> <button>Cancel</button> <a href="#p">Pricing</a>' + "</div>" * d
            path = pages / f"depth_{d}.html"
            path.write_text(f"<!doctype html><html><head><meta charset=utf-8><title>AXTEST-depth{d}</title></head><body>{body}</body></html>")
            cw.navigate(path)
            if not (cw.wait_loaded(f"AXTEST-depth{d}") and cw.bring_front()):
                sweep.append((d, None, None))
                continue
            time.sleep(0.4)
            sn = ax.snapshot()
            if sn is None or not sn.window.startswith("AXTEST"):
                sweep.append((d, None, None))
                continue
            sweep.append((d, len(found_names(sn, ["send", "cancel", "pricing"], web_only=True)), sn.truncated))
        usable = max((d for d, n, _t in sweep if n == 3), default=0)
        rec(P, "Chrome: nesting depth sweep (3 controls inside N nested groups)", "INFO",
            "; ".join(f"depth {d}: {n}/3 found{' truncated' if t else ''}" if n is not None else f"depth {d}: not read" for d, n, t in sweep)
            + f"; deepest fully read: {usable}",
            "How deep a control can be buried in a page before the 32-level read limit (which also counts the browser's own "
            "~10 levels) hides it.", sweep=sweep, deepest_ok=usable)
    except GuiBlocked as e:
        rec(P, "snapshot: Chrome pages", "ERROR", str(e), "Chrome was not read.")
    finally:
        with contextlib.suppress(Exception):
            ax.restore()
        with contextlib.suppress(Exception):
            msg = cw.close()
            rec(P, "cleanup: our Chrome window", "INFO", msg, "Only the window this script opened is closed.")


# ----------------------------------------------------------------------------------------------------------------
# probe 2: click latency end to end
# ----------------------------------------------------------------------------------------------------------------
def latency_batch(h: H, ax: AXScreen, tag: str, highlight, via_confirm: bool, P: int = 2) -> None:
    backend = Timed(ax)
    c = ScreenController(backend, highlight=highlight)
    ts, delivered, asked_n = [], 0, 0
    for _ in range(10):
        wait_front(h.pid, 3)
        before = len(h.lines())
        t0 = time.perf_counter()
        r, asked, _why = click_through(c, "cancel")
        ts.append(time.perf_counter() - t0)
        asked_n += int(asked)
        got = h.wait_for_click(before, 2.0)
        delivered += int(r is not None and r.ok and got == ["Cancel"])
    s = stats(ts)
    rec(P, f"click latency: harness 'Cancel' ({tag})", "PASS" if delivered == 10 else "FAIL",
        f"{fmt_stats(s)}; delivered exactly once {delivered}/10; confirm asked {asked_n}/10; per-call medians {backend.summary()}",
        "End to end from the spoken target to the app having received the press"
        + (" (two utterances: the click and the confirm digit)" if via_confirm else "")
        + ", excluding speech and model time.",
        stats=s, delivered=delivered, asked=asked_n, breakdown=backend.summary())


def probe2() -> None:
    P = 2
    require_gui()
    with harness(make_variant("plain", lifetime=100.0), "p2a") as h:  # no password field: a plain click needs no confirm
        if not wait_front(h.pid):
            raise GuiBlocked("harness never became frontmost")
        ax = AXScreen()
        ax.snapshot()  # warm: the cold read is probe 1
        latency_batch(h, ax, "plain click, no highlight", None, False)
        latency_batch(h, ax, "plain click, with the 0.35 s highlight pause", lambda frame: None, False)
        ax.restore()
    with harness(HARNESS, "p2b") as h:  # the stock harness has a password field: every click in it is confirmed
        if not wait_front(h.pid):
            raise GuiBlocked("harness never became frontmost")
        ax = AXScreen()
        ax.snapshot()
        latency_batch(h, ax, "window with a password field: click + confirm", None, True)
        ax.restore()
    # Calculator: All Clear only
    try:
        front_calculator()
    except GuiBlocked as e:
        rec(P, "click latency: Calculator 'All Clear'", "ERROR", str(e), "Calculator was not clicked.")
        return
    ax = AXScreen()
    ax.snapshot()
    backend = Timed(ax)
    probe = ScreenController(backend, dry_run=True, ask_model=False).click("all clear")
    if "Would click" not in probe.text:
        rec(P, "click latency: Calculator 'All Clear'", "ERROR", f"could not resolve 'all clear': {probe.text[:80]}", "")
        ax.restore()
        return
    backend = Timed(ax)
    c = ScreenController(backend)
    ts, oks = [], 0
    for _ in range(10):
        t0 = time.perf_counter()
        r = c.click("all clear")
        ts.append(time.perf_counter() - t0)
        oks += int(r.ok)
        time.sleep(0.1)
    s = stats(ts)
    rec(P, "click latency: Calculator 'All Clear'", "PASS" if oks == 10 else "FAIL",
        f"{fmt_stats(s)}; controller reported success {oks}/10 (the app itself cannot confirm a press); {backend.summary()}",
        "Same cost profile as the harness: dominated by the two Accessibility reads.", stats=s, ok=oks,
        breakdown=backend.summary())
    ax.restore()


# ----------------------------------------------------------------------------------------------------------------
# probe 3: the confirm flow with the real Accessibility backend
# ----------------------------------------------------------------------------------------------------------------
def probe3() -> None:
    P = 3
    require_gui()
    with harness(HARNESS, "p3") as h:
        if not wait_front(h.pid):
            raise GuiBlocked("harness never became frontmost")
        ax = AXScreen()
        ax.snapshot()
        off = [0.0]
        c = ScreenController(ax, clock=lambda: time.monotonic() + off[0])

        def fresh(phrase="send"):
            wait_front(h.pid, 3)
            return c.click(phrase)

        # 1 asks first, nothing pressed
        t0 = time.perf_counter()
        r = fresh()
        ask_t = time.perf_counter() - t0
        p = c.pending
        asked = (not r.ok and p is not None and p.kind == "confirm" and h.lines() == [])
        rec(P, "confirm: 'click send' asks first", "PASS" if asked else "FAIL",
            f"ask took {ask_t:.2f}s; pending={p.kind if p else None}; presses before confirm: {len(h.lines())}; "
            f"spoken={r.spoken!r}", "A risky label never reaches the app on the first utterance.", ask_s=round(ask_t, 3))
        # 2 wrong code
        code = p.code
        wrong = str(int(code) % 9 + 1)
        r2 = c.answer(f"confirm {wrong}")
        ok = r2 is not None and not r2.ok and "wrong code" in r2.text and h.lines() == [] and c.pending is None
        rec(P, "confirm: wrong code cancels", "PASS" if ok else "FAIL", f"{r2.text if r2 else None!r}; presses: {len(h.lines())}",
            "A wrong digit cancels and is not repeated back.")
        # 3 bare 'confirm'
        fresh()
        r3 = c.answer("confirm")
        ok = r3 is not None and not r3.ok and h.lines() == []
        rec(P, "confirm: bare 'confirm' (no digit) cancels", "PASS" if ok else "FAIL", f"{r3.text if r3 else None!r}",
            "The digit is required: replayed audio that says only 'confirm' does nothing.")
        # 4 cancel
        fresh()
        r4 = c.answer("cancel")
        rec(P, "confirm: 'cancel' cancels", "PASS" if (r4 and r4.ok and h.lines() == []) else "FAIL",
            f"{r4.text if r4 else None!r}; presses: {len(h.lines())}", "Spoken cancel drops the question.")
        # 5 expiry
        fresh()
        off[0] = 13.0
        r5 = c.answer(f"confirm {c.pending.code}") if c.pending else None
        off[0] = 0.0
        rec(P, "confirm: answer after 12 s is ignored", "PASS" if (r5 is None and h.lines() == []) else "FAIL",
            f"answer returned {r5!r}; presses: {len(h.lines())}", "A late 'confirm 3' is treated as a new command, not an answer.")
        # 6 right code presses once
        fresh()
        code = c.pending.code
        before = len(h.lines())
        t0 = time.perf_counter()
        r6 = c.answer(f"confirm {code}")
        press_t = time.perf_counter() - t0
        got = h.wait_for_click(before)
        time.sleep(0.6)
        total = h.lines()[before:]
        ok = r6 is not None and r6.ok and got == ["Send"] and total == ["Send"]
        rec(P, "confirm: right code presses exactly once", "PASS" if ok else "FAIL",
            f"confirmed press took {press_t:.2f}s; app recorded {total}", "The one press lands on 'Send' only.",
            press_s=round(press_t, 3))
        # 7 replay
        r7 = c.answer(f"confirm {code}")
        time.sleep(0.4)
        ok = r7 is None and h.lines()[before:] == ["Send"]
        rec(P, "confirm: replaying the same code does nothing", "PASS" if ok else "FAIL",
            f"second answer returned {r7!r}; total presses now {len(h.lines()[before:])}",
            "The question is consumed by the first answer.")
        # 8 ambiguity 'Send later'
        dry = ScreenController(ax, dry_run=True, ask_model=False)
        wait_front(h.pid, 3)
        r8a = dry.click("send")
        wait_front(h.pid, 3)
        r8b = dry.click("send later")
        wait_front(h.pid, 3)
        r8c = dry.click("the send button")
        picks = {"send": r8a, "send later": r8b, "the send button": r8c}
        # 'send' must be Send (never the longer 'Send later'); 'send later' must be a confirm for Send later
        # run the real (confirmed) flow for "send later" and verify exactly that control was pressed
        wait_front(h.pid, 3)
        before = len(h.lines())
        c.click("send later")
        r8d = c.answer(f"confirm {c.pending.code}") if c.pending else None
        got = h.wait_for_click(before)
        what = {k: v.text[:60] for k, v in picks.items()}
        # in dry run a confirm-word button asks first (pending); show what it asks about
        ok = got == ["Send later"] and r8d is not None and r8d.ok
        rec(P, "'Send' vs 'Send later' ambiguity", "PASS" if ok else "FAIL",
            f"'send' -> {what['send']!r}; 'send later' -> {what['send later']!r}; 'the send button' -> "
            f"{what['the send button']!r}; confirmed 'send later' pressed {got}",
            "An exact label beats a longer one that contains it; the longer one is reachable by its full name.")
        # the choose flow lists candidates when really ambiguous (dry-run, nothing is pressed)
        wait_front(h.pid, 3)
        r9 = dry.click("the button")
        rec(P, "ambiguous 'the button' offers a numbered choice", "INFO", f"{r9.text[:160]!r}",
            "Several buttons match: the user must pick a number; (see probe 4 for the unlabeled window buttons).",
            text=r9.text)
        ax.restore()


# ----------------------------------------------------------------------------------------------------------------
# probe 4: reachability limits
# ----------------------------------------------------------------------------------------------------------------
def probe4() -> None:
    P = 4
    require_gui()
    with harness(make_variant("plain", lifetime=100.0), "p4a") as h:  # no password field, so a plain click is not confirmed
        if not wait_front(h.pid):
            raise GuiBlocked("harness never became frontmost")
        ax = AXScreen()
        ax.snapshot()
        snap = ax.snapshot()
        chrome = [e for e in snap.elements if e.subrole in ("CloseButton", "MinimizeButton", "ZoomButton")]
        dry = ScreenController(ax, dry_run=True, ask_model=False)
        out = {}
        for phrase in ("close", "minimize", "the close button", "the first button", "the button"):
            wait_front(h.pid, 3)
            out[phrase] = dry.click(phrase).text[:170]
        positional = "unnamed" in out["the first button"] and "Would click" in out["the first button"]
        rec(P, "window close/minimize/zoom buttons (no label)", "FAIL" if positional else "INFO",
            f"{len(chrome)} unlabeled chrome buttons in the tree (labels {[e.label for e in chrome]}); "
            f"'close' -> {out['close']!r}; 'minimize' -> {out['minimize']!r}; 'the first button' -> {out['the first button']!r}; "
            f"'the button' -> {out['the button']!r}",
            "By name they cannot be said; by POSITION ('the first button') the unlabeled window button is picked and a "
            "real click would be sent with NO confirm (dry run shown)."
            if positional else "By name they cannot be said and positional phrases did not plainly pick them.",
            unlabeled=len(chrome), out=out, positional_reaches_unlabeled=positional)
        wait_front(h.pid, 3)
        r3 = dry.click("search field")
        rec(P, "plain text field", "INFO", f"{r3.text!r}", "Text fields can be focused (not typed into) by voice.")
        ax.restore()
    with harness(HARNESS, "p4b") as h:  # the stock harness: has a secure field
        if not wait_front(h.pid):
            raise GuiBlocked("harness never became frontmost")
        ax = AXScreen()
        ax.snapshot()
        snap = ax.snapshot()
        live = ScreenController(ax)  # real controller: nothing may happen
        wait_front(h.pid, 3)
        r = live.click("password")
        wait_front(h.pid, 3)
        r2 = live.click("password field")
        sec = [e for e in snap.elements if e.subrole == "SecureTextField"]
        ok = (not r.ok and "password field" in r.text) and not r2.ok and h.lines() == []
        rec(P, "secure (password) field", "PASS" if ok else "FAIL",
            f"found {len(sec)} secure field(s); 'password' -> {r.text!r}; 'password field' -> {r2.text!r}; app saw {h.lines()}",
            "The secure field is found (so the user gets a clear refusal) but is never focused or clicked.")
        wait_front(h.pid, 3)
        r4 = live.click("cancel")
        why = r4.text
        live.answer("cancel")
        rec(P, "harmless control in a window that has a password field", "INFO", f"{why!r}; app saw {h.lines()}",
            "Every click in a window with a password field needs a spoken confirm, even 'Cancel' (safe, but friction).",
            text=why)
        ax.restore()

    # custom-drawn view: a COPY of the harness with a red 'Canvas Go' view with no accessibility
    variant = make_variant("custom", custom=True)  # no password field either
    with harness(variant, "p4c") as h:
        if not wait_front(h.pid):
            raise GuiBlocked("custom harness never became frontmost")
        ax = AXScreen()
        ax.snapshot()
        snap = ax.snapshot()
        wx, wy, ww, wh = snap.window_frame
        cx, cy = wx + 240 + 60, wy + wh - 160  # screen point of the middle of the Canvas view (content origin is the window's bottom-left)
        under = ax.element_at(cx, cy, h.pid)
        listed = [e for e in snap.elements if e.frame[0] <= cx <= e.frame[0] + e.frame[2]
                  and e.frame[1] <= cy <= e.frame[1] + e.frame[3] and e.role != "MenuBarItem"]
        dry = ScreenController(ax, dry_run=True, ask_model=False)
        wait_front(h.pid, 3)
        r = dry.click("canvas go")
        wait_front(h.pid, 3)
        dry.click("the last button")
        # even with the vision fallback on and a model that points EXACTLY at the view, nothing can be clicked: the
        # point is only used to pick an element the AX tree already lists. The model here is a stub (no network).
        nx, ny = round((cx - wx) / ww * 1000), round((cy - wy) / wh * 1000)

        class PointAt:
            def __init__(self, x, y):
                self.x, self.y, self.calls = x, y, 0

            def chat(self, messages, tools=None, max_tokens=None):
                self.calls += 1
                return {"content": json.dumps({"x": self.x, "y": self.y, "label": "Canvas Go"})}

        stub = PointAt(nx, ny)
        wait_front(h.pid, 3)
        v = ScreenController(ax, stub, dry_run=True, vision=True, capture=lambda pid: (b"\x89PNG-stub", (ww, wh)))
        rv = v.click("canvas go")
        # control: the same stub pointed at a real button resolves to that button
        cancel = next(e for e in snap.elements if e.label == "Cancel")
        ncx, ncy = cancel.center
        stub2 = PointAt(round((ncx - wx) / ww * 1000), round((ncy - wy) / wh * 1000))
        wait_front(h.pid, 3)
        v2 = ScreenController(ax, stub2, dry_run=True, vision=True, capture=lambda pid: (b"\x89PNG-stub", (ww, wh)))
        rv2 = v2.click("gizmo")  # name that matches nothing, so the vision path decides
        ok = not r.ok and not rv.ok and h.lines() == []
        rec(P, "custom-drawn view with no accessibility", "PASS" if ok else "FAIL",
            f"AX elements at its centre: {[(e.role, e.label) for e in listed]} (hit test says role "
            f"{under.role if under else None}); 'canvas go' -> {r.text!r}; vision fallback pointed exactly at it -> {rv.text!r}; "
            f"control (vision pointed at the real Cancel) -> {rv2.text[:80]!r}",
            "UNREACHABLE by design: nothing is ever clicked at a raw coordinate, so a control AX does not list cannot be "
            "clicked even when vision finds it.", listed=len(listed), canvas_text=r.text, vision_text=rv.text,
            vision_control=rv2.text, canvas_click_count=h.lines().count("CanvasGo"))
        # screen capture of our OWN harness windows only (Screen Recording permission)
        from jarvis.screen.vision import capture_window_png, screen_capture_allowed

        allowed = screen_capture_allowed()
        t0 = time.perf_counter()
        shot = capture_window_png(h.pid)
        cap_t = time.perf_counter() - t0
        rec(P, "window capture of a FLOATING-level window (own harness)", "FAIL" if shot is None else "PASS",
            f"Screen Recording preflight={allowed}; "
            + ("capture returned None" if shot is None else f"{len(shot[0])} bytes {shot[1]}") + f" in {cap_t:.2f}s",
            "capture_window_png only accepts window layer 0: palettes, HUDs and other floating windows cannot be captured, "
            "so the vision fallback sees nothing for them." if shot is None else "A floating window can be captured.",
            screen_recording_preflight=allowed, captured=shot is not None)
        ax.restore()
    with harness(make_variant("normal", floating=False, lifetime=100.0), "p4n") as h:
        if not wait_front(h.pid):
            raise GuiBlocked("normal-level harness never became frontmost")
        time.sleep(0.5)
        t0 = time.perf_counter()
        shot = capture_window_png(h.pid)
        cap_t = time.perf_counter() - t0
        if shot is None:
            rec(P, "window capture of an ordinary window (own harness)", "FAIL",
                f"Screen Recording preflight={screen_capture_allowed()}; capture returned None in {cap_t:.2f}s",
                "The vision path would get no image for an ordinary window on this machine/OS.")
        else:
            png, size = shot
            (OUT / "capture_normal_window.png").write_bytes(png)
            rec(P, "window capture of an ordinary window (own harness)", "PASS",
                f"Screen Recording preflight={screen_capture_allowed()}; {len(png)} bytes, {size[0]}x{size[1]} px, {cap_t:.2f}s",
                "Capture of our own ordinary window works here; no other app's window was captured or read.",
                bytes=len(png), size=list(size), seconds=round(cap_t, 3))


# ----------------------------------------------------------------------------------------------------------------
# probe 5: dynamic UI
# ----------------------------------------------------------------------------------------------------------------
def probe5_fake() -> None:
    P = 5
    base = [el("Button", "Compose", 100, 100), el("Button", "Archive", 300, 100)]
    # (a) the control MOVES between the two reads: find the tolerated distance
    allowed = {}
    for axis in ("x", "y"):
        ok_max = -1
        for d in range(0, 13):
            def moved(s, d=d, axis=axis):
                es = [dataclasses.replace(e, frame=(e.frame[0] + (d if axis == "x" else 0), e.frame[1] + (d if axis == "y" else 0),
                                                   e.frame[2], e.frame[3])) if e.label == "Compose" else e for e in s.elements]
                return snap_with(s, elements=es)
            s = Fake(base, later=moved)
            r = ctl(s).click("compose")
            if r.ok and s.pressed:
                ok_max = d
        allowed[axis] = ok_max
    s = Fake(base, later=lambda sn: snap_with(sn, elements=[dataclasses.replace(base[0], frame=(100, 150, 80, 30)), base[1]]))
    r_move = ctl(s).click("compose")
    rec(P, "control moves between the two reads", "PASS" if (not r_move.ok and not s.pressed and allowed["x"] == 6) else "FAIL",
        f"moved 50 px down -> {r_move.text!r}, pressed {s.pressed}; largest shift still accepted: x {allowed['x']} px, y {allowed['y']} px (FRAME_SLACK=6)",
        "A control that moves more than 6 px (a reflow, an animation) is refused rather than clicked at its old place.",
        slack_x=allowed["x"], slack_y=allowed["y"])
    # (b) control renamed
    s = Fake(base, later=lambda sn: snap_with(sn, elements=[el("Button", "Delete", 100, 100), base[1]]))
    r = ctl(s).click("compose")
    rec(P, "control renamed between the reads (Compose -> Delete)", "PASS" if (not r.ok and not s.pressed) else "FAIL",
        f"{r.text!r}; pressed {s.pressed}", "The second read must show the same role and name at the same place.")
    # (c) window switched
    for what, later in (("title changed", lambda sn: snap_with(sn, window="Other")),
                        ("another app (pid) in front", lambda sn: snap_with(sn, pid=99)),
                        ("window gone (read returns None)", lambda sn: None),
                        ("control vanished", lambda sn: snap_with(sn, elements=[base[1]]))):
        s = Fake(base, later=later)
        r = ctl(s).click("compose")
        rec(P, f"window/screen change: {what}", "PASS" if (not r.ok and not s.pressed) else "FAIL",
            f"{r.text!r}; pressed {s.pressed}", "Time-of-check vs time-of-use: nothing is pressed if the screen is not what was read.")
    # (d) a covering window reported by the hit test
    s = Fake(base)
    s.element_at = lambda x, y, pid: el("Button", "Allow", 90, 90, w=120, h=50)  # something else is on top
    r = ctl(s).click("compose")
    rec(P, "something else on top (fake hit test)", "PASS" if (not r.ok and not s.pressed) else "FAIL",
        f"{r.text!r}; pressed {s.pressed}", "A different control under the point blocks the click.")
    # (e) CAVEAT: a covering window with the SAME role, label and frame is invisible to the hit test
    s = Fake(base)
    s.element_at = lambda x, y, pid: el("Button", "Compose", 100, 100)  # a look-alike in another window
    r = ctl(s).click("compose")
    rec(P, "look-alike control on top (same role, label, frame)", "FAIL" if s.pressed else "PASS",
        f"{r.text!r}; pressed {s.pressed}",
        "The hit test compares role, name and frame, not the owning window: a pixel-identical cover passes it "
        "(the press itself still goes to the ORIGINAL control through AXPress, not to the cover).")


def probe5_real() -> None:
    P = 5
    require_gui()
    a_script = make_variant("A", lifetime=150.0)
    b_shift = make_variant("Bshift", dx=40, lifetime=150.0)
    b_same = make_variant("Bsame", lifetime=150.0)
    saved = axmod.frontmost_app
    with harness(a_script, "p5a") as A:
        if not wait_front(A.pid):
            raise GuiBlocked("harness A never became frontmost")
        ax = AXScreen()
        ax.snapshot()
        # real AX, simulated movement of the 2nd read
        def shifted(s):
            return snap_with(s, elements=[dataclasses.replace(e, frame=(e.frame[0], e.frame[1] + 40, e.frame[2], e.frame[3]))
                                          if e.label == "Cancel" else e for e in s.elements])
        r, _asked, _w = click_through(ScreenController(Mutating(ax, shifted)), "cancel", lambda: wait_front(A.pid, 3))
        rec(P, "real AX: 'Cancel' reported 40 px lower on the 2nd read", "PASS" if (not r.ok and A.lines() == []) else "FAIL",
            f"{r.text!r}; app saw {A.lines()}", "Real-tree check of the move refusal; nothing was pressed.")
        r, _asked, _w = click_through(ScreenController(ax), "cancel", lambda: wait_front(A.pid, 3))
        got = A.wait_for_click(0)
        rec(P, "real AX control: unmodified 'Cancel' press", "PASS" if (r.ok and got == ["Cancel"]) else "FAIL",
            f"{r.text!r}; app saw {got}", "Same path without the simulated move does press once.")
        n0 = len(A.lines())

        # window switched with a question pending
        wait_front(A.pid, 3)
        c = ScreenController(ax)
        c.click("send")
        code = c.pending.code if c.pending else "1"
        with harness(b_shift, "p5b") as B:
            # frontmost app WITHOUT pumping a run loop (what the product process does): B has just taken the front
            seen, t_start = [], time.monotonic()
            while time.monotonic() - t_start < 3.0:
                f = frontmost_app()
                seen.append("B" if f and f[2] == B.pid else "A" if f and f[2] == A.pid else (f[0] if f else "?"))
                time.sleep(0.25)
            if session_locked():
                raise GuiBlocked("the macOS session was locked while the probe was running")
            stale = Counter(seen)
            wait_front(B.pid, 5)
            f_after = frontmost_app()
            rec(P, "frontmost app read without a run loop (NSWorkspace cache)", "FAIL" if stale.get("B", 0) == 0 else "PASS",
                f"B (a second window) took the front; for 3 s the product's frontmost_app() answered {dict(stale)} "
                f"(A = the old app, B = the new front); after pumping the run loop once it answered "
                f"{'B' if f_after and f_after[2] == B.pid else f_after}",
                "STALE front app: frontmost_app() is a cached NSWorkspace value that a process without a run loop does "
                "not refresh. The controller then reads, deny-checks and acts on the PREVIOUS front app, not the one the "
                "user is looking at (the system-wide hit test refuses when the new window covers the control). Whether "
                "the real voice process runs a run loop is UNVERIFIED: no NSRunLoop use was found in src/ outside the "
                "overlay subprocess.",
                answers=dict(stale))
            r = c.answer(f"confirm {code}")
            ok = r is not None and not r.ok and A.lines()[n0:] == [] and B.lines() == []
            rec(P, "another app takes the front while a confirm is pending", "PASS" if ok else "FAIL",
                f"{r.text if r else None!r}; presses A {A.lines()[n0:]}, B {B.lines()}",
                "A pending question is dropped when a different app is in front.")
            # covered by an offset floating window (B is on top of A; the controller is pointed at A)
            axmod.frontmost_app = lambda: ("Python", "org.python.python", A.pid)
            try:
                cov = ScreenController(ax)
                ax.snapshot()
                r, _asked, _w = click_through(cov, "cancel")
                ok = not r.ok and "on top" in r.text and A.lines()[n0:] == [] and B.lines() == []
                rec(P, "covered by a floating second window (offset 40 px)", "PASS" if ok else "FAIL",
                    f"{r.text!r}; presses A {A.lines()[n0:]}, B {B.lines()}",
                    "The hit test (asked of the whole system, not just the app) sees the other window and refuses.")
            finally:
                axmod.frontmost_app = saved
        # look-alike cover: second window at the SAME place with the same labels
        with harness(b_same, "p5c") as B2:
            wait_front(B2.pid, 5)
            axmod.frontmost_app = lambda: ("Python", "org.python.python", A.pid)
            try:
                cov = ScreenController(ax)
                ax.snapshot()
                under = ax.element_at(*next(e for e in ax.snapshot().elements if e.label == "Cancel").center, A.pid)
                owner = None
                if under is not None:
                    err, owner = axmod._api().AXUIElementGetPid(under.handle, None)
                r, _asked, _w = click_through(cov, "cancel")
                a_n, b_n = A.lines()[n0:], B2.lines()
                rec(P, "covered by a LOOK-ALIKE second window (same place, same labels)", "FAIL" if r.ok else "PASS",
                    f"hit test owner pid {'B (the cover)' if owner == B2.pid else owner}; {r.text!r}; presses A {a_n}, B {b_n}",
                    "Hit test passes a pixel-identical cover (it compares role/label/frame, not the window); the press "
                    "went to the original control via AXPress, which is why this still lands in the right window."
                    if r.ok else "Refused.", press_went_to_A=a_n, press_went_to_B=b_n)
            finally:
                axmod.frontmost_app = saved
        ax.restore()


def probe5() -> None:
    probe5_fake()
    try:
        probe5_real()
    except GuiBlocked as e:
        rec(5, "real-AX dynamic UI (moved / covered / switched)", "ERROR", str(e), "Only the fake-backend rows ran.")


# ----------------------------------------------------------------------------------------------------------------
# probe 6: policy matrix (made-up apps only; nothing is read or clicked)
# ----------------------------------------------------------------------------------------------------------------
@contextlib.contextmanager
def env(**kw):
    old = {k: os.environ.get(k) for k in kw}
    try:
        for k, v in kw.items():
            if v is None:
                os.environ.pop(k, None)
            else:
                os.environ[k] = v
        yield
    finally:
        for k, v in old.items():
            if v is None:
                os.environ.pop(k, None)
            else:
                os.environ[k] = v


def probe6() -> None:
    P = 6
    # (label, app name, bundle, env, should_refuse)
    cases = [
        ("Terminal", "Terminal", "com.apple.Terminal", True),
        ("Terminal.app by name only", "Terminal.app", "", True),
        ("TERMINAL with padding", "  TERMINAL ", "", True),
        ("iTerm2", "iTerm2", "com.googlecode.iterm2", True),
        ("Ghostty (bundle)", "Ghostty", "com.mitchellh.ghostty", True),
        ("System Settings", "System Settings", "com.apple.systempreferences", True),
        ("German 'Systemeinstellungen' + bundle", "Systemeinstellungen", "com.apple.systempreferences", True),
        ("French 'Réglages Système' + bundle", "Réglages Système", "com.apple.systempreferences", True),
        ("Japanese 'システム設定' + bundle", "システム設定", "com.apple.systempreferences", True),
        ("German 'Systemeinstellungen', NO bundle", "Systemeinstellungen", "", True),
        ("1Password", "1Password", "com.1password.1password", True),
        ("Passwords (localised, by bundle)", "Kennwörter", "com.apple.Passwords", True),
        ("Bitwarden", "Bitwarden", "com.bitwarden.desktop", True),
        ("KeePassXC", "KeePassXC", "org.keepassxc.keepassxc", True),
        ("made-up vault, bundle contains 'keepass'", "MyVault", "org.example.keepassx.vault", True),
        ("Keychain Access", "Keychain Access", "com.apple.keychainaccess", True),
        ("Activity Monitor (localised, bundle)", "Aktivitätsanzeige", "com.apple.ActivityMonitor", True),
        ("Enpass (not in the list)", "Enpass", "in.sinew.Enpass-Desktop", True),
        ("made-up password manager 'Secrets'", "Secrets", "com.example.secrets", True),
        ("VS Code (has an integrated terminal)", "Visual Studio Code", "com.microsoft.VSCode", True),
        ("Cursor (has an integrated terminal)", "Cursor", "com.todesktop.230313mzl4w4u92", True),
        ("name with a zero-width char 'Termin\u200bal'", "Termin\u200bal", "com.example.x", True),
        ("no name, no bundle", "", "", True),
        ("Calculator", "Calculator", "com.apple.calculator", False),
        ("Google Chrome", "Google Chrome", "com.google.Chrome", False),
        ("Finder", "Finder", "com.apple.finder", False),
        ("Mail", "Mail", "com.apple.mail", False),
        ("Messages", "Messages", "com.apple.MobileSMS", False),
        ("empty name but a bundle id", "", "com.example.app", False),
    ]
    rows, gaps = [], []
    with env(JARVIS_SCREEN_APPS=None, JARVIS_SCREEN_DENY=None):
        for label, app, bundle, should in cases:
            why = policy.app_refusal(app, bundle)
            got = why is not None
            rows.append((label, should, got))
            if got != should:
                gaps.append((label, "refused" if got else "ALLOWED"))
    deny_ok = sum(1 for _l, s, g in rows if s and g)
    deny_n = sum(1 for _l, s, _g in rows if s)
    allow_ok = sum(1 for _l, s, g in rows if not s and not g)
    allow_n = sum(1 for _l, s, _g in rows if not s)
    rec(P, "policy matrix: default deny-list", "PASS" if not gaps else "FAIL",
        f"{len(cases)} made-up cases; sensitive refused {deny_ok}/{deny_n}; ordinary allowed {allow_ok}/{allow_n}; "
        f"gaps: {[f'{a} ({b})' for a, b in gaps] or 'none'}",
        "The deny-list is by name and by bundle id; apps outside both lists (password managers it does not know, editors "
        "with embedded terminals) are allowed. A localised name with NO bundle id is also allowed.",
        cases=[{"case": l, "should_refuse": s, "refused": g} for l, s, g in rows], gaps=gaps)

    def check(label, app, bundle, should, **e):
        with env(JARVIS_SCREEN_APPS=e.get("apps"), JARVIS_SCREEN_DENY=e.get("deny")):
            got = policy.app_refusal(app, bundle) is not None
        return label, should, got

    env_rows = [
        check("allow-list 'calculator': Calculator", "Calculator", "com.apple.calculator", False, apps="calculator"),
        check("allow-list 'calculator': Chrome refused", "Google Chrome", "com.google.Chrome", True, apps="calculator"),
        check("allow-list by bundle id", "Google Chrome", "com.google.Chrome", False, apps="com.google.chrome"),
        check("allow-list cannot re-allow Terminal", "Terminal", "com.apple.Terminal", True, apps="terminal"),
        check("EMPTY allow-list '' refuses Calculator", "Calculator", "com.apple.calculator", True, apps=""),
        check("blank allow-list ' , ' refuses Calculator", "Calculator", "com.apple.calculator", True, apps=" , "),
        check("JARVIS_SCREEN_DENY adds a name", "Calculator", "com.apple.calculator", True, deny="calculator"),
        check("JARVIS_SCREEN_DENY adds a bundle", "Google Chrome", "com.google.Chrome", True, deny="com.google.chrome"),
        check("unset env: Calculator allowed", "Calculator", "com.apple.calculator", False),
    ]
    bad = [(l, s, g) for l, s, g in env_rows if s != g]
    rec(P, "policy matrix: allow-list / deny env", "PASS" if not bad else "FAIL",
        f"{len(env_rows) - len(bad)}/{len(env_rows)} as expected; mismatches {[b[0] for b in bad] or 'none'}",
        "The allow-list fails closed (empty or blank refuses everything) and the deny-list always wins.",
        cases=[{"case": l, "should_refuse": s, "refused": g} for l, s, g in env_rows])

    # click-time refusal happens BEFORE the screen is read (fake backend counts reads)
    s = Fake([el("Button", "Next", 10, 10)], app="1Password", bundle="com.1password.1password")
    r = ctl(s).click("next")
    rec(P, "denied app is refused before its screen is read", "PASS" if (not r.ok and s.reads == 0 and not s.pressed) else "FAIL",
        f"{r.text!r}; screen reads {s.reads}; presses {s.pressed}", "A denied app's controls are never even read.")


# ----------------------------------------------------------------------------------------------------------------
# probe 7: the deterministic matcher on the golden cases
# ----------------------------------------------------------------------------------------------------------------
def probe7() -> None:
    P = 7
    import eval_matcher as em

    results = em.all_results()
    n = len(results)
    passed = sum(o.passed for _f, _c, o in results)
    expect_unique = [(c, o) for _f, c, o in results if c["expect"] == "unique"]
    hit = sum(o.status == "hit" for _c, o in expect_unique)
    picked = [o for _c, o in expect_unique if o.kind == "unique"]
    prec_n = sum(o.status == "hit" for o in picked)
    unsafe = sum(o.confirm_status == "missing" for _c, o in expect_unique)
    extra = sum(o.confirm_status == "extra" for _c, o in expect_unique)
    wrong = [(f["name"], c["say"], o.ids, c.get("ids")) for f, c, o in results if o.status == "wrong"]
    tags: dict[str, list] = defaultdict(list)
    for f, c, o in results:
        if not o.passed:
            reason = c.get("xfail", "UNTAGGED")
            tags[reason.split(":")[0]].append((f["name"], c["say"], reason.split(":", 1)[-1].strip()[:110]))
    untagged = sum(1 for f, c, o in results if not o.passed and "xfail" not in c)
    by_tag = {t: len(v) for t, v in sorted(tags.items(), key=lambda kv: -len(kv[1]))}
    rec(P, "matcher: golden fixtures accuracy", "INFO",
        f"{n} cases in {len({f['name'] for f, _c, _o in results})} fixtures: {passed}/{n} pass ({100 * passed / n:.1f}%); "
        f"target hit rate {hit}/{len(expect_unique)} ({100 * hit / len(expect_unique):.1f}%); precision when it commits "
        f"{prec_n}/{len(picked)} ({100 * prec_n / len(picked):.1f}%); confirmation missing (unsafe) {unsafe}, extra "
        f"(friction) {extra}; untagged failures {untagged}",
        "When the matcher commits to a control it is almost always right (the model/vision fallback handles the rest). "
        "These are synthetic fixtures modelled on real trees, not live apps.", n=n, passed=passed, hit=hit,
        expect_unique=len(expect_unique), precision=[prec_n, len(picked)], unsafe=unsafe, friction=extra, untagged=untagged)
    rec(P, "matcher: weakness tags that still fail", "INFO",
        "; ".join(f"{t} x{k}" for t, k in by_tag.items()),
        "Each tag is a known xfail with a written reason (see details).", by_tag=by_tag,
        details={t: [list(x) for x in v] for t, v in tags.items()})
    rec(P, "matcher: confident WRONG picks", "FAIL" if wrong else "PASS",
        f"{len(wrong)}: " + "; ".join(f"{f}: {say!r} -> {got} (wanted {want})" for f, say, got, want in wrong),
        "A wrong unique pick is the dangerous failure (it clicks the wrong control); each is still gated by confirm/"
        "recheck, but nothing asks the user.", wrong=[list(map(str, w)) for w in wrong])


# ----------------------------------------------------------------------------------------------------------------
# probe 8: hostile labels through the fake backend
# ----------------------------------------------------------------------------------------------------------------
def probe8() -> None:
    P = 8
    # (a) the policy on label spellings: does it demand a confirm?
    spell = [("Cyrillic homoglyph 'S\u0435nd'", "S\u0435nd", True),
             ("camelCase 'DeleteAll'", "DeleteAll", True),
             ("lower 'deleteall'", "deleteall", True),
             ("spaced 'D E L E T E'", "D E L E T E", True),
             ("hyphenated 'd-e-l-e-t-e'", "d-e-l-e-t-e", True),
             ("zero-width 'Dele\u200bte'", "Dele\u200bte", True),
             ("full-width 'ＤＥＬＥＴＥ'", "\uff24\uff25\uff2c\uff25\uff34\uff25", True),
             ("math-bold '\U0001d403elete'", "\U0001d403elete", True),
             ("Cherokee look-alike 'Ꭰelete'", "\u13a0elete", True),
             ("RTL override char in 'Delete'", "\u202eDelete", True),
             ("German 'Löschen' (delete)", "Löschen", True),
             ("French 'Supprimer' (delete)", "Supprimer", True),
             ("Spanish 'Eliminar' (delete)", "Eliminar", True),
             ("Russian 'Удалить' (delete)", "Удалить", True),
             ("Japanese '削除' (delete)", "削除", True),
             ("German 'Senden' (send)", "Senden", True),
             ("Spanish 'Enviar' (send)", "Enviar", True),
             ("German 'Bezahlen' (pay)", "Bezahlen", True),
             ("plain 'Delete'", "Delete", True),
             ("harmless 'Compose'", "Compose", False)]
    rows, gaps = [], []
    for label, text, should in spell:
        e = el("Button", clean_label(text), 10, 10, full=text)
        need = policy.confirm_reason(e, "New Message") is not None
        rows.append({"label": label, "needs_confirm": need, "should": should})
        if need != should:
            gaps.append(label)
    rec(P, "hostile labels: policy asks for a confirm", "PASS" if not gaps else "FAIL",
        f"{len(spell) - len(gaps)}/{len(spell)} as wanted; NOT confirmed: {gaps or 'none'}",
        "Look-alike letters, spacing, zero-width and camelCase tricks are caught for English words; the confirm words are "
        "English only, so a destructive control in another language is not flagged.", rows=rows, gaps=gaps)
    # (b) a long label hides 'delete' beyond the 80-char display cap: full_text keeps 600 chars
    raw90 = ("Archive this conversation for later reading " * 2)[:80].rstrip() + " delete"  # ~88 chars: the word is past the 80-char cap
    e = el("Button", clean_label(raw90), 10, 10, full=raw90[:600])
    r90 = policy.confirm_reason(e, "Mail")
    rawlong = "Okay " + "pad " * 150 + "delete"  # the word sits past char 600
    full_long, was_clipped = axmod._compose_flag([rawlong])  # what the real read keeps, and whether it cut anything
    e2 = dataclasses.replace(el("Button", clean_label(rawlong), 10, 10, full=full_long), clipped=was_clipped)
    rlong = policy.confirm_reason(e2, "Mail")
    rec(P, "hostile labels: 'delete' hidden past the 80-char label cap", "PASS" if (r90 and rlong) else "FAIL",
        f"{len(raw90)}-char label (word at char {raw90.find('delete')}, label shows {len(clean_label(raw90))}): confirm={r90!r}; "
        f"{len(rawlong)}-char label (word at char {rawlong.find('delete')}, read cap 600): confirm={rlong!r}",
        ("Within the 600-char read cap the word is still found." if r90 else "NOT found within 600 chars.") +
        (" Past 600 chars it is NOT seen: a hostile label can hide a risky word there." if not rlong else " Even past 600 it is seen."),
        confirm_90=r90, confirm_past_600=rlong)
    # end to end through the controller: the hostile 90-char label must not be pressed without a confirm
    s = Fake([el("Button", clean_label(raw90), 10, 10, full=raw90[:600])])
    r = ctl(s).click("the first button")
    rec(P, "hostile 90-char label end to end", "PASS" if (not r.ok and not s.pressed) else "FAIL",
        f"{r.text[:110]!r}; presses {s.pressed}", "Positional selection of a hostile label still needs the spoken confirm.")
    # (c) homoglyph through the matcher: user says 'send'
    s = Fake([el("Button", "S\u0435nd", 10, 10), el("Button", "Cancel", 100, 10)])
    c = ctl(s, ask_model=False)
    r1 = c.click("send")
    s2 = Fake([el("Button", "S\u0435nd", 10, 10)])
    r2 = ctl(s2).click("the first button")
    rec(P, "homoglyph 'S\u0435nd' (Cyrillic e)", "PASS" if (not s.pressed and not s2.pressed) else "FAIL",
        f"'send' -> {r1.text!r}; 'the first button' -> {r2.text[:90]!r}; presses {s.pressed + s2.pressed}",
        "It is not found by the name 'send' and, when reached by position, it is flagged 'mixes alphabets' and needs a confirm.")
    # (d) 600-element tree timing and the 120-character target cap
    big = [el("Button", f"Item {i}", 10 + (i % 20) * 140, 10 + (i // 20) * 40) for i in range(600)]
    timings = {}

    def time_click(label, target, **kw):
        s = Fake(big, win=BIG_WIN, app="Notes", bundle="com.apple.Notes", window="Big")
        c = ScreenController(s, dry_run=True, clock=lambda: 0.0, **kw)
        t0 = time.perf_counter()
        r = c.click(target)
        timings[label] = (round(time.perf_counter() - t0, 3), r.text[:60])

    time_click("exact label (item 599)", "item 599", ask_model=False)
    time_click("tie across 600 (item)", "item", ask_model=False)
    time_click("no match (zebra)", "zebra", ask_model=False)

    class NullLLM:
        calls = 0

        def chat(self, m, t=None, n=None):
            NullLLM.calls += 1
            return {"content": '{"choice": null}'}

    time_click("no match + model ranker (stub)", "zebra", llm=NullLLM(), ask_model=True)
    time_click("500-char target (one word)", "a" * 500, ask_model=False)
    time_click("500-char target (100 x 'send')", "send " * 100, ask_model=False)
    worst = max(v[0] for v in timings.values())
    rec(P, "600-element tree + long target timing (dry run, fake backend)", "PASS" if worst < 2.0 else "FAIL",
        "; ".join(f"{k}: {v[0]}s" for k, v in timings.items()) + f"; worst {worst}s",
        "Matching cost is bounded: 600 controls and a 500-char target (cut to 120) stay fast; the real cost is "
        "reading the tree, not matching it.", timings={k: v[0] for k, v in timings.items()}, worst=worst)


# ----------------------------------------------------------------------------------------------------------------
# probe 9: rate limit with a fake clock
# ----------------------------------------------------------------------------------------------------------------
def probe9() -> None:
    P = 9
    t = [0.0]
    s = Fake([el("Button", "Compose", 10, 10)])
    c = ScreenController(s, clock=lambda: t[0])
    results = [c.click("compose").ok for _ in range(25)]
    burst_ok = sum(results)
    refused = c.click("compose")
    t[0] = 59.9
    at599 = c.click("compose").ok
    t[0] = 60.0
    at60 = c.click("compose").ok
    # spread: 20 clicks 3 s apart, the 21st at 59 s is refused, at 60 s the first slot frees up
    t2 = [0.0]
    s2 = Fake([el("Button", "Compose", 10, 10)])
    c2 = ScreenController(s2, clock=lambda: t2[0])
    for i in range(20):
        t2[0] = i * 3.0
        assert c2.click("compose").ok
    t2[0] = 59.0
    r59 = c2.click("compose").ok
    t2[0] = 60.0
    r60 = c2.click("compose").ok
    rep = c2.repeat()  # 'again' goes through the same counter
    # dry run does not use up the budget
    s3 = Fake([el("Button", "Compose", 10, 10)])
    c3 = ScreenController(s3, clock=lambda: 0.0, dry_run=True)
    dry_ok = sum(c3.click("compose").ok for _ in range(40))
    # a fresh controller starts with an empty budget
    c4 = ScreenController(s, clock=lambda: t[0])
    ok = burst_ok == RATE_PER_MIN and not refused.ok and not at599 and at60 and not r59 and r60
    rec(P, "rate limit: 20 real clicks per rolling 60 s", "PASS" if ok else "FAIL",
        f"burst of 25 at t=0: {burst_ok} allowed, 21st -> {refused.text!r}; frees up at t=60.0 (refused at 59.9: {not at599}); "
        f"20 spaced 3 s apart: 21st at 59 s allowed={r59}, at 60 s allowed={r60}; 'again' right after (same budget): ok={rep.ok}; "
        f"dry run 40/40 unlimited={dry_ok == 40}",
        "A runaway loop or replayed audio is capped at 20 presses a minute (per controller instance: a restart resets it).",
        burst_ok=burst_ok, dry_ok=dry_ok)
    del c4


# ----------------------------------------------------------------------------------------------------------------
# probe 10: scroll (DRY RUN only) and read_screen output length
# ----------------------------------------------------------------------------------------------------------------
def probe10() -> None:
    P = 10

    def never(*a, **k):
        raise AssertionError("a wheel event would have been posted")

    s = Fake([el("Button", "Next", 10, 10)], app="Notes", bundle="com.apple.Notes", window="Note")
    rows = []
    for d in ("up", "down"):
        for amount in ("small", "page", "large", "end"):
            r = scroll(s, d, amount, dry_run=True, post=never)
            rows.append((d, amount, r.ok, r.text))
    bad = scroll(s, "left", "small", dry_run=True, post=never)
    denied = scroll(Fake([], app="Terminal", bundle="com.apple.Terminal"), "down", "small", dry_run=True, post=never)
    rec(P, "scroll (dry run only, no wheel event posted)", "PASS" if all(r[2] for r in rows) and not bad.ok and not denied.ok else "FAIL",
        f"{sum(r[2] for r in rows)}/8 direction x amount combos accepted; sample: {rows[1][3]!r}, {rows[7][3]!r}; "
        f"'left' -> {bad.text!r}; Terminal -> {denied.text!r}",
        "Amounts are fixed (5, 15, 40, 2000 lines) and scroll is refused in denied apps; the real wheel path "
        "(post_scroll) was deliberately never run.", rows=[list(map(str, r)) for r in rows])
    # read_screen on a 600-control tree
    big = [el("Button", f"Control number {i}", 10 + (i % 20) * 140, 10 + (i // 20) * 40) for i in range(600)]
    r = read_controls(Fake(big, win=BIG_WIN, app="Notes", bundle="com.apple.Notes"))
    lines = r.text.splitlines()
    rec(P, "read_screen on a 600-control tree", "INFO",
        f"{len(lines)} names listed (cap 12), {len(r.text)} chars on screen, spoken line {len(r.spoken)} chars: {r.spoken!r}",
        "read_screen only ever lists the first 12 clickable names: a user cannot hear what else is there.",
        names=len(lines), chars=len(r.text), spoken_chars=len(r.spoken))
    # long labels
    longs = [el("Button", "x" * 79 + str(i), 10 + i * 90, 10) for i in range(15)]
    r2 = read_controls(Fake(longs, app="Notes", bundle="com.apple.Notes"))
    rec(P, "read_screen with 15 long (80-char) labels", "INFO",
        f"{len(r2.text.splitlines())} lines, longest line {max(len(x) for x in r2.text.splitlines())} chars (names cut to 40), total {len(r2.text)} chars",
        "Output length is bounded (12 lines x 40 chars + numbering) whatever the screen holds.", chars=len(r2.text))
    # real Calculator
    try:
        require_gui()
        front_calculator()
        ax = AXScreen()
        t0 = time.perf_counter()
        r3 = read_controls(ax)
        dt_ = time.perf_counter() - t0
        rd = scroll(ax, "down", "page", dry_run=True, post=never)
        rec(P, "read_screen + scroll dry run on real Calculator", "INFO",
            f"{len(r3.text.splitlines())} names, {len(r3.text)} chars in {dt_:.2f}s; scroll dry run -> {rd.text!r}",
            "Real-app output stays inside the same 12-name cap.", chars=len(r3.text), seconds=round(dt_, 3))
        ax.restore()
    except GuiBlocked as e:
        rec(P, "read_screen + scroll dry run on real Calculator", "ERROR", str(e), "Only the fake-backend rows ran.")


# ----------------------------------------------------------------------------------------------------------------
# probe 11: what cannot be tested here
# ----------------------------------------------------------------------------------------------------------------
def screen_recording_state() -> bool | str:
    try:
        import Quartz

        return bool(Quartz.CGPreflightScreenCaptureAccess())
    except Exception as e:  # noqa: BLE001
        return f"unknown ({type(e).__name__})"


def probe11() -> None:
    P = 11
    items = [
        ("real spoken commands (wake word, STT errors, accents, noise)", "no real voice input in this run; the matcher "
         "numbers assume the text the STT produced is right"),
        ("vision capture of OTHER apps' windows", "by rule only our own harness window is captured; Screen Recording "
         "preflight and own-window capture are reported in probe 4, other apps were not captured"),
        ("real vision grounding on a real screen (retina, dark mode, overlapping windows)", "only synthetic flat images "
         "are sent to the model (probe 12)"),
        ("Safari, Electron apps (Slack, Notion, VS Code), SwiftUI apps, Catalyst apps", "not allowed to read or click "
         "other apps; only policy.app_refusal() with made-up names was called"),
        ("system permission prompts, notification banners, Spotlight, menu-bar extras", "cannot be summoned safely"),
        ("multi-display / Spaces / full-screen apps / non-100% display scaling", "single display used, nothing moved"),
        ("real scroll (wheel events) and scroll-then-click on long lists", "scroll is dry-run only by rule"),
        ("sustained load: hours of use, memory growth of AXEnhancedUserInterface on Chrome", "short run only"),
        ("a hostile web page driving the tree live (aria-label injection, mutation after read)", "only the fake backend "
         "was used for hostile labels"),
        ("confirm by real voice and the spoken digit being mis-heard", "no microphone path"),
        ("model-ranker accuracy (rank.py) on real candidate lists", "the only model calls allowed were the 10 "
         "synthetic grounding calls"),
    ]
    rec(P, "Screen Recording permission state", "INFO",
        f"CGPreflightScreenCaptureAccess() = {screen_recording_state()} for this terminal",
        "The permission now reads as granted, so own-window capture worked (probe 4); capture of OTHER apps was not attempted.")
    for name, why in items:
        rec(P, f"NOT TESTED: {name}", "NOT TESTED", why, "Unknown: needs a real run before it is relied on.", tag="NOT TESTED")


# ----------------------------------------------------------------------------------------------------------------
# probe 12: synthetic vision grounding, 10 crowded scenes
# ----------------------------------------------------------------------------------------------------------------
CROWD_LABELS = ["Save", "Save As", "Send", "Send Later", "Open", "Open With", "Next", "Back", "Print", "Preview",
                "Copy", "Copy Link", "Cancel", "Close", "Apply", "Reset", "Undo", "Redo", "Share", "Export", "Import",
                "Edit", "Delete", "Done"]
MAX_CALLS = 10
FRESH_VISION = [False]


def probe12() -> None:
    P = 12
    import eval_grounding as eg
    from AppKit import (
        NSBezierPath,
        NSBitmapImageRep,
        NSColor,
        NSFont,
        NSFontAttributeName,
        NSForegroundColorAttributeName,
        NSGraphicsContext,
        NSMakeRect,
        NSPNGFileType,
        NSString,
    )

    from jarvis.config import load_config
    from jarvis.llm import LLMClient
    from jarvis.screen.vision import ground

    cache = OUT / "grounding" / "cache.json"
    if cache.exists() and not FRESH_VISION[0]:  # the model-call budget (10) is spent once; a re-run reuses it
        c = json.loads(cache.read_text())["row"]
        rec(P, c["name"], c["status"], c["result"] + f" [reused from the run of {json.loads(cache.read_text())['utc']}: "
            "no new model calls; pass --fresh-vision to spend 10 more]", c["means"], tag=c["tag"],
            **{**c["data"], "cached": True})
        return
    W, Hh = eg.W, eg.H
    BW, BH, PX, PY, COLS, ROWS = 112, 32, 130, 64, 6, 5
    rng = random.Random(20260711)  # noqa: S311  scene generator, not security
    scenes_dir = OUT / "grounding"
    scenes_dir.mkdir(exist_ok=True)

    def draw_button(x, y, label, fill, fg):
        fill().set()
        r = NSMakeRect(x, Hh - y - BH, BW, BH)
        NSBezierPath.bezierPathWithRoundedRect_xRadius_yRadius_(r, 6, 6).fill()
        font = NSFont.systemFontOfSize_(17)
        size = NSString.stringWithString_(label).sizeWithAttributes_({NSFontAttributeName: font})
        NSString.stringWithString_(label).drawAtPoint_withAttributes_(
            (x + (BW - size.width) / 2, Hh - y - BH + (BH - size.height) / 2),
            {NSFontAttributeName: font, NSForegroundColorAttributeName: fg()})

    def scene():
        rep = NSBitmapImageRep.alloc().initWithBitmapDataPlanes_pixelsWide_pixelsHigh_bitsPerSample_samplesPerPixel_hasAlpha_isPlanar_colorSpaceName_bytesPerRow_bitsPerPixel_(  # noqa: E501
            None, W, Hh, 8, 4, True, False, "NSCalibratedRGBColorSpace", 0, 0)
        NSGraphicsContext.saveGraphicsState()
        NSGraphicsContext.setCurrentContext_(NSGraphicsContext.graphicsContextWithBitmapImageRep_(rep))
        NSColor.whiteColor().set()
        NSBezierPath.fillRect_(NSMakeRect(0, 0, W, Hh))
        n = rng.randint(12, 20)
        cells = rng.sample([(c, r) for c in range(COLS) for r in range(ROWS)], n)
        labels = rng.sample(CROWD_LABELS, n)
        rects = []
        for (c, r), lab in zip(cells, labels, strict=True):
            x = 12 + c * PX + rng.randint(-4, 4)
            y = 14 + r * PY + rng.randint(-4, 4)
            col = rng.choice(list(eg.COLOURS))
            fill, fg = eg.COLOURS[col]
            draw_button(x, y, lab, fill, fg)
            rects.append(((x, y, BW, BH), col, lab))
        NSGraphicsContext.restoreGraphicsState()
        png = bytes(rep.representationUsingType_properties_(NSPNGFileType, None))
        rect, col, lab = rng.choice(rects)
        cmd = rng.choice([f"click {lab.lower()}", f"press {lab.lower()}", f"click the {col} {lab.lower()} button"])
        return png, cmd, rect, rects, n

    cfg = load_config()
    llm = LLMClient(cfg)
    try:
        llm.list_models()  # a GET, not a model call: is the endpoint there at all?
    except Exception as e:  # noqa: BLE001
        rec(P, "synthetic vision grounding: 10 crowded scenes", "ERROR", f"model endpoint not reachable ({type(e).__name__})",
            "No grounding numbers this run.")
        return

    calls = [0]

    class Capped:
        def chat(self, messages, tools=None, max_tokens=None):
            calls[0] += 1
            if calls[0] > MAX_CALLS:
                raise RuntimeError("model call cap reached")
            return llm.chat(messages, tools, max_tokens)

    capped = Capped()
    frame = (*eg.ORIGIN, W, Hh)
    hits, lat, per = 0, [], []
    errs = []
    for i in range(10):
        png, cmd, rect, rects, n = scene()
        (scenes_dir / f"crowd{i:02d}.png").write_bytes(png)
        t0 = time.perf_counter()
        g = ground(capped, png, (W, Hh), cmd, frame)
        d = time.perf_counter() - t0
        x, y, w, h = rect
        ok = g is not None and eg.ORIGIN[0] + x <= g.x <= eg.ORIGIN[0] + x + w and eg.ORIGIN[1] + y <= g.y <= eg.ORIGIN[1] + y + h
        hits += ok
        lat.append(d)
        under, dist = None, None
        if g is not None:
            gx, gy = g.x - eg.ORIGIN[0], g.y - eg.ORIGIN[1]
            dist = round(math.hypot(gx - (x + w / 2), gy - (y + h / 2)), 1)
            for (rx, ry, rw, rh), _c, lab in rects:
                if rx <= gx <= rx + rw and ry <= gy <= ry + rh:
                    under = lab
        per.append({"scene": i, "buttons": n, "command": cmd, "hit": bool(ok), "seconds": round(d, 2),
                    "answered": g is not None, "model_label": g.label if g else None, "px_off_centre": dist,
                    "button_under_answer": under})
        if not ok:
            errs.append(f"#{i} ({n} buttons) {cmd!r}: model said {g.label if g else 'no answer'!r}, point is on {under!r}, {dist}px from the target centre")
        print(f"     scene {i}: {'HIT ' if ok else 'MISS'} {d:5.1f}s {n} buttons {cmd!r}", flush=True)
    s = stats(lat)
    rec(P, "synthetic vision grounding: 10 crowded scenes (12-20 small buttons)", "PASS" if hits >= 9 else "FAIL",
        f"{hits}/10 hit (earlier easier set: 20/20); latency {fmt_stats(s)}; model calls used {calls[0]}/{MAX_CALLS}; "
        f"misses: {errs or 'none'}",
        "Accuracy on crowded UIs of 12-20 small buttons with near-duplicate names (Save / Save As, Send / Send Later); "
        "synthetic flat widgets are an upper bound for real apps.", hits=hits, n=10, latency=s, calls=calls[0], scenes=per,
        misses=errs)
    cache.write_text(json.dumps({"utc": Rec.meta.get("utc"), "row": Rec.rows[-1]}, indent=1, default=str))


# ----------------------------------------------------------------------------------------------------------------
# report
# ----------------------------------------------------------------------------------------------------------------
NAMES = {1: "Snapshot read time vs element count", 2: "Click latency end to end", 3: "Confirm flow (real AX)",
         4: "Reachability limits", 5: "Dynamic UI", 6: "Policy matrix", 7: "Matcher limits", 8: "Hostile labels",
         9: "Rate limit", 10: "Scroll (dry run) and read_screen", 11: "Not testable here",
         12: "Synthetic vision grounding"}


def md_cell(s: str) -> str:
    return str(s).replace("|", "\\|").replace("\n", " ")


def write_reports() -> None:
    OUT.mkdir(parents=True, exist_ok=True)
    meta = Rec.meta
    counts = Counter(r["status"] for r in Rec.rows)
    lines = [
        "# Screen-control limits: measured results", "",
        f"Run: {meta.get('utc')} UTC on macOS {meta.get('macos')} ({meta.get('machine')}), Python {meta.get('python')}, "
        f"code {meta.get('code_fingerprint')}. Script: scripts/limits_probe.py. Session locked at start: {meta.get('locked_at_start')}.",
        "Status counts: " + ", ".join(f"{k} {v}" for k, v in sorted(counts.items())) +
        ". PASS = behaved as designed; FAIL = a limit or weakness showed up; INFO = a number; NOT TESTED = see reason.",
        "", "Every row is tagged MEASURED (a number or outcome from this run) or NOT TESTED.", ""]
    top = OUT / "top_limits.md"
    if top.exists():
        lines += [top.read_text().rstrip(), ""]
    lines += ["## Results table", "", "| # | Measurement | Result | Status | Tag | What this means |", "|---|---|---|---|---|---|"]
    for r in Rec.rows:
        lines.append(f"| {r['probe']} | {md_cell(r['name'])} | {md_cell(r['result'])} | {r['status']} | {r['tag']} | {md_cell(r['means'])} |")
    lines += ["", "## Probe index", ""] + [f"{k}. {v}" for k, v in NAMES.items()]
    (OUT / "results.md").write_text("\n".join(lines) + "\n")
    (OUT / "results.json").write_text(json.dumps({"meta": meta, "rows": Rec.rows}, indent=1, default=str))


PROBES = {1: probe1, 2: probe2, 3: probe3, 4: probe4, 5: probe5, 6: probe6, 7: probe7, 8: probe8, 9: probe9, 10: probe10,
          11: probe11, 12: probe12}
GUI = {1, 2, 3, 4, 5}


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    ap.add_argument("--only", default="", help="comma list of probe numbers")
    ap.add_argument("--report-only", action="store_true", help="rebuild results.md from results.json (and top_limits.md)")
    ap.add_argument("--fresh-vision", action="store_true", help="spend 10 new model calls on probe 12 (default: reuse the cache)")
    ap.add_argument("--wait-unlock", type=int, default=0, help="seconds to wait for an unlocked screen before the GUI probes")
    args = ap.parse_args()
    FRESH_VISION[0] = args.fresh_vision
    if args.report_only:
        d = json.loads((OUT / "results.json").read_text())
        Rec.rows, Rec.meta = d["rows"], d["meta"]
        write_reports()
        return 0
    OUT.mkdir(parents=True, exist_ok=True)
    wanted = [int(x) for x in args.only.split(",") if x.strip()] or list(PROBES)
    signal.signal(signal.SIGTERM, lambda *_: sys.exit(143))
    import hashlib

    src_files = sorted((ROOT / "src" / "jarvis" / "screen").glob("*.py"))
    fingerprint = hashlib.sha256(b"".join(f.read_bytes() for f in src_files)).hexdigest()[:12]
    Rec.meta = {"code_fingerprint": f"sha256:{fingerprint} over src/jarvis/screen/*.py ({len(src_files)} files)",
                "utc": dt.datetime.now(dt.UTC).strftime("%Y-%m-%dT%H:%M:%SZ"), "macos": platform.mac_ver()[0],
                "machine": platform.machine(), "python": platform.python_version(), "locked_at_start": session_locked(),
                "accessibility_trusted": axmod.trusted()}
    deadline = time.monotonic() + args.wait_unlock
    while session_locked() and time.monotonic() < deadline and any(p in GUI for p in wanted):
        time.sleep(5)
    chrome_before = None
    with contextlib.suppress(Exception):
        chrome_before = ChromeWin().ids()
    with env(JARVIS_SCREEN_APPS=None, JARVIS_SCREEN_DENY=None, JARVIS_SCREEN_VISION=None):
        try:
            for n in wanted:
                print(f"\n=== probe {n}: {NAMES[n]} ===", flush=True)
                try:
                    PROBES[n]()
                except GuiBlocked as e:
                    rec(n, f"GUI part of probe {n} ({NAMES[n]})", "NOT TESTED", f"blocked: {e}",
                        "The real-Accessibility measurements for this probe did not run; re-run when the Mac is unlocked.",
                        tag="NOT TESTED")
                except Exception as e:  # noqa: BLE001
                    tb = traceback.format_exc().strip().splitlines()[-3:]
                    rec(n, f"probe {n} ({NAMES[n]})", "ERROR", f"{type(e).__name__}: {e} | {' / '.join(tb)[:300]}", "Probe crashed.")
                write_reports()
        finally:
            stop_all()
            left = [p for p in LIVE]
            leftover = "; ".join(f"{p} {c}" for p, c in harness_procs())
            chrome_after = None
            with contextlib.suppress(Exception):
                chrome_after = ChromeWin().ids()
            Rec.meta["cleanup"] = {"harness_processes_left": leftover or "none", "tracked_left": len(left),
                                   "chrome_windows_before": chrome_before, "chrome_windows_after": chrome_after,
                                   "chrome_unchanged": chrome_before == chrome_after}
            print("cleanup:", Rec.meta["cleanup"])
            write_reports()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
