"""Real synthesized speech -> segmenter -> real Parakeet -> controller -> (dry-run) typing. Skipped if unavailable."""

import shutil
import subprocess
import sys
import wave
from pathlib import Path

import pytest

np = pytest.importorskip("numpy")

from jarvis import cli  # noqa: E402

pytestmark = pytest.mark.skipif(
    sys.platform != "darwin"
    or not shutil.which("say")
    or not shutil.which("ffmpeg")
    or not any((Path.home() / ".cache/huggingface/hub").glob("models--mlx-community--parakeet-tdt-0.6b-v2*")),
    reason="needs macOS say, ffmpeg and a cached Parakeet model",
)

RNG = np.random.default_rng(11)


def clip(tmp_path, n, voice, phrase):
    aiff, wav = tmp_path / f"{n}.aiff", tmp_path / f"{n}.wav"
    subprocess.run(["say", "-v", voice, "-o", str(aiff), phrase], check=True, timeout=60)
    subprocess.run(["ffmpeg", "-loglevel", "error", "-y", "-i", str(aiff), "-ar", "16000", "-ac", "1", str(wav)],
                   check=True, timeout=60)  # fmt: skip
    with wave.open(str(wav)) as w:
        return np.frombuffer(w.readframes(w.getnframes()), dtype="<i2").astype("float32") / 32768


def room(s):
    return (RNG.standard_normal(int(16000 * s)) * 0.002).astype("float32")


class Stream:
    def __init__(self, audio):
        self.a = audio

    def flush(self):
        pass

    def blocks(self, stop):
        for i in range(0, len(self.a), 480):
            yield self.a[i : i + 480]
        stop.set()


def run(audio, monkeypatch, tmp_path):
    monkeypatch.setattr("jarvis.feedback.LOG_PATH", tmp_path / "activity.jsonl")
    monkeypatch.setattr("jarvis.handsfree.frontmost_bundle", lambda: "com.apple.TextEdit")
    cli.main(["--listen", "--dry-run", "--offline", "--quiet", "--wake", "computer"], stream=Stream(audio))


def test_dictation_session_with_ambient_speech_and_commands(tmp_path, monkeypatch, capsys):
    parts = [
        clip(tmp_path, 1, "Daniel", "The weather is really nice today and open gmail would be a good idea."),
        clip(tmp_path, 2, "Samantha", "Computer, type."),
        clip(tmp_path, 3, "Samantha",
             "Hello world. This is my first line. New line. This is the second line. Scratch that. "
             "This is a better second line. Stop typing."),
        clip(tmp_path, 4, "Daniel", "my bank pin is four two seven one"),  # after stop: must be ignored
        clip(tmp_path, 5, "Samantha", "Computer, open Chrome."),
    ]  # fmt: skip
    audio = np.concatenate([room(1.5)] + [x for p in parts for x in (p, room(1.8))])
    run(audio, monkeypatch, tmp_path)
    out = capsys.readouterr().out
    assert "[dictation_started]" in out and "[dictation_stopped] spoken" in out
    assert "[type] 'Hello, world. This is my first line'" in out
    assert "[key] return" in out and "[backspace x23]" in out
    assert "better second line" in out
    assert out.count("[command]") == 1 and "open -a Google Chrome" in out  # only the wake-word command ran
    log = (tmp_path / "activity.jsonl").read_text()
    assert "pin" not in log.lower() and "gmail" not in log.lower() and "hello" not in log.lower()
