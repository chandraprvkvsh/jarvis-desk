"""Everyday commands: window snapping, edit shortcuts, text editing by voice, safe repeats, hide and minimize.

Nothing here sends a real key, moves a real window or the mouse: the Toolbox gets a fake key sender and a fake window
backend. Safety rules under test: counts are capped at 10; a repeat never presses Return, a terminal key, or anything
that needs a spoken confirm; "do that again" repeats only a safe command the router ran (a click goes through the
existing repeat_click guards); every new tool is hidden from the model; the open window still needs the wake word for
everything new except scrolling, which was already allowed there."""

from __future__ import annotations

from types import SimpleNamespace

import pytest

from jarvis import router
from jarvis.agent import Agent
from jarvis.custom import parse_entry
from jarvis.handsfree import split_wake
from jarvis.router import Route, route, route_all
from jarvis.tools import MAX_REPEAT, Toolbox
from jarvis.windows import Rect, Win

SCREEN = Rect(0, 25, 1440, 875)


@pytest.fixture(autouse=True)
def _no_custom(tmp_path, monkeypatch):
    monkeypatch.setattr("jarvis.custom.COMMANDS_FILE", tmp_path / "commands.json")
    for k in ("JARVIS_SCREEN_APPS", "JARVIS_SCREEN_DENY"):
        monkeypatch.delenv(k, raising=False)


def r(text, apps=None, custom=None):
    return route(text, sites={}, apps=apps or {}, custom=custom or {})


# --- routing --------------------------------------------------------------------------------------------------------
@pytest.mark.parametrize("said,where", [
    ("left half", "left"), ("Left half.", "left"), ("snap window left", "left"), ("move window to left half", "left"),
    ("right half", "right"), ("snap right", "right"), ("put this window on the right half", "right"),
    ("maximize", "full"), ("maximise window", "full"), ("maximize this window", "full"), ("fill screen", "full"),
    ("fill the whole screen", "full"), ("restore window", "restore"), ("restore this window", "restore"),
    ("restore window size", "restore"),
])  # fmt: skip
def test_snap_phrases(said, where):
    assert r(said) == Route("snap_window", {"where": where})


@pytest.mark.parametrize("said,chord", [
    ("cut that", "cmd+x"), ("cut", "cmd+x"), ("cut it", "cmd+x"), ("redo", "cmd+shift+z"), ("redo that", "cmd+shift+z"),
    ("paste as plain text", "cmd+opt+shift+v"), ("paste without formatting", "cmd+opt+shift+v"),
    ("paste and match style", "cmd+opt+shift+v"),
])  # fmt: skip
def test_edit_shortcuts(said, chord):
    assert r(said) == Route("press_keys", {"chord": chord})


@pytest.mark.parametrize("said,action,times", [
    ("select previous word", "select_prev_word", "1"), ("select last word", "select_prev_word", "1"),
    ("select previous three words", "select_prev_word", "3"), ("select next word", "select_next_word", "1"),
    ("select next 2 words", "select_next_word", "2"), ("delete previous word", "delete_prev_word", "1"),
    ("delete last word", "delete_prev_word", "1"), ("delete previous three words", "delete_prev_word", "3"),
    ("delete the last ten words", "delete_prev_word", "10"), ("delete previous twelve words", "delete_prev_word", "12"),
    ("go to end of line", "line_end", "1"), ("go to the end of the line", "line_end", "1"),
    ("end of line", "line_end", "1"), ("go to start of line", "line_start", "1"),
    ("go to the beginning of the line", "line_start", "1"), ("start of line", "line_start", "1"),
    ("select line", "select_line", "1"), ("select this line", "select_line", "1"),
    ("select the whole line", "select_line", "1"),
])  # fmt: skip
def test_text_editing_phrases(said, action, times):
    assert r(said) == Route("edit_text", {"action": action, "times": times})


