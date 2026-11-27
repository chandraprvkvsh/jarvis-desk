"""Spoken keyboard shortcuts: parsing, routing, the safety policy and the confirm flow. No real key events anywhere:
the Toolbox gets a fake sender, and `keys.send` gets a fake Quartz."""

from __future__ import annotations

import pytest

from jarvis.agent import Agent
from jarvis.handsfree import redact
from jarvis.router import Route, describe, route, route_all
from jarvis.screen import keys
from jarvis.screen.keys import Chord, assess, parse_chord
from jarvis.tools import HELP_TEXT, KEYS_PER_MIN, Toolbox


@pytest.fixture(autouse=True)
def _no_env(monkeypatch):
    for k in ("JARVIS_SCREEN_APPS", "JARVIS_SCREEN_DENY"):
        monkeypatch.delenv(k, raising=False)


def r(text):
    return route(text, sites={}, apps={})


class Rig:
    """A Toolbox with every outside thing faked: the front app, secure input, Accessibility, the clock, the sender."""

    def __init__(self, name="TextEdit", bundle="com.apple.TextEdit", **kw):
        self.sent: list[Chord] = []
        self.front = (name, bundle)
        self.secure, self.trusted, self.now = False, True, 0.0
        self.tb = Toolbox(key_sender=self.sent.append, front_app=lambda: self.front, secure=lambda: self.secure,
                          trusted=lambda: self.trusted, clock=lambda: self.now, **kw)  # fmt: skip

    def press(self, chord):
        return self.tb.press_keys(chord)

    def code(self):
        return self.tb._key_pending.code


# --- parsing --------------------------------------------------------------------------------------
@pytest.mark.parametrize("text,spec", [
    ("command s", "cmd+s"), ("Command S", "cmd+s"), ("cmd+s", "cmd+s"), ("command shift t", "cmd+shift+t"),
    ("shift command t", "cmd+shift+t"), ("control tab", "ctrl+tab"), ("option left", "opt+left"),
    ("escape", "escape"), ("esc", "escape"), ("return", "return"), ("enter", "return"), ("escape key", "escape"),
    ("tab", "tab"), ("space", "space"), ("space bar", "space"), ("delete", "delete"), ("backspace", "delete"),
    ("f5", "f5"), ("f 12", "f12"), ("command one", "cmd+1"), ("command 7", "cmd+7"), ("left arrow", "left"),
    ("command up arrow", "cmd+up"), ("command left", "cmd+left"), ("alt tab", "opt+tab"),
    ("control-tab", "ctrl+tab"),
])  # fmt: skip
def test_parse_chord_accepts_known_keys(text, spec):
    c = parse_chord(text)
    assert c is not None and c.spec == spec


@pytest.mark.parametrize("text", [
    "", "command", "command shift", "command banana", "banana", "s", "7", "a", "left", "up", "command command s",
    "command s s", "f13", "f0", "the", "command s and then t", "ctrl+", "command  ;", "control alt",
    "command rm -rf", "x" * 40, "play", "send", "power", "eject", "command space bar bar",
])  # fmt: skip
def test_parse_chord_rejects_everything_else(text):
    assert parse_chord(text) is None  # no free text as a key name; a bare letter or digit is typing, not a shortcut


def test_spec_round_trips_and_keycodes_are_the_us_layout():
    for text in ("command shift t", "control option delete", "f9", "command up arrow", "return"):
        c = parse_chord(text)
        assert parse_chord(c.spec) == c
    assert keys.KEYCODES["s"] == 1 and keys.KEYCODES["c"] == 8 and keys.KEYCODES["return"] == 36
    assert keys.KEYCODES["escape"] == 53 and keys.KEYCODES["tab"] == 48 and keys.KEYCODES["left"] == 123
    letters = "abcdefghijklmnopqrstuvwxyz"
    assert len({keys.KEYCODES[ch] for ch in letters}) == 26
    assert len({keys.KEYCODES[ch] for ch in "0123456789"}) == 10
    assert len({keys.KEYCODES[f"f{i}"] for i in range(1, 13)}) == 12
    assert keys.KEYCODES["return"] == __import__("jarvis.typers", fromlist=["x"]).KEYCODES["return"]


