# ruff: noqa: E501
"""Voice UX in terminals: full window lists, "open claude" opens the app, focus a terminal by title, "type into the codex
terminal", a new terminal window, help by front app, "list my commands", wake-word prompts, spread wording and the
"needs the wake word" cue. Fakes only: nothing moves, types or launches on the real Mac."""

from __future__ import annotations

import json
import subprocess

import pytest

from jarvis import custom
from jarvis.agent import Agent, ToolResult, speakable
from jarvis.desktops import Desktops, Layout
from jarvis.handsfree import HandsFree, unparsed_type_into, window_type_request
from jarvis.router import route, route_all
from jarvis.tools import _HELP, HELP_TEXT, Toolbox
from jarvis.windows import Rect, Win, parse_window_command

np = pytest.importorskip("numpy")

SCREEN = [Rect(0, 0, 1600, 1000)]


def win(x, title, app="Terminal", bundle="com.apple.Terminal", focused=False):
    return Win(app, bundle, title, Rect(x, 40, 500, 400), focused=focused)


class Backend:
    def __init__(self, wins, front="com.apple.Terminal"):
        self.wins, self.front, self.focused = wins, front, []

    def trusted(self):
        return True

    def screens(self):
        return list(SCREEN)

    def windows(self, bundles, name):
        return [w for w in self.wins if bundles is None or w.bundle in bundles]

    def move(self, w, rect):
        return True

    def focus(self, w):
        self.focused.append(w.title)
        self.front = w.bundle
        return True

    def front_bundle(self):
        return self.front


def three():
    return [win(0, "zsh - claude --help"), win(520, "codex - review"),
            win(1040, "zsh - claude resume", app="iTerm2", bundle="com.googlecode.iterm2")]


def tb(wins=None, **kw):
    return Toolbox(lambda a: subprocess.CompletedProcess(a, 0, "", ""), windows=Backend(wins if wins is not None else three()),
                   sleep=lambda s: None, **kw)  # fmt: skip


# --- (2) list results are printed whole, never spoken ------------------------------------------------------------
def test_list_terminals_prints_every_window_but_speaks_only_the_count():
    agent = Agent(None, tb())
    res = agent.handle("list terminals")
    lines = res.text.splitlines()
    assert len(lines) == 3 and lines[1].startswith("2: Terminal - codex")
    assert res.untrusted and res.spoken.startswith("3 terminal windows") and "codex" not in res.spoken


def test_a_long_list_is_capped_per_line_and_in_total():
    many = [win(i * 10, "t" * 200 + str(i)) for i in range(24)]
    res = Agent(None, tb(many)).handle("list terminals")
    assert len(res.text.splitlines()) == 24 and all(len(ln) <= 120 for ln in res.text.splitlines())


def test_ordinary_results_still_keep_only_their_first_line():
    assert speakable([ToolResult(True, "a\nb")]) == "a"
    assert speakable([ToolResult(True, "a\nb", listing=True), ToolResult(True, "c")]) == "a\nc"


# --- (3) open claude --------------------------------------------------------------------------------------------
APPS = {"claude": "Claude", "github desktop": "GitHub Desktop", "calendar": "Calendar"}


@pytest.mark.parametrize("said", ["open claude", "open the claude app", "open claude desktop", "launch claude app",
                                  "open claude desktop app"])
def test_open_claude_opens_the_installed_app(said, monkeypatch):
    monkeypatch.setattr("jarvis.router.installed_apps", lambda *a, **k: APPS)
    assert [(r.tool, r.args) for r in route_all(said)] == [("open_app", {"name": "Claude"})], said


def test_the_site_stays_the_site(monkeypatch):
    monkeypatch.setattr("jarvis.router.installed_apps", lambda *a, **k: APPS)
    assert route_all("open claude.ai")[0].args == {"url": "https://claude.ai"}
    assert route_all("open calendar")[0].tool == "open_url"  # Google Calendar: a different product from Calendar.app
    assert route_all("open github desktop")[0].args == {"name": "GitHub Desktop"}


def test_without_the_app_open_claude_is_the_site_and_claude_desktop_opens_nothing(monkeypatch):
    monkeypatch.setattr("jarvis.router.installed_apps", lambda *a, **k: {})
    assert route_all("open claude")[0].tool == "open_url"
    assert route_all("open claude desktop") is None  # never claude.ai plus the Desktop folder
    assert [r.tool for r in route_all("open documents and desktop")] == ["open_folder", "open_folder"]