@pytest.mark.parametrize("said,route_", [
    ("press tab three times", Route("press_keys", {"chord": "tab", "times": "3"})),
    ("press tab twice", Route("press_keys", {"chord": "tab", "times": "2"})),
    ("press down arrow 4 times", Route("press_keys", {"chord": "down", "times": "4"})),
    ("press enter three times", Route("press_keys", {"chord": "return", "times": "3"})),  # the tool refuses it
    ("press tab twenty times", Route("press_keys", {"chord": "tab", "times": "20"})),  # the tool refuses it
    ("scroll down twice", Route("scroll", {"direction": "down", "amount": "small", "times": "2"})),
    ("scroll up three times", Route("scroll", {"direction": "up", "amount": "small", "times": "3"})),
    ("page down twice", Route("scroll", {"direction": "down", "amount": "page", "times": "2"})),
    ("next tab twice", Route("tab_nav", {"action": "next_tab", "times": "2"})),
    ("previous tab three times", Route("tab_nav", {"action": "prev_tab", "times": "3"})),
    ("do that again", Route("repeat_last", {"times": "1"})), ("again", Route("repeat_last", {"times": "1"})),
    ("repeat that", Route("repeat_last", {"times": "1"})), ("one more time", Route("repeat_last", {"times": "1"})),
    ("do it again", Route("repeat_last", {"times": "1"})),
    ("do that again three times", Route("repeat_last", {"times": "3"})),
])  # fmt: skip
def test_counted_and_repeat_phrases(said, route_):
    assert r(said) == route_


def test_plain_scroll_and_press_are_unchanged():
    assert r("scroll down") == Route("scroll", {"direction": "down", "amount": "small"})
    assert r("press tab") == Route("press_keys", {"chord": "tab"})
    assert r("next tab") == Route("tab_nav", {"action": "next_tab"})
    assert r("click it again") == Route("repeat_click", {})


@pytest.mark.parametrize("said,app", [("hide slack", "Slack"), ("hide the slack app", "Slack"),
                                      ("hide chrome", "Google Chrome"), ("hide this app", ""), ("hide app", "")])
def test_hide_phrases(said, app):
    assert r(said, apps={"slack": "Slack"}) == Route("hide_app", {"name": app})


@pytest.mark.parametrize("said", ["minimize", "minimize window", "minimise this window", "minimize the window"])
def test_minimize_phrases(said):
    assert r(said) == Route("minimize_window", {})


@pytest.mark.parametrize("said", [
    "left half of the pizza", "maximize profits", "restore the database", "cut the cake",
    "redo the kitchen", "paste the link", "select previous", "delete everything", "delete the file",
    "go to the end", "end of the line of credit", "hide the evidence", "hide sidebar", "minimize risk",
    "do that again later", "again and again", "press tab many times", "scroll down zero times",
    "delete previous zero words", "repeat after me", "quit", "quit slack", "force quit",
])  # fmt: skip
def test_ordinary_sentences_are_not_everyday_commands(said):
    got = r(said, apps={"slack": "Slack"})
    new = {"snap_window", "edit_text", "repeat_last", "hide_app", "minimize_window"}
    assert got is None or got.tool not in new and "times" not in got.args, (said, got)


def test_clicks_stay_clicks():
    assert r("select the second option") == Route("click", {"target": "second option"})
    assert r("click line") == Route("click", {"target": "line"})
    assert r("click hide sidebar") == Route("click", {"target": "hide sidebar"})
    assert r("click minimize") == Route("click", {"target": "minimize"})
    assert r("undo") == Route("press_keys", {"chord": "cmd+z"})


@pytest.mark.parametrize("phrase", ["left half", "redo", "do that again", "hide slack", "minimize window"])
def test_your_own_phrase_wins_over_the_everyday_one(phrase):
    mine = {phrase: parse_entry(phrase, {"keys": "cmd+l"})}
    got = r(phrase, apps={"slack": "Slack"}, custom=mine)
    assert got is not None and got.tool == "run_custom"


def test_an_everyday_command_with_a_terminal_key_stands_alone():
    assert route_all("press escape twice") == [Route("press_keys", {"chord": "escape", "times": "2"})]
    assert route_all("press escape twice, next tab") is None


def test_again_stands_alone():
    assert route_all("again and again") is None and route_all("do that again, scroll down") is None


def test_every_new_tool_is_hidden_from_the_model():
    tb = Toolbox()
    for name in ("snap_window", "edit_text", "repeat_last", "hide_app", "minimize_window"):
        assert name in tb.tools and not tb.tools[name].llm_visible


# --- the wake word ----------------------------------------------------------------------------------------------------
@pytest.mark.parametrize("said,rest", [("mac left half", "left half"), ("mac redo", "redo"),
                                       ("mac do that again", "do that again"), ("mac hide this app", "hide this app"),
                                       ("mac minimize window", "minimize window"), ("mac maximize", "maximize")])
