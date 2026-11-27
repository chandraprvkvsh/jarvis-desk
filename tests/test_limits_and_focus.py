# ruff: noqa: E501
import json

import pytest

np = pytest.importorskip("numpy")

from functools import partial as _partial  # noqa: E402

from jarvis.agent import Agent  # noqa: E402
from jarvis.feedback import ActivityLog, Feedback  # noqa: E402
from jarvis.handsfree import HandsFree, split_wake  # noqa: E402

HandsFree = _partial(HandsFree, wake="computer")  # scripts say "Computer, ..."
from jarvis.tools import Toolbox  # noqa: E402
from jarvis.typers import DryTyper  # noqa: E402


class STT:
    def __init__(self, *t):
        self.t = list(t)

    def transcribe_samples(self, _):
        return self.t.pop(0)


class Clock:
    t = 100.0

    def __call__(self):
        return self.t


def rig(tmp_path, runner, *texts, app=None, **kw):
    clock, typed, state = Clock(), [], {"app": app or "com.apple.TextEdit"}
    ctl = HandsFree(STT(*texts), Agent(None, Toolbox(runner)), DryTyper(out=typed.append), Feedback(enabled=False),
                    ActivityLog(tmp_path / "l.jsonl", clock=clock), clock=clock, frontmost=lambda: state["app"], **kw)  # fmt: skip
    return ctl, typed, clock, state


def say(ctl, n=1):
    return [ctl.on_utterance(np.zeros(4, dtype="float32")) for _ in range(n)]


def typed_text(events):
    return "".join(e.split("'", 1)[1].rsplit("'", 1)[0] for e in events if e.startswith("[type]"))


def test_one_long_utterance_cannot_type_past_the_character_limit(tmp_path, runner):
    ctl, typed, *_ = rig(tmp_path, runner, "Computer, type.", "x" * 5000, dictation_max_chars=100)
    out = say(ctl, 2)
    assert out[1].kind == "dictation_stopped" and out[1].detail == "limit"
    assert len(typed_text(typed)) == 100  # cut BEFORE typing, not after 5000 characters were already in the document


def test_the_limit_counts_across_utterances(tmp_path, runner):
    ctl, typed, *_ = rig(tmp_path, runner, "Computer, type.", "a" * 40, "b" * 40, "c" * 40, dictation_max_chars=100)
    say(ctl, 4)
    assert len(typed_text(typed)) == 100 and not ctl.session.active


def test_line_breaks_are_capped_before_they_are_pressed(tmp_path, runner):
    ctl, typed, *_ = rig(tmp_path, runner, "Computer, type.", "One. " + "New line. " * 30 + "Two.", max_returns=5)
    say(ctl, 2)
    assert sum(1 for e in typed if e.startswith("[key]")) == 5 and not ctl.session.active  # not 31


def test_text_within_the_limits_is_typed_in_full(tmp_path, runner):
    ctl, typed, *_ = rig(tmp_path, runner, "Computer, type.", "Hello world. New line. Second line.")
    out = say(ctl, 2)
    assert out[1].kind == "typed" and ctl.session.active
    assert typed_text(typed) == "Hello world.Second line." and sum(e.startswith("[key]") for e in typed) == 1


def test_switching_apps_stops_dictation_on_the_next_tick_without_waiting_for_speech(tmp_path, runner):
    ctl, typed, clock, state = rig(tmp_path, runner, "Computer, type.", "Hello.")
    say(ctl, 2)
    assert ctl.tick() is None
    state["app"] = "com.apple.Safari"
    clock.t += 2.0
    o = ctl.tick()
    assert o is not None and o.kind == "dictation_stopped" and o.detail == "focus_changed" and not ctl.session.active


def test_the_focus_check_is_throttled(tmp_path, runner):
    ctl, _, clock, state = rig(tmp_path, runner, "Computer, type.")
    say(ctl)
    calls = []
    ctl.frontmost = lambda: calls.append(1) or state["app"]
    for _ in range(50):
        clock.t += 0.03  # one audio block at a time
        ctl.tick()
    assert len(calls) <= 3  # about once a second, not once per 30 ms block (that would spawn lsappinfo 33 times/s)


@pytest.mark.parametrize("text", ["Computer help", "computer begin typing", "Computer, help"])
def test_help_and_begin_wake_without_a_pause(text):
    assert split_wake(text, "computer")[0] is True


def test_rate_limit_is_reported_as_its_own_kind_not_as_ignored_speech(tmp_path, runner, fake_llm, cfg):
    from jarvis.llm import LLMClient

    fake_llm.replies = [{"role": "assistant", "content": "ok"}] * 5
    clock = Clock()
    ctl = HandsFree(STT(*[f"Computer, tell me about topic number {i} please." for i in range(4)]),
                    Agent(LLMClient(cfg), Toolbox(runner)), DryTyper(out=lambda s: None), Feedback(enabled=False),
                    ActivityLog(tmp_path / "l.jsonl", clock=clock), clock=clock, max_model_commands_per_min=2,
                    frontmost=lambda: "com.apple.TextEdit")  # fmt: skip
    out = say(ctl, 4)
    assert [o.kind for o in out] == ["command", "command", "rate_limited", "rate_limited"]
    assert json.loads((tmp_path / "l.jsonl").read_text().splitlines()[-1])["kind"] == "rate_limited"


def test_fallback_without_a_chosen_model_is_refused():
    import pytest

    from jarvis.config import ConfigError, load_fallback

    with pytest.raises(ConfigError):
        load_fallback({"JARVIS_FALLBACK_BASE_URL": "http://localhost:11434/v1"}, ())
