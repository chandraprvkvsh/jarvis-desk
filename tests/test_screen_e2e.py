"""End to end: fake speech -> HandsFree -> Agent -> Toolbox(screen=ScreenController(FakeScreen)).

Asserts through the outputs a user sees and hears (Feedback.say, FakeScreen presses, the activity log), not through
controller internals, so the wording of the spoken lines may change freely."""

from __future__ import annotations

import json
import re

import pytest

np = pytest.importorskip("numpy")

from functools import partial as _partial  # noqa: E402

from test_screen_controller import FakeScreen, el  # noqa: E402

from jarvis.agent import Agent  # noqa: E402
from jarvis.feedback import ActivityLog, Feedback  # noqa: E402
from jarvis.handsfree import HandsFree  # noqa: E402

HandsFree = _partial(HandsFree, wake="computer")  # scripts say "Computer, ..."
from jarvis.screen.controller import ScreenController  # noqa: E402
from jarvis.tools import Toolbox  # noqa: E402
from jarvis.typers import DryTyper  # noqa: E402


class STT:
    def __init__(self):
        self.next = ""

    def transcribe_samples(self, _):
        return self.next


class Clock:
    t = 100.0

    def __call__(self):
        return self.t


class FakeLLM:
    last_used = "primary"

    def __init__(self):
        self.calls = []

    def chat(self, *a, **kw):
        self.calls.append((a, kw))
        raise AssertionError("the model must not be called in these tests")


class Rig:
    def __init__(self, tmp_path, runner, **kw):
        self.screen = FakeScreen([el("Button", "Compose", 10, 10), el("Button", "Send", 100, 10),
                                  el("Button", "Archive", 200, 10)])  # fmt: skip
        self.clock, self.stt, self.llm, self.said = Clock(), STT(), FakeLLM(), []
        fb = Feedback(enabled=False)
        fb.say = fb.say_failure = self.said.append  # every spoken line, success or failure
        self.log_path = tmp_path / "activity.jsonl"
        ctl = ScreenController(self.screen, clock=self.clock)
        self.hf = HandsFree(self.stt, Agent(self.llm, Toolbox(runner, screen=ctl)), DryTyper(out=lambda _: None), fb,
                            ActivityLog(self.log_path, clock=self.clock), clock=self.clock,
                            frontmost=lambda: "com.apple.mail", **kw)  # fmt: skip

    def say(self, text):
        self.stt.next = text
        self.clock.t += 0.5
        return self.hf.on_utterance(np.zeros(4, dtype="float32"))

    def code(self):
        """The digit the last spoken line asked for."""
        m = re.search(r"\b(\d)\b", self.said[-1])
        assert m, f"no digit in the spoken question: {self.said[-1]!r}"
        return m.group(1)

    def log_strings(self):
        out = []
        for line in self.log_path.read_text().splitlines():
            def walk(v):
                if isinstance(v, str):
                    out.append(v)
                elif isinstance(v, dict):
                    [walk(x) for x in v.values()]
                elif isinstance(v, list):
                    [walk(x) for x in v]
            walk(json.loads(line))
        return out


@pytest.fixture
def rig(tmp_path, runner):
    return Rig(tmp_path, runner)


def test_a_plain_click_presses_once(rig):
    rig.say("Computer, click compose.")
    assert rig.screen.pressed == ["Compose"]
    assert rig.llm.calls == []


def test_a_risky_click_is_asked_aloud_with_a_digit_and_presses_nothing(rig):
    rig.say("Computer, click send.")
    assert rig.screen.pressed == []
    assert rig.said and "confirm" in rig.said[-1].lower()
    rig.code()


def test_confirm_with_the_right_digit_presses_exactly_once(rig):
    rig.say("Computer, click send.")
    code = rig.code()
    rig.say(f"Computer, confirm {code}.")
    assert rig.screen.pressed == ["Send"]
    rig.say(f"Computer, confirm {code}.")  # a repeat cannot press it a second time
    assert rig.screen.pressed == ["Send"]
    assert rig.llm.calls == []


def test_a_wrong_digit_or_a_bare_confirm_presses_nothing(rig):
    rig.say("Computer, click send.")
    code = rig.code()
    wrong = str((int(code) + 1) % 10)
    rig.say(f"Computer, confirm {wrong}.")
    rig.say("Computer, confirm.")
    assert rig.screen.pressed == []
    assert rig.llm.calls == []


def test_an_unrelated_command_drops_the_pending_question(rig):
    rig.say("Computer, click send.")
    code = rig.code()
    rig.say("Computer, click archive.")
    assert rig.screen.pressed == ["Archive"]
    rig.say(f"Computer, confirm {code}.")
    assert rig.screen.pressed == ["Archive"]  # Send was never pressed
    assert rig.llm.calls == []


def test_the_activity_log_never_holds_the_target_label_or_digit(rig):
    rig.say("Computer, click send.")
    code = rig.code()
    rig.say(f"Computer, confirm {code}.")
    rig.say("Computer, click compose.")
    assert rig.screen.pressed == ["Send", "Compose"]
    strings = rig.log_strings()
    assert strings, "nothing was logged"
    for s in strings:
        low = s.lower()
        assert "send" not in low and "compose" not in low, f"log leaks the target/label: {s!r}"
        assert not re.search(rf"\b{code}\b", s), f"log leaks the confirm digit: {s!r}"


def test_confirm_with_nothing_pending_does_not_call_the_model_or_count_toward_the_limit(tmp_path, runner):
    rig = Rig(tmp_path, runner, max_model_commands_per_min=1)
    outs = [rig.say("Computer, confirm."), rig.say("Computer, confirm 3."), rig.say("Computer, cancel.")]
    assert rig.llm.calls == []
    assert all(o.kind != "rate_limited" for o in outs), [o.kind for o in outs]
    assert len(rig.hf._model_cmds) == 0
    assert rig.screen.pressed == []


def test_speech_without_the_wake_word_never_clicks(rig):
    for text in ("click compose", "click send", "confirm 1", "press archive"):
        assert rig.say(text).kind == "ignored"
    assert rig.screen.pressed == [] and rig.screen.reads == 0 and rig.llm.calls == []
    assert rig.said == []
