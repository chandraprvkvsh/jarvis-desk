# ruff: noqa: E501
"""Failures are heard by default, and every changed refusal says what to do next.

Through the real HandsFree -> Agent -> router -> Toolbox path with the fakes of test_custom (the Bench) and a real
Feedback whose `say`/`afplay` processes are recorded instead of started. Nothing is typed, pressed or spoken."""

import re

import pytest
from test_custom import HELP_COMMAND, STT, Bench

from jarvis import custom
from jarvis.agent import Agent
from jarvis.feedback import FAILURE_REPEAT_S, ActivityLog, Feedback
from jarvis.tools import AUTOMATION_TIMEOUT_SPOKEN, NO_AUTOMATION_NO_TYPING_SPOKEN, Toolbox
from jarvis.windows import Rect, Win

TERM = "com.apple.Terminal"
EDITOR = "com.apple.TextEdit"
KEYS_OFF = "Answer keys are off. Run: jarvis terminal-keys allow return,1."


@pytest.fixture
def cfile(tmp_path, monkeypatch):
    p = tmp_path / "commands.json"
    monkeypatch.setattr(custom, "COMMANDS_FILE", p)
    custom._cache.clear()
    return p


class Clock:
    t = 100.0

    def __call__(self):
        return self.t


class Proc:
    """A `say`/`afplay` process that is still running until the test ends it."""

    running = True

    def poll(self):
        return None if self.running else 0


class Ears:
    """A real Feedback; every process it would start is recorded here."""

    def __init__(self, clock, **kw):
        self.started: list[list[str]] = []
        self.procs: list[Proc] = []

        def popen(argv, **_):
            self.started.append(list(argv))
            self.procs.append(Proc())
            return self.procs[-1]

        self.fb = Feedback(popen=popen, clock=clock, **kw)

    @property
    def spoken(self):
        return [a[2] for a in self.started if a[0] == "say"]

    @property
    def cues(self):
        return [a for a in self.started if a[0] == "afplay"]

    def finish(self):
        for p in self.procs:
            p.running = False


def hands(tmp_path, tb, *texts, front=TERM, **fbkw):
    pytest.importorskip("numpy")
    from jarvis.handsfree import HandsFree
    from jarvis.typers import DryTyper

    clock = Clock()
    ears = Ears(clock, **fbkw)
    ctl = HandsFree(STT(*texts), Agent(None, tb), DryTyper(out=lambda s: None), ears.fb,
                    ActivityLog(tmp_path / "l.jsonl", clock=clock), wake="mac", clock=clock,
                    frontmost=lambda: front)  # fmt: skip
    return ctl, ears, clock


def say(ctl, ears, clock, n=1):
    import numpy as np

    outs = []
    for _ in range(n):
        outs.append(ctl.on_utterance(np.zeros(4, dtype="float32")))
        ears.finish()  # the line is over before the next sentence
        clock.t += 1.0
    return outs


# --- 1. failures are spoken by default ------------------------------------------------------------------------------
def test_a_refusal_is_spoken_by_default_without_speak(cfile, tmp_path):
    b = Bench(cfile, {}, front=TERM)
    ctl, ears, clock = hands(tmp_path, b.tb, "Mac, yes.")
    say(ctl, ears, clock)
    assert ears.spoken == [KEYS_OFF] and b.events == []
    assert any("Basso" in c[1] for c in ears.cues)  # the error cue still plays too


def test_a_success_stays_silent_by_default_and_is_spoken_with_speak(cfile, tmp_path):
    b = Bench(cfile, {"claude help": HELP_COMMAND}, automation=True)
    ctl, ears, clock = hands(tmp_path, b.tb, "Mac, claude help.")
    say(ctl, ears, clock)
    assert b.events == [("script", HELP_COMMAND["run"])] and ears.spoken == []
    b2 = Bench(cfile, {"claude help": HELP_COMMAND}, automation=True)
    ctl, ears, clock = hands(tmp_path, b2.tb, "Mac, claude help.", speak=True)
    say(ctl, ears, clock)
    assert ears.spoken == ["Running it."]


def test_quiet_turns_off_every_sound_including_failures(cfile, tmp_path):
    b = Bench(cfile, {}, front=TERM)
    ctl, ears, clock = hands(tmp_path, b.tb, "Mac, yes.", enabled=False)
    say(ctl, ears, clock)
    assert ears.started == []


