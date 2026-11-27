# ruff: noqa: E501
"""Tabs and panes by voice, inside terminals too: the grammar, the per-app allow-list of navigation chords, the
router-only tab_nav tool and the open window. No real key events: the Toolbox gets a fake sender and a fake front app."""

from __future__ import annotations

import subprocess

import pytest

from jarvis.agent import Agent
from jarvis.handsfree import split_wake
from jarvis.router import normalize, route, route_all
from jarvis.screen import keys
from jarvis.screen.keys import TERMINAL_NAV, assess, nav_allowed, parse_chord
from jarvis.terminals import ACTIONS, AMBIENT_ACTIONS, parse_tab_command
from jarvis.tools import KEYS_PER_MIN, Toolbox
from jarvis.typers import CHAT_APPS

TERM = ("Terminal", "com.apple.Terminal")
ITERM = ("iTerm2", "com.googlecode.iterm2")
CHROME = ("Google Chrome", "com.google.Chrome")
OTHER_TERMINALS = [("Ghostty", "com.mitchellh.ghostty"), ("kitty", "net.kovidgoyal.kitty"), ("Alacritty", "org.alacritty"),
                   ("WezTerm", "com.github.wez.wezterm"), ("Warp", "dev.warp.Warp-Stable"), ("Cursor", "com.todesktop.230313mzl4w4u92"),
                   ("Code", "com.microsoft.VSCode")]  # fmt: skip


@pytest.fixture(autouse=True)
def _no_env(monkeypatch):
    for k in ("JARVIS_SCREEN_APPS", "JARVIS_SCREEN_DENY"):
        monkeypatch.delenv(k, raising=False)


class Runner:
    def __init__(self, out="ok"):
        self.calls, self.out = [], out

    def __call__(self, argv):
        self.calls.append(argv)
        return subprocess.CompletedProcess(argv, 0, self.out, "")


class Rig:
    def __init__(self, front=TERM, **kw):
        self.sent, self.front, self.secure, self.trusted, self.now = [], front, False, True, 0.0
        self.runner = Runner()
        self.tb = Toolbox(self.runner, key_sender=self.sent.append, front_app=lambda: self.front,
                          frontmost=lambda: self.front[1], secure=lambda: self.secure, trusted=lambda: self.trusted,
                          clock=lambda: self.now, **kw)  # fmt: skip

    def specs(self):
        return [c.spec for c in self.sent]


# --- grammar ----------------------------------------------------------------------------------------------------
@pytest.mark.parametrize("said,want", [
    ("next tab", ("next_tab", 0)), ("Next tab.", ("next_tab", 0)), ("go to the next tab", ("next_tab", 0)),
    ("switch to next tab", ("next_tab", 0)), ("tab right", ("next_tab", 0)), ("previous tab", ("prev_tab", 0)),
    ("prior tab", ("prev_tab", 0)), ("tab three", ("tab", 3)), ("tab 3", ("tab", 3)), ("tab to", ("tab", 2)),
    ("go to tab number three", ("tab", 3)), ("switch to tab 9", ("tab", 9)), ("third tab", ("tab", 3)),
    ("go to the first tab", ("tab", 1)), ("new tab", ("new_tab", 0)), ("open a new tab", ("new_tab", 0)),
    ("close this tab", ("close_tab", 0)), ("close tab", ("close_tab", 0)), ("split", ("split", 0)),
    ("split pane", ("split", 0)), ("split the pane", ("split", 0)), ("new pane", ("split", 0)),
    ("split vertically", ("split_vertical", 0)), ("split the pane horizontally", ("split_horizontal", 0)),
    ("next pane", ("next_pane", 0)), ("previous pane", ("prev_pane", 0)), ("close pane", ("close_pane", 0)),
    ("close the split", ("close_pane", 0)),
])  # fmt: skip
def test_tab_grammar_understands(said, want):
    assert parse_tab_command(normalize(said)) == want


@pytest.mark.parametrize("said", [
    "next tab is slow", "the next tab please close it", "split the bill", "split it with bob", "tab", "tab ten", "tab 0",
    "tab 12", "last tab", "select the first tab", "a tab", "close the tab and the window", "next", "pane", "tabs",
    "close all tabs", "what is in the next tab", "new tab with gmail", "split screen with safari", "tab tab tab",
])  # fmt: skip
def test_tab_grammar_leaves_ordinary_speech_alone(said):
    assert parse_tab_command(normalize(said)) is None


def test_router_sends_tab_commands_to_tab_nav_and_leaves_near_misses():
    assert route("next tab", sites={}, apps={}).tool == "tab_nav"
    r = route("go to tab three", sites={}, apps={})
    assert (r.tool, r.args) == ("tab_nav", {"action": "tab", "n": "3"})
    assert route("new tab", sites={}, apps={}).args == {"action": "new_tab"}
    assert route("reload", sites={}, apps={}).tool == "chrome_tab"  # untouched
    near = route("next tab is slow", sites={}, apps={})
    assert near is None or near.tool != "tab_nav"
    assert [x.tool for x in route_all("next tab and next tab")] == ["tab_nav", "tab_nav"]


