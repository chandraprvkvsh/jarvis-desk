"""Measure the Linux speech path with synthetic speech. Run INSIDE the linux-voice container
(scripts/linux_voice_check.sh).

Generates WAVs with espeak-ng (and piper when JARVIS_EVAL_PIPER_MODEL is set), adds noise/silence/garbage clips,
transcribes each through the configured engine (JARVIS_STT_ENGINE ...), prints word error rate, then routes the
transcripts through `jarvis --wav --dry-run --offline` and through the hands-free listener (segmenter -> engine ->
HandsFree) on a continuous stream. Synthetic speech is NOT a measurement of real microphones or accents.

Usage: python scripts/linux_voice_eval.py [workdir]
"""

from __future__ import annotations

import contextlib
import io
import os
import re
import subprocess
import sys
import tempfile
import threading
import time
import wave
from pathlib import Path

import numpy as np

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "src"))

from jarvis import cli  # noqa: E402
from jarvis.linux_voice import SAMPLE_RATE, make_transcriber, read_wav_samples  # noqa: E402
from jarvis.screen.controller import _CONFIRM_CODE, code_form  # noqa: E402

COMMANDS = [
    "jarvis open notes", "jarvis volume down", "jarvis volume up", "jarvis open gmail", "jarvis mute",
    "jarvis open terminal", "jarvis confirm four seven", "jarvis confirm three", "jarvis stop typing",
    "jarvis open safari and search for cats", "jarvis type",
]
BARE = ["open notes", "volume down", "open gmail", "mute", "open terminal", "confirm four seven", "stop typing"]
VOICES = [("en-us", 150), ("en-gb", 165), ("en-us+f3", 140)]


def tts(text: str, voice: str, wpm: int, out: Path) -> None:
    raw = subprocess.run(["espeak-ng", "-v", voice, "-s", str(wpm), "--stdout", "--", text],  # noqa: S603
                         check=True, capture_output=True).stdout
    out.write_bytes(raw)


def piper_tts(text: str, model: str, out: Path) -> None:
    subprocess.run(["piper", "--model", model, "--output_file", str(out)], input=text.encode(),  # noqa: S603
                   check=True, capture_output=True)


def save(path: Path, x: np.ndarray) -> None:
    with wave.open(str(path), "wb") as w:
        w.setnchannels(1)
        w.setsampwidth(2)
        w.setframerate(SAMPLE_RATE)
        w.writeframes((np.clip(x, -1, 1) * 32767).astype("<i2").tobytes())


def words(t: str) -> list[str]:
    return re.sub(r"[^a-z0-9' ]+", " ", t.lower()).split()


_NUM = {"0": "zero", "1": "one", "2": "two", "3": "three", "4": "four", "5": "five", "6": "six", "7": "seven",
        "8": "eight", "9": "nine"}


def norm_words(t: str) -> list[str]:  # digits and number words count as the same word, as the router treats them
    return [_NUM.get(w, w) for w in words(t)]


def wer(ref: str, hyp: str) -> tuple[int, int]:
    r, h = norm_words(ref), norm_words(hyp)
    d = list(range(len(h) + 1))
    for i, rw in enumerate(r, 1):
        prev, d[0] = d[0], i
        for j, hw in enumerate(h, 1):
            prev, d[j] = d[j], min(d[j] + 1, d[j - 1] + 1, prev + (rw != hw))
    return d[len(h)], len(r)