def test_flags_and_spoken_form():
    c = parse_chord("command shift t")
    assert c.flags == keys.FLAG_COMMAND | keys.FLAG_SHIFT and c.spoken == "command shift t"
    assert parse_chord("left arrow").spoken == "left arrow" and parse_chord("escape").flags == 0


# --- routing --------------------------------------------------------------------------------------
@pytest.mark.parametrize("said,spec", [
    ("press command s", "cmd+s"), ("Press command S.", "cmd+s"), ("press escape", "escape"),
    ("press return", "return"), ("press enter", "return"), ("press control tab", "ctrl+tab"),
    ("press the escape key", "escape"), ("computer, press command shift t", "cmd+shift+t"),
    ("undo", "cmd+z"), ("undo that", "cmd+z"), ("copy", "cmd+c"), ("copy that", "cmd+c"), ("paste", "cmd+v"),
    ("paste it", "cmd+v"), ("select all", "cmd+a"), ("new window", "cmd+n"), ("open a new window", "cmd+n"),
    ("close window", "cmd+w"), ("close this window", "cmd+w"),
])  # fmt: skip
def test_phrases_route_to_press_keys(said, spec):
    assert r(said) == Route("press_keys", {"chord": spec})
    assert route_all(said) == [Route("press_keys", {"chord": spec})]


@pytest.mark.parametrize("said", ["press play", "press the button", "press send", "press the save button",
                                  "press the equals button", "press archive", "press a", "press command banana"])
def test_ordinary_presses_stay_clicks_or_unclaimed(said):
    got = r(said)
    assert got is None or got.tool == "click"
    if said.startswith("press ") and said not in ("press a", "press command banana"):
        assert got is not None and got.tool == "click"  # "press play" is the control called Play


@pytest.mark.parametrize("said", [
    "select all the files", "select all of them", "copy the report to bob", "copy this paragraph into notes",
    "paste the link into slack", "undo the last three changes", "new window for the project", "close window number two",
    "close the window and open gmail please now", "press escape from the prompt please", "i want to press escape",
    "paste", "press", "press shift", "press command",
])  # fmt: skip
def test_sentences_are_not_claimed_as_shortcuts(said):
    got = r(said)
    if said == "paste":
        assert got == Route("press_keys", {"chord": "cmd+v"})
    else:
        assert got is None or got.tool != "press_keys"


def test_two_shortcuts_in_one_command():
    assert route_all("select all then copy") == [Route("press_keys", {"chord": "cmd+a"}),
                                                Route("press_keys", {"chord": "cmd+c"})]


def test_click_commands_are_unchanged():
    assert r("click save") == Route("click", {"target": "save"})
    assert r("tap send") == Route("click", {"target": "send"})
    assert r("select the second option").tool == "click"


# --- the log and the help line --------------------------------------------------------------------
def test_log_description_names_the_tool_only():
    for said in ("press command shift t", "undo", "press escape", "select all"):
        assert describe(route_all(said)) == "press_keys"
        assert redact(said) == "press_keys"


def test_help_text_fits_and_mentions_shortcuts():
    assert len(HELP_TEXT) <= 160 and "press command s" in HELP_TEXT


def test_press_keys_is_router_only():
    tb = Toolbox(dry_run=True)
    assert "press_keys" in tb.tools and not tb.tools["press_keys"].llm_visible
    assert "press_keys" not in {s["function"]["name"] for s in tb.schemas()}
    agent = Agent(None, tb)
    res = agent._call("press_keys", {"chord": "cmd+s"}, [], from_llm=True)  # the model cannot call it
    assert not res.ok and "unknown tool" in res.text


# --- the policy -----------------------------------------------------------------------------------
@pytest.mark.parametrize("text", ["command shift q", "control command q", "command option shift q",
                                  "command option shift delete"])
def test_lock_and_logout_combos_are_refused(text):
    assert assess(parse_chord(text)).kind == "refuse"


@pytest.mark.parametrize("text", [
    "command q", "command w", "command delete", "command option escape", "command shift delete",
    "command shift w", "command control f", "command control space", "control command left",
])  # fmt: skip
def test_risky_chords_need_a_spoken_confirm(text):
    assert assess(parse_chord(text), "TextEdit", "com.apple.TextEdit").kind == "confirm"


@pytest.mark.parametrize("text", ["command s", "command z", "command c", "command v", "command a", "command n",
                                  "command t", "escape", "tab", "control tab", "space", "f5", "command left",
                                  "option delete", "shift tab"])
