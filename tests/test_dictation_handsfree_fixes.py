"""Regression tests for dictation and hands-free mode."""

import threading

import pytest

np = pytest.importorskip("numpy")

from functools import partial as _partial  # noqa: E402

from jarvis import cli  # noqa: E402
from jarvis.agent import Agent  # noqa: E402
from jarvis.dictation import DictationSession, grapheme_len, perform  # noqa: E402
from jarvis.feedback import ActivityLog, Feedback  # noqa: E402
from jarvis.handsfree import HandsFree, split_wake  # noqa: E402

HandsFree = _partial(HandsFree, wake="computer")  # scripts say "Computer, ..."
from jarvis.listen import run_listener  # noqa: E402
from jarvis.segmenter import SAMPLE_RATE, Segmenter  # noqa: E402
from jarvis.tools import Toolbox  # noqa: E402
from jarvis.typers import CHAT_APPS, SHIFT_FLAG, TERMINALS, DryTyper, QuartzTyper, frontmost_bundle  # noqa: E402

RNG = np.random.default_rng(5)


class STT:
    def __init__(self, *t):
        self.t = list(t)

    def transcribe_samples(self, _):
        return self.t.pop(0)


class Clock:
    t = 100.0

    def __call__(self):
        return self.t


@pytest.fixture
def mk(tmp_path, runner):
    clock, out = Clock(), []

    def make(*texts, app="com.apple.TextEdit", **kw):
        make.app = app
        typer = DryTyper(out=out.append)
        ctl = HandsFree(STT(*texts), Agent(None, Toolbox(runner)), typer, Feedback(enabled=False),
                        ActivityLog(tmp_path / "l.jsonl"), clock=clock, frontmost=lambda: make.app, **kw)  # fmt: skip
        make.ctl = ctl
        return ctl

    make.clock, make.out, make.log, make.runner = clock, out, tmp_path / "l.jsonl", runner
    return make


def say(ctl, n=1):
    return [ctl.on_utterance(np.zeros(4, dtype="float32")) for _ in range(n)]


def logged(mk):
    return mk.log.read_text() if mk.log.exists() else ""


# --- spoken "new line" must not execute things in a terminal ---
class FakeQuartz:
    kCGHIDEventTap = 0

    def __init__(self):
        self.posted = []

    def CGEventCreateKeyboardEvent(self, src, code, down):  # noqa: N802
        return {"code": code, "down": down, "text": None, "flags": None}

    def CGEventKeyboardSetUnicodeString(self, ev, n, text):  # noqa: N802
        ev["text"] = text

    def CGEventSetFlags(self, ev, flags):  # noqa: N802
        ev["flags"] = flags

    def CGEventPost(self, tap, ev):  # noqa: N802
        self.posted.append(ev)


def qtyper(app):
    q = FakeQuartz()
    return QuartzTyper(quartz=q, trusted=lambda: True, secure=lambda: False, sleep=lambda s: None,
                       frontmost=lambda: app), q  # fmt: skip


@pytest.mark.parametrize("app", sorted(TERMINALS))
def test_return_is_never_pressed_in_a_terminal(app):
    t, q = qtyper(app)
    t.type_text("rm -rf ~")
    t.press("return")
    t.type_text("a\nb")
    presses = [e for e in q.posted if e["down"] and e["text"] is None]
    assert presses == []  # no Return key event at all
    assert "".join(e["text"] for e in q.posted if e["down"]) == "rm -rf ~" + " " + "a" + " " + "b"


@pytest.mark.parametrize("app", sorted(CHAT_APPS))
def test_return_becomes_shift_return_in_chat_apps(app):
    t, q = qtyper(app)
    t.press("return")
    # down and up carry Shift; a final flag-free release leaves no Shift "held" in the system input state (measured on
    # the real Mac: without it the next click anywhere is a Shift-click)
    assert [e["flags"] for e in q.posted] == [SHIFT_FLAG, SHIFT_FLAG, 0] and q.posted[0]["code"] == 36
    assert [e["down"] for e in q.posted] == [True, False, False]


def test_return_is_plain_elsewhere_and_flags_are_always_cleared():
    t, q = qtyper("com.apple.TextEdit")
    t.press("return")
    t.type_text("x")
    t.backspace(1)
    assert q.posted[0]["code"] == 36 and all(e["flags"] == 0 for e in q.posted)  # held Cmd/Ctrl cannot leak in


def test_a_blocked_return_still_counts_as_one_character_so_scratch_stays_correct():
    s = DictationSession()
    s.begin()
    t, q = qtyper("com.apple.Terminal")
    perform(s.feed("First. New line. Second."), t)
    perform(s.feed("Scratch that."), t)  # removes "Second."
    perform(s.feed("Scratch that."), t)  # removes the blocked Return (a space), not a letter of "First."
    typed = [e for e in q.posted if e["down"] and e["text"]]
    deletes = [e for e in q.posted if e["down"] and e["text"] is None and e["code"] == 51]
    assert "".join(e["text"] for e in typed) == "First. Second."
    assert len(deletes) == len("Second.") + 1