def clips(work: Path) -> list[tuple[str, Path, str]]:
    """(kind, path, reference text) -- reference "" means nothing should be heard."""
    out: list[tuple[str, Path, str]] = []
    rng = np.random.default_rng(7)
    for voice, wpm in VOICES:
        for i, c in enumerate(COMMANDS):
            p = work / f"{voice.replace('+', '_')}_{i}.wav"
            tts(c, voice, wpm, p)
            out.append(("speech", p, c))
    for i, c in enumerate(BARE):
        p = work / f"bare_en-us_{i}.wav"
        tts(c, "en-us", 150, p)
        out.append(("bare", p, c))
    noisy = []
    for i, c in enumerate(COMMANDS[:6]):
        src = read_wav_samples(work / f"en-us_{i}.wav")
        for snr in (20, 10):
            n = rng.standard_normal(src.size).astype("float32")
            n *= np.sqrt(np.mean(src**2) / 10 ** (snr / 10))
            p = work / f"noisy{snr}_{i}.wav"
            save(p, src + n)
            noisy.append((f"speech+noise{snr}dB", p, c))
    out += noisy
    n = SAMPLE_RATE * 3
    t = np.arange(n) / SAMPLE_RATE
    clicks = np.zeros(n, "float32")
    clicks[:: SAMPLE_RATE // 4] = 0.8
    garbage = {
        "silence": np.zeros(n, "float32"),
        "room-noise": rng.standard_normal(n).astype("float32") * 0.01,
        "loud-white-noise": rng.standard_normal(n).astype("float32") * 0.2,
        "mains-hum": (0.1 * np.sin(2 * np.pi * 50 * t) + 0.05 * np.sin(2 * np.pi * 150 * t)).astype("float32"),
        "keyboard-clicks": clicks,
        "tone-sweep": (0.2 * np.sin(2 * np.pi * (200 + 400 * t) * t)).astype("float32"),
        "brown-noise": np.cumsum(rng.standard_normal(n)).astype("float32") * 0.002,
    }
    for k, x in garbage.items():
        p = work / f"garbage_{k}.wav"
        save(p, np.clip(x, -1, 1))
        out.append(("garbage:" + k, p, ""))
    return out


def transcription_report(stt, items) -> dict:
    print("\n== (a) transcription ==")
    agg: dict[str, list[int]] = {}
    for kind, p, ref in items:
        t0 = time.perf_counter()
        hyp = stt.transcribe_file(p)
        dt = time.perf_counter() - t0
        key = kind.split(":")[0]
        e, n = wer(ref, hyp) if ref else (len(norm_words(hyp)), 0)
        a = agg.setdefault(key if ref else "garbage", [0, 0, 0, 0.0])
        a[0] += e
        a[1] += n
        a[2] += 1
        a[3] += dt
        flag = "" if (not ref and not hyp) or (ref and e == 0) else "   <-- differs"
        print(f"{kind:24s} ref={ref!r:42s} hyp={hyp!r}  [{dt:.2f}s]{flag}")
    print("\nsummary (word errors / reference words; clips; mean seconds per clip):")
    for k, (e, n, c, dt) in agg.items():
        if k == "garbage":
            print(f"  {k:20s} clips={c:3d} clips with hallucinated words: see differs above; total words heard={e}")
        else:
            print(f"  {k:20s} WER={e}/{n}={e / max(n, 1):.1%} clips={c} mean={dt / c:.2f}s")
    return agg


_DIGIT_WORD = ["zero", "one", "two", "three", "four", "five", "six", "seven", "eight", "nine"]


def digits_report(stt, work: Path) -> None:
    """Confirmation codes need a spoken digit: does "confirm <digit>" come back as the digit character? Anything else
    fails closed in the confirmation flow, so this counts how often the user would have to repeat."""
    print("\n== (a2) spoken confirmation digits: 'confirm <digit>' (read by the screen controller's own code_form) ==")
    for label, make in (("espeak-ng en-us", lambda t, p: tts(t, "en-us", 150, p)),
                        ("piper", (lambda t, p: piper_tts(t, PIPER, p)) if PIPER else None)):
        if make is None:
            continue
        ok, rows = 0, []
        for n in range(10):
            p = work / f"digit_{n}.wav"
            make(f"confirm {_DIGIT_WORD[n]}", p)
            heard = stt.transcribe_file(p)
            m = _CONFIRM_CODE.match(code_form(heard))  # the confirmation flow's own reading
            good = bool(m and m.group(1) == str(n))
            ok += good
            rows.append(f"{n}:{heard!r}{'' if good else ' (X)'}")
        print(f"  {label}: exact digit {ok}/10   " + "  ".join(rows))


def command_mode_report(stt, items) -> None:
    """transcribe_command (the path hands-free mode uses; hotwords apply here when JARVIS_STT_HOTWORDS=on)."""
    errs = words_n = 0
    for kind, p, ref in items:
        if kind not in ("bare", "speech") or not (p.name.startswith(("bare_", "piper_")) or "en-us_" in p.name):
            continue
        e, n = wer(ref, stt.transcribe_command(read_wav_samples(p)))
        errs, words_n = errs + e, words_n + n
    print(f"\n== (a3) command-mode decode (transcribe_command) over bare/wake/piper clips: WER={errs}/{words_n}"
          f"={errs / max(words_n, 1):.1%} ==")


def routed_report(stt, items) -> None:
    print("\n== (b1) jarvis --wav <file> --dry-run --offline (no wake word in the audio, as --wav expects) ==")
    for kind, p, ref in items:
        if kind != "bare" or not p.name.startswith("bare_piper_" if PIPER else "bare_en-us_"):
            continue
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            rc = cli.main(["--wav", str(p), "--dry-run", "--offline"], stt=stt)
        calls = [ln.strip() for ln in err.getvalue().splitlines() if ln.strip().startswith("->")]
        print(f"{ref!r:42s} rc={rc} {out.getvalue().splitlines()[:1]} calls={calls}")


def handsfree_report(stt, work: Path) -> None:
    """Segmenter -> engine -> HandsFree on a continuous stream: silence, command, silence, garbage, command ..."""
    print("\n== (b2) hands-free pipeline on a continuous stream (dry typer, recording runner) ==")
    from jarvis.agent import Agent
    from jarvis.feedback import ActivityLog, Feedback
    from jarvis.handsfree import HandsFree
    from jarvis.listen import run_listener
    from jarvis.segmenter import Segmenter
    from jarvis.tools import Toolbox
    from jarvis.typers import DryTyper

    rng = np.random.default_rng(3)

    def quiet(s):
        return (rng.standard_normal(int(SAMPLE_RATE * s)) * 0.002).astype("float32")

    seq = [("jarvis open notes", "en-us"), ("jarvis volume down", "en-us"), ("open gmail", "en-us"),
           ("jarvis confirm four seven", "en-us"), ("the weather is nice today", "en-us"),
           ("jarvis, open terminal", "en-us")]
    parts = [quiet(1.0)]
    for text, v in seq:
        p = work / "stream_tmp.wav"
        if PIPER:
            piper_tts(text, PIPER, p)
        else:
            tts(text, v, 150, p)
        parts += [read_wav_samples(p), quiet(1.5)]
        if text == "jarvis volume down":
            parts += [rng.standard_normal(SAMPLE_RATE * 2).astype("float32") * 0.15, quiet(1.2)]  # loud noise burst
    audio = np.concatenate(parts)
    calls: list = []

    def runner(argv, **kw):
        calls.append(list(argv))
        return subprocess.CompletedProcess(argv, 0, "", "")

    typed: list = []
    log = ActivityLog(Path(tempfile.mkdtemp()) / "l.jsonl")
    ctl = HandsFree(stt, Agent(None, Toolbox(runner, dry_run=True)), DryTyper(out=typed.append),
                    Feedback(enabled=False), log, wake="jarvis", show_heard=True)  # fmt: skip

    class Stream:
        def blocks(self, stop):
            for i in range(0, len(audio), 480):
                yield audio[i : i + 480]
            stop.set()

        def flush(self):
            pass

    seen: list = []
    run_listener(Stream(), Segmenter(), ctl, threading.Event(), seen.append)
    for o in seen:
        print(f"  [{o.kind}] {str(o.detail)[:100]}")
    print(f"  recording runner saw {len(calls)} call(s) (dry run: expected 0); typed={typed}")


PIPER = os.environ.get("JARVIS_EVAL_PIPER_MODEL", "")


def main() -> int:
    work = Path(sys.argv[1] if len(sys.argv) > 1 else tempfile.mkdtemp(prefix="jarvis-eval-"))
    work.mkdir(parents=True, exist_ok=True)
    from jarvis.vocab import vocabulary_source

    stt = make_transcriber(vocabulary=vocabulary_source("jarvis"))
    print(f"engine={type(stt).__name__} settings={getattr(stt, 'settings', None)}")
    items = clips(work)
    if PIPER:
        for i, c in enumerate(COMMANDS):
            p = work / f"piper_{i}.wav"
            piper_tts(c, PIPER, p)
            items.append(("piper-speech", p, c))
        for i, c in enumerate(BARE):
            p = work / f"bare_piper_{i}.wav"
            piper_tts(c, PIPER, p)
            items.append(("bare", p, c))
    t0 = time.perf_counter()
    stt.warm_up()
    print(f"warm-up {time.perf_counter() - t0:.1f}s")
    transcription_report(stt, items)
    digits_report(stt, work)
    command_mode_report(stt, items)
    routed_report(stt, items)
    handsfree_report(stt, work)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
