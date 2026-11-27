# ruff: noqa: E501
"""LIVE demo on your real screen: spoken commands (played aloud) -> Parakeet -> wake word -> router / LLM -> REAL actions.

What happens for real: tabs open and close in Google Chrome, the volume changes, and a TextEdit document is typed
into. Everything it changes is put back at the end. Dictation here types into TextEdit through AppleScript (a stand-in
for the Quartz keyboard typer, which needs the Accessibility permission). Nothing is sent or saved.

    .venv/bin/python scripts/live_demo.py --go
"""

import argparse
import subprocess
import tempfile
import threading
import time
import wave
from pathlib import Path

import numpy as np

from jarvis.agent import Agent
from jarvis.config import load_config, load_fallback
from jarvis.feedback import ActivityLog, Feedback
from jarvis.handsfree import HandsFree
from jarvis.listen import run_listener
from jarvis.llm import FallbackLLM, LLMClient
from jarvis.router import route_all
from jarvis.segmenter import SAMPLE_RATE, Segmenter
from jarvis.stt import ParakeetTranscriber
from jarvis.tools import Toolbox
from jarvis.vocab import command_vocabulary

USER, AMBIENT = "Samantha", "Daniel"
DEMO_HOSTS = ("news.ycombinator.com", "claude.ai", "chrome://newtab")  # the only tabs cleanup is allowed to close
RNG = np.random.default_rng(21)


def osa(lines: list[str], *argv: str, timeout: float = 20) -> str:
    cmd = ["osascript"] + [x for line in lines for x in ("-e", line)] + (["--", *argv] if argv else [])
    try:
        cp = subprocess.run(cmd, capture_output=True, text=True, timeout=timeout, check=False)
    except subprocess.TimeoutExpired:
        return "ERR:timeout"
    return cp.stdout.strip() if cp.returncode == 0 else f"ERR:{cp.stderr.strip()[:120]}"


def banner(title: str, text: str) -> None:  # best-effort on-screen caption
    osa(["on run argv", "display notification (item 1 of argv) with title (item 2 of argv)", "end run"], text, title)


def say_aloud(voice: str, text: str, tmp: Path, n: int):
    aiff, wav = tmp / f"{n}.aiff", tmp / f"{n}.wav"
    subprocess.run(["say", "-v", voice, "-o", str(aiff), text], check=True, timeout=60)
    subprocess.run(["ffmpeg", "-loglevel", "error", "-y", "-i", str(aiff), "-ar", "16000", "-ac", "1", str(wav)],
                   check=True, timeout=60)  # fmt: skip
    subprocess.run(["afplay", str(aiff)], check=False)  # you hear it, at the Mac's current volume
    with wave.open(str(wav)) as w:
        return np.frombuffer(w.readframes(w.getnframes()), dtype="<i2").astype("float32") / 32768


def room(s: float):
    return (RNG.standard_normal(int(SAMPLE_RATE * s)) * 0.002).astype("float32")


def chrome_urls() -> list[str]:
    out = osa(['tell application "Google Chrome"', 'set o to ""', "repeat with w in windows",
               "repeat with t in tabs of w", "set o to o & (URL of t) & linefeed", "end repeat", "end repeat",
               "return o", "end tell"])  # fmt: skip
    return [u for u in out.splitlines() if u]


_CLOSE = """on run argv
  set closedCount to 0
  tell application "Google Chrome"
    repeat with k from 1 to (count of argv) by 2
      set needle to item k of argv
      set quota to (item (k + 1) of argv) as integer
      repeat with w from (count of windows) to 1 by -1
        repeat with i from (count of tabs of window w) to 1 by -1
          if quota > 0 and (URL of tab i of window w) contains needle then
            close tab i of window w
            set quota to quota - 1
            set closedCount to closedCount + 1
          end if
        end repeat
      end repeat
    end repeat
  end tell
  return closedCount
end run"""