def test_wake_word_without_a_pause_before_an_everyday_command(said, rest):
    assert split_wake(said, "mac") == (True, rest)


@pytest.mark.parametrize("said", ["mac left the room", "mac maximize profits", "mac do you know", "mac again crashed"])
def test_wake_word_without_a_pause_before_talk_is_still_talk(said):
    assert split_wake(said, "mac")[0] is False


# --- a rig: fake keys, fake front app, fake windows -----------------------------------------------------------------
class Backend:
    def __init__(self, wins, trusted=True, running=("Slack",)):
        self.wins, self._trusted, self.running = wins, trusted, set(running)
        self.moves, self.minimized, self.hidden = [], [], []

    def trusted(self):
        return self._trusted

    def screens(self):
        return [SCREEN]

    def windows(self, bundles, name):
        return list(self.wins)

    def move(self, w, rect):
        self.moves.append(rect)
        w.rect = rect
        return True

    def focus(self, w):
        return True

    def front_bundle(self):
        return "com.apple.TextEdit"

    def minimize(self, w):
        self.minimized.append(w.title)
        return True

    def hide_app(self, name):
        if name and name not in self.running:
            return None
        self.hidden.append(name)
        return True


ORIGINAL = Rect(100, 100, 600, 400)


def win(title="Doc", focused=True, rect=ORIGINAL):
    return Win("TextEdit", "com.apple.TextEdit", title, rect, focused=focused, handle=object())


class NoTerminals:
    """A session probe that reads no terminals at all (nothing real runs)."""

    def sessions(self, until=None):
        from jarvis.sessions import Probe

        return Probe([], [])


class Rig:
    def __init__(self, name="TextEdit", bundle="com.apple.TextEdit", wins=None, role="AXTextArea", **kw):
        self.sent = []
        self.front = (name, bundle)
        self.now, self.role = 0.0, role  # the focused element's AX role: a text area unless a test says otherwise
        self.be = Backend([win()] if wins is None else wins)
        self.tb = Toolbox(key_sender=self.sent.append, front_app=lambda: self.front, secure=lambda: False,
                          trusted=lambda: True, clock=lambda: self.now, windows=self.be,
                          focus_role=lambda: self.role, sessions=NoTerminals(), **kw)  # fmt: skip

    @property
    def specs(self):
        return [c.spec for c in self.sent]


# --- snapping ---------------------------------------------------------------------------------------------------------
def test_snap_left_right_full_and_restore():
    g = Rig()
    assert g.tb.snap_window("left").ok and g.be.moves[-1] == Rect(0, 25, 720, 875)
    assert g.tb.snap_window("right").ok and g.be.moves[-1] == Rect(720, 25, 720, 875)
    assert g.tb.snap_window("full").ok and g.be.moves[-1] == SCREEN
    res = g.tb.snap_window("restore")  # back to where it was before the FIRST snap, not the last one
    assert res.ok and g.be.moves[-1] == Rect(100, 100, 600, 400)
    assert g.sent == []  # windows are moved through Accessibility: no key reaches the app


def test_snap_with_no_window_in_front_does_nothing_and_says_so():
    g = Rig(wins=[win(focused=False)])
    for where in ("left", "right", "full", "restore"):
        res = g.tb.snap_window(where)
        assert not res.ok and "No window is in front" in res.spoken
    assert g.be.moves == []


def test_restore_without_an_earlier_snap_does_nothing():
    g = Rig()
    res = g.tb.snap_window("restore")
    assert not res.ok and g.be.moves == [] and "nothing to restore" in res.text


def test_snap_needs_accessibility_and_a_known_place():
    g = Rig()
    g.be._trusted = False
    assert not g.tb.snap_window("left").ok and g.be.moves == []
    assert not Rig().tb.snap_window("diagonal").ok


def test_snap_dry_run_moves_nothing():
    g = Rig(dry_run=True)
    assert g.tb.snap_window("left").ok and g.be.moves == []


# --- minimize and hide ------------------------------------------------------------------------------------------------
def test_minimize_the_front_window_and_nothing_when_none_is_front():
    g = Rig()
    assert g.tb.minimize_window().ok and g.be.minimized == ["Doc"]
    g2 = Rig(wins=[])
    res = g2.tb.minimize_window()
    assert not res.ok and g2.be.minimized == [] and "No window is in front" in res.spoken