def test_ordinary_chords_are_allowed_in_a_text_editor(text):
    assert assess(parse_chord(text), "TextEdit", "com.apple.TextEdit").kind == "allow"


@pytest.mark.parametrize("name,bundle", [
    ("Google Chrome", "com.google.Chrome"), ("Safari", "com.apple.Safari"), ("Firefox", "org.mozilla.firefox"),
    ("Brave Browser", "com.brave.Browser"), ("Arc", "company.thebrowser.Browser"), ("Mail", "com.apple.mail"),
    ("Microsoft Outlook", "com.microsoft.Outlook"), ("Spark", "com.readdle.smartemail-Mac"),
    ("Slack", "com.tinyspeck.slackmacgap"), ("Messages", "com.apple.MobileSMS"),
])  # fmt: skip
def test_return_could_submit_so_it_is_confirmed_in_browsers_mail_and_chat(name, bundle):
    assert assess(parse_chord("return"), name, bundle).kind == "confirm"
    assert assess(parse_chord("enter"), "", bundle).kind == "confirm"
    assert assess(parse_chord("command return"), name, bundle).kind == "confirm"
    assert assess(parse_chord("escape"), name, bundle).kind == "allow"


def test_return_is_fine_where_it_only_starts_a_new_line_or_selects():
    assert assess(parse_chord("return"), "TextEdit", "com.apple.TextEdit").kind == "allow"
    assert assess(parse_chord("return"), "Finder", "com.apple.finder").kind == "allow"


def test_delete_key_in_a_mail_app_is_confirmed():
    assert assess(parse_chord("delete"), "Mail", "com.apple.mail").kind == "confirm"
    assert assess(parse_chord("delete"), "TextEdit", "com.apple.TextEdit").kind == "allow"


# --- the tool: sending ----------------------------------------------------------------------------
def test_an_allowed_chord_is_sent_once_and_spoken():
    rig = Rig()
    res = rig.press("cmd+s")
    assert res.ok and rig.sent == [parse_chord("command s")]
    assert res.spoken == "Pressed command s." and not res.untrusted


def test_unknown_chord_sends_nothing():
    rig = Rig()
    for bad in ("", "banana", "command banana", "s", "cmd+", "rm -rf /"):
        assert not rig.press(bad).ok
    assert rig.sent == []


@pytest.mark.parametrize("name,bundle", [
    ("Terminal", "com.apple.Terminal"), ("iTerm2", "com.googlecode.iterm2"), ("1Password", "com.1password.1password"),
    ("System Settings", "com.apple.systempreferences"), ("", ""),
])  # fmt: skip
def test_denied_or_unknown_front_app_gets_no_keys(name, bundle):
    rig = Rig(name, bundle)
    res = rig.press("cmd+v")
    assert not res.ok and rig.sent == []
    in_term = "Not in a terminal. Say control c, escape, or next tab."
    assert res.spoken == (in_term if "Term" in name else "Not in this app.")


def test_allow_list_env_applies(monkeypatch):
    monkeypatch.setenv("JARVIS_SCREEN_APPS", "notes")
    rig = Rig("TextEdit", "com.apple.TextEdit")
    assert not rig.press("cmd+s").ok and rig.sent == []
    rig.front = ("Notes", "com.apple.Notes")
    assert rig.press("cmd+s").ok and len(rig.sent) == 1


def test_no_keys_in_secure_input():
    rig = Rig()
    rig.secure = True
    res = rig.press("cmd+v")
    assert not res.ok and "password" in res.text and rig.sent == []


def test_secure_input_is_checked_again_when_a_confirm_is_answered():
    rig = Rig()
    rig.press("cmd+q")
    rig.secure = True
    res = rig.tb.answer_pending(f"confirm {rig.code()}")
    assert not res.ok and rig.sent == []


def test_missing_accessibility_sends_nothing():
    rig = Rig()
    rig.trusted = False
    res = rig.press("cmd+s")
    assert not res.ok and "Accessibility" in res.text and rig.sent == []


def test_sender_failure_is_reported_not_raised():
    def boom(_):
        raise OSError("no")

    rig = Rig()
    rig.tb._key_sender = boom
    res = rig.press("cmd+s")
    assert not res.ok and res.spoken == "I couldn't press the keys."


