"""Dictation must not type into a password field, nor keep typing after focus moved to a different kind of element
(a screen-security finding). No GUI: the focus probe is injected."""

import subprocess
import sys

import pytest

np = pytest.importorskip("numpy")

from functools import partial as _partial  # noqa: E402

from jarvis.agent import Agent  # noqa: E402
from jarvis.dictation import element_kind, is_secure_role  # noqa: E402
from jarvis.feedback import ActivityLog, Feedback  # noqa: E402
from jarvis.handsfree import HandsFree  # noqa: E402

HandsFree = _partial(HandsFree, wake="computer")  # scripts say "Computer, ..."
from jarvis.tools import Toolbox  # noqa: E402
from jarvis.typers import DryTyper, QuartzTyper, focused_element_role  # noqa: E402

TEXT, SECURE, BUTTON = "AXTextField", "AXTextField/AXSecureTextField", "AXButton"


class STT:
    def __init__(self, *t):
        self.t = list(t)

    def transcribe_samples(self, _):
        return self.t.pop(0)


class Clock:
    t = 100.0

    def __call__(self):
        return self.t


def rig(tmp_path, runner, *texts, role=TEXT, typer=None, **kw):
    clock, typed, state = Clock(), [], {"role": role}
    typer = typer if typer is not None else DryTyper(out=typed.append)
    ctl = HandsFree(STT(*texts), Agent(None, Toolbox(runner)), typer, Feedback(enabled=False),
                    ActivityLog(tmp_path / "l.jsonl", clock=clock), clock=clock,
                    frontmost=lambda: "com.apple.TextEdit", focus_role=lambda: state["role"], **kw)  # fmt: skip
    return ctl, typed, clock, state


def say(ctl, n=1):
    return [ctl.on_utterance(np.zeros(4, dtype="float32")) for _ in range(n)]


def test_role_helpers():
    assert is_secure_role(SECURE) and not is_secure_role(TEXT) and not is_secure_role(None)
    assert element_kind(SECURE) == "AXTextField" and element_kind(None) is None


def test_dictation_refused_in_a_password_field(tmp_path, runner):
    ctl, typed, *_ = rig(tmp_path, runner, "Computer, type hello", role=SECURE)
    (out,) = say(ctl)
    assert out.kind == "blocked" and "password" in out.detail.lower()
    assert not ctl.session.active and typed == []


def test_dictation_in_a_text_field_still_types(tmp_path, runner):
    ctl, typed, *_ = rig(tmp_path, runner, "Computer, type hello")
    (out,) = say(ctl)
    assert out.kind == "dictation_started" and any("hello" in t.lower() for t in typed)


def test_unavailable_focus_api_allows_as_before(tmp_path, runner):
    ctl, typed, *_ = rig(tmp_path, runner, "Computer, type hello", "more words", role=None)
    out = say(ctl, 2)
    assert out[0].kind == "dictation_started" and out[1].kind == "typed"


def test_raising_focus_probe_is_treated_as_unknown(tmp_path, runner):
    ctl, typed, *_ = rig(tmp_path, runner, "Computer, type hello")

    def boom():
        raise RuntimeError("AX gone")

    ctl.focus_role = boom
    assert say(ctl)[0].kind == "dictation_started"


def test_focus_moving_to_a_button_ends_dictation_before_typing(tmp_path, runner):
    ctl, typed, clock, state = rig(tmp_path, runner, "Computer, type.", "first", "second")
    out = say(ctl, 2)
    assert out[1].kind == "typed"
    n = len(typed)
    state["role"] = BUTTON  # a page script stole focus, or the click did nothing
    (out,) = say(ctl)
    assert out.kind == "dictation_stopped" and out.detail == "focus_changed"
    assert len(typed) == n and not ctl.session.active


def test_tick_ends_dictation_when_focus_moves(tmp_path, runner):
    ctl, _, clock, state = rig(tmp_path, runner, "Computer, type.")
    say(ctl)
    state["role"] = BUTTON
    clock.t += 2.0
    out = ctl.tick()
    assert out is not None and out.detail == "focus_changed" and not ctl.session.active


def test_subrole_change_alone_is_not_a_move(tmp_path, runner):
    ctl, typed, clock, state = rig(tmp_path, runner, "Computer, type.", "first", role="AXTextField/AXSearchField")
    state["role"] = "AXTextField"
    assert say(ctl, 2)[1].kind == "typed"


def test_password_field_appearing_mid_dictation_blocks(tmp_path, runner):
    ctl, typed, clock, state = rig(tmp_path, runner, "Computer, type.", "secret")
    say(ctl)
    state["role"] = SECURE
    out = ctl.on_utterance(np.zeros(4, dtype="float32"))
    assert out.kind == "blocked" and "password" in out.detail.lower()
    assert typed == [] and not ctl.session.active


def test_default_probe_comes_from_the_typer(tmp_path, runner):
    class T(DryTyper):
        def focused_element_role(self):
            return SECURE

    ctl, *_ = rig(tmp_path, runner, "Computer, type hello", typer=T())
    ctl.focus_role = T().focused_element_role  # what the constructor picks when focus_role is not given
    assert say(ctl)[0].kind == "blocked"

    plain = HandsFree(STT(), Agent(None, Toolbox(runner)), T(), Feedback(enabled=False),
                      ActivityLog(tmp_path / "x.jsonl"))  # fmt: skip
    assert plain.focus_role() == SECURE
    assert HandsFree(STT(), Agent(None, Toolbox(runner)), DryTyper(), Feedback(enabled=False),
                     ActivityLog(tmp_path / "y.jsonl")).focus_role() is None  # fmt: skip


def test_quartz_typer_method_delegates_and_never_raises(monkeypatch):
    monkeypatch.setitem(sys.modules, "ApplicationServices", None)  # import fails -> None, no exception
    assert focused_element_role() is None
    assert QuartzTyper(quartz=object()).focused_element_role() is None


def test_ax_failures_and_roles_with_a_fake_module(monkeypatch):
    class AS:
        def __init__(self, focused, role, sub):
            self.vals = {"AXFocusedUIElement": focused, "AXRole": role, "AXSubrole": sub}

        def AXUIElementCreateSystemWide(self):
            return "sys"

        def AXUIElementCopyAttributeValue(self, el, attr, _):
            v = self.vals[attr]
            return (0, v) if v is not None else (-25212, None)

    for fake, want in [
        (AS(object(), "AXTextField", "AXSecureTextField"), SECURE),
        (AS(object(), "AXButton", None), BUTTON),
        (AS(None, "AXButton", None), None),
        (AS(object(), None, None), None),
    ]:
        monkeypatch.setitem(sys.modules, "ApplicationServices", fake)
        assert focused_element_role() == want


def test_importing_typers_does_not_import_pyobjc():
    code = (
        "import sys, jarvis.typers, jarvis.handsfree; "
        "print('ApplicationServices' in sys.modules or 'Quartz' in sys.modules)"
    )
    r = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True, check=True)
    assert r.stdout.strip() == "False"
