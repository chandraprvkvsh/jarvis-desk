# ruff: noqa: E501
"""Keys for the program in a terminal (Claude Code, codex): Ctrl-C and Escape always, Return and 1-9 only after the
user opted in, Terminal.app and iTerm2 only, never from the model, never without the wake word. No real key events."""

from __future__ import annotations

import json
import os
import subprocess

import pytest

from jarvis.router import route, route_all
from jarvis.screen import keys
from jarvis.screen.keys import (
    TERMINAL_KEYS_OPTIONAL,
    load_terminal_keys,
    save_terminal_keys,
    terminal_chord,
    terminal_key_allowed,
    terminal_keys_cli,
)
from jarvis.tools import Toolbox

TERM = ("Terminal", "com.apple.Terminal")
ITERM = ("iTerm2", "com.googlecode.iterm2")
GHOSTTY = ("Ghostty", "com.mitchellh.ghostty")
CHROME = ("Google Chrome", "com.google.Chrome")


@pytest.fixture(autouse=True)
def _no_env(monkeypatch):
    for k in ("JARVIS_SCREEN_APPS", "JARVIS_SCREEN_DENY"):
        monkeypatch.delenv(k, raising=False)


class Typer:
    def __init__(self, role="AXTextArea"):
        self.role = role

    def ready(self):
        return None

    def focused_element_role(self):
        return self.role


class Rig:
    def __init__(self, front=TERM, role="AXTextArea"):
        self.sent, self.front, self.secure, self.trusted, self.now = [], front, False, True, 0.0
        self.clicked = []
        self.typer = Typer(role)
        self.tb = Toolbox(lambda argv: subprocess.CompletedProcess(argv, 0, "", ""), key_sender=self.sent.append,
                          front_app=lambda: self.front, frontmost=lambda: self.front[1], secure=lambda: self.secure,
                          trusted=lambda: self.trusted, clock=lambda: self.now, typer=self.typer)  # fmt: skip
        self.tb.click = lambda target: (self.clicked.append(target), keys_ok())[1]

    def specs(self):
        return [c.spec for c in self.sent]


def keys_ok():
    from jarvis.tools import ToolResult

    return ToolResult(True, "clicked")


def allow(*names):
    save_terminal_keys(set(names))


# --- grammar ----------------------------------------------------------------------------------------------------
@pytest.mark.parametrize("said", ["interrupt", "Interrupt.", "interrupt claude", "cancel that", "stop it", "stop claude",
                                  "stop codex", "cancel the command", "stop the running command", "control c", "send control c"])
def test_interrupt_phrases_are_ctrl_c(said):
    r = route(said, sites={}, apps={})
    assert (r.tool, r.args) == ("terminal_key", {"key": "ctrl+c"}), said


@pytest.mark.parametrize("said", ["stop it I said", "cancel that meeting", "interrupt the speaker please now ok",
                                  "stop", "cancel", "stop listening"])
def test_ordinary_speech_is_not_an_interrupt(said):
    r = route_all(said)
    assert not r or r[0].tool != "terminal_key", said


def test_escape_enter_digits_and_yes():
    assert route("escape", sites={}, apps={}).args == {"chord": "escape"}
    assert route("press escape", sites={}, apps={}).args == {"chord": "escape"}
    assert route("hit enter", sites={}, apps={}).args == {"chord": "return"}
    assert route("press enter", sites={}, apps={}).args == {"chord": "return"}
    r = route("press two", sites={}, apps={})
    assert (r.tool, r.args) == ("terminal_key", {"key": "2", "or_click": "two"})
    assert route("press 3", sites={}, apps={}).args == {"key": "3", "or_click": "3"}
    assert route("yes", sites={}, apps={}).args == {"key": "1"}


def test_the_model_never_sees_the_terminal_tools():
    names = {s["function"]["name"] for s in Toolbox().schemas()}
    assert not {"terminal_key", "press_keys", "new_terminal_window", "list_my_commands"} & names