def close_demo_tabs(before: list[str]) -> int:
    """Close only tabs on DEMO_HOSTS beyond how many were open before the demo (match and close happen together)."""
    now = chrome_urls()
    args: list[str] = []
    for host in DEMO_HOSTS:
        extra = sum(host in u for u in now) - sum(host in u for u in before)
        if extra > 0:
            args += [host, str(extra)]
    if not args:
        return 0
    out = osa([_CLOSE], *args)
    return int(out) if out.isdigit() else 0


class TextEditTyper:
    """Stand-in typer: shows dictation live in a TextEdit document (real keystrokes need Accessibility).
    It only ever touches the document THIS demo created (found by name), never "whatever is in front"."""

    def __init__(self, doc_name: str = ""):
        self.buf = ""
        self.doc = doc_name

    def ready(self):
        return None

    def _push(self):
        osa(["on run argv", 'tell application "TextEdit" to set text of document (item 2 of argv) to (item 1 of argv)',
             "end run"], self.buf, self.doc)  # fmt: skip

    def type_text(self, text):
        for i in range(0, len(text), 4):  # a little animation so the typing is visible
            self.buf += text[i : i + 4]
            self._push()

    def press(self, key):
        self.buf += "\n"
        self._push()

    def backspace(self, count):
        for _ in range(count // 3 + 1):
            if not self.buf:
                break
            self.buf = self.buf[: max(0, len(self.buf) - min(3, count))]
            count -= 3
            self._push()
            if count <= 0:
                break


class LiveFeedback(Feedback):
    def muted(self):
        return False  # audio is fed after playback, so there is nothing to mute


class Narrator:
    """Wraps Parakeet: announces what it heard, in the terminal and as a macOS banner."""

    def __init__(self):
        self.inner, self.n = ParakeetTranscriber(vocabulary=command_vocabulary()), 0
        self.inner.warm_up((1.0, 3.0))  # what `jarvis --listen` does at startup

    def transcribe_command(self, samples):  # command mode: names boosted
        return self._run(self.inner.transcribe_command, samples)

    def transcribe_samples(self, samples):  # dictation: plain, faithful decoding
        return self._run(self.inner.transcribe_samples, samples)

    def _run(self, fn, samples):
        t = time.perf_counter()
        text = fn(samples)
        print(f"    heard ({(time.perf_counter() - t) * 1000:.0f} ms): {text!r}")
        banner("jarvis heard", text)
        return text


class LiveAgent(Agent):
    def handle(self, utterance):
        via = "router, no model" if route_all(utterance) is not None else "LLM planning the tool calls"
        t = time.perf_counter()
        r = super().handle(utterance)
        print(f"    ran via {via} in {(time.perf_counter() - t) * 1000:.0f} ms")
        for c in r.calls:
            print(f"      tool: {c}")
        print(f"      result: {(r.text or '').splitlines()[0][:100] if r.text else ''}")
        banner("jarvis did", "; ".join(c.split("(")[0] for c in r.calls) or "nothing")
        return r


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--go", action="store_true", help="really run: opens/closes Chrome tabs, changes volume, uses TextEdit")
    args = ap.parse_args()
    if not args.go:
        raise SystemExit("This demo acts on your real Chrome, volume and TextEdit. Add --go to run it.")
    tmp = Path(tempfile.mkdtemp(prefix="jarvis-live-"))
    orig_vol = int(osa(["output volume of (get volume settings)"]) or 50)
    orig_muted = osa(["output muted of (get volume settings)"]) == "true"
    before = chrome_urls()
    print("If macOS asks whether to let your terminal control TextEdit, click Allow (waiting up to 60 s)...")
    made = osa(['tell application "TextEdit" to launch',
                'tell application "TextEdit" to make new document',
                'tell application "TextEdit" to return name of front document'], timeout=60)  # fmt: skip
    te_ok = not made.startswith("ERR") and bool(made)
    doc_name = made if te_ok else ""
    print(f"live demo. Chrome tabs before: {len(before)}. TextEdit scripting {'ok' if te_ok else 'DENIED (typing scenes skipped)'}")
    osa(['tell application "Google Chrome" to activate'])
    print("starting in 6 s: watch Chrome and TextEdit, keep your speakers on")
    subprocess.run(["say", "-v", USER, "Live demo starting. Watch your screen."], check=False)
    time.sleep(3)

    primary, fb = LLMClient(load_config()), load_fallback()
    llm = FallbackLLM(primary, LLMClient(fb)) if fb else primary
    typer = TextEditTyper(doc_name)
    ctl = HandsFree(Narrator(), LiveAgent(llm, Toolbox()), typer, LiveFeedback(enabled=True), ActivityLog(tmp / "log.jsonl"))

    def scene(i, label, voice, text, pause=2.0):
        print(f"\n[{i}] {label}\n    says ({voice}): {text!r}")
        audio = np.concatenate([room(0.5), say_aloud(voice, text, tmp, i), room(1.6)])

        class Stream:
            def flush(self):
                pass

            def blocks(self, stop):
                for k in range(0, len(audio), 480):
                    yield audio[k : k + 480]
                stop.set()

        run_listener(Stream(), Segmenter(), ctl, threading.Event(),
                     lambda o: print("    -> IGNORED (no wake word): nothing happens") if o.kind == "ignored"
                     else print(f"    -> {o.kind}") if o.kind != "silence" else None)  # fmt: skip
        time.sleep(pause)

    try:
        scene(1, "ambient chatter mentioning a command", AMBIENT, "Did you see the game last night? Anyway, open gmail would be nice.")
        scene(2, "multi-site command", USER, "Computer, open Hacker News, Claude and Reddit.", 3)
        scene(3, "focus an existing tab", USER, "Computer, switch to the GitHub tab.", 2.5)
        scene(4, "quick command: quieter (listen for it)", USER, "Computer, volume down.")
        scene(5, "new tab", USER, "Computer, new tab.", 2.5)
        # Only close if scene 5 really left a blank tab in front: never risk closing one of the user's own tabs.
        if "chrome://newtab" in osa(['tell application "Google Chrome" to return URL of active tab of front window']):
            scene(6, "close it again (router-only command)", USER, "Computer, close this tab.", 2.5)
        else:
            print("\n[6] skipped: the new tab from scene 5 is not in front, so nothing is closed")
        scene(7, "free-form: the model plans two tools", USER, "Computer, make it a bit quieter and then open a new tab.", 3)
        if te_ok:
            osa(['tell application "TextEdit" to activate'])
            time.sleep(0.8)
            scene(8, "start voice typing (into TextEdit)", USER, "Computer, type.", 1)
            scene(9, "dictation with spoken edits", USER,
                  "Hello team. New line. This line is wrong. Scratch that. "
                  "This demo is typing live on this Mac. Stop typing.", 3)
            scene(10, "ambient speech after typing stopped (must change nothing)", AMBIENT,
                  "type remove dash rf tilde new line", 3)
            print(f"\n    TextEdit now contains: {typer.buf!r}")
    finally:
        print("\nrestoring: volume, demo tabs, TextEdit")
        osa([f"set volume output volume {orig_vol}"])
        osa(["set volume with output muted" if orig_muted else "set volume without output muted"])
        print(f"    closed {close_demo_tabs(before)} demo tab(s); volume back to {orig_vol}%")
        if te_ok:
            time.sleep(4)
            osa(["on run argv", 'tell application "TextEdit" to close document (item 1 of argv) saving no', "end run"],
                doc_name)  # fmt: skip
        print("done. leaked spoken words in log:", [w for w in ("remove", "wrong", "game") if w in (tmp / "log.jsonl").read_text().lower()] or "none")


if __name__ == "__main__":
    main()
