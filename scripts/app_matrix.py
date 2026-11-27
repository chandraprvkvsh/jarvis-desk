#!/usr/bin/env python3
"""Read-only matrix: how does the Accessibility reader do on real apps?

    .venv/bin/python scripts/app_matrix.py Finder Safari Notes

For each RUNNING app (none is launched): bring it to the front (osascript `activate`, nothing else), take two snapshots
and print COUNTS only: read time, elements per role, whether the read was cut short, and what a dry-run click on
its first named button would say.
Labels, titles and file names of your real windows are never printed or stored. Apps on the deny-list are skipped,
nothing is clicked or typed, and the lock screen is never bypassed."""

from __future__ import annotations

import subprocess
import sys
import time
from collections import Counter
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "src"))

from jarvis.screen import policy  # noqa: E402
from jarvis.screen.ax import AXScreen, frontmost_app, trusted  # noqa: E402
from jarvis.screen.controller import ScreenController  # noqa: E402


def locked() -> bool:
    out = subprocess.run(["ioreg", "-n", "Root", "-d1", "-a"], capture_output=True, text=True).stdout
    return "CGSSessionScreenIsLocked" in out


def main(apps: list[str]) -> int:
    if not trusted():
        print("Accessibility is not granted to this terminal")
        return 2
    for app in apps:
        if locked():
            print(f"{app}: skipped, the session is locked")
            continue
        run = subprocess.run(["osascript", "-e", f'application "{app}" is running'], capture_output=True, text=True)
        if run.stdout.strip() != "true":
            print(f"{app}: not running, skipped (this script never launches an app)")
            continue
        subprocess.run(["osascript", "-e", f'tell application "{app}" to activate'], capture_output=True, timeout=20)
        end = time.monotonic() + 6
        front = None
        while time.monotonic() < end:
            front = frontmost_app()
            if front and app.lower() in front[0].lower():
                break
            time.sleep(0.3)
        if not front or app.lower() not in front[0].lower():
            print(f"{app}: could not be brought to the front (front is {front[0] if front else None})")
            continue
        why = policy.app_refusal(front[0], front[1])
        if why:
            print(f"{app}: skipped by policy ({why})")
            continue
        ax = AXScreen()
        t0 = time.perf_counter()
        snap = ax.snapshot()
        cold = time.perf_counter() - t0
        t0 = time.perf_counter()
        snap = ax.snapshot()
        warm = time.perf_counter() - t0
        if snap is None:
            print(f"{app}: no snapshot")
            continue
        roles = Counter(e.role for e in snap.elements)
        named = sum(1 for e in snap.elements if e.names())
        sample = next((e for e in snap.elements if e.role == "Button" and e.label), None)
        dry = "-"
        if sample is not None:
            r = ScreenController(AXScreen(), dry_run=True, ask_model=False).click(sample.label)
            dry = "ok" if r.ok else ("asks for a code" if "confirm" in r.spoken.lower() else "refused/none")
        print(f"{app}: cold {cold:.2f}s warm {warm:.2f}s, {len(snap.elements)} elements ({named} named), "
              f"truncated={snap.truncated}, roles={dict(roles.most_common(6))}, dry-run click: {dry}")
        ax.restore()
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:] or ["Finder"]))