# --- defaults: ctrl+c and escape only ----------------------------------------------------------------------------
@pytest.mark.parametrize("front", [TERM, ITERM])
def test_ctrl_c_and_escape_work_in_terminal_and_iterm(front):
    rig = Rig(front)
    assert rig.tb.terminal_key("ctrl+c").ok
    assert rig.tb.press_keys("escape").ok
    assert rig.tb.press_keys("ctrl+c").ok
    assert rig.specs() == ["ctrl+c", "escape", "ctrl+c"]


@pytest.mark.parametrize("front", [TERM, ITERM])
@pytest.mark.parametrize("key", ["return", "1", "2", "9"])
def test_return_and_digits_are_off_by_default_and_say_how_to_turn_them_on(front, key):
    rig = Rig(front)
    res = rig.tb.terminal_key(key)
    assert not res.ok and rig.sent == []
    assert "jarvis terminal-keys allow" in res.text and "jarvis terminal-keys allow" in res.spoken
    assert res.spoken.startswith("Answer keys are off.")


@pytest.mark.parametrize("spec", ["tab", "ctrl+d", "ctrl+z", "ctrl+j", "ctrl+m", "cmd+v", "opt+x", "shift+return",
                                  "space", "delete", "up arrow"])
def test_the_rest_stays_denied_even_with_everything_opted_in(spec):
    allow(*TERMINAL_KEYS_OPTIONAL)
    rig = Rig(TERM)
    res = rig.tb.press_keys(spec)
    assert not res.ok and rig.sent == []
    assert "only press control c, escape" in res.text and res.spoken == "Not in a terminal. Say control c, escape, or next tab."


def test_other_terminals_and_other_apps_get_no_terminal_keys():
    rig = Rig(GHOSTTY)
    res = rig.tb.terminal_key("ctrl+c")
    assert not res.ok and rig.sent == [] and "Terminal and iTerm2" in res.text
    assert not rig.tb.press_keys("ctrl+c").ok and rig.sent == []
    rig = Rig(CHROME)
    res = rig.tb.terminal_key("ctrl+c")
    assert not res.ok and rig.sent == [] and "front app" in res.text


def test_press_one_outside_a_terminal_is_still_the_click_it_was():
    rig = Rig(CHROME)
    assert rig.tb.terminal_key("1", or_click="one").ok and rig.clicked == ["one"] and rig.sent == []
    rig = Rig(TERM)
    allow("1")
    assert rig.tb.terminal_key("1", or_click="one").ok and rig.clicked == [] and rig.specs() == ["1"]


# --- opt-in --------------------------------------------------------------------------------------------------------
def test_opted_in_keys_work_only_in_terminal_and_iterm():
    allow("return", "1", "2")
    for front in (TERM, ITERM):
        rig = Rig(front)
        assert rig.tb.terminal_key("return").ok and rig.tb.terminal_key("2").ok and rig.tb.press_keys("return").ok
        assert not rig.tb.terminal_key("3").ok
        assert rig.specs() == ["return", "2", "return"]
    rig = Rig(GHOSTTY)
    assert not rig.tb.terminal_key("return").ok and rig.sent == []


def test_secure_input_accessibility_and_the_key_cap_still_apply():
    allow("return")
    rig = Rig(TERM)
    rig.secure = True
    assert not rig.tb.terminal_key("ctrl+c").ok and rig.sent == []
    rig.secure, rig.trusted = False, False
    assert not rig.tb.terminal_key("return").ok and rig.sent == []
    rig.trusted = True
    from jarvis.tools import KEYS_PER_MIN

    for _ in range(KEYS_PER_MIN):
        assert rig.tb.terminal_key("ctrl+c").ok
    assert not rig.tb.terminal_key("ctrl+c").ok and len(rig.sent) == KEYS_PER_MIN


@pytest.mark.parametrize("role", ["AXSheet", "AXButton", "AXTextField/AXSecureTextField"])
def test_return_or_a_digit_is_not_pressed_into_a_dialog(role):
    allow("return", "1")
    rig = Rig(TERM, role=role)
    assert not rig.tb.terminal_key("return").ok and not rig.tb.terminal_key("1").ok and rig.sent == []
    assert rig.tb.terminal_key("escape").ok  # escape closes such a dialog: allowed


