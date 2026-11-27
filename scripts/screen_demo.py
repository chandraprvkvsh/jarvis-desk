#!/usr/bin/env python3
"""End-to-end screen-control demo: the REAL pipeline against the REAL macOS Accessibility tree, no model.

    Agent(None, Toolbox()).handle("click seven")  ->  router -> click tool -> ScreenController -> AXScreen -> press

Drives Calculator (7 + 3 = 10), reads the display back through Accessibility to check the arithmetic really happened,
and prints a table: spoken phrase -> routed tool -> result text -> latency. A phrase that does not work is reported
as it is (the phrase "click plus" is a known synonym gap: Calculator calls that button "Add").

    .venv/bin/python scripts/screen_demo.py             # live: presses Calculator's buttons
    .venv/bin/python scripts/screen_demo.py --dry-run   # nothing is pressed; every click only says what it would do

Needs the Accessibility permission for the terminal you run it from. Exit status: 0 when the display reads 10 (or in
--dry-run), 1 when it does not, 2 when Accessibility is not granted. Calculator is left open, showing the result.
"""

from __future__ import annotations

import argparse
import re
import statistics
import subprocess
import sys
import time
from dataclasses import dataclass

from jarvis.agent import Agent
from jarvis.router import route_all
from jarvis.screen import ax as axmod
from jarvis.screen.ax import AXScreen
from jarvis.screen.controller import ScreenController
from jarvis.tools import Toolbox

APP = "Calculator"
EXPECTED = "10"


@dataclass
class Row:
    phrase: str
    tool: str  # what the router chose, from the agent's own call log
    ok: bool
    text: str
    ms: float  # the whole agent.handle() call
    route_ms: float  # route_all() alone (pattern match + apps/sites lookup)
    display: str  # what Calculator's display said right after
    parts: dict[str, float]  # backend time inside this call, by operation
    note: str = ""


# --- driving the app (not timed) ------------------------------------------------------------------------------------
def osa(script: str) -> str:
    r = subprocess.run(["osascript", "-e", script], capture_output=True, text=True, timeout=10, check=False)
    return r.stdout.strip()


def launch_calculator() -> None:
    subprocess.run(["open", "-a", APP], check=False)
    for _ in range(40):
        if osa(f'tell application "System Events" to exists process "{APP}"') == "true":
            break
        time.sleep(0.25)


def place_window(x: int = 1000, y: int = 120) -> None:
    """Move Calculator to the right edge. Other apps' windows (a test harness, a mail draft) may sit on top of it: the
    controller refuses to click a control something else covers, which is correct, but it makes the demo meaningless."""
    osa(f'tell application "System Events" to tell process "{APP}" to set position of window 1 to {{{x}, {y}}}')


def frontmost(timeout: float = 3.0) -> bool:
    """Bring Calculator to the front and wait until Accessibility agrees. Not part of any timing."""
    end = time.monotonic() + timeout
    while time.monotonic() < end:
        osa(f'tell application "{APP}" to activate')
        front = axmod.frontmost_app()
        if front and front[0] == APP:
            time.sleep(0.15)  # let the window settle after the switch
            return True
        time.sleep(0.15)
    return False


def display() -> str:
    """The result line of the display via Accessibility: AXStaticText values in Calculator's window."""
    import ApplicationServices as AS

    front = axmod.frontmost_app()
    if not front or front[0] != APP:
        return "?"
    app = AS.AXUIElementCreateApplication(front[2])
    err, win = AS.AXUIElementCopyAttributeValue(app, "AXFocusedWindow", None)
    if err != 0 or win is None:
        return "?"

    texts: list[str] = []

    def walk(el, depth=0):
        err, role = AS.AXUIElementCopyAttributeValue(el, "AXRole", None)
        if role == "AXStaticText":
            err, val = AS.AXUIElementCopyAttributeValue(el, "AXValue", None)
            if err == 0 and isinstance(val, str) and val.strip():
                texts.append(val.strip())
        if depth < 12:
            err, kids = AS.AXUIElementCopyAttributeValue(el, "AXChildren", None)
            for k in kids or []:
                walk(k, depth + 1)

    walk(win)
    # Calculator shows the expression ("7 + 3") above the result ("10"); the result is the last text. Invisible
    # direction marks around the digits are dropped.
    return (
        "".join(c for c in texts[-1] if c.isprintable() and c not in "\u200e\u200f\u202a\u202c\u2066\u2069")
        if texts
        else "?"
    )


