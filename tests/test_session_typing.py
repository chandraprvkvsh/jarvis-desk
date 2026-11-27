# ruff: noqa: E501
""""mac, type into the codex terminal <text>": the tab is found by the program running in it (sessions.py), never by a
window title while the terminals can be read, and right before dictation starts the front tab must still run that
program on the tty that was focused. Only when the terminals cannot be read is the title used, and said so.

Fakes only (the Mac / box of test_sessions): nothing moves, types or runs on the real Mac."""

import pytest
from test_sessions import CLAUDE, CODEX, G1, G2, ITERM, PYTHON, SELECT_SCRIPTS, SHELL, TERMINAL, Mac, box

from jarvis.agent import Agent
from jarvis.handsfree import HandsFree
from jarvis.sessions import FrontShell

np = pytest.importorskip("numpy")


class STT:
    def __init__(self, *t):
        self.t = list(t)

    def transcribe_samples(self, _):
        return self.t.pop(0)


class FB:
    def __init__(self):
        self.cues, self.said = [], []

    def cue(self, n):
        self.cues.append(n)

    def say(self, t):
        self.said.append(t)

    def say_failed(self, t):
        self.said.append(t)


class Typer:
    def __init__(self):
        self.typed = []

    def ready(self):
        return None

    def type_text(self, t):
        self.typed.append(t)

    def press_return(self):
        self.typed.append("\n")

    def focused_element_role(self):
        return None


class Log:
    def __init__(self):
        self.rows = []

    def record(self, *a, **k):
        self.rows.append((a, k))


class Clock:
    t = 100.0

    def __call__(self):
        return self.t


def hands(mac, tb, *texts):
    fb, typer = FB(), Typer()
    ctl = HandsFree(STT(*texts), Agent(None, tb), typer, fb, Log(), wake="mac", frontmost=lambda: mac.front, clock=Clock())
    return ctl, fb, typer


def say(ctl):
    return ctl.on_utterance(np.zeros(4, dtype="float32"))


def two_apps(**kw):
    """A shell tab in front in Terminal, codex in one iTerm2 window, claude in another."""
    return Mac(terminal={506: ["ttys003"]}, iterm={207: [(G1, "ttys005")], 242: [(G2, "ttys006")]},
               fg={"ttys003": SHELL, "ttys005": CLAUDE, "ttys006": CODEX}, front=TERMINAL, **kw)


@pytest.mark.parametrize("said, wid, tty", [
    ("Mac, type into the codex terminal yes", 242, "ttys006"),
    ("Mac, type into the claude terminal yes", 207, "ttys005"),
    ("Mac, type into the claude code terminal yes", 207, "ttys005"),
    ("Mac, in the codex terminal, type yes", 242, "ttys006"),
])
def test_the_session_is_found_by_its_program_then_the_text_is_typed_once(said, wid, tty):
    mac = two_apps()
    tb, wins, _ = box(mac)
    ctl, fb, typer = hands(mac, tb, said)
    out = say(ctl)
    assert wins.focused == [wid] and mac.front == ITERM and mac.tty_of_front(ITERM) == tty
    assert typer.typed == ["yes"] and (out.kind, out.detail) == ("dictation_stopped", "once"), out
    assert not ctl.session.active and "\n" not in typer.typed
    assert not any("title" in s for s in fb.said)


def test_a_title_saying_codex_never_counts_while_the_terminals_can_be_read():
    mac = Mac(terminal={506: ["ttys003"]}, fg={"ttys003": PYTHON})  # every window's title in the fake says "claude codex"
    tb, wins, _ = box(mac)
    ctl, fb, typer = hands(mac, tb, "Mac, type into the codex terminal yes")
    out = say(ctl)
    assert typer.typed == [] and wins.focused == [] and fb.cues == ["error"]
    assert "No Codex terminal found. Say list terminals." in fb.said, fb.said
    assert out.kind == "command"