# --- one wake word must not keep the assistant listening ---
def test_one_wake_word_does_not_make_later_ambient_speech_a_command(mk):
    ctl = mk("Computer, open chrome.", "type rm dash rf tilde new line")
    a, b = say(ctl, 2)
    assert a.kind == "command" and b.kind == "ignored"
    assert mk.out == []  # nothing typed


def test_wake_alone_serves_exactly_one_utterance(mk):
    ctl = mk("Computer.", "open chrome", "open notes")
    assert [o.kind for o in say(ctl, 3)] == ["awake", "command", "ignored"]


def test_dictation_cannot_be_started_without_the_wake_word(mk):
    assert say(mk("type hello"))[0].kind == "ignored" and mk.out == []


def test_ambient_speech_cannot_keep_dictation_alive_past_the_time_limit(mk):
    ctl = mk("Computer, type.", "one.", "two.", "three.", "four.", dictation_idle_s=15, dictation_max_s=40)
    say(ctl, 2)
    for _ in range(3):
        mk.clock.t += 14  # always inside the idle limit
        say(ctl)
    mk.clock.t += 1
    o = ctl.tick()
    assert o is not None and o.detail == "time_limit"


# --- speech after dictation ends is neither run nor logged ---
def test_speech_after_stop_typing_is_ignored_and_not_logged(mk):
    ctl = mk("Computer, type.", "Hello.", "Stop typing.", "my bank PIN is four two seven one")
    o = say(ctl, 4)
    assert o[2].kind == "dictation_stopped" and o[3].kind == "ignored"
    assert "PIN" not in logged(mk) and "bank" not in logged(mk)


def test_speech_after_a_blocked_dictation_is_ignored_not_logged(mk):
    ctl = mk("Computer, type.", "First.", "secret words here", "more secret words")
    say(ctl, 2)
    ctl.typer.ready = lambda: "secure input is on"  # focus moved into a password field
    o = say(ctl, 2)
    assert o[0].kind == "blocked" and o[1].kind == "ignored"
    assert "secret" not in logged(mk)


# --- ordinary sentences are not editing commands ---
@pytest.mark.parametrize(
    "sentence",
    ["I need a new line of credit.", "Please delete that file tomorrow.", "You can scratch that idea.",
     "The new paragraph style is nice."],
)
def test_ordinary_sentences_containing_command_words_are_typed_literally(sentence):
    s = DictationSession()
    s.begin()
    actions = s.feed(sentence)
    assert [a.kind for a in actions] == ["type"] and sentence.rstrip(".") in actions[0].text


@pytest.mark.parametrize("said", ["Thanks for the update stop typing", "all done, stop typing.", "Stop typing"])
def test_stop_typing_is_recognised_anywhere(said):
    s = DictationSession()
    s.begin()
    s.feed(said)
    assert not s.active


# --- errors must not end always-listening ---
class ListStream:
    def __init__(self, audio):
        self.blocks_list = [audio[i : i + 480] for i in range(0, len(audio), 480)]

    def blocks(self, stop):
        yield from self.blocks_list
        stop.set()

    def flush(self):
        pass


def noise(s):
    return (RNG.standard_normal(int(SAMPLE_RATE * s)) * 0.002).astype("float32")


def speech(s):
    t = np.arange(int(SAMPLE_RATE * s)) / SAMPLE_RATE
    return (0.1 * np.sin(2 * np.pi * 180 * t)).astype("float32")


def test_listener_survives_an_exception_and_leaves_dictation(mk):
    class Boom:
        calls = 0

        def transcribe_samples(self, _):
            Boom.calls += 1
            if Boom.calls == 1:
                raise RuntimeError("secret words in the message")
            return "Computer, open chrome."

    ctl = mk()
    ctl.stt = Boom()
    ctl.session.active = True
    ctl._last_typed = ctl._started = ctl.clock()  # fresh session: the idle timer must not fire first
    seen = []
    audio = np.concatenate([noise(1), speech(1.2), noise(1.5), speech(1.2), noise(1.5)])
    run_listener(ListStream(audio), Segmenter(), ctl, threading.Event(), seen.append)
    assert [o.kind for o in seen] == ["error", "command"] and not ctl.session.active
    assert "secret" not in "".join(o.detail for o in seen) + logged(mk)  # only the exception class name is kept


def test_typing_unavailable_without_quartz_is_reported_not_raised():
    class NoQuartz(QuartzTyper):
        @property
        def q(self):
            raise ImportError

    assert "voice extras" in NoQuartz(trusted=lambda: True).ready()


# --- backspace counts and focus ---
@pytest.mark.parametrize(
    "s,n",
    [("abc", 3), ("", 0), ("é", 1), ("👨‍👩‍👧", 1), ("👍🏽", 1), ("🇮🇳", 1), ("🇮🇳🇺🇸", 2), ("a😀b", 3),
     ("❤️", 1)],
)
def test_grapheme_len_matches_what_one_delete_removes(s, n):
    assert grapheme_len(s) == n


