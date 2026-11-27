#!/usr/bin/env python3
# ruff: noqa
"""Soak test: hours of simulated audio through the whole hands-free pipeline, watching for memory or buffer growth.

Random quiet stretches and speech bursts feed the real segmenter and controller (fake speech model, dry-run tools, no
microphone). Usage:  .venv/bin/python scripts/soak_check.py [HOURS]     (default 2; seconds, not hours, of wall time)

Results depend on the run and environment; inspect the reported bounds and memory growth.
"""
import random, resource, time, tempfile, sys, threading
from pathlib import Path
import numpy as np
sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "src"))
from jarvis.agent import Agent
from jarvis.feedback import ActivityLog, Feedback
from jarvis.handsfree import HandsFree
from jarvis.listen import run_listener
from jarvis.segmenter import Segmenter, SAMPLE_RATE
from jarvis.tools import Toolbox
from jarvis.typers import DryTyper

rng = random.Random(5); nrng = np.random.default_rng(5)
CMDS = ["Computer, open gmail.", "Computer, type.", "Hello there. New line. Scratch that. Stop typing.", "just talking about lunch",
        "Computer vision is hard", "Computer, volume down.", "Computers can do many things", "Computer, what can I say", "Computer, new tab", "my pin is 1234"]
class STT:
    def transcribe_samples(self, _): return rng.choice(CMDS)
clock = [0.0]
tmp = Path(tempfile.mkdtemp())
log = ActivityLog(tmp/"a.jsonl", clock=lambda: clock[0])
ctl = HandsFree(STT(), Agent(None, Toolbox(lambda a: None, dry_run=True)), DryTyper(out=lambda s: None), Feedback(enabled=False), log,
                clock=lambda: clock[0], frontmost=lambda: "com.apple.TextEdit")
seg = Segmenter()
HOURS = float(sys.argv[1]) if len(sys.argv) > 1 else 2.0
total = int(HOURS * 3600 * SAMPLE_RATE); BLOCK = 480
def audio():
    t = 0
    while t < total:
        quiet = nrng.standard_normal(SAMPLE_RATE * rng.randint(8, 25)) * 0.002
        n = SAMPLE_RATE * rng.randint(1, 4); tt = np.arange(n) / SAMPLE_RATE
        speech = 0.1 * np.sin(2 * np.pi * 180 * tt)
        for a in (quiet, speech):
            a = a.astype("float32"); t += len(a)
            for i in range(0, len(a), BLOCK): yield a[i:i+BLOCK]
class S:
    n = 0; max_t = 0
    def blocks(self, stop):
        for b in audio():
            clock[0] += 0.03; S.n += 1
            t0 = time.perf_counter(); yield b
            if S.n % 2000 == 0: pass
        stop.set()
    def flush(self): pass
import threading
rss0 = resource.getrusage(resource.RUSAGE_SELF).ru_maxrss / 1e6
t0 = time.time(); kinds = {}
def on(o): kinds[o.kind] = kinds.get(o.kind, 0) + 1
run_listener(S(), seg, ctl, threading.Event(), on)
dt = time.time() - t0
rss1 = resource.getrusage(resource.RUSAGE_SELF).ru_maxrss / 1e6
print(f"{HOURS} h of audio ({S.n} blocks) in {dt:.1f}s")
print(f"peak RSS: {rss0:.0f} MB -> {rss1:.0f} MB  (growth {rss1-rss0:+.0f} MB)")
print("segmenter history len:", len(seg._hist), "| pre-roll:", len(seg._pre), "| speech buf:", len(seg._speech), "| model_cmds deque:", len(ctl._model_cmds))
print("outcomes:", dict(sorted(kinds.items())))
sz = [p.stat().st_size for p in tmp.iterdir()]
print("log files:", sorted(p.name for p in tmp.iterdir()), "sizes (bytes):", sz, "| dictation left active:", ctl.session.active)
