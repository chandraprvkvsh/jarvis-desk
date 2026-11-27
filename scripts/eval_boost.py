#!/usr/bin/env python3
"""Before/after measurement of command-mode vocabulary boosting on synthetic `say` clips. Manual only, never in CI.

    .venv/bin/python scripts/eval_boost.py

Each sentence is spoken by two macOS voices into a 16 kHz WAV in a private temp folder (deleted at the end), padded
with 0.7 s of quiet (what the segmenter keeps after speech; without it the boosted decoders cut off the last word),
and decoded three ways:
  plain  no boosting (what dictation always uses)
  base   the earlier list: wake word, command words, sites and the router's site spellings ("git hub")
  prev   the previous list: the current one without the "<phrase> in <project>" entries (vocab.project_phrases)
  extra  the current list (vocab.command_vocabulary) with the dev and shell presets and two projects installed in a
         temp commands file: your phrases and projects, "<phrase> in <project>", interrupt/escape/codex, no aliases,
         no site spellings
Positives count when the transcript matches the sentence exactly (lower case, punctuation dropped). Negatives
(unrelated sentences, and wake-word sentences that only sound like commands) count when the transcript CHANGED.
Your real ~/.config/jarvis is never read or written: the commands file and sites are fixed here.

Needs the pinned speech model already in the Hugging Face cache (it is never downloaded by this script), macOS `say`,
and the `voice` extra. Uses a few dozen short clips: about a minute of CPU on an M-series Mac.
"""

from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import time
import wave
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "src"))

POS = ["jarvis, claude help", "jarvis, codex help", "jarvis, resume claude", "jarvis, continue claude", "jarvis, codex",
       "jarvis, claude", "jarvis, git status", "jarvis, git diff", "jarvis, interrupt", "jarvis, escape",
       "jarvis, press escape",
       "jarvis, interrupt claude", "jarvis, claude help in sampleapp", "jarvis, codex in sampleapp",
       "jarvis, claude in sampletools",
       "jarvis, codex help in sampletools", "jarvis, switch to the codex terminal", "jarvis, go to the claude terminal",
       "jarvis, git log", "jarvis, where am i"]  # fmt: skip
NEG = ["The weather is really nice today and we should go for a walk.",
       "I put the photos in the cloud last night.",
       "Can you escape from that meeting early tomorrow?",
       "Please don't interrupt me while I am talking.",
       "The code looks fine but the tests are slow.",
       "My cousin Claudia moved to Lisbon in the spring.",
       "We watched a documentary about Mexico yesterday.",
       "He said you only live once and bought a boat.",
       "Get the status report to me by Friday.",
       "Let's continue this conversation after lunch."]  # fmt: skip
# wake word, but not one of the boosted phrases
NEAR = ["jarvis, close the cloud", "jarvis, get the status of the build", "jarvis, the codecs are out of date",
        "jarvis, get the logs from the server", "jarvis, clear the screen door"]
VOICES = ["Samantha", "Daniel"]
PAD_S = 0.7


def norm(s: str) -> str:
    return " ".join(re.sub(r"[^a-z0-9 ]", " ", s.lower()).split())


def skip(why: str) -> None:
    print(f"eval_boost: skipped: {why}")
    raise SystemExit(0)


def base_vocabulary(wake: str, sites: dict[str, str]) -> dict[str, float]:
    """Baseline vocabulary for comparison with custom project boosting."""
    from jarvis.router import _APP_ALIASES, _SITE_ALIASES

    brands = {"gmail": "Gmail", "linkedin": "LinkedIn", "github": "GitHub", "youtube": "YouTube",
              "chatgpt": "ChatGPT", "whatsapp": "WhatsApp", "hacker news": "Hacker News",
              "stack overflow": "Stack Overflow"}  # fmt: skip
    words = ("Type", "type", "Volume", "volume", "tab", "Mute", "Unmute", "terminal", "terminals", "arrange")
    names = set(sites) | set(_APP_ALIASES) | set(_SITE_ALIASES)
    v: dict[str, float] = {wake: 3.0, wake.title(): 3.0}
    for w in words:
        v[w] = 2.25
    for n in sorted(names):
        if not n or n in {"x", "docs", "maps", "drive", "sheets"}:
            continue
        for form in {n, n.title(), brands.get(n, n.title())}:
            v[form] = 3.0
    return dict(list(v.items())[:120])


