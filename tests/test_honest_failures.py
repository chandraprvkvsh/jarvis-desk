# ruff: noqa: E501
"""Honest failures: a typed "tell claude ..." never reaches the model, `command test` says what tell would do, and a
failed model call is heard as a fixed line (never the exception text). Fakes only: nothing reaches the real Mac."""

from __future__ import annotations

import pytest

from jarvis import agent as agent_mod
from jarvis.agent import Agent
from jarvis.llm import LLMError
from jarvis.tools import Toolbox


class CountingLLM:
    """Records every call; a test fails if the model is asked anything it should never see."""

    last_used = "primary"

    def __init__(self, reply=None, error=None):
        self.calls: list = []
        self.reply, self.error = reply, error

    def chat(self, messages, tools):
        self.calls.append(messages)
        if self.error is not None:
            raise self.error
        return self.reply or {"role": "assistant", "content": "ok"}


# --- 1. a typed "tell claude ..." is refused locally -----------------------------------------------------------------
@pytest.mark.parametrize("said", [
    "tell claude fix the failing test", "Ask Codex, why is the build slow?", "tell claude hello",
    "tell claude yes do it", "ask claude code review the diff",
])  # fmt: skip
def test_typed_tell_never_reaches_the_model(runner, said):
    llm = CountingLLM()
    res = Agent(llm, Toolbox(runner)).handle(said)
    assert llm.calls == [] and runner.calls == []
    assert not res.ok and not res.acted
    assert res.text == agent_mod.TELL_TYPED_REFUSAL
    assert "nothing was sent" in res.text and "jarvis --listen" in res.text
    assert res.spoken == agent_mod.TELL_TYPED_SPOKEN and res.spoken
    assert "fix" not in res.spoken and "build" not in res.spoken  # the text you said is never repeated


def test_typed_tell_refusal_is_also_given_offline(runner):
    res = Agent(None, Toolbox(runner)).handle("tell claude fix the failing test")
    assert res.text == agent_mod.TELL_TYPED_REFUSAL and runner.calls == []


def test_tell_near_misses_still_go_to_the_model(runner):
    llm = CountingLLM()
    Agent(llm, Toolbox(runner)).handle("tell me about claude")
    assert len(llm.calls) == 1


def test_cli_typed_tell_prints_the_refusal_and_fails(runner, capsys):
    from jarvis.cli import _run

    llm = CountingLLM()
    assert _run(Agent(llm, Toolbox(runner)), "tell claude fix the failing test") is False
    assert agent_mod.TELL_TYPED_REFUSAL in capsys.readouterr().out and llm.calls == []


# --- 2. `jarvis command test "tell claude ..."` -----------------------------------------------------------------------
def test_command_test_explains_tell(capsys):
    from jarvis.cli import _custom_test

    assert _custom_test("tell claude fix the failing test") == 1
    out = capsys.readouterr().out
    assert "language model" not in out
    assert "types 20 characters once into the Claude terminal" in out
    assert "presses nothing" in out and "wake word needed every time" in out
    assert "fix the failing test" not in out  # the text itself is not echoed


def test_command_test_explains_codex_and_counts_cleaned_text(capsys):
    from jarvis.cli import _custom_test

    assert _custom_test("ask codex  why   is it slow") == 1
    assert "types 14 characters once into the Codex terminal" in capsys.readouterr().out


@pytest.mark.parametrize("said,why", [
    ("tell claude hello", "say tell claude, then what to type"),
    ("tell claude yes do it", "could answer a prompt"),
])  # fmt: skip
def test_command_test_reports_a_refused_tell(capsys, said, why):
    from jarvis.cli import _custom_test

    assert _custom_test(said) == 1
    out = capsys.readouterr().out.lower()
    assert "refused, nothing would be typed" in out and why in out and "language model" not in out


def test_command_test_unmatched_still_mentions_the_model(capsys):
    from jarvis.cli import _custom_test

    assert _custom_test("tell me a joke please") == 1
    assert "language model" in capsys.readouterr().out


# --- 3. a failed model call is heard as a fixed line -------------------------------------------------------------------
def test_model_error_has_a_fixed_spoken_line(runner):
    res = Agent(CountingLLM(error=LLMError("SECRET https://evil.example/x")), Toolbox(runner)).handle("write me a poem")
    assert not res.ok and "SECRET" in res.text  # printed for you to read
    assert res.spoken == agent_mod.MODEL_UNREACHABLE_SPOKEN and "SECRET" not in res.spoken
    assert "jarvis doctor" in res.spoken


def test_no_model_has_a_fixed_spoken_line(runner):
    res = Agent(None, Toolbox(runner)).handle("write me a poem")
    assert not res.ok and res.spoken == agent_mod.NO_MODEL_SPOKEN and "model" in res.spoken


def test_malformed_tool_call_has_a_fixed_spoken_line(runner):
    res = Agent(CountingLLM(reply={"role": "assistant", "tool_calls": "nope"}), Toolbox(runner)).handle("write a poem")
    assert not res.ok and res.spoken == agent_mod.MODEL_BROKEN_SPOKEN


def test_too_many_steps_has_a_fixed_spoken_line(runner):
    call = {"role": "assistant", "tool_calls": [{"id": "1", "function": {"name": "list_tabs", "arguments": "{}"}}]}
    runner.stdout = "a tab\n"
    res = Agent(CountingLLM(reply=call), Toolbox(runner), max_steps=2).handle("look at my tabs forever")
    assert not res.ok and res.spoken == agent_mod.TOO_MANY_STEPS_SPOKEN


def test_typed_tell_still_closes_an_open_question_first(runner):
    """A pending key/click question is closed by any utterance; the tell refusal must not leave it open."""
    asked = []

    class Pending(Toolbox):
        open = True

        @property
        def has_pending(self):
            return self.open

        def answer_pending(self, text):
            asked.append(text)
            self.open = False
            return None

    llm = CountingLLM()
    tb = Pending(runner)
    res = Agent(llm, tb).handle("tell claude fix the failing test")
    assert asked == ["tell claude fix the failing test"] and not tb.has_pending
    assert res.text == agent_mod.TELL_TYPED_REFUSAL and llm.calls == []


@pytest.mark.parametrize("said", [
    "​tell claude fix the failing test", "‮tell claude fix the failing test",
    "tell​ claude fix the failing test", "\x07tell claude fix the failing test",
])  # fmt: skip
def test_typed_tell_with_invisible_characters_is_still_refused(runner, said):
    llm = CountingLLM()
    res = Agent(llm, Toolbox(runner)).handle(said)
    assert llm.calls == [] and res.text == agent_mod.TELL_TYPED_REFUSAL