def test_hide_an_app_by_name_or_the_front_one():
    g = Rig()
    assert g.tb.hide_app("Slack").ok and g.be.hidden == ["Slack"]
    assert g.tb.hide_app("").ok and g.be.hidden == ["Slack", ""]
    res = g.tb.hide_app("Notes")
    assert not res.ok and "not running" in res.text and g.be.hidden == ["Slack", ""]
    assert not g.tb.hide_app("bad;name$(x)").ok


def test_there_is_no_quit_tool():
    assert not any("quit" in n for n in Toolbox().tools)


# --- counted key presses ---------------------------------------------------------------------------------------------
def test_press_tab_three_times():
    g = Rig()
    res = g.tb.press_keys("tab", times="3")
    assert res.ok and g.specs == ["tab", "tab", "tab"]


@pytest.mark.parametrize("times", ["0", "11", "20", "-1", "x", ""])
def test_counts_outside_one_to_ten_press_nothing(times):
    g = Rig()
    res = g.tb.press_keys("tab", times=times) if times else g.tb.press_keys("tab")
    if times == "":
        assert res.ok and g.specs == ["tab"]
    else:
        assert not res.ok and g.sent == []


def test_cap_is_ten():
    assert MAX_REPEAT == 10
    g = Rig()
    assert g.tb.press_keys("tab", times="10").ok and len(g.sent) == 10


@pytest.mark.parametrize("chord", ["return", "enter"])
def test_return_is_never_repeated(chord):
    g = Rig()
    res = g.tb.press_keys(chord, times="2")
    assert not res.ok and g.sent == [] and g.tb._key_pending is None


def test_a_chord_that_needs_a_confirm_is_never_repeated():
    g = Rig()
    res = g.tb.press_keys("cmd+w", times="2")
    assert not res.ok and g.sent == [] and g.tb._key_pending is None and "confirm" in res.text


def test_terminal_keys_are_never_repeated():
    g = Rig("Terminal", "com.apple.Terminal")
    for chord in ("escape", "ctrl+c"):
        res = g.tb.press_keys(chord, times="2")
        assert not res.ok and g.sent == []


def test_repeat_stops_when_another_app_comes_to_the_front():
    g = Rig()
    real = g.sent.append

    def sender(c):
        real(c)
        g.front = ("Slack", "com.tinyspeck.slackmacgap")

    g.tb._key_sender = sender
    res = g.tb.press_keys("tab", times="3")
    assert not res.ok and len(g.sent) == 1


# --- text editing -----------------------------------------------------------------------------------------------------
def test_delete_previous_three_words():
    g = Rig()
    assert g.tb.edit_text("delete_prev_word", "3").ok and g.specs == ["opt+delete"] * 3


def test_select_words_and_lines_and_line_ends():
    g = Rig()
    g.tb.edit_text("select_prev_word", "2")
    g.tb.edit_text("select_next_word", "1")
    g.tb.edit_text("line_end", "1")
    g.tb.edit_text("line_start", "1")
    g.tb.edit_text("select_line", "1")
    assert g.specs == ["opt+shift+left"] * 2 + ["opt+shift+right", "cmd+right", "cmd+left", "cmd+left",
                                                 "cmd+shift+right"]


def test_text_editing_is_refused_in_a_terminal_with_a_reason():
    for name, bundle in (("Terminal", "com.apple.Terminal"), ("iTerm2", "com.googlecode.iterm2")):
        g = Rig(name, bundle)
        res = g.tb.edit_text("delete_prev_word", "1")
        assert not res.ok and g.sent == [] and "terminal" in res.spoken.lower()
        assert len(res.spoken.split(". ")) == 1  # one short sentence


def test_deleting_words_in_mail_asks_first_and_is_never_repeated():
    g = Rig("Mail", "com.apple.mail")
    res = g.tb.edit_text("delete_prev_word", "2")
    assert not res.ok and g.sent == [] and g.tb._key_pending is None
    res = g.tb.edit_text("delete_prev_word", "1")  # once: the usual spoken-code question
    assert not res.ok and g.sent == [] and g.tb._key_pending is not None