def test_the_app_changing_before_the_press_presses_nothing():
    rig = Rig(TERM)
    calls = iter([TERM, CHROME])
    rig.tb._front_app = lambda: next(calls)
    assert not rig.tb.terminal_key("ctrl+c").ok and rig.sent == []


def test_dry_run_presses_nothing():
    tb = Toolbox(lambda a: None, dry_run=True, key_sender=lambda c: pytest.fail("sent"))
    assert tb.terminal_key("ctrl+c").ok and "[dry-run]" in tb.terminal_key("return").text


# --- the file -----------------------------------------------------------------------------------------------------
def test_save_and_load_round_trip_owner_only(tmp_path):
    p = tmp_path / "d" / "tk.json"
    save_terminal_keys({"return", "3"}, p)
    assert load_terminal_keys(p) == {"return", "3"}
    assert oct(p.stat().st_mode & 0o777) == "0o600" and json.loads(p.read_text()) == {"allow": ["return", "3"]}
    assert not [x for x in p.parent.iterdir() if x.name != "tk.json"]  # no temp file left behind


def test_the_file_is_ignored_on_any_doubt(tmp_path):
    p = tmp_path / "tk.json"
    p.write_text(json.dumps({"allow": ["return", "tab", "ctrl+d", 5, "one"]}))
    os.chmod(p, 0o600)
    assert load_terminal_keys(p) == {"return", "1"}  # names that can never be allowed are skipped
    os.chmod(p, 0o666)  # noqa: S103  the test is that such a file is ignored
    assert load_terminal_keys(p) == frozenset()  # writable by others
    os.chmod(p, 0o600)
    p.write_text("{not json")
    assert load_terminal_keys(p) == frozenset()
    p.write_text(json.dumps({"allow": "return"}))
    assert load_terminal_keys(p) == frozenset()
    p.write_text(json.dumps({"allow": ["return"], "x": "y" * 5000}))
    assert load_terminal_keys(p) == frozenset()  # oversized
    link = tmp_path / "link.json"
    good = tmp_path / "good.json"
    save_terminal_keys({"return"}, good)
    link.symlink_to(good)
    assert load_terminal_keys(link) == frozenset()
    with pytest.raises(ValueError):
        save_terminal_keys({"return"}, link)
    with pytest.raises(ValueError):
        save_terminal_keys({"tab"}, good)


def test_terminal_key_allowed_is_exact():
    assert terminal_key_allowed(terminal_chord("ctrl+c"), "com.apple.Terminal", frozenset())
    assert not terminal_key_allowed(terminal_chord("return"), "com.apple.Terminal", frozenset())
    assert terminal_key_allowed(terminal_chord("return"), "com.googlecode.iterm2", frozenset({"return"}))
    assert not terminal_key_allowed(terminal_chord("ctrl+c"), "com.mitchellh.ghostty", frozenset())
    assert terminal_chord("tab") is None and terminal_chord("ctrl+d") is None
    assert terminal_chord("7").keycode == keys.KEYCODES["7"] and terminal_chord("7").mods == ()


def test_cli(tmp_path, capsys):
    p = tmp_path / "tk.json"
    assert terminal_keys_cli([], p) == 0 and "nothing else" in capsys.readouterr().out
    assert terminal_keys_cli(["allow", "return,1,", "two"], p) == 0
    out = capsys.readouterr().out
    assert "return, 1, 2" in out and "trade-off" in out
    assert load_terminal_keys(p) == {"return", "1", "2"}
    assert terminal_keys_cli(["allow", "tab"], p) == 1 and load_terminal_keys(p) == {"return", "1", "2"}
    assert terminal_keys_cli(["deny", "1"], p) == 0 and load_terminal_keys(p) == {"return", "2"}
    assert terminal_keys_cli(["reset"], p) == 0 and load_terminal_keys(p) == frozenset()
    assert terminal_keys_cli(["bogus"], p) == 2