@pytest.mark.parametrize("chord", ["cmd+shift+q", "cmd+ctrl+q", "cmd+opt+shift+q", "cmd+opt+shift+delete"])
def test_lock_and_logout_never_send_even_with_a_confirm(chord):
    rig = Rig()
    res = rig.press(chord)
    assert not res.ok and rig.sent == [] and rig.tb._key_pending is None and "won't" in res.text


def test_rate_limit():
    rig = Rig()
    for _ in range(KEYS_PER_MIN):
        assert rig.press("cmd+s").ok
    assert not rig.press("cmd+s").ok and len(rig.sent) == KEYS_PER_MIN
    rig.now = 61.0
    assert rig.press("cmd+s").ok


def test_dry_run_sends_nothing_and_reads_no_app():
    def no_app():
        raise AssertionError("a dry run must not look at the front app")

    sent = []
    tb = Toolbox(dry_run=True, key_sender=sent.append, front_app=no_app, secure=no_app, trusted=no_app)
    assert tb.press_keys("cmd+s").text == "[dry-run] press command s"
    assert "would ask to confirm" in tb.press_keys("cmd+q").text
    refused = tb.press_keys("cmd+shift+q")
    assert not refused.ok and "refuse" in refused.text
    assert not tb.press_keys("banana").ok and sent == [] and tb._key_pending is None


def test_no_screen_stand_in_refuses_keys():
    class Off:  # the cli's --no-screen stand-in has no backend and no key support
        pending = None

    rig = Rig(screen=Off())
    res = rig.press("cmd+s")
    assert not res.ok and rig.sent == []


# --- the confirm flow -----------------------------------------------------------------------------
def test_quit_asks_first_and_sends_only_with_the_right_code():
    rig = Rig()
    res = rig.press("cmd+q")
    assert not res.ok and rig.sent == [] and rig.tb.has_pending
    assert "confirm" in res.spoken and rig.code() in res.spoken
    code = rig.code()
    assert rig.tb.would_answer(f"confirm {code}")
    done = rig.tb.answer_pending(f"confirm {code}")
    assert done.ok and rig.sent == [parse_chord("command q")] and not rig.tb.has_pending
    assert rig.tb.answer_pending(f"confirm {code}") is None  # a replay cannot press it a second time
    assert len(rig.sent) == 1


@pytest.mark.parametrize("wrong", ["confirm", "confirm 0", "yes confirm"])
def test_wrong_or_bare_confirm_cancels(wrong):
    rig = Rig()
    rig.press("cmd+w")
    res = rig.tb.answer_pending(wrong)
    assert not res.ok and "wrong code" in res.text and rig.sent == [] and not rig.tb.has_pending


def test_cancel_and_other_commands_drop_the_question():
    rig = Rig()
    rig.press("cmd+q")
    assert rig.tb.answer_pending("cancel").text == "Cancelled." and not rig.tb.has_pending
    rig.press("cmd+q")
    code = rig.code()
    assert rig.tb.answer_pending("open gmail") is None and not rig.tb.has_pending
    assert rig.tb.answer_pending(f"confirm {code}") is None  # the question is gone: a late code does nothing
    assert rig.sent == []


def test_the_question_expires():
    rig = Rig()
    rig.press("cmd+q")
    code = rig.code()
    rig.now = 13.0
    assert rig.tb.answer_pending(f"confirm {code}") is None and rig.sent == []


def test_another_app_in_front_drops_the_question():
    rig = Rig()
    rig.press("cmd+q")
    code = rig.code()
    rig.front = ("Notes", "com.apple.Notes")
    res = rig.tb.answer_pending(f"confirm {code}")
    assert not res.ok and rig.sent == []


def test_the_front_app_becoming_denied_blocks_a_confirmed_press():
    rig = Rig()
    rig.press("cmd+q")
    code = rig.code()
    rig.front = ("Terminal", "com.apple.Terminal")
    assert not rig.tb.answer_pending(f"confirm {code}").ok and rig.sent == []


def test_return_in_a_browser_waits_for_the_code_and_in_a_text_editor_does_not():
    rig = Rig("Google Chrome", "com.google.Chrome")
    res = rig.press("return")
    assert not res.ok and rig.sent == [] and "confirm" in res.spoken
    assert rig.tb.answer_pending(f"confirm {rig.code()}").ok and [c.key for c in rig.sent] == ["return"]
    editor = Rig()
    assert editor.press("return").ok and len(editor.sent) == 1