def test_in_a_browser_line_moves_never_use_command_arrows():
    g = Rig("Safari", "com.apple.Safari")  # Command-Left there is Back when no text field has focus
    g.tb.edit_text("line_start", "1")
    g.tb.edit_text("line_end", "1")
    assert g.specs == ["ctrl+a", "ctrl+e"]
    res = g.tb.edit_text("select_line", "1")
    assert not res.ok and g.specs == ["ctrl+a", "ctrl+e"] and "browser" in res.spoken
    g.tb.edit_text("delete_prev_word", "2")  # the focused element is a text area here
    assert g.specs[2:] == ["opt+delete"] * 2


def test_edit_counts_are_capped_and_unknown_actions_refused():
    g = Rig()
    assert not g.tb.edit_text("delete_prev_word", "12").ok and g.sent == []
    assert not g.tb.edit_text("rm_rf", "1").ok and g.sent == []
    assert not g.tb.edit_text("select_line", "2").ok and g.sent == []  # selecting a line twice means nothing


# --- tabs and scrolling -----------------------------------------------------------------------------------------------
def test_next_tab_twice_in_a_browser_and_new_tab_is_never_repeated():
    g = Rig("Safari", "com.apple.Safari")
    assert g.tb.tab_nav("next_tab", times="2").ok and g.specs == ["ctrl+tab", "ctrl+tab"]
    g.sent.clear()
    assert not g.tb.tab_nav("new_tab", times="2").ok and g.sent == []
    assert not g.tb.tab_nav("close_tab", times="2").ok and g.sent == []


def test_next_tab_twice_in_terminal_uses_its_navigation_chord():
    g = Rig("Terminal", "com.apple.Terminal")
    assert g.tb.tab_nav("next_tab", times="2").ok and g.specs == ["cmd+shift+rightbracket"] * 2


def test_scroll_down_twice(monkeypatch):
    calls = []

    def fake_scroll(backend, direction, amount, dry_run=False, trust=None):
        calls.append((direction, amount))
        return SimpleNamespace(ok=True, text="scrolled", spoken="")

    monkeypatch.setattr("jarvis.screen.scroll.scroll", fake_scroll)
    g = Rig(screen=SimpleNamespace(backend=object(), require_trust=None, off=False, pending=None))
    assert g.tb.scroll("down", "small", times="2").ok and calls == [("down", "small")] * 2
    calls.clear()
    assert not g.tb.scroll("down", "small", times="11").ok and calls == []


# --- "do that again" --------------------------------------------------------------------------------------------------
class Screen:
    pending = None
    backend = None
    require_trust = None
    off = False

    def __init__(self):
        self.repeats = 0

    def repeat(self):
        self.repeats += 1
        return SimpleNamespace(ok=True, text="clicked again", spoken="Clicked.", private=False)

    def click(self, target):
        return SimpleNamespace(ok=True, text="clicked", spoken="Clicked.", private=False)


def agent_rig(runner=None, **kw):
    g = Rig(runner=runner or (lambda argv: SimpleNamespace(returncode=0, stdout="", stderr="")), **kw)
    return g, Agent(None, g.tb)


def test_do_that_again_repeats_the_last_safe_command():
    g, a = agent_rig()
    a.handle("mac press tab".removeprefix("mac "))
    a.handle("do that again")
    assert g.specs == ["tab", "tab"]
    a.handle("do that again three times")
    assert g.specs == ["tab"] * 5
    a.handle("select previous two words")
    a.handle("again")
    assert g.specs[5:] == ["opt+shift+left"] * 4


def test_do_that_again_twice_repeats_the_original_not_itself():
    g, a = agent_rig()
    a.handle("press tab")
    a.handle("again")
    a.handle("again")
    assert g.specs == ["tab"] * 3


def test_a_repeat_over_the_cap_does_nothing():
    g, a = agent_rig()
    a.handle("press tab four times")
    res = a.handle("do that again three times")  # 12 > 10
    assert g.specs == ["tab"] * 4 and not res.ok


@pytest.mark.parametrize("first", ["open notes", "close this window", "volume up", "hide slack", "left half",
                                   "minimize window", "new tab", "press enter"])
def test_nothing_unsafe_is_ever_repeated(first):
    g, a = agent_rig()
    a.handle(first)
    sent, moves, hidden = list(g.sent), list(g.be.moves), list(g.be.hidden)
    res = a.handle("do that again")
    assert not res.ok and g.sent == sent and g.be.moves == moves and g.be.hidden == hidden


def test_nothing_to_repeat_at_the_start():
    g, a = agent_rig()
    res = a.handle("do that again")
    assert not res.ok and g.sent == [] and "nothing" in res.text.lower()