@pytest.mark.parametrize("verb", ["allow", "deny"])
@pytest.mark.parametrize("said", [["control c"], ["control", "c"], ["ctrl+c"], ["escape"]])
def test_cli_always_on_keys_are_one_phrase_and_worded_for_the_verb(tmp_path, capsys, verb, said):
    p = tmp_path / "tk.json"
    terminal_keys_cli(["allow", "return"], p)
    capsys.readouterr()
    assert terminal_keys_cli([verb, *said], p) == 1 and load_terminal_keys(p) == {"return"}  # nothing changed
    out = capsys.readouterr().out
    phrase = " ".join(said)
    assert f"{phrase} is always on" in out and f"cannot be {'allowed' if verb == 'allow' else 'denied'}" in out
    assert "control, c" not in out and "can never be allowed" not in out


def test_cli_deny_of_a_non_key_names_the_verb_and_keeps_the_file(tmp_path, capsys):
    p = tmp_path / "tk.json"
    terminal_keys_cli(["allow", "return,1"], p)
    capsys.readouterr()
    assert terminal_keys_cli(["deny", "tab, control c"], p) == 1 and load_terminal_keys(p) == {"return", "1"}
    out = capsys.readouterr().out
    assert "tab is not a terminal key you can deny" in out and "control c is always on" in out
    assert terminal_keys_cli(["deny", "return 1"], p) == 0 and load_terminal_keys(p) == frozenset()  # words split


def test_cli_entry_point_dispatches(monkeypatch, capsys):
    from jarvis import cli

    assert cli.main(["terminal-keys", "list"]) == 0 and "control c, escape" in capsys.readouterr().out


# --- further cases ---
def test_a_terminal_key_stands_alone_in_its_sentence():
    for said in ("yes. yes. yes.", "hit enter, hit enter", "next terminal, yes", "yes, then next terminal",
                 "interrupt, interrupt"):  # fmt: skip
        assert route_all(said) is None, said
    assert [r.tool for r in route_all("interrupt")] == ["terminal_key"]


@pytest.mark.parametrize("said", ["yes", "cancel that", "stop it", "interrupt"])
def test_a_waiting_question_is_never_answered_by_a_key_in_the_terminal(said):
    from jarvis.agent import Agent

    rig = Rig(front=TERM)
    allow("1")
    agent = Agent(None, rig.tb)
    rig.tb.press_keys("cmd+w")  # asks for a confirm code: a key question is now open
    assert rig.tb.has_pending
    out = agent.handle(said)
    assert not out.acted and rig.specs() == [], (said, rig.specs())
    assert not rig.tb.has_pending


def test_the_open_window_refuses_an_ambient_terminal_key_after_a_step_that_changes_the_front_app(tmp_path, monkeypatch):
    from jarvis import custom

    monkeypatch.setattr(custom, "COMMANDS_FILE", tmp_path / "c.json")
    (tmp_path / "c.json").write_text(json.dumps({"close popup": {"keys": "escape", "ambient": True}}))
    pytest.importorskip("numpy")
    from jarvis.agent import Agent
    from jarvis.feedback import ActivityLog, Feedback
    from jarvis.handsfree import HandsFree
    from jarvis.typers import DryTyper

    rig = Rig(front=CHROME)
    hf = HandsFree(None, Agent(None, rig.tb), DryTyper(out=lambda s: None), Feedback(enabled=False),
                   ActivityLog(tmp_path / "l.jsonl"), wake="mac", frontmost=lambda: CHROME[1], session_s=600.0)  # fmt: skip
    assert hf._window_accepts("close popup")  # alone, in a browser: your shortcut, as before
    assert not hf._window_accepts("next terminal, close popup")  # an earlier step may bring a terminal to the front
    assert not hf._window_accepts("desktop two, close popup")


def test_a_terminal_other_than_terminal_and_iterm2_is_refused_with_the_macos_wording():
    r = Rig(front=GHOSTTY)
    res = r.tb.press_keys("escape")
    assert not res.ok and r.sent == []
    assert res.text == "I only press keys in Terminal and iTerm2, not in Ghostty."
    assert res.spoken == "I only press keys in Terminal and iTerm2."