def test_a_click_question_and_a_key_question_replace_each_other():
    rig = Rig()
    rig.press("cmd+q")
    assert rig.tb.has_pending
    rig.tb._screen = type("S", (), {"pending": None, "backend": object(),
                                    "click": lambda self, t: type("R", (), {"ok": True, "text": "", "spoken": ""})()})()
    rig.tb.click("send")
    assert rig.tb._key_pending is None and not rig.tb.has_pending


# --- through the Agent: no model, a fake sender ---------------------------------------------------
def test_agent_runs_a_shortcut_and_a_confirm_without_the_model():
    rig = Rig()
    agent = Agent(None, rig.tb)
    ok = agent.handle("press command s")
    assert ok.ok and ok.spoken == "Pressed command s." and ok.calls == ['press_keys({"chord": "cmd+s"})']
    asked = agent.handle("press command q")
    assert not asked.ok and "confirm" in asked.spoken and len(rig.sent) == 1
    done = agent.handle(f"confirm {rig.code()}")
    assert done.ok and [c.spec for c in rig.sent] == ["cmd+s", "cmd+q"]


def test_agent_stops_a_chain_at_a_key_question():
    rig = Rig()
    res = Agent(None, rig.tb).handle("close window and then copy")
    assert not res.ok and rig.sent == [] and "Stopped at step 1 of 2" in res.text


# --- send(): the Quartz events --------------------------------------------------------------------
class FakeQuartz:
    kCGHIDEventTap = "tap"

    def __init__(self, fail_second=False):
        self.events: list[dict] = []
        self.fail_second, self.posts = fail_second, 0

    def CGEventCreateKeyboardEvent(self, src, code, down):  # noqa: N802
        ev = {"code": code, "down": down, "flags": None}
        self.events.append(ev)
        return ev

    def CGEventSetFlags(self, ev, flags):  # noqa: N802
        ev["flags"] = flags

    def CGEventPost(self, tap, ev):  # noqa: N802
        self.posts += 1
        if self.fail_second and self.posts == 2:
            raise RuntimeError("post failed")
        assert tap == "tap"


def test_send_posts_down_then_up_with_the_flags_on_both():
    q = FakeQuartz()
    keys.send(parse_chord("command shift t"), quartz=q, sleep=lambda s: None)
    want = keys.FLAG_COMMAND | keys.FLAG_SHIFT
    assert q.events == [{"code": keys.KEYCODES["t"], "down": True, "flags": want},
                        {"code": keys.KEYCODES["t"], "down": False, "flags": want},
                        {"code": keys.KEYCODES["t"], "down": False, "flags": 0}]  # the last one: see the next test


def test_a_modified_chord_ends_with_a_flag_free_release_so_no_modifier_stays_held():
    """Observed behaviour on macOS: after a key-up that still carries Control, the system input state keeps Control held
    (every later click becomes a Control-click). A final flag-free release leaves nothing held."""
    q = FakeQuartz()
    keys.send(parse_chord("control tab"), quartz=q, sleep=lambda s: None)
    assert q.events[-1] == {"code": keys.KEYCODES["tab"], "down": False, "flags": 0}
    assert [e["down"] for e in q.events] == [True, False, False]


def test_a_chord_without_modifiers_posts_only_down_and_up():
    q = FakeQuartz()
    keys.send(parse_chord("escape"), quartz=q, sleep=lambda s: None)
    assert [e["down"] for e in q.events] == [True, False]


def test_send_a_plain_key_sets_flags_to_zero_explicitly():
    q = FakeQuartz()
    keys.send(parse_chord("escape"), quartz=q, sleep=lambda s: None)
    assert [e["flags"] for e in q.events] == [0, 0] and q.events[0]["code"] == 53


def test_send_releases_with_cleared_flags_if_the_release_fails():
    q = FakeQuartz(fail_second=True)
    with pytest.raises(RuntimeError):
        keys.send(parse_chord("command s"), quartz=q, sleep=lambda s: None)
    assert q.events[-1] == {"code": keys.KEYCODES["s"], "down": False, "flags": 0}