def clip(d: Path, n: int, voice: str, text: str, np):  # noqa: ANN001
    wav = d / f"{n}.wav"
    subprocess.run(["say", "-v", voice, "--data-format=LEI16@16000", "-o", str(wav), text], check=True, timeout=60,
                   capture_output=True)  # fmt: skip
    with wave.open(str(wav)) as w:
        a = np.frombuffer(w.readframes(w.getnframes()), dtype="<i2").astype("float32") / 32768
    wav.unlink()
    quiet = (np.random.default_rng(n).standard_normal(int(16_000 * PAD_S)) * 0.002).astype("float32")
    return np.concatenate([a, quiet])


def main() -> None:
    if os.environ.get("CI"):
        skip("CI is set; this needs the speech model and macOS voices (run it by hand)")
    if sys.platform != "darwin" or shutil.which("say") is None:
        skip("needs macOS `say`")
    try:
        import numpy as np
        from huggingface_hub import snapshot_download
        from parakeet_mlx import from_pretrained
    except ImportError as e:
        skip(f"needs the voice extra ({e.name} is missing): uv pip install -e '.[voice]'")
    from jarvis import custom, vocab
    from jarvis.stt import ALLOWED_FILES, DEFAULT_MODEL, PINNED_REVISION, ParakeetTranscriber
    from jarvis.tools import BUILTIN_SITES
    from jarvis.vocab import command_vocabulary

    try:
        folder = snapshot_download(DEFAULT_MODEL, revision=PINNED_REVISION, local_files_only=True,
                                   allow_patterns=ALLOWED_FILES)  # fmt: skip
        if not all((Path(folder) / f).exists() for f in ALLOWED_FILES):
            raise FileNotFoundError(folder)
    except Exception:  # noqa: BLE001
        skip(f"the speech model {DEFAULT_MODEL}@{PINNED_REVISION[:8]} is not in the Hugging Face cache "
             "(run `jarvis --listen` once to fetch it)")

    sites = dict(BUILTIN_SITES)
    with tempfile.TemporaryDirectory(prefix="jarvis-eval-boost-") as tmp:
        d = Path(tmp)
        custom.COMMANDS_FILE = d / "commands.json"  # never the real one
        for name in ("dev", "shell"):
            custom.install_preset(name)
        data = json.loads(custom.COMMANDS_FILE.read_text())
        for proj in ("sampleapp", "sampletools"):
            (d / "projects" / proj).mkdir(parents=True)
            data[proj] = {"project": str(d / "projects" / proj)}
        custom.COMMANDS_FILE.write_text(json.dumps(data))
        custom._cache.clear()
        real = vocab.project_phrases
        vocab.project_phrases = lambda commands=None: []  # the previous list, for the before/after comparison
        try:
            prev = command_vocabulary("jarvis", sites)
        finally:
            vocab.project_phrases = real
        lists = {"plain": None, "base": base_vocabulary("jarvis", sites), "prev": prev,
                 "extra": command_vocabulary("jarvis", sites)}  # fmt: skip
        print("entries: " + ", ".join(f"{k} {len(v)}" for k, v in lists.items() if v))
        model = from_pretrained(folder)
        stts = {k: ParakeetTranscriber(model=model, vocabulary=v) for k, v in lists.items()}
        ok = {k: 0 for k in stts}
        changed = {k: 0 for k in stts}
        near = {k: 0 for k in stts}
        secs = {k: 0.0 for k in stts}
        n = 0
        for group, items in (("POS", POS), ("NEG", NEG), ("NEAR", NEAR)):
            for text in items:
                for voice in VOICES:
                    n += 1
                    a = clip(d, n, voice, text, np)
                    out = {}
                    for k, s in stts.items():
                        t = time.perf_counter()
                        out[k] = s.transcribe_command(a)
                        secs[k] += time.perf_counter() - t
                    for k in stts:
                        same = norm(out[k]) == norm(text)
                        ok[k] += group == "POS" and same
                        changed[k] += group == "NEG" and not same
                        near[k] += group == "NEAR" and not same
                    flag = "" if len({norm(x) for x in out.values()}) == 1 else "  <-- differs"
                    print(f"{group:4} {voice:8} {text!r}{flag}")
                    for k in stts:
                        print(f"       {k:5}: {out[k]!r}")
    pos, neg, nm = len(POS) * len(VOICES), len(NEG) * len(VOICES), len(NEAR) * len(VOICES)
    print(f"\npositives exact (of {pos}) | unrelated changed (of {neg}) | near-miss changed (of {nm}) | decode s")
    for k in stts:
        print(f"{k:5}  {ok[k]:3}/{pos} ({100 * ok[k] / pos:.0f}%) | {changed[k]:3}/{neg} | {near[k]:3}/{nm} | "
              f"{secs[k]:.1f}")
    print("A near-miss 'changed' is not always wrong (the plain decoder mishears too): read the rows above.")


if __name__ == "__main__":
    main()
