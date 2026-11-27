import io
import shutil
import subprocess
import sys
import threading
import wave
from pathlib import Path

import pytest

np = pytest.importorskip("numpy")

from jarvis import cli  # noqa: E402
from jarvis.audio import MAX_SECONDS, SAMPLE_RATE, Recorder, has_speech, to_wav_bytes  # noqa: E402
from jarvis.router import route  # noqa: E402
from jarvis.stt import ParakeetTranscriber  # noqa: E402


def tone(seconds=1.0, amp=0.3):
    t = np.arange(int(SAMPLE_RATE * seconds)) / SAMPLE_RATE
    return (amp * np.sin(2 * np.pi * 220 * t)).astype("float32")


def test_wav_roundtrip_is_16k_mono_16bit():
    data = to_wav_bytes(tone(0.5))
    with wave.open(io.BytesIO(data)) as w:
        assert (w.getnchannels(), w.getsampwidth(), w.getframerate()) == (1, 2, SAMPLE_RATE)
        assert w.getnframes() == SAMPLE_RATE // 2


def test_wav_clips_out_of_range_samples():
    data = to_wav_bytes(np.array([5.0, -5.0], dtype="float32"))
    with wave.open(io.BytesIO(data)) as w:
        pcm = np.frombuffer(w.readframes(2), dtype="<i2")
    assert pcm.tolist() == [32767, -32767]


@pytest.mark.parametrize(
    "samples,expected",
    [
        (tone(1.0), True),
        (tone(0.1), False),  # too short
        (np.zeros(SAMPLE_RATE, dtype="float32"), False),  # silence
        (tone(1.0, amp=0.001), False),  # too quiet
        ([], False),
    ],
)
def test_has_speech_gate(samples, expected):
    assert has_speech(samples) is expected


class FakeStream:
    """Delivers a few chunks to the callback, as sounddevice would, then idles."""

    def __init__(self, cb, chunks):
        self.cb, self.chunks = cb, chunks

    def __enter__(self):
        for c in self.chunks:
            self.cb(c.reshape(-1, 1), len(c), None, None)
        return self

    def __exit__(self, *a):
        return False


def test_recorder_concatenates_chunks_until_stop():
    chunks = [tone(0.25), tone(0.25)]
    rec = Recorder(stream_factory=lambda cb: FakeStream(cb, chunks))
    stop = threading.Event()
    stop.set()
    out = rec.record(stop)
    assert out.shape == (SAMPLE_RATE // 2,) and out.dtype == np.float32


def test_recorder_respects_max_seconds():
    rec = Recorder(stream_factory=lambda cb: FakeStream(cb, []))
    out = rec.record(threading.Event(), max_seconds=0.05)  # never stopped by user: must time out
    assert out.size == 0 and MAX_SECONDS >= 5


class FakeModel:
    def __init__(self):
        self.paths = []

    def transcribe(self, path):
        self.paths.append(Path(path))
        assert Path(path).exists() and (Path(path).parent.stat().st_mode & 0o077) == 0  # private dir
        return type("R", (), {"text": " Open Chrome. "})()


def test_samples_go_through_a_private_temp_file_that_is_deleted():
    m = FakeModel()
    assert ParakeetTranscriber(model=m).transcribe_samples(tone()) == "Open Chrome."
    assert not m.paths[0].exists() and not m.paths[0].parent.exists()


class FakeSTT:
    def __init__(self, text):
        self.text = text

    def transcribe_file(self, path):
        return self.text

    def transcribe_samples(self, samples):
        return self.text


def test_cli_wav_runs_the_spoken_command(capsys):
    rc = cli.main(["--wav", "x.wav", "--dry-run", "--offline"], stt=FakeSTT("Open Chrome."))
    out = capsys.readouterr()
    assert rc == 0 and "heard: 'Open Chrome.'" in out.out and "open_app" in out.err


def test_cli_wav_with_empty_transcript_fails(capsys):
    assert cli.main(["--wav", "x.wav", "--offline"], stt=FakeSTT("")) == 1


def test_cli_ptt_loop(monkeypatch, capsys):
    answers = iter(["", "", "", "", "q"])  # talk, stop, talk(silent), stop, quit
    monkeypatch.setattr("builtins.input", lambda _="": next(answers))
    takes = iter([tone(), np.zeros(SAMPLE_RATE, dtype="float32")])

    class R:
        def record(self, stop):
            stop.wait(5)
            return next(takes)

    rc = cli.main(["--ptt", "--dry-run", "--offline"], stt=FakeSTT("open gmail"), recorder=R())
    out = capsys.readouterr()
    assert rc == 0 and "heard: 'open gmail'" in out.out and "(heard nothing)" in out.out


# --- merged-word STT output examples -----------------------------------------------------
@pytest.mark.parametrize("heard", ["OpenGithub.com.", "Open github.com.", "open Github.com"])
def test_router_handles_real_parakeet_output_for_domains(heard):
    r = route(heard)
    assert r and r.tool == "open_url" and r.args == {"url": "https://github.com"}


@pytest.mark.parametrize("said", ["opener", "starting over", "launchpad"])
def test_open_without_space_does_not_hijack_other_words(said):
    assert route(said) is None


# --- end to end with the real model: speak -> transcribe -> route. Skipped if model/`say` are unavailable ----
def _model_cached():
    return any((Path.home() / ".cache/huggingface/hub").glob("models--mlx-community--parakeet-tdt-0.6b-v2*"))


@pytest.mark.skipif(
    sys.platform != "darwin" or not shutil.which("say") or not shutil.which("ffmpeg") or not _model_cached(),
    reason="needs macOS say, ffmpeg and a cached Parakeet model",
)
@pytest.mark.parametrize(
    "phrase,tool",
    [("Open Chrome", "open_app"), ("Open Gmail", "open_url"), ("Switch to the Jira tab", "switch_tab")],
)
def test_real_model_speech_to_action(tmp_path, phrase, tool):
    pytest.importorskip("parakeet_mlx")
    aiff, wav = tmp_path / "a.aiff", tmp_path / "a.wav"
    subprocess.run(["say", "-v", "Samantha", "-o", str(aiff), phrase], check=True, timeout=30)
    subprocess.run(["ffmpeg", "-loglevel", "error", "-y", "-i", str(aiff), "-ar", "16000", "-ac", "1", str(wav)],
                   check=True, timeout=30)
    heard = ParakeetTranscriber().transcribe_file(wav)
    r = route(heard)
    assert r is not None and r.tool == tool, f"heard {heard!r}"