def test_failures_off_keeps_only_the_cue(cfile, tmp_path):
    b = Bench(cfile, {}, front=TERM)
    ctl, ears, clock = hands(tmp_path, b.tb, "Mac, yes.", failures=False)
    say(ctl, ears, clock)
    assert ears.spoken == [] and ears.cues


def test_the_same_failure_is_spoken_at_most_once_in_ten_seconds(cfile, tmp_path):
    b = Bench(cfile, {}, front=TERM)
    ctl, ears, clock = hands(tmp_path, b.tb, "Mac, yes.", "Mac, yes.", "Mac, yes.")
    say(ctl, ears, clock, 2)  # 1 s apart
    assert ears.spoken == [KEYS_OFF]
    clock.t += FAILURE_REPEAT_S
    say(ctl, ears, clock)
    assert ears.spoken == [KEYS_OFF, KEYS_OFF]


def test_the_mic_is_muted_while_a_failure_is_spoken(cfile, tmp_path):
    b = Bench(cfile, {}, front=TERM)
    ctl, ears, clock = hands(tmp_path, b.tb, "Mac, yes.")
    import numpy as np

    ctl.on_utterance(np.zeros(4, dtype="float32"))
    assert ears.spoken == [KEYS_OFF]
    clock.t += 60.0  # far beyond any time estimate: still speaking
    assert ears.fb.muted()
    ears.finish()
    assert ears.fb.muted()  # a short tail after the process ends
    clock.t += 1.0
    assert not ears.fb.muted()


def test_titles_urls_and_model_text_are_never_spoken_by_default(cfile, tmp_path):
    class LLM:
        last_used = "primary"

        def chat(self, messages, tools):
            from jarvis.llm import LLMError

            raise LLMError("SECRET-MODEL-ERROR https://evil.example/x")

    pytest.importorskip("numpy")
    from jarvis.handsfree import HandsFree
    from jarvis.typers import DryTyper

    clock = Clock()
    ears = Ears(clock)
    b = Bench(cfile, {}, front=EDITOR)
    ctl = HandsFree(STT("Mac, write a poem about the sea."), Agent(LLM(), b.tb), DryTyper(out=lambda s: None), ears.fb,
                    ActivityLog(tmp_path / "l.jsonl", clock=clock), wake="mac", clock=clock, frontmost=lambda: EDITOR)  # fmt: skip
    out = say(ctl, ears, clock)[0]
    assert "SECRET-MODEL-ERROR" in out.detail  # printed
    # A failed model call is heard, but only as our fixed line: the exception text is never spoken.
    from jarvis.agent import MODEL_UNREACHABLE_SPOKEN

    assert ears.spoken == [MODEL_UNREACHABLE_SPOKEN]
    assert all("SECRET" not in s and "evil" not in s for s in ears.spoken)


def test_a_window_title_that_does_not_match_is_printed_but_only_a_fixed_line_is_spoken(cfile, tmp_path):
    class Wins:
        def trusted(self):
            return True

        def screens(self):
            return [Rect(0, 0, 1000, 800)]

        def windows(self, bundles, name):
            return [Win("Terminal", TERM, "SECRET-TITLE codex", Rect(0, 0, 400, 300)),
                    Win("Terminal", TERM, "SECRET-TITLE codex two", Rect(400, 0, 400, 300))]

        def front_bundle(self):
            return TERM

        def focus(self, w):
            return True

    from conftest import RecordingRunner

    # "the codex terminal" now asks the terminals which tab runs codex (sessions.py); the title match is only used when
    # they cannot be read, so the terminals here refuse the question (AppleScript error -1708).
    tb = Toolbox(RecordingRunner(returncode=1, stderr="execution error: (-1708)"), windows=Wins(),
                 sleep=lambda s: None, frontmost=lambda: TERM)
    ctl, ears, clock = hands(tmp_path, tb, "Mac, switch to the codex terminal.")
    out = say(ctl, ears, clock)[0]
    assert ears.spoken == ["2 match. Say terminal, then the number."], (out, ears.spoken)
    assert all("SECRET" not in s for s in ears.spoken)