def test_your_own_site_named_claude_still_wins(monkeypatch, tmp_path):
    monkeypatch.setattr("jarvis.router.installed_apps", lambda *a, **k: APPS)
    f = tmp_path / "sites.json"
    f.write_text(json.dumps({"claude": "https://claude.ai/project/x"}))
    monkeypatch.setattr("jarvis.tools.SITES_FILE", f)
    assert route_all("open claude")[0].tool == "open_url"


# --- (4) focus by title, and "type into the codex terminal" -------------------------------------------------------
# "switch to the codex terminal" and "go to the claude one" moved to focus_session (terminal sessions): they
# now find the tab by the program running in it, and use the title only when the terminals cannot be read. The title
# grammar itself is unchanged for every other word.
@pytest.mark.parametrize("said,title", [("switch to the vim terminal", "vim"), ("go to the server one", "server"),
                                        ("terminal with codex", "codex"), ("focus the terminal running codex", "codex")])
def test_title_grammar(said, title):
    r = route(said, sites={}, apps={})
    assert (r.tool, r.args) == ("focus_window", {"app": "terminals", "which": "next", "title": title})


@pytest.mark.parametrize("said,kind", [("switch to the codex terminal", "codex"), ("go to the claude one", "claude")])
def test_claude_and_codex_terminals_are_found_by_session_first(said, kind):
    r = route(said, sites={}, apps={})
    assert (r.tool, r.args) == ("focus_session", {"kind": kind})


@pytest.mark.parametrize("said", ["the big one", "switch to the next one", "go to the first one", "switch to terminal"])
def test_no_title_from_position_words(said):
    assert parse_window_command(said.replace("the ", "")) is None or "title" not in parse_window_command(said.replace("the ", ""))[1]


def test_focus_by_title_only_when_exactly_one_matches():
    t = tb()
    res = t.focus_window("terminals", "next", title="codex")
    assert res.ok and t._windows.focused == ["codex - review"] and res.spoken == "Window 2 of 3."
    res = t.focus_window("terminals", "next", title="claude")
    assert not res.ok and "numbers 1 and 3" in res.text and "claude" not in res.spoken
    assert t._windows.focused == ["codex - review"]
    res = t.focus_window("terminals", "next", title="vim")
    assert not res.ok and "list terminals" in res.text
    assert t.focus_window("terminals", "next", title="iterm2").ok  # the app name counts too
    assert not t.focus_window("terminals", "next", title="x" * 61).ok


def test_type_into_shapes():
    assert tuple(window_type_request("type into terminal two yes")) == ("terminals", "2", "yes")
    w = window_type_request("type into the codex terminal yes")
    assert (w.title, w.text) == ("codex", "yes")
    w = window_type_request("in the codex terminal, type git status")
    assert (w.title, w.which, w.text) == ("codex", "next", "git status")
    assert tuple(window_type_request("in terminal two, type ls")) == ("terminals", "2", "ls")
    assert window_type_request("in this terminal, type ls") is None
    assert unparsed_type_into("type into the terminal with codex yes")
    assert not unparsed_type_into("type hello there") and not unparsed_type_into("type into terminal two yes")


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
    def record(self, *a, **k):
        pass


class Clock:
    t = 100.0

    def __call__(self):
        return self.t


def hands(*texts, toolbox=None, front=lambda: "com.apple.Terminal", session_s=0.0):
    fb, typer = FB(), Typer()
    box = toolbox or tb()
    ctl = HandsFree(STT(*texts), Agent(None, box), typer, fb, Log(), wake="mac", frontmost=front, clock=Clock(),
                    session_s=session_s)  # fmt: skip
    return ctl, fb, typer, box


def say(ctl):
    return ctl.on_utterance(np.zeros(4, dtype="float32"))


class Unreadable:
    """A sessions probe that cannot read the terminals (no Automation): "type into the codex terminal" then falls back
    to the title, and says so. With readable terminals the tab is found by process (tests/test_session_typing.py)."""

    def sessions(self, until=None):
        from jarvis.sessions import Probe, ProbeError

        return Probe([], [ProbeError("com.apple.Terminal", "timeout", "Terminal did not answer", "Say it again.")])


def test_type_into_the_codex_terminal_focuses_it_then_types_only_the_text():
    ctl, fb, typer, box = hands("Mac, type into the codex terminal yes", toolbox=tb(sessions=Unreadable()))
    say(ctl)
    assert box._windows.focused == ["codex - review"] and typer.typed == ["yes"]
    assert "I matched by title." in fb.said