def test_the_front_one_is_used_when_several_run_that_program():
    mac = Mac(terminal={}, iterm={207: [(G1, "ttys005")], 242: [(G2, "ttys006")]},
              fg={"ttys005": CLAUDE, "ttys006": CLAUDE}, front=ITERM)
    mac.front_win[ITERM] = 242
    tb, wins, _ = box(mac)
    ctl, fb, typer = hands(mac, tb, "Mac, type into the claude terminal yes")
    say(ctl)
    assert typer.typed == ["yes"] and mac.tty_of_front(ITERM) == "ttys006" and set(wins.focused) <= {242}


def test_several_and_none_in_front_types_nothing_and_moves_nothing():
    mac = Mac(terminal={506: ["ttys003"]}, iterm={207: [(G1, "ttys005")], 242: [(G2, "ttys006")]},
              fg={"ttys003": SHELL, "ttys005": CLAUDE, "ttys006": CLAUDE}, front=TERMINAL)
    tb, wins, _ = box(mac)
    ctl, fb, typer = hands(mac, tb, "Mac, type into the claude terminal yes")
    say(ctl)
    assert typer.typed == [] and wins.focused == [] and mac.front == TERMINAL
    assert "There are 2 Claude terminals. Say next claude first." in fb.said, fb.said
    assert not [c for c in mac.calls if c[0] == "osascript" and c[2] in SELECT_SCRIPTS.values()]


def test_the_front_tab_changing_program_after_the_focus_types_nothing():
    mac = two_apps()

    def runner(argv):  # the select works, then the tab's foreground is a shell again (codex quit meanwhile)
        out = mac(argv)
        if argv[0] == "osascript" and argv[2] == SELECT_SCRIPTS[ITERM]:
            mac.fg["ttys006"] = SHELL
        return out

    tb, wins, _ = box(mac, runner=runner)
    ctl, fb, typer = hands(mac, tb, "Mac, type into the codex terminal yes")
    say(ctl)
    assert wins.focused == [242] and typer.typed == [] and fb.cues == ["error"]
    assert "The front terminal is not that Codex session, so I typed nothing." in fb.said, fb.said


def test_a_different_tty_in_front_after_the_focus_types_nothing(monkeypatch):
    mac = two_apps()
    tb, wins, _ = box(mac)
    monkeypatch.setattr(tb, "front_session", lambda: FrontShell("ttys009", 900, "codex"))
    ctl, fb, typer = hands(mac, tb, "Mac, type into the codex terminal yes")
    say(ctl)
    assert typer.typed == [] and "The front terminal is not that Codex session, so I typed nothing." in fb.said


def test_another_app_in_front_after_the_focus_types_nothing(monkeypatch):
    mac = two_apps()
    tb, wins, _ = box(mac)
    monkeypatch.setattr(tb, "front_session", lambda: FrontShell("ttys006", 700, "codex"))  # the tty and kind agree
    fb, typer = FB(), Typer()
    ctl = HandsFree(STT("Mac, type into the codex terminal yes"), Agent(None, tb), typer, fb, Log(), wake="mac",
                    frontmost=lambda: TERMINAL, clock=Clock())  # but the listener sees Terminal in front, not iTerm2
    say(ctl)
    assert typer.typed == [] and "The front terminal is not that Codex session, so I typed nothing." in fb.said


def test_an_unreadable_front_tab_after_the_focus_types_nothing(monkeypatch):
    mac = two_apps()
    tb, wins, _ = box(mac)
    monkeypatch.setattr(tb, "front_session", lambda: None)
    ctl, fb, typer = hands(mac, tb, "Mac, type into the codex terminal yes")
    say(ctl)
    assert typer.typed == [] and fb.cues == ["error"]


def test_when_the_terminals_cannot_be_read_the_title_is_used_and_said():
    mac = Mac(terminal={506: ["ttys003"]})
    mac.fail[("list", TERMINAL)] = "timeout"
    mac.fail[("list", ITERM)] = "timeout"
    tb, wins, _ = box(mac)
    ctl, fb, typer = hands(mac, tb, "Mac, type into the codex terminal yes")
    say(ctl)
    assert wins.focused == [506] and typer.typed == ["yes"]
    assert "I matched by title." in fb.said, fb.said