def test_every_action_the_grammar_can_emit_is_one_tab_nav_knows():
    for said in ("next tab", "previous tab", "tab two", "new tab", "split", "split vertically", "split horizontally",
                 "next pane", "previous pane", "close pane", "close tab"):  # fmt: skip
        assert parse_tab_command(said)[0] in ACTIONS
    assert AMBIENT_ACTIONS == {"next_tab", "prev_tab", "tab"}


# --- the allow-list ---------------------------------------------------------------------------------------------
def test_bracket_keys_parse_only_with_a_modifier():
    assert parse_chord("command shift right bracket").spec == "cmd+shift+rightbracket"
    assert parse_chord("cmd+[").spec == "cmd+leftbracket" and parse_chord("command close bracket").key == "rightbracket"
    assert parse_chord("cmd+shift+rightbracket").spoken == "command shift right bracket"
    assert keys.KEYCODES["leftbracket"] == 33 and keys.KEYCODES["rightbracket"] == 30  # kVK_ANSI_LeftBracket/RightBracket
    for bare in ("right bracket", "]", "[", "open bracket"):
        assert parse_chord(bare) is None  # typing a character, not a shortcut


def test_the_table_is_only_terminal_and_iterm2_and_only_command_chords():
    assert set(TERMINAL_NAV) == {"com.apple.terminal", "com.googlecode.iterm2"}
    for table in TERMINAL_NAV.values():
        for spec in table.values():
            c = parse_chord(spec)
            assert c is not None and c.spec == spec, spec
            assert "cmd" in c.mods and "opt" not in c.mods and "ctrl" not in c.mods, spec  # never reaches the shell
            assert c.key not in ("return", "tab", "escape", "v", "k", "c", "q"), spec


@pytest.mark.parametrize("front", [TERM, ITERM])
def test_every_table_chord_is_pressed_in_its_terminal_cmd_w_after_a_code(front):
    for spec in sorted(set(TERMINAL_NAV[front[1].lower()].values())):
        rig = Rig(front)
        res = rig.tb.press_keys(spec)
        if spec == "cmd+w":  # closing still asks for the spoken code
            assert not res.ok and rig.sent == [] and "confirm" in res.spoken
            assert rig.tb.answer_pending(f"confirm {rig.tb._key_pending.code}").ok
        else:
            assert res.ok, (spec, res.text)
        assert rig.specs() == [spec]


# ctrl+c and escape are no longer here: they are terminal keys (tests/test_terminal_keys.py). Return stays off until
# the user opts in.
DENIED = ["ctrl+d", "ctrl+z", "ctrl+j", "ctrl+m", "ctrl+tab", "ctrl+shift+tab", "return", "tab",
          "up arrow", "left arrow", "cmd+v", "cmd+k", "opt+x", "opt+left", "cmd+opt+left", "cmd+opt+w", "cmd+shift+v",
          "cmd+q", "cmd+a", "cmd+c", "shift+return", "cmd+return", "space", "delete", "f5", "cmd+ctrl+t"]  # fmt: skip


@pytest.mark.parametrize("front", [TERM, ITERM])
@pytest.mark.parametrize("spec", DENIED)
def test_everything_else_stays_refused_in_terminals(front, spec):
    rig = Rig(front)
    res = rig.tb.press_keys(spec)
    assert not res.ok and rig.sent == [] and rig.tb._key_pending is None, spec
    assert res.spoken in ("Not in a terminal. Say control c, escape, or next tab.",
                          "Answer keys are off. Run: jarvis terminal-keys allow return,1.")


def test_the_tables_are_per_app():
    assert nav_allowed(parse_chord("cmd+]"), "com.googlecode.iterm2")  # next pane in iTerm2
    assert not nav_allowed(parse_chord("cmd+]"), "com.apple.Terminal")  # not a Terminal shortcut
    rig = Rig(TERM)
    assert not rig.tb.press_keys("cmd+]").ok and rig.sent == []
    assert nav_allowed(parse_chord("cmd+t"), "COM.APPLE.TERMINAL")  # bundle ids compare case-blind
    assert not nav_allowed(parse_chord("cmd+t"), "com.apple.Terminal.evil")
    assert not nav_allowed(parse_chord("cmd+t"), "")


@pytest.mark.parametrize("front", OTHER_TERMINALS)
def test_other_terminals_and_editors_still_refuse_every_key(front):
    for spec in sorted({s for t in TERMINAL_NAV.values() for s in t.values()}):
        rig = Rig(front)
        assert not rig.tb.press_keys(spec).ok and rig.sent == [], (front, spec)
        assert not rig.tb.tab_nav("next_tab").ok and rig.sent == []