def test_a_model_call_is_never_repeated():
    g, a = agent_rig()
    a.handle("press tab")
    a._call("list_tabs", {}, [], from_llm=True)  # anything the model did since: "again" no longer means the tab
    res = a.handle("do that again")
    assert not res.ok and g.specs == ["tab"]


def test_a_click_the_model_made_is_never_what_again_repeats():
    scr = Screen()
    g, a = agent_rig(screen=scr)
    a.handle("press tab")
    a._call("click", {"target": "save"}, [], from_llm=True)
    res = a.handle("do that again")
    assert not res.ok and scr.repeats == 0 and g.specs == ["tab"]


def test_free_form_speech_for_the_model_forgets_the_last_command():
    g, a = agent_rig()
    a.handle("press tab")
    a.handle("what is the weather like")  # no model here: it fails, but it was not a router command
    res = a.handle("do that again")
    assert not res.ok and g.specs == ["tab"]


@pytest.mark.parametrize("name,args", [
    ("open_app", {"name": "Notes"}), ("run_custom", {"name": "x"}), ("tell_agent", {"kind": "claude", "text": "hi"}),
    ("snap_window", {"where": "left"}), ("press_keys", {"chord": "return"}), ("press_keys", {"chord": "escape"}),
    ("tab_nav", {"action": "close_tab"}), ("edit_text", {"action": "select_line"}),
])  # fmt: skip
def test_only_safe_commands_are_remembered_or_repeated(name, args):
    tb = Rig().tb
    tb.remember(name, args, True)
    assert tb._last is None
    tb._last = (name, args)  # even if something slipped in, repeat_last refuses it
    assert not tb.repeat_last().ok


def test_again_after_a_click_uses_the_guarded_repeat_click():
    scr = Screen()
    g, a = agent_rig(screen=scr)
    a.handle("click save")
    a.handle("do that again")
    assert scr.repeats == 1
    res = a.handle("do that again three times")  # a click is repeated one at a time
    assert not res.ok and scr.repeats == 1


def test_an_answered_confirm_clears_what_again_would_repeat():
    g, a = agent_rig()
    a.handle("press tab")
    a.handle("close this window")
    code = g.tb._key_pending.code
    a.handle(f"confirm {code}")
    sent = list(g.sent)
    res = a.handle("do that again")
    assert not res.ok and g.sent == sent  # never closes another window


def test_router_exposes_the_everyday_parser():
    assert router.parse_everyday("left half") == Route("snap_window", {"where": "left"})
    assert router.parse_everyday("open gmail") is None


# --- help and the open window -----------------------------------------------------------------------------------------
@pytest.mark.parametrize("said,topic", [("help with windows", "window"), ("window help", "window"),
                                        ("help with editing", "edit"), ("edit help", "edit")])
def test_help_topics_for_the_new_commands(said, topic):
    assert r(said) == Route("show_help", {"topic": topic})
    text = Toolbox().show_help(topic).text
    assert ("left half" in text) if topic == "window" else ("redo" in text)


def _hf(tmp_path, *texts):
    pytest.importorskip("numpy")
    from jarvis.feedback import ActivityLog, Feedback
    from jarvis.handsfree import HandsFree
    from jarvis.typers import DryTyper

    class STT:
        def __init__(self, t):
            self.t = list(t)

        def transcribe_samples(self, _):
            return self.t.pop(0)

    def clock():
        return 100.0

    g = Rig()
    ctl = HandsFree(STT(texts), Agent(None, g.tb), DryTyper(out=lambda s: None), Feedback(enabled=False, clock=clock),
                    ActivityLog(tmp_path / "l.jsonl", clock=clock), wake="mac", session_s=600.0, clock=clock,
                    frontmost=lambda: "com.apple.TextEdit")  # fmt: skip
    return ctl, g


@pytest.mark.parametrize("said", ["left half", "maximize", "restore window", "minimize window", "hide this app",
                                  "cut that", "redo", "paste as plain text", "delete previous three words",
                                  "select line", "press tab three times", "do that again", "again"])
def test_the_new_commands_need_the_wake_word_inside_the_open_window(tmp_path, said):
    np = pytest.importorskip("numpy")  # the core CI job has no voice extras: skipped there, run on macos-full and here

    ctl, g = _hf(tmp_path, "Mac, volume down.", said)
    outs = [ctl.on_utterance(np.zeros(4, dtype="float32")) for _ in range(2)]
    assert outs[1].kind == "ignored" and g.sent == [] and g.be.moves == [] and g.be.hidden == []