# --- timing inside the backend: where the milliseconds go -----------------------------------------------------------
class Timed(AXScreen):
    """The real AXScreen, with a stopwatch on each operation so a slow command can be pinned on the right step."""

    def __init__(self) -> None:
        super().__init__()
        self.spent: dict[str, float] = {}

    def _t(self, name, fn, *a):
        t = time.perf_counter()
        try:
            return fn(*a)
        finally:
            self.spent[name] = self.spent.get(name, 0.0) + (time.perf_counter() - t) * 1000

    def snapshot(self):
        return self._t("snapshot", super().snapshot)

    def element_at(self, x, y, pid):
        return self._t("element_at", super().element_at, x, y, pid)

    def press(self, e):
        return self._t("press", super().press, e)

    def click_at(self, x, y):
        return self._t("click_at", super().click_at, x, y)


def make_agent(dry_run: bool) -> tuple[Agent, Timed]:
    backend = Timed()
    box = Toolbox(dry_run=dry_run, screen=ScreenController(backend, None, dry_run=dry_run))
    return Agent(None, box), backend  # no model: only the deterministic router can answer


def say(agent: Agent, backend: Timed, phrase: str, note: str = "") -> Row:
    if not frontmost():
        return Row(phrase, "-", False, "Calculator would not come to the front", 0.0, 0.0, "?", {}, note)
    t = time.perf_counter()
    routes = route_all(phrase)
    route_ms = (time.perf_counter() - t) * 1000
    backend.spent.clear()
    t = time.perf_counter()
    res = agent.handle(phrase)
    ms = (time.perf_counter() - t) * 1000
    tool = ", ".join(res.calls) if res.calls else ("click_answer" if res.text in ("Cancelled.",) else "(no route)")
    if not res.calls and routes:
        tool = "(route found, not run)"
    return Row(phrase, tool, res.ok, res.text, ms, route_ms, display(), dict(backend.spent), note)


# --- output ---------------------------------------------------------------------------------------------------------
def table(rows: list[Row]) -> None:
    def cut(s: str, n: int) -> str:
        s = s.replace("\n", " ")
        return s if len(s) <= n else s[: n - 1] + "…"

    print(f"{'spoken phrase':<26} {'routed tool':<30} {'ok':<5} {'ms':>7}  {'disp':<5} result")
    print("-" * 140)
    for r in rows:
        print(
            f"{cut(r.phrase, 26):<26} {cut(r.tool, 30):<30} {'yes' if r.ok else 'NO':<5} {r.ms:7.0f}  "
            f"{cut(r.display, 5):<5} {cut(r.text, 70)}"
        )