def test_a_terminal_name_on_another_bundle_gets_nothing():
    rig = Rig(("Terminal", "com.example.fake"))
    assert not rig.tb.press_keys("cmd+t").ok and rig.sent == []


def test_secure_input_accessibility_and_the_key_cap_still_apply():
    rig = Rig(TERM)
    rig.secure = True
    assert not rig.tb.press_keys("cmd+t").ok and rig.sent == []
    rig.secure, rig.trusted = False, False
    assert not rig.tb.tab_nav("next_tab").ok and rig.sent == []
    rig.trusted = True
    for _ in range(KEYS_PER_MIN):
        assert rig.tb.tab_nav("next_tab").ok
    res = rig.tb.tab_nav("next_tab")
    assert not res.ok and "Too many" in res.text and len(rig.sent) == KEYS_PER_MIN


def test_the_users_own_deny_and_allow_lists_win(monkeypatch):
    monkeypatch.setenv("JARVIS_SCREEN_DENY", "com.googlecode.iterm2")
    rig = Rig(ITERM)
    assert not rig.tb.press_keys("cmd+t").ok and rig.sent == []
    assert Rig(TERM).tb.press_keys("cmd+t").ok
    monkeypatch.delenv("JARVIS_SCREEN_DENY")
    monkeypatch.setenv("JARVIS_SCREEN_APPS", "notes")
    rig = Rig(TERM)
    assert not rig.tb.press_keys("cmd+t").ok and rig.sent == []
    monkeypatch.setenv("JARVIS_SCREEN_APPS", "notes,com.apple.terminal")
    assert Rig(TERM).tb.press_keys("cmd+t").ok


def test_a_confirmed_close_is_dropped_when_the_front_app_changed():
    rig = Rig(TERM)
    rig.tb.tab_nav("close_tab")
    code = rig.tb._key_pending.code
    rig.front = ("Ghostty", "com.mitchellh.ghostty")
    assert not rig.tb.answer_pending(f"confirm {code}").ok and rig.sent == []
    rig = Rig(TERM)
    rig.tb.tab_nav("close_tab")
    code = rig.tb._key_pending.code
    rig.front = ITERM  # also a terminal with cmd+w in its table, but not the app that was asked about
    assert not rig.tb.answer_pending(f"confirm {code}").ok and rig.sent == []


# --- tab_nav ----------------------------------------------------------------------------------------------------
@pytest.mark.parametrize("front,action,n,spec", [
    (TERM, "next_tab", "", "cmd+shift+rightbracket"), (TERM, "prev_tab", "", "cmd+shift+leftbracket"),
    (TERM, "tab", "3", "cmd+3"), (TERM, "new_tab", "", "cmd+t"), (TERM, "split", "", "cmd+d"),
    (TERM, "split_vertical", "", "cmd+d"), (TERM, "split_horizontal", "", "cmd+d"), (TERM, "close_pane", "", "cmd+shift+d"),
    (ITERM, "next_tab", "", "cmd+shift+rightbracket"), (ITERM, "tab", "9", "cmd+9"), (ITERM, "split", "", "cmd+d"),
    (ITERM, "split_vertical", "", "cmd+d"), (ITERM, "split_horizontal", "", "cmd+shift+d"),
    (ITERM, "next_pane", "", "cmd+rightbracket"), (ITERM, "prev_pane", "", "cmd+leftbracket"),
    (CHROME, "next_tab", "", "ctrl+tab"), (CHROME, "prev_tab", "", "ctrl+shift+tab"), (CHROME, "tab", "2", "cmd+2"),
    (("Safari", "com.apple.Safari"), "new_tab", "", "cmd+t"), (("Firefox", "org.mozilla.firefox"), "next_tab", "", "ctrl+tab"),
])  # fmt: skip
def test_tab_nav_presses_the_front_apps_own_shortcut(front, action, n, spec):
    rig = Rig(front)
    res = rig.tb.tab_nav(action, n)
    assert res.ok, res.text
    assert rig.specs() == [spec] and rig.runner.calls == []
    assert res.spoken.endswith(".") and "bracket" not in res.spoken  # "Next tab.", not the key names


@pytest.mark.parametrize("front,actions", [(TERM, ("close_tab",)), (ITERM, ("close_tab", "close_pane")),
                                           (("Safari", "com.apple.Safari"), ("close_tab",))])  # fmt: skip
def test_closing_a_tab_or_pane_with_cmd_w_needs_the_code(front, actions):
    for action in actions:  # Terminal's close_pane is cmd+shift+d: it closes the split view only, the shell stays
        rig = Rig(front)
        res = rig.tb.tab_nav(action)
        assert not res.ok and rig.sent == [] and "confirm" in res.spoken
        assert rig.tb.answer_pending(f"confirm {rig.tb._key_pending.code}").ok and rig.specs() == ["cmd+w"]