def test_a_denied_probe_whose_title_match_fails_types_nothing():
    mac = Mac(terminal={506: ["ttys003"], 507: ["ttys004"]})  # two windows whose titles both say codex: ambiguous
    mac.fail[("list", TERMINAL)] = "denied"
    mac.fail[("list", ITERM)] = "denied"
    tb, wins, _ = box(mac)
    ctl, fb, typer = hands(mac, tb, "Mac, type into the codex terminal yes")
    say(ctl)
    assert typer.typed == [] and wins.focused == [] and fb.cues == ["error"]


def test_a_permission_prompt_alert_does_not_block_typing_you_chose_to_answer_there():
    class Board:
        def permission_pending(self, kind, tty):
            return True

    mac = two_apps()
    tb, wins, _ = box(mac)
    tb.alerts = Board()
    ctl, fb, typer = hands(mac, tb, "Mac, type into the codex terminal yes")
    say(ctl)
    assert typer.typed == ["yes"]  # you are answering there on purpose (README: Tabs and panes)


def test_other_titles_still_use_the_title_match():
    mac = Mac(terminal={506: ["ttys003"]}, fg={"ttys003": SHELL})
    tb, wins, _ = box(mac)
    ctl, fb, typer = hands(mac, tb, "Mac, type into the claude codex terminal yes")
    say(ctl)
    assert wins.focused == [506] and typer.typed == ["yes"]
    assert not any("title" in s for s in fb.said)


# --- focus_session(kind, "here"): the tab in front if it runs that program, else the only one --------------------------
def test_here_keeps_the_front_session_where_next_moves_on():
    mac = Mac(terminal={}, iterm={207: [(G1, "ttys005")], 242: [(G2, "ttys006")]},
              fg={"ttys005": CLAUDE, "ttys006": CLAUDE}, front=ITERM)
    mac.front_win[ITERM] = 242
    tb, wins, _ = box(mac)
    r = tb.focus_session("claude", "here")
    assert r.ok and tb.focused_session.tty == "ttys006" and not tb.focused_by_title
    r = tb.focus_session("claude", "next")
    assert r.ok and tb.focused_session.tty == "ttys005"


def test_here_with_several_and_none_in_front_is_refused():
    mac = Mac(terminal={506: ["ttys003"]}, iterm={207: [(G1, "ttys005")], 242: [(G2, "ttys006")]},
              fg={"ttys003": SHELL, "ttys005": CLAUDE, "ttys006": CLAUDE}, front=TERMINAL)
    tb, wins, _ = box(mac)
    r = tb.focus_session("claude", "here")
    assert not r.ok and r.spoken == "There are 2 Claude terminals. Say next claude first." and wins.focused == []
    assert tb.focused_session is None


def test_a_failed_or_title_focus_leaves_no_focused_session():
    mac = Mac(terminal={506: ["ttys003"]})
    mac.fail[("list", TERMINAL)] = "timeout"
    mac.fail[("list", ITERM)] = "timeout"
    tb, wins, _ = box(mac)
    r = tb.focus_session("codex", "here")
    assert r.ok and tb.focused_session is None and tb.focused_by_title
    mac.fail.clear()
    mac.fg = {"ttys003": SHELL}
    assert not tb.focus_session("codex", "here").ok and tb.focused_session is None and not tb.focused_by_title


def test_front_session_reads_the_front_tab():
    mac = two_apps()
    tb, _, _ = box(mac)
    assert tb.front_session() == FrontShell("ttys003", 500, "shell")
    mac.front = "com.apple.TextEdit"
    assert tb.front_session() is None


@pytest.mark.parametrize("said", ["type into the codex terminal yes", "in the codex terminal, type yes"])
def test_the_open_window_never_types_into_a_session_without_the_wake_word(said):
    mac = two_apps()
    tb, wins, _ = box(mac)
    fb, typer = FB(), Typer()
    ctl = HandsFree(STT("Mac, list terminals", said), Agent(None, tb), typer, fb, Log(), wake="mac",
                    frontmost=lambda: mac.front, clock=Clock(), session_s=600.0)  # fmt: skip
    say(ctl)
    out = say(ctl)
    assert out.kind == "ignored" and typer.typed == [] and wins.focused == []