def test_an_unreadable_type_into_is_refused_not_typed():
    ctl, fb, typer, box = hands("Mac, type into the terminal with codex yes")
    out = say(ctl)
    assert typer.typed == [] and "which window" in out.detail and fb.cues == ["error"]


def test_an_ambiguous_title_types_nothing():
    ctl, fb, typer, box = hands("Mac, type into the claude terminal yes")
    say(ctl)
    assert typer.typed == [] and box._windows.focused == []


# --- (5) new terminal window ---------------------------------------------------------------------------------------
@pytest.mark.parametrize("said,app", [("new terminal window", ""), ("open a new terminal", ""), ("new iterm window", "iterm"),
                                      ("open a new iterm2 window", "iterm"), ("new terminal", "")])
def test_new_terminal_window_grammar(said, app):
    r = route(said, sites={}, apps={})
    assert (r.tool, r.args) == ("new_terminal_window", {"app": app})


def test_new_terminal_window_uses_the_existing_opener(monkeypatch):
    t = tb(frontmost=lambda: "com.googlecode.iterm2")
    got = []
    monkeypatch.setattr(t, "_open_terminal_window", lambda c: got.append(c.bundle))
    assert t.new_terminal_window().ok and got == ["com.googlecode.iterm2"]
    t = tb(frontmost=lambda: "com.google.Chrome")
    monkeypatch.setattr(t, "_open_terminal_window", lambda c: got.append(c.bundle))
    assert t.new_terminal_window().ok and got[-1] == "com.apple.Terminal"
    assert not t.new_terminal_window("ghostty").ok


def test_new_terminal_window_failure_is_passed_on(monkeypatch):
    t = tb()
    monkeypatch.setattr(t, "_open_terminal_window", lambda c: ToolResult(False, "no new window", spoken="No."))
    assert not t.new_terminal_window("terminal").ok


def test_new_window_needs_the_wake_word():
    ctl, fb, typer, box = hands("Mac, open notes.", "new terminal window", session_s=600.0)
    say(ctl)
    out = say(ctl)
    assert out.kind == "ignored" and "wake word" in out.detail and fb.cues[-1] == "nothing"


# --- (6) help and list my commands --------------------------------------------------------------------------------
def test_help_depends_on_the_front_app_and_names_the_wake_word():
    for bundle, word in (("com.apple.Terminal", "interrupt"), ("com.google.Chrome", "gmail tab"), ("com.apple.Notes", "desktop two")):
        res = tb(frontmost=lambda b=bundle: b).show_help()
        assert word in res.text and "jarvis" in res.text and "computer" not in res.text
    t = tb(frontmost=lambda: None)
    assert t.show_help().text == HELP_TEXT
    t.wake = "jarvis"
    assert "Say jarvis, then" in t.show_help().text
    assert "desktop" in t.show_help("desktop").text and "pane" in t.show_help("tab").text
    t.wake = ""
    assert "{wake}" not in t.show_help().text and "Say:" in t.show_help().text


def test_every_help_line_fits_the_spoken_limit():
    from jarvis.agent import MAX_REPLY_LINE
    from jarvis.tools import HELP_WAKE_ROOM

    for text in _HELP.values():  # the cap speakable() really applies, with room for a wake word up to HELP_WAKE_ROOM
        assert len(text.format(wake="w" * HELP_WAKE_ROOM)) <= MAX_REPLY_LINE and "\n" not in text


@pytest.mark.parametrize("bundle", ["com.apple.Terminal", "com.google.Chrome", "com.apple.Notes", None])
@pytest.mark.parametrize("wake", ["mac", "hey computer", "", "abracadabra open sesame please"])
def test_what_can_i_say_is_heard_whole_through_the_agent(bundle, wake):
    t = tb(frontmost=lambda: bundle)
    t.wake = wake
    res = Agent(None, t).handle("what can I say")
    assert res.ok and res.text.endswith(".") and len(res.text) <= 120, res.text  # never cut mid-word
    if len(wake) <= 12:  # every item is there; a longer wake word drops whole items instead of cutting one
        kind = {"com.apple.Terminal": "terminal", "com.google.Chrome": "browser"}.get(bundle or "", "")
        full = _HELP[kind].format(wake=wake) if wake else t.show_help().text
        assert res.text == full