def test_chrome_keeps_its_applescript_for_new_and_close():
    from jarvis import tools

    rig = Rig(CHROME)
    assert rig.tb.tab_nav("new_tab").ok and rig.tb.tab_nav("close_tab").ok and rig.sent == []
    assert [c[2] for c in rig.runner.calls] == [tools._CHROME_ACTIONS["new"], tools._CHROME_ACTIONS["close"]]


@pytest.mark.parametrize("front,action", [
    (TERM, "next_pane"), (TERM, "prev_pane"), (CHROME, "split"), (CHROME, "next_pane"),
    (("TextEdit", "com.apple.TextEdit"), "next_tab"), (("TextEdit", "com.apple.TextEdit"), "new_tab"),
    (("Finder", "com.apple.finder"), "tab"), (("", ""), "next_tab"),
])  # fmt: skip
def test_tab_nav_refuses_where_it_has_no_shortcut(front, action):
    rig = Rig(front)
    res = rig.tb.tab_nav(action, "2")
    assert not res.ok and rig.sent == [] and rig.runner.calls == [] and rig.tb._key_pending is None


@pytest.mark.parametrize("action,n", [("tab", ""), ("tab", "0"), ("tab", "10"), ("tab", "٣"), ("tab", "3x"), ("bogus", ""),
                                      ("cmd+v", ""), ("tab_3", ""), ("new_window", "")])  # fmt: skip
def test_tab_nav_validates_its_arguments(action, n):
    rig = Rig(TERM)
    assert not rig.tb.tab_nav(action, n).ok and rig.sent == []


def test_tab_nav_presses_nothing_if_the_app_changes_between_choosing_and_pressing():
    rig = Rig(TERM)
    # chosen for Terminal (cmd+shift+d closes the split view), but iTerm2 is in front when the gate looks: there the
    # same chord is in the table too and would open a new split, so only the bundle check stops it
    fronts = iter([TERM, ITERM])
    rig.tb._front_app = lambda: next(fronts)
    res = rig.tb.tab_nav("close_pane")
    assert not res.ok and rig.sent == [] and "app changed" in res.spoken


def test_tab_nav_dry_run_reads_nothing_and_presses_nothing():
    rig = Rig(TERM, dry_run=True)
    rig.tb._front_app = lambda: (_ for _ in ()).throw(AssertionError("no app read in a dry run"))
    assert rig.tb.tab_nav("next_tab").ok and rig.sent == []


def test_the_model_can_neither_see_nor_call_tab_nav():
    tb = Rig(TERM).tb
    assert "tab_nav" not in {s["function"]["name"] if "function" in s else s.get("name") for s in tb.schemas()}
    assert "tab_nav" not in str(tb.schemas())
    agent = Agent(None, tb)
    res = agent._call("tab_nav", {"action": "next_tab"}, [], from_llm=True)
    assert not res.ok and "unknown tool" in res.text


# --- voice: wake word and the open window ------------------------------------------------------------------------
def test_mac_next_tab_without_a_pause_is_a_command_but_talk_is_not():
    assert split_wake("mac next tab", "mac") == (True, "next tab")
    assert split_wake("Mac tab three", "mac") == (True, "tab three")
    assert split_wake("mac split", "mac") == (True, "split")
    for talk in ("mac next tab is slow", "mac split the bill", "Mac tabs are great"):
        assert split_wake(talk, "mac") == (False, talk)


def test_the_open_window_allows_only_switching_tabs(tmp_path, runner):
    np = pytest.importorskip("numpy")
    del np
    from jarvis.feedback import ActivityLog, Feedback
    from jarvis.handsfree import HandsFree
    from jarvis.typers import DryTyper

    ctl = HandsFree(None, Agent(None, Toolbox(runner)), DryTyper(out=lambda s: None), Feedback(enabled=False),
                    ActivityLog(tmp_path / "l.jsonl"), wake="mac", session_s=600.0, frontmost=lambda: "com.apple.Terminal")  # fmt: skip
    for ok in ("next tab", "previous tab", "tab three", "go to the second tab", "next tab and next tab"):
        assert ctl._window_accepts(ok), ok
    for no in ("new tab", "close tab", "close this tab", "split", "split vertically", "next pane", "previous pane",
               "close pane", "next tab and close tab"):  # fmt: skip
        assert not ctl._window_accepts(no), no


# --- chat apps --------------------------------------------------------------------------------------------------
def test_claude_desktop_is_a_chat_app_so_return_needs_a_code():
    assert "com.anthropic.claudefordesktop" in CHAT_APPS
    assert assess(parse_chord("return"), "Claude", "com.anthropic.claudefordesktop").kind == "confirm"