# --- 2. spoken next steps --------------------------------------------------------------------------------------------
NEXT_STEP_LINES = {
    "terminal keys off": KEYS_OFF,
    "terminal key never": "Not in a terminal. Say control c, escape, or next tab.",
    "terminal key, no terminal": "No terminal in front. Say next terminal first.",
    "no title match": "No window matches that. Say list terminals.",
    "several title matches": "2 match. Say terminal, then the number.",
    "automation timeout": AUTOMATION_TIMEOUT_SPOKEN,
    "applescript refused": "The terminal refused it. Check its windows, then say it again.",
    "no automation, no accessibility": NO_AUTOMATION_NO_TYPING_SPOKEN,
}


@pytest.mark.parametrize("what", sorted(NEXT_STEP_LINES))
def test_every_changed_spoken_line_is_at_most_twelve_words_and_says_what_to_do(what):
    line = NEXT_STEP_LINES[what]
    assert len(line.split()) <= 12, (what, line)
    assert re.search(r"\b(?:Say|Run|Allow|Check)\b", line), (what, line)  # a next step, not only what went wrong


def test_yes_with_answer_keys_off_names_the_switch_not_the_digit(cfile):
    b = Bench(cfile, {}, front=TERM)
    r = Agent(None, b.tb).handle("yes")
    assert not r.ok and r.spoken == KEYS_OFF and "1 is off" not in r.spoken
    r = Agent(None, b.tb).handle("press enter")
    assert r.spoken == KEYS_OFF
    r = Agent(None, b.tb).handle("press three")
    assert r.spoken == "Answer keys are off. Run: jarvis terminal-keys allow 3."


def test_several_title_matches_ask_for_terminal_and_a_number_which_routes(cfile):
    from jarvis.router import route

    assert route("two", sites={}, apps={}, custom={}) is None  # why "say the number" was wrong: it goes to the model
    r = route("terminal two", sites={}, apps={}, custom={})
    assert r.tool == "focus_window" and r.args == {"app": "terminals", "which": "2"}


@pytest.mark.parametrize("failure, spoken", [("timeout", AUTOMATION_TIMEOUT_SPOKEN),
                                             ("other", "The terminal refused it. Check its windows, then say it again.")])
def test_applescript_failures_say_what_to_do_and_type_nothing(cfile, failure, spoken):
    b = Bench(cfile, {"claude help": HELP_COMMAND}, automation=failure)
    r = Agent(None, b.tb).handle("claude help")
    assert not r.ok and r.spoken == spoken and b.typer.typed == [] and b.events == []
    assert "Automation" in spoken if failure == "timeout" else True


def test_no_automation_and_no_accessibility_never_claims_it_typed(cfile):
    b = Bench(cfile, {"claude help": HELP_COMMAND}, automation=False, trusted=False)
    r = Agent(None, b.tb).handle("claude help")
    assert not r.ok and b.typer.typed == [] and b.events == []
    assert "typed it instead" not in r.text and "nothing ran" in r.text and "Automation" in r.text
    assert r.spoken == NO_AUTOMATION_NO_TYPING_SPOKEN


def test_no_automation_but_typing_works_still_says_it_typed(cfile):
    b = Bench(cfile, {"claude help": HELP_COMMAND}, automation=False, windows_before=2)
    r = Agent(None, b.tb).handle("claude help")
    assert r.ok and "so I typed it instead" in r.text and b.typer.typed == [HELP_COMMAND["run"]]


def test_an_unclear_type_into_says_how_to_name_the_window(cfile, tmp_path):
    b = Bench(cfile, {}, front=EDITOR)
    ctl, ears, clock = hands(tmp_path, b.tb, "Mac, type into the terminal with codex yes.", front=EDITOR)
    say(ctl, ears, clock)
    assert ears.spoken == ["Which window? Say mac, type into terminal two, then the text."]
    assert len(ears.spoken[0].split()) <= 12


def test_no_automation_and_a_half_finished_keyboard_path_says_what_was_typed(cfile):
    b = Bench(cfile, {"claude help": HELP_COMMAND}, automation=False, windows_before=2, front_changes_after_type=EDITOR)
    r = Agent(None, b.tb).handle("claude help")
    assert not r.ok and b.typer.typed == [HELP_COMMAND["run"]] and ("key", "return") not in b.events
    assert "nothing ran" not in r.text and "typed it" in r.text and r.spoken == "I typed it but did not press Return."