def test_every_item_in_the_help_is_a_command_the_router_knows():
    import re as _re

    for kind, text in _HELP.items():
        body = text.split("then: ", 1)[1].rstrip(".").split(". ")[0]
        for item in body.split("; "):
            if item in ("open an app or site", "open a site"):
                continue
            assert route_all(item.removeprefix("or ")), (kind, item)
        assert not _re.search(r"\{(?!wake\})", text)


def test_type_into_a_window_types_once_so_the_next_wake_word_command_runs():
    sent = []
    box = tb(key_sender=sent.append, front_app=lambda: ("Terminal", "com.apple.Terminal"), trusted=lambda: True,
             secure=lambda: False, frontmost=lambda: "com.apple.Terminal", sessions=Unreadable())  # fmt: skip
    ctl, fb, typer, box = hands("Mac, type into the codex terminal yes", "Mac, interrupt", toolbox=box)
    first = say(ctl)
    assert (first.kind, first.detail) == ("dictation_stopped", "once") and not ctl.session.active
    second = say(ctl)
    assert typer.typed == ["yes"]  # "mac, interrupt" was NOT typed as text
    assert second.kind == "command" and [c.spec for c in sent] == ["ctrl+c"], second.detail


def test_plain_type_still_keeps_dictating():
    ctl, fb, typer, box = hands("Mac, type hello there", "and more words", front=lambda: "com.apple.Notes")
    say(ctl)
    assert ctl.session.active
    say(ctl)
    assert typer.typed == ["Hello there", " and more words"] and ctl.session.active


def test_without_a_wake_word_prompts_name_none():
    from jarvis.handsfree import with_wake

    ctl, fb, typer, box = hands(toolbox=tb(frontmost=lambda: "com.apple.Notes"))
    ctl2 = HandsFree(STT(), Agent(None, box), Typer(), FB(), Log(), wake="", frontmost=lambda: None, clock=Clock())
    assert ctl2.agent.toolbox.wake == ""
    assert box.show_help().text.startswith("Say: ") and "," not in box.show_help().text.split(":")[0]
    assert with_wake("Click Send? Say jarvis, confirm 4.", "") == "Click Send? Say confirm 4."
    assert with_wake("Say 'jarvis, two'.", "") == "Say 'two'."
    assert with_wake("A jarvis, I mean.", "") == "A jarvis, I mean."


def test_a_confirm_prompt_without_a_wake_word_says_just_confirm():
    sent = []
    box = tb(key_sender=sent.append, front_app=lambda: ("TextEdit", "com.apple.TextEdit"), trusted=lambda: True,
             secure=lambda: False, frontmost=lambda: "com.apple.TextEdit")  # fmt: skip
    HandsFree(STT(), Agent(None, box), Typer(), FB(), Log(), wake="", frontmost=lambda: None, clock=Clock())
    res = Agent(None, box).handle("press command q")
    assert "Say 'confirm " in res.text and "mac" not in res.text and sent == []


def test_new_terminal_window_failure_does_not_claim_it_typed(monkeypatch):
    class Be(Backend):
        def windows(self, bundles, name):
            return []

    t = Toolbox(lambda a: subprocess.CompletedProcess(a, 0, "", ""), windows=Be([]), sleep=lambda s: None,
                frontmost=lambda: "com.apple.Terminal", key_sender=lambda c: None)  # fmt: skip
    res = Agent(None, t).handle("new terminal window")
    assert not res.ok and "no new terminal window appeared" in res.text and "typed" not in res.text


def test_close_tab_in_terminal_says_it_closes_the_tab():
    sent = []
    for front, word in ((("Terminal", "com.apple.Terminal"), "closes this tab"),
                        (("iTerm2", "com.googlecode.iterm2"), "closes this pane"),
                        (("TextEdit", "com.apple.TextEdit"), "closes the window")):
        box = tb(key_sender=sent.append, front_app=lambda f=front: f, trusted=lambda: True, secure=lambda: False,
                 frontmost=lambda f=front: f[1])  # fmt: skip
        res = Agent(None, box).handle("close tab" if front[0] != "TextEdit" else "press command w")
        assert not res.ok and word in res.text, res.text
    assert sent == []


def test_help_topic_grammar():
    assert route("help with desktops", sites={}, apps={}).args == {"topic": "desktop"}
    assert route("terminal help", sites={}, apps={}).args == {"topic": "terminal"}


@pytest.mark.parametrize("said", ["list my commands", "what are my commands", "Mac list my commands", "my commands",
                                  "show me my custom commands"])