def test_a_counted_scroll_or_tab_switch_is_as_ambient_as_a_plain_one(tmp_path):
    ctl, _ = _hf(tmp_path)
    assert ctl._window_accepts("scroll down twice") and ctl._window_accepts("scroll down")
    assert ctl._window_accepts("next tab twice") and ctl._window_accepts("next tab")  # as ambient as "next tab"


# --- deleting by count, a stale "again", restore by window ------------------------------------------
@pytest.mark.parametrize("chord", ["delete", "backspace", "forward delete", "opt+delete", "cmd+delete", "shift+delete",
                                   "cmd+n", "cmd+d", "cmd+shift+n"])
@pytest.mark.parametrize("app", [("Notes", "com.apple.Notes"), ("TextEdit", "com.apple.TextEdit")])
def test_deleting_or_making_new_things_is_never_counted(chord, app):
    g = Rig(*app)
    res = g.tb.press_keys(chord, times="3")
    assert not res.ok and g.sent == [] and g.tb._key_pending is None


@pytest.mark.parametrize("chord", ["delete", "cmd+n"])
def test_a_single_delete_or_new_is_unchanged(chord):
    g = Rig("Notes", "com.apple.Notes")
    assert g.tb.press_keys(chord).ok and len(g.sent) == 1


@pytest.mark.parametrize("role", [None, "AXOutline", "AXTable", "AXRow", "AXList", "AXButton", "AXGroup"])
def test_counted_word_deletion_needs_a_text_field_in_focus(role):
    g = Rig("Notes", "com.apple.Notes", role=role)  # the note list has focus: Option-Delete there deletes notes
    res = g.tb.edit_text("delete_prev_word", "3")
    assert not res.ok and g.sent == [] and res.spoken == "I won't delete more than once by count here."
    assert g.tb.edit_text("delete_prev_word", "1").ok and g.specs == ["opt+delete"]  # once: unchanged


@pytest.mark.parametrize("role", ["AXTextArea", "AXTextField", "AXTextField/AXSearchField", "AXComboBox"])
def test_counted_word_deletion_in_a_text_field(role):
    g = Rig("Notes", "com.apple.Notes", role=role)
    assert g.tb.edit_text("delete_prev_word", "3").ok and g.specs == ["opt+delete"] * 3


@pytest.mark.parametrize("first", ["press delete", "press backspace", "delete previous word",
                                   "delete previous two words", "press command n"])
def test_again_never_deletes_or_makes_new_things(first):
    g, a = agent_rig()
    a.handle(first)
    sent = list(g.sent)
    res = a.handle("do that again")
    assert not res.ok and g.sent == sent


def test_again_is_forgotten_when_another_app_comes_to_the_front():
    g, a = agent_rig()
    a.handle("press tab")
    g.front = ("Notes", "com.apple.Notes")
    res = a.handle("do that again")
    assert not res.ok and g.specs == ["tab"] and g.tb._last is None
    g.front = ("TextEdit", "com.apple.TextEdit")  # coming back does not bring it back
    assert not a.handle("do that again").ok and g.specs == ["tab"]


def test_again_expires_after_a_minute():
    g, a = agent_rig()
    a.handle("press tab")
    g.now = 59.0
    assert a.handle("do that again").ok and g.specs == ["tab", "tab"]
    g.now = 59.0 + 61.0  # the repeat itself does not renew it: the original command was 120 s ago
    res = a.handle("do that again")
    assert not res.ok and g.specs == ["tab", "tab"] and g.tb._last is None


@pytest.mark.parametrize("between", ["type hello there", "tell claude fix the test", "type into terminal two ls",
                                     "what is the weather like"])
def test_dictation_tell_typing_and_talk_forget_again(tmp_path, between):
    pytest.importorskip("numpy")
    import numpy as np

    ctl, g = _hf(tmp_path, "mac press tab", f"mac {between}")
    ctl.on_utterance(np.zeros(4, dtype="float32"))
    assert g.tb._last is not None
    ctl.on_utterance(np.zeros(4, dtype="float32"))
    assert g.tb._last is None