# --- review: a title is only trusted for an app whose tabs could not be read --------------------------------
def test_a_readable_terminal_is_never_picked_by_title_when_only_iterm_is_unreadable():
    mac = Mac(terminal={506: ["ttys003"]}, fg={"ttys003": SHELL})  # Terminal read fine: its one tab runs a shell
    mac.fail[("list", ITERM)] = "denied"
    tb, wins, _ = box(mac)
    ctl, fb, typer = hands(mac, tb, "Mac, type into the codex terminal rm -rf build")
    say(ctl)
    assert typer.typed == [] and wins.focused == [] and fb.cues == ["error"], (typer.typed, fb.said)
    assert "I matched by title." not in fb.said


def test_an_unreadable_iterm_window_may_be_matched_by_title_and_said():
    mac = Mac(terminal={506: ["ttys003"]}, iterm={207: [(G1, "ttys005")]}, fg={"ttys003": SHELL, "ttys005": CODEX})
    mac.fail[("list", ITERM)] = "denied"
    tb, wins, _ = box(mac)
    ctl, fb, typer = hands(mac, tb, "Mac, type into the codex terminal yes")
    say(ctl)
    assert wins.focused == [207] and mac.front == ITERM and typer.typed == ["yes"]
    assert "I matched by title." in fb.said


def test_after_a_title_match_a_readable_app_in_front_types_nothing():
    mac = Mac(terminal={506: ["ttys003"]}, iterm={207: [(G1, "ttys005")]}, fg={"ttys003": SHELL, "ttys005": CODEX})
    mac.fail[("list", ITERM)] = "denied"
    tb, wins, _ = box(mac)
    fb, typer = FB(), Typer()
    ctl = HandsFree(STT("Mac, type into the codex terminal yes"), Agent(None, tb), typer, fb, Log(), wake="mac",
                    frontmost=lambda: TERMINAL, clock=Clock())  # the listener sees Terminal (read fine) in front
    say(ctl)
    assert wins.focused == [207] and typer.typed == [] and fb.cues == ["error"]


def test_switching_by_title_also_skips_the_readable_app():
    mac = Mac(terminal={506: ["ttys003"]}, fg={"ttys003": SHELL})
    mac.fail[("list", ITERM)] = "denied"
    tb, wins, _ = box(mac)
    r = tb.focus_session("codex")
    assert not r.ok and wins.focused == [] and not tb.focused_by_title


def test_when_the_processes_cannot_be_read_every_probed_app_counts_as_unread():
    from test_sessions import Spaces, Wins

    from jarvis.desktops import Desktops
    from jarvis.sessions import Probe, ProbeError
    from jarvis.tools import Toolbox

    class NoPs:
        def sessions(self, until=None):
            return Probe([], [ProbeError("", "timeout", "no time left to read the processes", "Say it again.")])

    mac = Mac(terminal={506: ["ttys003"]})
    spaces = Spaces()
    wins = Wins(mac, spaces)
    tb = Toolbox(mac, windows=wins, desktops=Desktops(spaces, sleep=lambda s: None), sleep=lambda s: None,
                 trusted=lambda: True, frontmost=lambda: mac.front, clock=lambda: 0.0, sessions=NoPs())  # fmt: skip
    r = tb.focus_session("codex", "here")
    assert r.ok and wins.focused == [506] and tb.focused_by_title and TERMINAL in tb.title_bundles


@pytest.mark.parametrize("said", ["Mac, type into the codex terminal yes mac close all tabs",
                                  "Mac, in the codex terminal, type Mac, quit everything"])
def test_the_wake_word_inside_the_typed_text_types_nothing(said):
    mac = two_apps()
    tb, wins, _ = box(mac)
    ctl, fb, typer = hands(mac, tb, said)
    say(ctl)
    assert typer.typed == [] and wins.focused == [] and fb.cues == ["error"]
    assert "One command at a time, so I typed nothing." in fb.said, fb.said


def test_a_word_that_only_contains_the_wake_word_is_still_typed():
    mac = two_apps()
    tb, wins, _ = box(mac)
    ctl, fb, typer = hands(mac, tb, "Mac, type into the codex terminal use the macro")
    say(ctl)
    assert typer.typed == ["use the macro"]