def test_list_my_commands_grammar(said):
    said = said.removeprefix("Mac ")
    assert route_all(said)[0].tool == "list_my_commands"
    assert route_all("list commands")[0].tool == "show_help"  # without "my": the general help


def test_list_my_commands_shows_phrases_never_run_values():
    custom.COMMANDS_FILE.write_text(json.dumps({
        "claude help": {"run": "claude --help SECRET_TOKEN"},
        **{f"phrase number {i}": {"open": "notes"} for i in range(20)}}))
    custom._cache.clear()
    res = Agent(None, tb()).handle("list my commands")
    assert "claude help" in res.text and "SECRET" not in res.text and "dangerously" not in res.text
    assert len(res.text.splitlines()) == 22 and len(res.spoken) <= 160 and "and more" in res.spoken
    assert "SECRET" not in res.spoken


def test_list_my_commands_with_none():
    assert "no commands of your own" in tb().list_my_commands().text


def test_key_confirm_prompts_say_the_wake_word():
    sent = []
    t = Toolbox(lambda a: None, key_sender=sent.append, front_app=lambda: ("TextEdit", "com.apple.TextEdit"),
                secure=lambda: False, trusted=lambda: True)  # fmt: skip
    res = t.press_keys("cmd+q")
    assert "Say jarvis, confirm" in res.spoken and "'jarvis, confirm" in res.text and "computer" not in res.text
    ctl, *_ = hands(toolbox=t)
    t.wake = "mac"
    ctl2 = HandsFree(STT(), Agent(None, t), Typer(), FB(), Log(), wake="jarvis")
    assert ctl2.agent.toolbox.wake == "jarvis" and "Say jarvis, confirm" in t.press_keys("cmd+q").spoken


# --- (7) spread wording and the cue -------------------------------------------------------------------------------
class Desk:
    def __init__(self):
        self.lay = Layout((1, 2, 3), 1)
        self.held = None

    def layout(self):
        return self.lay

    def step(self, d):
        i = self.lay.spaces.index(self.lay.active) + d
        if not 0 <= i < len(self.lay.spaces):
            return False
        self.lay = Layout(self.lay.spaces, self.lay.spaces[i])
        return True

    def window_space(self, w):
        return self.lay.active

    def drag_begin(self, w):
        return True

    def drag_end(self):
        pass

    def add_space(self):
        self.lay = Layout((*self.lay.spaces, max(self.lay.spaces) + 1), self.lay.active)
        return True

    def elsewhere(self, b, n):
        return []


def test_spread_says_which_window_went_to_which_desktop():
    r = Desktops(Desk(), sleep=lambda s: None).spread([win(0, "a"), win(10, "b", app="iTerm2")])
    assert r.ok and "windows 2 to 2" not in r.text
    assert "Terminal window 1 stays on desktop 1" in r.text and "iTerm2 window 2 to desktop 4" in r.text
    assert "a" not in r.spoken.split()  # titles are never spoken


def test_a_wakeless_known_command_in_the_window_cues_but_everyday_words_do_not():
    ctl, fb, typer, box = hands("Mac, open notes.", "put each terminal on its own desktop", "yes", "stop it",
                                front=lambda: "com.apple.Notes", session_s=600.0)  # fmt: skip
    say(ctl)
    cues = len(fb.cues)
    assert say(ctl).kind == "ignored" and fb.cues[cues:] == ["nothing"]
    assert say(ctl).kind == "ignored" and say(ctl).kind == "ignored" and fb.cues[cues:] == ["nothing"]


def test_ambient_custom_keys_never_send_terminal_keys():
    custom.COMMANDS_FILE.write_text(json.dumps({"halt": {"keys": "ctrl+c", "ambient": True},
                                                "save it": {"keys": "cmd+s", "ambient": True}}))
    custom._cache.clear()
    ctl, fb, typer, box = hands("Mac, open notes.", front=lambda: "com.apple.Terminal", session_s=600.0)
    assert not ctl._window_accepts("halt")
    ctl2, *_ = hands(front=lambda: "com.apple.TextEdit", session_s=600.0)
    assert ctl2._window_accepts("halt") and ctl._window_accepts("save it")


def test_terminal_keys_never_run_without_the_wake_word():
    ctl, fb, typer, box = hands(session_s=600.0)
    for said in ("interrupt", "escape", "press enter", "press one", "yes", "stop it"):
        assert not ctl._window_accepts(said), said
