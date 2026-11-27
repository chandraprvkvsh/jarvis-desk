"""A spoken "new line" in a terminal must never reach a Return key press.

Driven through the real hands-free flow (HandsFree -> DictationSession -> perform -> QuartzTyper) with a fake Quartz
that records every posted key event. Two layers keep Return out of a terminal: DictationSession in shell mode turns
"new line" into a space (no key action at all), and QuartzTyper.press turns a Return into a space in any app that is
not on the safe list. Each layer is tested on its own, so a mutant of either one is caught."""

from __future__ import annotations

import subprocess

import pytest

from jarvis.agent import Agent
from jarvis.dictation import DictationSession, perform
from jarvis.handsfree import HandsFree
from jarvis.tools import Toolbox
from jarvis.typers import KEYCODES, TERMINALS, QuartzTyper
from jarvis.windows import Rect, Win

np = pytest.importorskip("numpy")

RETURN = KEYCODES["return"]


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


class Log:
    def record(self, *a, **k):
        pass


class Clock:
    t = 100.0

    def __call__(self):
        return self.t


class Backend:
    """Accessibility windows: one Terminal window titled for codex (the "type into the codex terminal" path)."""

    def __init__(self):
        self.front = "com.apple.Terminal"

    def trusted(self):
        return True

    def screens(self):
        return [Rect(0, 0, 1600, 1000)]

    def windows(self, bundles, name):
        return [Win("Terminal", "com.apple.Terminal", "codex - review", Rect(0, 40, 500, 400), handle=506)]

    def move(self, w, rect):
        return True

    def focus(self, w):
        return True

    def front_bundle(self):
        return self.front


class CodexTab:
    """The sessions probe: codex runs in the one Terminal tab (ttys005), so "type into the codex terminal" finds it."""

    def sessions(self, until=None):
        from jarvis.sessions import Probe, Session

        return Probe([Session("Terminal", "com.apple.Terminal", 506, "506:ttys005", 1, "ttys005", "codex")], [])

    def select(self, s):
        return "ok"

    def front_tty(self, bundle):
        return "ttys005"

    def front_shell(self, bundle):
        from jarvis.sessions import FrontShell

        return FrontShell("ttys005", 700, "codex")


def returns(q):
    return [e for e in q.posted if e["code"] == RETURN and e["text"] is None]


def typed(q):
    return "".join(e["text"] for e in q.posted if e["down"] and e["text"])


def flow(*texts, app="com.apple.Terminal"):
    q = FakeQuartz()
    typer = QuartzTyper(quartz=q, trusted=lambda: True, secure=lambda: False, sleep=lambda s: None,
                        frontmost=lambda: app)  # fmt: skip
    box = Toolbox(lambda a: subprocess.CompletedProcess(a, 0, "", ""), windows=Backend(), sleep=lambda s: None,
                  frontmost=lambda: app, sessions=CodexTab())  # fmt: skip
    ctl = HandsFree(STT(*texts), Agent(None, box), typer, FB(), Log(), wake="mac", frontmost=lambda: app,
                    clock=Clock())  # fmt: skip
    return ctl, q


def say(ctl, n=1):
    return [ctl.on_utterance(np.zeros(4, dtype="float32")) for _ in range(n)]


@pytest.mark.parametrize("app", sorted(TERMINALS))
def test_dictation_new_line_in_a_terminal_never_posts_return(app):
    ctl, q = flow("Mac, type.", "Fix the bug, new line. Then run tests.", "New paragraph.", "Stop typing.", app=app)
    say(ctl, 4)
    assert returns(q) == [] and "fix the bug" in typed(q).lower() and "then run tests" in typed(q).lower()


def test_type_into_the_codex_terminal_with_new_line_never_posts_return():
    ctl, q = flow("Mac, in the codex terminal, type fix the bug, new line. Then run tests.")
    out = say(ctl)[0]
    assert out.kind == "dictation_stopped" and out.detail == "once"
    assert returns(q) == [] and "fix the bug" in typed(q) and "run tests" in typed(q)


def test_type_into_terminal_two_with_new_paragraph_never_posts_return():
    ctl, q = flow("Mac, type into terminal one fix it, new paragraph. Then go.")
    say(ctl)
    assert returns(q) == [] and "fix it" in typed(q)


def test_shell_mode_dictation_emits_no_key_action_at_all():
    """The first layer, on its own: in a terminal "new line" is a space, not a key, whatever typer runs it."""
    s = DictationSession()
    s.begin(shell=True)  # noqa: S604  (a terminal prompt, not a subprocess)
    acts = s.feed("Fix the bug, new line. Then run tests.") + s.feed("New paragraph.")
    assert [a for a in acts if a.kind == "key"] == []
    assert "".join(a.text for a in acts if a.kind == "type") == "fix the bug then run tests  "


def test_shell_mode_scratch_still_removes_the_blocked_line_break():
    s = DictationSession()
    s.begin(shell=True)  # noqa: S604  (a terminal prompt, not a subprocess)
    q = FakeQuartz()
    t = QuartzTyper(quartz=q, trusted=lambda: True, secure=lambda: False, sleep=lambda s: None,
                    frontmost=lambda: "com.apple.Terminal")  # fmt: skip
    perform(s.feed("first, new line. second"), t)
    perform(s.feed("scratch that."), t)  # removes "second" (with its joining space? no: after a break, no space)
    perform(s.feed("scratch that."), t)  # removes the space that stands for the line break
    deletes = [e for e in q.posted if e["down"] and e["code"] == KEYCODES["delete"]]
    assert typed(q) == "first second" and len(deletes) == len("second") + 1 and returns(q) == []


def test_outside_a_terminal_new_line_is_still_a_return_key_in_a_safe_app():
    ctl, q = flow("Mac, type.", "Dear Sam, new line. Thanks.", app="com.apple.TextEdit")
    say(ctl, 2)
    assert len([e for e in returns(q) if e["down"]]) == 1  # unchanged behaviour where Return only breaks a line