def test_restore_is_refused_when_two_windows_share_a_title():
    a, b = win("zsh", rect=Rect(100, 100, 600, 400)), win("zsh", focused=False, rect=Rect(800, 500, 300, 200))
    g = Rig(wins=[a, b])
    assert g.tb.snap_window("left").ok
    a.focused, b.focused = False, True
    res = g.tb.snap_window("restore")
    assert not res.ok and b.rect == Rect(800, 500, 300, 200) and "same title" in res.text


def test_restore_by_window_id_tells_same_titled_windows_apart():
    a = Win("Terminal", "com.apple.Terminal", "zsh", Rect(100, 100, 600, 400), focused=True, handle=11)
    b = Win("Terminal", "com.apple.Terminal", "zsh", Rect(800, 500, 300, 200), focused=False, handle=22)
    g = Rig(wins=[a, b])
    assert g.tb.snap_window("left").ok
    a.focused, b.focused = False, True
    assert not g.tb.snap_window("restore").ok and b.rect == Rect(800, 500, 300, 200)  # b was never snapped
    a.focused, b.focused = True, False
    assert g.tb.snap_window("restore").ok and a.rect == Rect(100, 100, 600, 400)


def test_restore_refuses_a_place_no_screen_shows_any_more():
    g = Rig(wins=[win(rect=Rect(5000, 5000, 600, 400))])  # e.g. it was on a display that is now unplugged
    assert g.tb.snap_window("left").ok
    res = g.tb.snap_window("restore")
    assert not res.ok and "nothing sensible to restore" in res.text and g.be.moves == [Rect(0, 25, 720, 875)]


def test_help_names_click_line_for_a_control_called_line():
    assert "click line" in Toolbox().show_help("edit").text


# --- tabs, splits and Space are never counted; dry run agrees; restore by handle -------------------
@pytest.mark.parametrize("app", [("Terminal", "com.apple.Terminal"), ("iTerm2", "com.googlecode.iterm2"),
                                 ("Google Chrome", "com.google.Chrome")])
@pytest.mark.parametrize("chord", ["cmd+t", "cmd+shift+t", "cmd+d", "cmd+shift+d", "cmd+n", "space"])
def test_new_tabs_splits_and_space_are_never_counted_or_repeated(app, chord):
    g, a = agent_rig()
    g.front = app
    res = g.tb.press_keys(chord, times="10")
    assert not res.ok and g.sent == []
    a.handle(f"press {chord.replace('+', ' ').replace('cmd', 'command')}")
    sent = list(g.sent)
    assert not a.handle("do that again nine times").ok and g.sent == sent


@pytest.mark.parametrize("chord", ["return", "delete", "cmd+t", "space", "escape"])
def test_a_dry_run_refuses_what_a_real_counted_press_refuses(chord):
    tb = Toolbox(dry_run=True)
    res = tb.press_keys(chord, times="3")
    assert not res.ok and "dry-run" in res.text
    assert tb.press_keys("tab", times="3").ok


def test_restore_never_moves_a_new_window_that_has_the_same_title():
    old = Win("TextEdit", "com.apple.TextEdit", "Doc", ORIGINAL, focused=True, handle=1)
    g = Rig(wins=[old])
    assert g.tb.snap_window("left").ok
    new = Win("TextEdit", "com.apple.TextEdit", "Doc", Rect(800, 500, 300, 200), focused=True, handle=2)
    g.be.wins = [new]  # the first window was closed and a new "Doc" opened
    assert not g.tb.snap_window("restore").ok and new.rect == Rect(800, 500, 300, 200)


def test_an_unreadable_focus_is_not_a_text_field():
    def boom():
        raise OSError("no accessibility")

    g = Rig("Notes", "com.apple.Notes")
    g.tb._focus_role = boom
    res = g.tb.edit_text("delete_prev_word", "3")
    assert not res.ok and g.sent == []


def test_restore_without_window_handles_refuses_two_windows_with_one_title():
    a = Win("Terminal", "com.apple.Terminal", "zsh", Rect(100, 100, 600, 400), focused=True)
    b = Win("Terminal", "com.apple.Terminal", "zsh", Rect(800, 500, 300, 200), focused=False)
    g = Rig(wins=[a, b])
    assert g.tb.snap_window("left").ok
    res = g.tb.snap_window("restore")
    assert not res.ok and "same title" in res.text and a.rect != Rect(100, 100, 600, 400)