def test_scratch_over_emoji_deletes_the_right_amount():
    s = DictationSession()
    s.begin()
    s.feed("Family 👨‍👩‍👧 photo.")
    (a,) = s.feed("Scratch that.")
    assert a.count == grapheme_len(" ".join([]) or "Family 👨‍👩‍👧 photo.")


def test_dictation_stops_when_the_frontmost_app_changes(mk):
    ctl = mk("Computer, type.", "In the first app.", "Now in another app.")
    say(ctl, 2)
    mk.app = "com.apple.Safari"
    o = say(ctl)[0]
    assert o.kind == "dictation_stopped" and o.detail == "focus_changed"
    assert mk.out == ["[type] 'In the first app.'"]


def test_frontmost_bundle_parses_lsappinfo():
    import subprocess

    def run(argv, **k):
        out = "ASN:0x0-0x1:" if argv[1] == "front" else '    bundleID="com.apple.TextEdit"\n'
        return subprocess.CompletedProcess(argv, 0, out, "")

    assert frontmost_bundle(run) == "com.apple.TextEdit"
    assert frontmost_bundle(lambda argv, **k: subprocess.CompletedProcess(argv, 0, "", "")) is None

    def boom(argv, **k):
        raise FileNotFoundError

    assert frontmost_bundle(boom) is None


@pytest.mark.parametrize("app", ["com.apple.loginwindow", "com.apple.ScreenSaver.Engine"])
def test_never_types_on_the_lock_screen(app):
    t, _ = qtyper(app)
    assert "locked" in t.ready()


# --- segmenter robustness ---
def test_constant_loud_noise_does_not_produce_endless_clips():
    seg = Segmenter()
    loud = (RNG.standard_normal(SAMPLE_RATE * 60) * 0.1).astype("float32")
    out = []
    for i in range(0, len(loud), 480):
        out += seg.feed(loud[i : i + 480])
    assert len(out) <= 1  # it adapts instead of cutting a 20 s "utterance" every 20 s


def test_quiet_speech_is_still_detected():
    seg = Segmenter()
    t = np.arange(int(SAMPLE_RATE * 1.2)) / SAMPLE_RATE
    quiet = (0.011 * np.sin(2 * np.pi * 180 * t)).astype("float32")  # rms about 0.008
    audio = np.concatenate([noise(1), quiet, noise(1.5)])
    out = []
    for i in range(0, len(audio), 480):
        out += seg.feed(audio[i : i + 480])
    assert len(out) == 1


def test_nan_and_inf_input_do_not_break_the_segmenter():
    seg = Segmenter()
    bad = np.full(4800, np.nan, dtype="float32")
    bad[::7] = np.inf
    assert seg.feed(bad) == []
    audio = np.concatenate([noise(1), speech(1.2), noise(1.5)])
    out = []
    for i in range(0, len(audio), 480):
        out += seg.feed(audio[i : i + 480])
    assert len(out) == 1  # still works afterwards


def test_punctuation_only_transcripts_are_treated_as_silence(mk):
    ctl = mk("Computer, type.", ". . .", "...")
    say(ctl)
    assert [o.kind for o in say(ctl, 2)] == ["silence", "silence"] and mk.out == []


# --- low findings ---
@pytest.mark.parametrize(
    "text,woke",
    [("Computer's broken", False), ("computer-science majors", False), ("computer.type hello", False),
     ("Computer, open gmail", True), ("computer open gmail", True), ("Computer. Open gmail", True),
     ("Computer!", True), ("COMPUTER", True)],
)
def test_wake_word_must_be_a_whole_word(text, woke):
    assert split_wake(text, "computer")[0] is woke


def test_idle_timeout_is_not_delayed_by_a_playing_cue(mk):
    ctl = mk("Computer, type.", dictation_idle_s=5)
    say(ctl)
    mk.clock.t += 6
    ctl.fb.muted = lambda: True
    seen = []
    run_listener(ListStream(noise(0.2)), Segmenter(), ctl, threading.Event(), seen.append)
    assert seen and seen[0].detail == "idle"


def test_existing_log_directory_is_tightened_and_symlinks_refused(tmp_path):
    d = tmp_path / "state"
    d.mkdir(mode=0o755)
    ActivityLog(d / "a.jsonl").record("x")
    assert (d.stat().st_mode & 0o077) == 0 and ((d / "a.jsonl").stat().st_mode & 0o077) == 0
    victim = tmp_path / "victim.txt"
    victim.write_text("keep")
    (d / "link.jsonl").symlink_to(victim)
    ActivityLog(d / "link.jsonl").record("x")  # must not raise and must not write through the link
    assert victim.read_text() == "keep"


def test_doctor_reports_typing_even_when_the_endpoint_is_unconfigured(capsys, monkeypatch):
    from jarvis.config import ConfigError

    def no_config():
        raise ConfigError("nothing set")

    monkeypatch.setattr(cli, "load_config", no_config)
    assert cli.doctor() == 1
    assert "typing:" in capsys.readouterr().out