def breakdown(rows: list[Row]) -> None:
    print(
        f"\n{'spoken phrase':<26} {'route_all':>9} {'snapshot':>9} {'element_at':>10} {'press':>7} {'other':>7} "
        f"{'total':>7}"
    )
    for r in rows:
        if not r.parts and not r.route_ms:
            continue
        snap, el, pr = (r.parts.get(k, 0.0) for k in ("snapshot", "element_at", "press"))
        other = r.ms - snap - el - pr
        print(f"{r.phrase[:26]:<26} {r.route_ms:9.0f} {snap:9.0f} {el:10.0f} {pr:7.0f} {other:7.0f} {r.ms:7.0f}")


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    ap.add_argument("--dry-run", action="store_true", help="press nothing; each click only reports what it would do")
    args = ap.parse_args()

    if not axmod.trusted():
        print("Accessibility is not granted for this terminal (System Settings > Privacy & Security > Accessibility).")
        return 2
    launch_calculator()
    if not frontmost():
        print("Could not bring Calculator to the front.")
        return 1

    place_window()
    frontmost()
    agent, backend = make_agent(args.dry_run)
    print(f"mode: {'DRY RUN (nothing pressed)' if args.dry_run else 'LIVE'}   display at start: {display()!r}\n")

    # 1. the arithmetic: 7 + 3 = 10 ---------------------------------------------------------------------------------
    rows: list[Row] = []
    sequence = ["click all clear", "click seven", "click plus", "click add", "click three", "click equals"]
    for phrase in sequence:
        rows.append(say(agent, backend, phrase))
    final = display()
    print("== 7 + 3 through spoken commands ==")
    table(rows)
    breakdown(rows)

    # 2. "the second option" / "the third one": what an ordinal picks in a window that has no option group ------------
    # Always dry-run (own agent): the point is to see WHICH control it would choose, and one of them may be a window
    # button. Clicking blindly is exactly what this check is here to avoid.
    dry_agent, dry_backend = make_agent(True)
    ordinal_rows = [
        say(dry_agent, dry_backend, p)
        for p in ("click the second option", "click the third one", "click the last button")
    ]
    print("\n== ordinal phrases, DRY RUN (which control would be chosen) ==")
    table(ordinal_rows)

    # 3. the confirm flow, DRY RUN. Calculator's 'Delete' button contains the word 'delete', which policy treats as
    #    irreversible, so the click is held until the user says 'confirm' (and 'cancel' drops it). ---------------------
    def confirm_phrase(asked: Row) -> str:
        """The prompt may carry a code ("confirm 8"): say what it asks for, else just 'confirm'."""
        m = re.search(r"confirm\s+(\w+)'", asked.text)
        return f"confirm {m.group(1)}" if m else "confirm"

    flow_rows = [say(dry_agent, dry_backend, "click delete")]
    flow_rows.append(say(dry_agent, dry_backend, confirm_phrase(flow_rows[-1])))
    flow_rows.append(say(dry_agent, dry_backend, "click delete"))
    flow_rows.append(say(dry_agent, dry_backend, "cancel"))
    flow_rows.append(say(dry_agent, dry_backend, "click delete"))
    flow_rows.append(say(dry_agent, dry_backend, "click seven"))  # an unrelated command must drop the pending question
    flow_rows.append(say(dry_agent, dry_backend, "confirm"))  # ...so this must NOT confirm anything
    print("\n== confirm flow, DRY RUN ==")
    table(flow_rows)

    # 4. verdict -----------------------------------------------------------------------------------------------------
    by = {r.phrase: r for r in rows}
    print("\n== verdict ==")
    for phrase in ("click seven", "click plus", "click add", "click three", "click equals", "click all clear"):
        r = by[phrase]
        print(f"  {phrase:<18} {'ok  ' if r.ok else 'FAIL'} {r.text}")
    clicks = [r for r in rows if r.ms and r.parts.get("snapshot")]  # commands that actually reached the screen layer
    if clicks:
        ms = [r.ms for r in clicks]
        print(
            f"\nlatency per click that reached the screen ({len(ms)} commands): total {sum(ms):.0f} ms, "
            f"median {statistics.median(ms):.0f} ms, min {min(ms):.0f}, max {max(ms):.0f}"
        )
    routed_only = [r for r in rows if not r.parts.get("snapshot")]
    for r in routed_only:
        print(f"  note: {r.phrase!r} never reached the screen layer: {r.tool}: {r.text}")

    if args.dry_run:
        print(f"\ndisplay after (dry run, nothing pressed): {final!r}")
        return 0
    print(f"\ndisplay after 7 + 3: {final!r} (expected {EXPECTED!r})")
    if final != EXPECTED:
        print("FAIL: the display does not show 10.")
        return 1
    print("PASS: Calculator shows 10; it is left open.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
