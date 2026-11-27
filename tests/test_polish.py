# ruff: noqa: E501
import re
import shutil
import subprocess
from functools import partial as _partial  # noqa: E402
from pathlib import Path

import pytest

from jarvis.agent import Agent
from jarvis.handsfree import HandsFree, split_wake, wake_form
from jarvis.router import route_all
from jarvis.tools import HELP_TEXT, Toolbox

HandsFree = _partial(HandsFree, wake="computer")  # scripts say "Computer, ..."

ROOT = Path(__file__).resolve().parent.parent


# --- wake word tolerance -----------------------------------------------------------------------------------------------
@pytest.mark.parametrize(
    "text",
    ["Computers, open gmail", "Commuter, open gmail", "compute her, open gmail", "Computar, volume down",
     "Compute, volume down", "hey computers, write a mail to bob", "Computor, new tab"],  # near-misses need a pause
)
def test_common_mishearings_of_the_wake_word_still_wake(text):
    woke, rest = split_wake(text, "computer")
    assert woke and rest


@pytest.mark.parametrize(
    "text",
    ["Computer vision is hard", "Compute the sum of two numbers", "Computers are great", "computing open gmail",
     "Computer's broken", "computer-science majors", "Commuter trains are late today", "complete the form",
     "Computers can do many things", "Computed new values", "commuter start the car", "Hey computers open terminal"],
)
def test_near_misses_without_a_pause_or_command_verb_do_not_wake(text):
    woke, rest = split_wake(text, "computer")
    assert not woke and rest == text.strip()  # the ORIGINAL text comes back, not a rewritten one


def test_wake_form_only_rewrites_plain_letters_at_the_start():
    assert wake_form("Computers, open gmail", "computer") == ("computer, open gmail", True)  # a real word: pause needed
    assert wake_form("I like computers", "computer")[0] == "I like computers"  # not at the start
    assert wake_form("Computer's", "computer")[0] == "Computer's"
    assert wake_form("anything else here", "computer")[0] == "anything else here"


def test_other_wake_words_are_not_given_computer_variants():
    assert split_wake("Computers, open gmail", "jarvis")[0] is False


# --- help ---------------------------------------------------------------------------------------------------------------
@pytest.mark.parametrize("said", ["what can I say", "what can you do", "help", "help me", "show commands", "list commands",
                                  "how do I use this", "what commands do you have"])
def test_help_phrases_route_without_the_model(said):
    r = route_all(said)
    assert r and r[0].tool == "show_help"


@pytest.mark.parametrize("said", ["open the help page", "helpful tips", "help yourself to gmail", "I need help with taxes"])
def test_help_does_not_swallow_other_requests(said):
    r = route_all(said)
    assert r is None or r[0].tool != "show_help"


def test_help_is_one_short_line_and_the_model_cannot_call_it(runner):
    tb = Toolbox(runner)
    tb._frontmost = lambda: "com.example.unknown"  # not the real front app: this must not depend on where you run pytest
    res = tb.show_help()
    assert res.ok and res.text == HELP_TEXT and "\n" not in res.text and len(res.text) <= 300
    assert "show_help" not in {s["function"]["name"] for s in Toolbox().schemas()}
    assert runner.calls == []  # touches nothing


def test_hint_is_added_when_nothing_was_done(tmp_path, runner, fake_llm, cfg):
    np = pytest.importorskip("numpy")

    from jarvis.feedback import ActivityLog, Feedback
    from jarvis.llm import LLMClient
    from jarvis.typers import DryTyper

    fake_llm.replies = [{"role": "assistant", "content": "I can't do that."}]

    class STT:
        def transcribe_samples(self, _):
            return "Computer, fly me to the moon please."

    ctl = HandsFree(STT(), Agent(LLMClient(cfg), Toolbox(runner)), DryTyper(out=lambda s: None), Feedback(enabled=False),
                    ActivityLog(tmp_path / "l.jsonl"), frontmost=lambda: "com.apple.TextEdit")  # fmt: skip
    out = ctl.on_utterance(np.zeros(4, dtype="float32"))
    assert out.kind == "command" and "computer, help" in out.detail


def test_ignored_speech_shows_its_length_so_clipping_can_be_told_from_a_missing_wake_word(tmp_path, runner):
    np = pytest.importorskip("numpy")

    from jarvis.feedback import ActivityLog, Feedback
    from jarvis.typers import DryTyper

    class STT:
        def transcribe_samples(self, _):
            return "just talking about lunch"

    ctl = HandsFree(STT(), Agent(None, Toolbox(runner)), DryTyper(out=lambda s: None), Feedback(enabled=False),
                    ActivityLog(tmp_path / "l.jsonl"), show_heard=True)  # fmt: skip
    out = ctl.on_utterance(np.zeros(32_000, dtype="float32"))
    assert out.kind == "ignored" and "lunch" in out.detail and "(2.0s)" in out.detail
    assert "lunch" not in (tmp_path / "l.jsonl").read_text()  # never written down


# --- repository guards ----------------------------------------------------------------------------------------------------
def test_github_actions_are_pinned_to_commit_shas():
    wf = (ROOT / ".github" / "workflows" / "ci.yml").read_text()
    uses = re.findall(r"uses:\s*(\S+)", wf)
    assert uses, "no actions found"
    assert all(re.fullmatch(r"[\w./-]+@[0-9a-f]{40}", u) for u in uses), uses  # a moving tag could change under us


def test_ci_installs_with_locked_so_a_stale_lock_fails():
    wf = (ROOT / ".github" / "workflows" / "ci.yml").read_text()
    assert "uv sync --locked" in wf and "--frozen" not in wf.replace("# the version", "")


@pytest.mark.skipif(shutil.which("uv") is None, reason="needs uv")
def test_the_lock_file_matches_pyproject():
    r = subprocess.run(["uv", "lock", "--check"], cwd=ROOT, capture_output=True, text=True, timeout=120)
    assert r.returncode == 0, r.stderr[-300:]


def test_the_ci_job_does_not_run_macos_unless_started_by_hand():
    wf = (ROOT / ".github" / "workflows" / "ci.yml").read_text()
    assert "if: github.event_name == 'workflow_dispatch'" in wf and "macos-26" in wf
