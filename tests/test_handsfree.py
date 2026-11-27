import pytest

np = pytest.importorskip("numpy")

from functools import partial as _partial  # noqa: E402

from jarvis.agent import Agent  # noqa: E402
from jarvis.feedback import ActivityLog, Feedback  # noqa: E402
from jarvis.handsfree import HandsFree, split_wake  # noqa: E402

HandsFree = _partial(HandsFree, wake="computer")  # scripts say "Computer, ..."
from jarvis.tools import Toolbox  # noqa: E402
from jarvis.typers import DryTyper  # noqa: E402


class ScriptedSTT:
    def __init__(self, *texts):
        self.texts = list(texts)

    def transcribe_samples(self, _):
        return self.texts.pop(0)


class FakeTyper(DryTyper):
    def __init__(self, problem=None):
        self.events, self.problem = [], problem
        super().__init__(out=self.events.append)

    def ready(self):
        return self.problem


class Clock:
    def __init__(self):
        self.t = 100.0

    def __call__(self):
        return self.t


@pytest.fixture
def rig(tmp_path, runner, request):
    clock = Clock()
    cues = []
    fb = Feedback(enabled=True, popen=lambda argv, **k: cues.append(argv[1].split("/")[-1][:-5]), clock=clock)
    typer = FakeTyper()
    log = ActivityLog(tmp_path / "log.jsonl", clock=clock)

    def make(*texts, **kw):
        kw.setdefault("frontmost", lambda: make.app)
        ctl = HandsFree(ScriptedSTT(*texts), Agent(None, Toolbox(runner)), typer, fb, log, clock=clock, **kw)
        return ctl

    make.clock, make.cues, make.typer, make.log, make.runner = clock, cues, typer, log, runner
    make.app = "com.apple.TextEdit"
    return make


def say(ctl, n=1):
    return [ctl.on_utterance(np.zeros(10, dtype="float32")) for _ in range(n)]


@pytest.mark.parametrize(
    "text,woke,rest",
    [
        ("Computer, open gmail.", True, "open gmail."),
        ("hey computer open gmail", True, "open gmail"),
        ("Computer.", True, ""),
        ("computers are great", False, "computers are great"),
        ("open gmail", False, "open gmail"),
        ("I said computer earlier", False, "I said computer earlier"),
    ],
)
def test_split_wake(text, woke, rest):
    assert split_wake(text, "computer") == (woke, rest)


def test_no_wake_word_required_when_wake_is_empty():
    assert split_wake("open gmail", "") == (True, "open gmail")


def test_ambient_speech_without_the_wake_phrase_is_ignored_and_not_stored(rig):
    ctl = rig("They said open gmail and linkedin in the video.")
    (o,) = say(ctl)
    assert o.kind == "ignored" and rig.runner.calls == []
    logged = rig.log.path.read_text()
    assert "gmail" not in logged and "video" not in logged and '"chars"' in logged


def test_wake_phrase_runs_a_command(rig):
    (o,) = say(rig("Computer, open chrome."))
    assert o.kind == "command" and rig.runner.calls == [["open", "-a", "Google Chrome"]]
    assert rig.cues == ["Tink"]


def test_wake_alone_opens_an_attention_window(rig):
    ctl = rig("Computer.", "open chrome", "open github")
    a, b = say(ctl, 2)
    assert a.kind == "awake" and b.kind == "command"
    rig.clock.t += 11  # window (10 s) has passed
    (c,) = say(ctl)
    assert c.kind == "ignored"


def test_a_command_does_not_open_a_window_for_more_speech(rig):
    ctl = rig("Computer, open chrome.", "open slack")
    say(ctl)
    assert say(ctl)[0].kind == "ignored"  # every command needs its own wake word


def test_type_starts_dictation_and_types_following_speech(rig):
    ctl = rig("Computer, type.", "Hello world.", "New line.", "Second line. Stop typing.")
    a, b, c, d = say(ctl, 4)
    assert (a.kind, b.kind) == ("dictation_started", "typed")
    assert d.kind == "dictation_stopped" and not ctl.session.active
    assert rig.typer.events == ["[type] 'Hello world.'", "[key] return", "[type] 'Second line.'"]
    assert rig.cues == ["Glass", "Bottle"]


def test_type_with_text_types_it_at_once(rig):
    ctl = rig("Computer, type hello there.")
    (o,) = say(ctl)
    assert o.kind == "dictation_started" and rig.typer.events == ["[type] 'Hello there.'"]


def test_dictation_does_not_need_the_wake_word(rig):
    ctl = rig("Computer, type.", "This has no wake word.")
    say(ctl, 2)
    assert rig.typer.events == ["[type] 'This has no wake word.'"]


def test_commands_inside_dictation_are_typed_not_executed(rig):
    ctl = rig("Computer, type.", "Please open gmail for me.")
    say(ctl, 2)
    assert rig.runner.calls == [] and "gmail" in rig.typer.events[0]


def test_dictation_stops_by_itself_when_idle(rig):
    ctl = rig("Computer, type.", "Hi.")
    say(ctl, 2)
    rig.clock.t += 31
    o = ctl.tick()
    assert o.kind == "dictation_stopped" and o.detail == "idle" and not ctl.session.active


def test_dictation_stops_at_the_character_limit(rig):
    ctl = rig("Computer, type.", "x" * 60, dictation_max_chars=50)
    o = say(ctl, 2)[1]
    assert o.kind == "dictation_stopped" and o.detail == "limit"


def test_tick_does_nothing_when_not_dictating(rig):
    assert rig().tick() is None


def test_dictation_refused_when_typing_is_not_possible(rig):
    rig.typer.problem = "A password field has focus (secure input is on), so I won't type."
    ctl = rig("Computer, type.", "hunter2")
    a, b = say(ctl, 2)
    assert a.kind == "blocked" and not ctl.session.active
    assert rig.typer.events == []
    assert b.kind == "ignored"  # the next utterance is just ambient speech again
    assert rig.cues == ["Basso"]


def test_focus_moving_into_a_password_field_mid_dictation_stops_it(rig):
    ctl = rig("Computer, type.", "First.", "My password is secret.")
    say(ctl, 2)
    rig.typer.problem = "secure input is on"
    o = say(ctl)[0]
    assert o.kind == "blocked" and not ctl.session.active
    assert rig.typer.events == ["[type] 'First.'"]  # the password sentence was never typed


def test_dictated_text_is_never_logged(rig):
    ctl = rig("Computer, type.", "My secret plan is to quit.", "Stop typing.")
    say(ctl, 3)
    logged = rig.log.path.read_text()
    assert "secret" not in logged and "dictation_stopped" in logged and '"chars"' in logged


def test_empty_transcript_is_silence(rig):
    assert say(rig("   "))[0].kind == "silence"


def test_command_text_is_logged_for_audit(rig):
    say(rig("Computer, open chrome."))
    assert "open_app Google Chrome" in rig.log.path.read_text()  # what it did, not the words


def test_log_file_is_owner_only(rig):
    say(rig("Computer, open chrome."))
    assert (rig.log.path.stat().st_mode & 0o077) == 0
