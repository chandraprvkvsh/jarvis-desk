"""Type into a scratch TextEdit document with the real QuartzTyper and read the text back.

Run after granting Accessibility to your terminal:  .venv/bin/python scripts/typing_selftest.py
It creates a new TextEdit document, types, checks the result, and closes the document WITHOUT saving.
"""

import subprocess
import sys
import time

from jarvis.typers import QuartzTyper, frontmost_bundle

EXPECTED = "Hello from jarvis. héllo wörld 😀 done\nsecond line"


def osa(script: str) -> str:
    cp = subprocess.run(["osascript", "-e", script], capture_output=True, text=True, timeout=20, check=False)
    if cp.returncode != 0:
        raise SystemExit(f"osascript failed: {cp.stderr.strip()}")
    return cp.stdout.rstrip("\n")


def main() -> int:
    typer = QuartzTyper()
    problem = typer.ready()
    if problem:
        print(f"SKIPPED: {problem}")
        return 2
    osa('tell application "TextEdit" to activate\ntell application "TextEdit" to make new document')
    time.sleep(1.0)
    if frontmost_bundle() != "com.apple.TextEdit":  # never type or delete into some other app
        osa('tell application "TextEdit" to close front document saving no')
        print("SKIPPED: TextEdit did not come to the front, so nothing was typed.")
        return 2
    try:
        typer.type_text("Hello from jarvis. héllo wörld 😀 done")
        typer.press("return")
        typer.type_text("second line plus junk")
        typer.backspace(len(" plus junk"))  # "scratch that" style deletion
        time.sleep(0.5)
        got = osa('tell application "TextEdit" to get text of document 1').replace("\r", "\n")
    finally:
        osa('tell application "TextEdit" to close document 1 saving no')
    ok = got == EXPECTED
    print(f"{'PASS' if ok else 'FAIL'}: typed text read back from TextEdit")
    if not ok:
        print(f"  expected: {EXPECTED!r}\n  got:      {got!r}")
    return 0 if ok else 1


if __name__ == "__main__":
    sys.exit(main())
