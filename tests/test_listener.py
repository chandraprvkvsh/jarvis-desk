import threading

import pytest

np = pytest.importorskip("numpy")

from functools import partial as _partial  # noqa: E402

from jarvis import cli  # noqa: E402
from jarvis.agent import Agent  # noqa: E402
from jarvis.audio import BlockStream  # noqa: E402
from jarvis.feedback import ActivityLog, Feedback  # noqa: E402
from jarvis.handsfree import HandsFree  # noqa: E402

HandsFree = _partial(HandsFree, wake="computer")  # scripts say "Computer, ..."
from jarvis.listen import run_listener  # noqa: E402
from jarvis.segmenter import SAMPLE_RATE, Segmenter  # noqa: E402
from jarvis.tools import Toolbox  # noqa: E402
from jarvis.typers import DryTyper  # noqa: E402

RNG = np.random.default_rng(1)


def noise(s):
    return (RNG.standard_normal(int(SAMPLE_RATE * s)) * 0.002).astype("float32")


def speech(s):
    t = np.arange(int(SAMPLE_RATE * s)) / SAMPLE_RATE
    return (0.1 * np.sin(2 * np.pi * 180 * t)).astype("float32")


class ListStream:
    def __init__(self, audio, block=480):
        self.blocks_list = [audio[i : i + block] for i in range(0, len(audio), block)]
        self.flushed = 0

    def blocks(self, stop):
        yield from self.blocks_list
        stop.set()

    def flush(self):
        self.flushed += 1


class ScriptedSTT:
    def __init__(self, *texts):
        self.texts = list(texts)

    def transcribe_samples(self, _):
        return self.texts.pop(0)

    def transcribe_file(self, _):
        raise AssertionError


def build(texts, runner, tmp_path):
    out = []
    fb = Feedback(enabled=False)
    typer = DryTyper(out=out.append)
    ctl = HandsFree(ScriptedSTT(*texts), Agent(None, Toolbox(runner)), typer, fb, ActivityLog(tmp_path / "l.jsonl"))
    return ctl, typer, out


def test_listener_turns_audio_into_utterances_and_runs_them(runner, tmp_path):
    ctl, _, _ = build(["Computer, open chrome.", "Computer, open notes."], runner, tmp_path)
    audio = np.concatenate([noise(1), speech(1.2), noise(1.5), speech(1.0), noise(1.5)])
    stream, seen = ListStream(audio), []
    run_listener(stream, Segmenter(), ctl, threading.Event(), seen.append)
    assert [c[2] for c in runner.calls] == ["Google Chrome", "Notes"]
    assert [o.kind for o in seen] == ["command", "command"]
    assert stream.flushed == 2  # audio queued while a command ran is dropped each time


def test_listener_mutes_while_a_cue_plays(runner, tmp_path):
    ctl, _, _ = build(["Computer, open chrome."], runner, tmp_path)
    ctl.fb.muted = lambda: True  # pretend a sound is always playing
    audio = np.concatenate([noise(1), speech(1.2), noise(1.5)])
    run_listener(ListStream(audio), Segmenter(), ctl, threading.Event())
    assert runner.calls == []  # it did not "hear" anything while muted


def test_listener_ends_dictation_on_idle_blocks(runner, tmp_path):
    clock = [0.0]
    ctl, _, out = build(["Computer, type."], runner, tmp_path)
    ctl.clock = lambda: clock[0]
    ctl.idle_s = 5

    class SlowStream(ListStream):
        def blocks(self, stop):
            yield from self.blocks_list
            clock[0] = 60.0
            yield None  # idle tick, as the real stream emits while nobody speaks
            stop.set()

    seen = []
    run_listener(SlowStream(np.concatenate([noise(1), speech(1.2), noise(1.5)])), Segmenter(), ctl,
                 threading.Event(), seen.append)
    assert [o.kind for o in seen] == ["dictation_started", "dictation_stopped"]


def test_block_stream_yields_mic_blocks_flushes_and_ticks_when_idle():
    class FakeStream:
        def __init__(self, cb):
            self.cb = cb

        def __enter__(self):
            for _ in range(3):
                self.cb(np.ones((10, 1), dtype="float32"), 10, None, None)
            return self

        def __exit__(self, *a):
            return False

    bs = BlockStream(stream_factory=FakeStream)
    stop = threading.Event()
    it = bs.blocks(stop)
    assert next(it).shape == (10,)
    bs.flush()
    assert next(it) is None  # nothing left: idle tick
    stop.set()
    assert list(it) == []


def test_cli_listen_dry_run_end_to_end(capsys, runner, monkeypatch, tmp_path):
    monkeypatch.setattr("jarvis.feedback.LOG_PATH", tmp_path / "x.jsonl")
    texts = ["Computer, type.", "Dry run text. Stop typing."]
    audio = np.concatenate([noise(1), speech(1.2), noise(1.5), speech(1.2), noise(1.5)])
    argv = ["--listen", "--dry-run", "--offline", "--quiet", "--wake", "computer"]
    rc = cli.main(argv, stt=ScriptedSTT(*texts), stream=ListStream(audio))
    out = capsys.readouterr().out
    assert rc == 0 and "Listening" in out and "[dictation_started]" in out
    assert "[type] 'Dry run text.'" in out and "[dictation_stopped] spoken" in out
