# ruff: noqa: E501
"""Custom voice commands: your own phrase -> a command typed in a terminal, a shortcut, or something to open.

Nothing here types or presses a real key: the Toolbox is given a fake typer, a fake key sender and a fake window
backend. The rules under test are the safety ones: the wake word, what is allowed without it, where text may be typed,
when Return is pressed, and that the model can never reach any of it."""

import json
import os
import stat
import subprocess

import pytest

from jarvis import custom
from jarvis.agent import Agent
from jarvis.custom import TERMINAL_APPS, Custom, find, parse_entry
from jarvis.router import normalize, route_all
from jarvis.tools import Toolbox
from jarvis.typers import TERMINALS
from jarvis.windows import Rect, Win

TERM = "com.apple.Terminal"
EDITOR = "com.apple.TextEdit"  # an app where spoken key presses are allowed (terminals are on the deny-list)


@pytest.fixture
def cfile(tmp_path, monkeypatch):
    p = tmp_path / "commands.json"
    monkeypatch.setattr(custom, "COMMANDS_FILE", p)
    custom._cache.clear()
    return p


def write(p, data):
    p.write_text(json.dumps(data), encoding="utf-8")
    custom._cache.clear()


HELP_COMMAND = {"run": "claude --help", "in": "new", "enter": True}


# --- parsing and validation ----------------------------------------------------------------------------------------
def test_a_run_entry_has_safe_defaults():
    c = parse_entry("Claude  HELP", {"run": "claude --help"})
    assert isinstance(c, Custom)
    assert (c.phrase, c.kind, c.where, c.enter, c.ambient, c.app) == ("claude help", "run", "front", False, False, "terminal")
    assert c.value == "claude --help"


def test_a_run_entry_can_ask_for_a_new_window_and_return():
    c = parse_entry("claude help", HELP_COMMAND)
    assert (c.where, c.enter, c.bundle) == ("new", True, TERM)
    assert parse_entry("claude help", {"run": "claude", "in": "new", "app": "iTerm"}).bundle == "com.googlecode.iterm2"


def test_keys_and_open_entries():
    k = parse_entry("next tab", {"keys": "ctrl+tab", "ambient": True})
    assert (k.kind, k.chords, k.ambient) == ("keys", ("ctrl+tab",), True)
    k2 = parse_entry("go home", {"keys": ["cmd+l", "control tab"]})
    assert k2.chords == ("cmd+l", "ctrl+tab")
    assert parse_entry("two keys", {"keys": "cmd+k, cmd+l"}).chords == ("cmd+k", "cmd+l")
    o = parse_entry("standup", {"open": "https://meet.google.com/abc-defg-hij"})
    assert (o.kind, o.value) == ("open", "https://meet.google.com/abc-defg-hij")
    assert parse_entry("my downloads", {"open": "downloads"}).kind == "open"
    assert parse_entry("write", {"open": "Visual Studio Code"}).value == "Visual Studio Code"


@pytest.mark.parametrize(
    "phrase, entry, why",
    [
        ("claude help", {"run": "x", "ambient": True}, "wake word"),  # a run command is never ambient
        ("", {"run": "x"}, "words"),
        ("one two three four five six seven eight nine", {"run": "x"}, "words"),
        ("confirm 4", {"run": "x"}, "answers"),
        ("confirm", {"run": "x"}, "answers"),
        ("cancel", {"run": "x"}, "answers"),
        ("yes", {"run": "x"}, "answers"),
        ("two", {"run": "x"}, "answers"),
        ("7", {"run": "x"}, "answers"),
        ("stop listening", {"run": "x"}, "answers"),
        ("go to sleep", {"keys": "ctrl+tab"}, "answers"),
        ("claude help", {}, "exactly one"),
        ("claude help", {"run": "x", "keys": "ctrl+tab"}, "exactly one"),
        ("claude help", "claude --help", "object"),
        ("claude help", {"run": ""}, "one line"),
        ("claude help", {"run": "   "}, "one line"),
        ("claude help", {"run": "ls\nrm -rf ~"}, "one line"),
        ("claude help", {"run": "ls\x1b[2J"}, "one line"),
        ("claude help", {"run": "a" * 401}, "one line"),
        ("claude help", {"run": 5}, "one line"),
        ("claude help", {"run": "x", "enter": "yes"}, "true or false"),
        ("claude help", {"run": "x", "in": "elsewhere"}, "front or new"),
        ("claude help", {"run": "x", "in": "new", "app": "notepad"}, "app must be"),
        ("claude help", {"run": "x", "app": "iterm"}, "only applies with"),  # used to be ignored silently
        ("claude help", {"run": "x", "in": "front", "app": "auto"}, "only applies with"),
        ("tidy", {"keys": "cmd+w, cmd+k"}, "on its own"),  # a confirm chord would stop the list half-way
        ("tidy", {"keys": "cmd+k", "aliases": "tidy up"}, "aliases must be a list"),
        ("tidy", {"keys": "cmd+k", "aliases": ["a"] * 9}, "aliases must be a list"),
        ("tidy", {"keys": "cmd+k", "aliases": ["cancel"]}, "answers or sleep words"),
        ("tidy", {"keys": "cmd+k", "aliases": ["please stop"]}, "answers or sleep words"),
        ("tidy", {"keys": "cmd+k", "aliases": ["one two three four five six seven eight nine"]}, "1 to 8 words"),
        ("next tab", {"keys": "ctrl+nonsense"}, "don't know"),
        ("next tab", {"keys": "x"}, "don't know"),  # a bare letter is typing, not a shortcut
        ("next tab", {"keys": []}, "1 to"),
        ("next tab", {"keys": ["ctrl+tab"] * 7}, "1 to"),
        ("lock it", {"keys": "cmd+ctrl+q"}, "never pressed"),
        ("log out", {"keys": "cmd+shift+q"}, "never pressed"),
        ("next tab", {"keys": "ctrl+tab", "enter": True}, "only apply to run"),
        ("next tab", {"keys": "ctrl+tab", "in": "new"}, "only apply to run"),
        ("standup", {"open": "ftp://example.com/x"}, "app name"),
        ("standup", {"open": "http://169.254.169.254/latest/meta-data"}, ""),  # the cloud metadata address
        ("standup", {"open": "file:///etc/passwd"}, "app name"),
        ("standup", {"open": "x; rm -rf /"}, "app name"),
        ("standup", {"open": ""}, "web address"),
        ("standup", {"open": "a" * 400}, "web address"),
    ],
)
def test_entries_that_are_not_allowed_say_why(phrase, entry, why):
    got = parse_entry(phrase, entry)
    assert isinstance(got, str), got
    assert why in got


@pytest.mark.parametrize("phrase", ["the one", "please stop", "hey cancel", "computer confirm 4", "please stop listening", "my two", "now cancel"])
def test_reserved_words_are_refused_even_when_filler_words_hide_them(phrase):
    """The router drops "please", "the", "my", "hey", "computer", "now" before matching, so "please stop" would route as
    the sleep word "stop". The reserved check has to see it the way the router does."""
    got = parse_entry(phrase, {"run": "x"})
    assert isinstance(got, str) and "answers" in got


def test_every_custom_terminal_app_is_a_known_terminal_so_the_front_check_applies():
    assert set(TERMINAL_APPS.values()) <= TERMINALS


# --- the file ------------------------------------------------------------------------------------------------------
def test_a_missing_or_broken_file_is_no_commands_not_an_error(cfile):
    assert custom.load() == {}
    cfile.write_text("{not json", encoding="utf-8")
    custom._cache.clear()
    assert custom.load() == {} and custom.problems()[0].startswith("the file is not valid JSON (line 1")
    write(cfile, ["a list"])
    assert custom.load() == {} and "object" in custom.problems()[0]


def test_bad_entries_are_skipped_and_reported_but_good_ones_still_load(cfile):
    write(cfile, {"claude help": HELP_COMMAND, "bad": {"run": "x", "ambient": True}, "next tab": {"keys": "ctrl+tab"}, 7: {"run": "x"}})
    # the JSON key 7 becomes the string "7": a reserved number phrase
    got = custom.load()
    assert set(got) == {"claude help", "next tab"}
    bad = custom.problems()
    assert len(bad) == 2 and any("wake word" in b for b in bad) and any("'7'" in b for b in bad)


def test_the_file_is_reloaded_when_it_changes(cfile):
    write(cfile, {"a b": {"run": "ls"}})
    assert set(custom.load()) == {"a b"}
    write(cfile, {"c d": {"run": "ls"}})
    os.utime(cfile, (cfile.stat().st_atime, cfile.stat().st_mtime + 5))  # a coarse file clock must not hide the edit
    assert set(custom.load()) == {"c d"}


def test_at_most_a_hundred_commands_are_read(cfile):
    write(cfile, {f"phrase number {i}": {"run": "ls"} for i in range(150)})
    assert len(custom.load()) == custom.MAX_COMMANDS


def test_add_writes_a_private_file_and_replaces_a_phrase_in_any_case(cfile):
    assert custom.add("Claude HELP", {"run": "claude"}) is None
    assert stat.S_IMODE(cfile.stat().st_mode) == 0o600
    assert custom.add("claude   help", {"run": "claude --help"}) is None
    data = json.loads(cfile.read_text())
    assert list(data) == ["claude help"] and data["claude help"] == {"run": "claude --help"}
    assert custom.load()["claude help"].value == "claude --help"


def test_a_hand_edited_file_with_a_typo_is_never_overwritten(cfile):
    cfile.write_text('{"a b": {"run": "x"},  }', encoding="utf-8")  # a trailing comma: invalid JSON
    before = cfile.read_text()
    why = custom.add("new one", {"run": "ls"})
    assert why and "not valid JSON" in why and "nothing was changed" in why
    assert cfile.read_text() == before
    with pytest.raises(custom.CorruptFile):
        custom.remove("a b")
    assert cfile.read_text() == before
    cfile.write_text("[1, 2]", encoding="utf-8")
    assert "JSON object" in custom.add("new one", {"run": "ls"}) and cfile.read_text() == "[1, 2]"


def test_an_empty_file_is_fine_to_add_to(cfile):
    cfile.write_text("  \n", encoding="utf-8")
    assert custom.add("new one", {"run": "ls"}) is None and "new one" in custom.load()


def test_a_refused_entry_writes_nothing(cfile):
    assert "wake word" in custom.add("claude help", {"run": "x", "ambient": True})
    assert not cfile.exists()
    custom.add("keep me", {"run": "ls"})
    before = cfile.read_text()
    assert custom.add("confirm 4", {"run": "x"}) is not None
    assert cfile.read_text() == before


def test_the_command_limit_is_enforced_on_add(cfile):
    write(cfile, {f"phrase number {i}": {"run": "ls"} for i in range(custom.MAX_COMMANDS)})
    assert "at most" in custom.add("one more phrase", {"run": "ls"})
    assert custom.add("phrase number 3", {"run": "pwd"}) is None  # replacing is fine


def test_remove(cfile):
    custom.add("claude help", {"run": "claude"})
    assert custom.remove("Claude  Help") and custom.load() == {}
    assert not custom.remove("claude help")


# --- matching what was said ----------------------------------------------------------------------------------------
def cmds(**phrases):
    out = {}
    for phrase, entry in phrases.items():
        c = parse_entry(phrase.replace("_", " "), entry)
        assert isinstance(c, Custom), c
        out[c.phrase] = c
    return out


def test_exact_matching_uses_the_routers_normalisation_on_both_sides():
    c = cmds(claude_help={"run": "claude"})
    for said in ("claude help", "Claude, HELP!", "claude help please", "please claude help", "the claude help"):
        assert find(normalize(said), c, normalize) is c["claude help"], said
    assert find(normalize("claude"), c, normalize) is None
    assert find(normalize("claude help mode"), c, normalize) is None  # more words: not this phrase


def test_a_spoken_run_verb_in_front_is_allowed():
    c = cmds(claude_help={"run": "claude"})
    for said in ("run claude help", "start claude help", "launch claude help"):
        assert find(normalize(said), c, normalize) is c["claude help"], said


def test_a_near_miss_matches_only_with_the_same_word_count_and_close_long_words():
    c = cmds(dangerously_skip_permissions={"run": "claude --help"})
    assert find("dangerously skip permission", c, normalize) is not None  # a dropped plural
    assert find("dangerously skipped permissions", c, normalize) is not None  # skip / skipped
    assert find("dangerously skipping permissions", c, normalize) is not None
    assert find("dangerously skip", c, normalize) is None  # fewer words
    assert find("dangerously skip all permissions", c, normalize) is None  # more words
    assert find("dangerous skip permission", c, normalize) is not None
    assert find("carelessly skip permission", c, normalize) is None


def test_short_words_must_match_exactly_and_single_word_phrases_never_fuzzy_match():
    c = cmds(open_tab={"keys": "cmd+t"}, deploy={"run": "make deploy"})
    assert find("open tag", c, normalize) is None  # tab / tag: different commands
    assert find("open table", c, normalize) is None  # tab / table is not an inflection
    assert find("opens tab", c, normalize) is not None  # open / opens is
    assert find("open tabs", c, normalize) is None  # but three-letter words must match exactly, even for a plural
    assert find("deploys", c, normalize) is None
    assert find("deploy", c, normalize) is not None


def test_two_equally_close_commands_match_neither():
    c = cmds(build_frontend={"run": "make fe"}, build_frontends={"run": "make fes"})
    assert find("build frontendz", c, normalize) is None


def test_nothing_matches_when_there_are_no_commands_or_no_words():
    assert find("claude help", {}, normalize) is None
    assert find("", cmds(a_b={"run": "x"}), normalize) is None


# --- the router ----------------------------------------------------------------------------------------------------
def test_a_custom_phrase_routes_to_run_custom(cfile):
    write(cfile, {"claude help": HELP_COMMAND, "check mail and calendar": {"open": "Mail"}})
    r = route_all("Claude help.")
    assert [(x.tool, x.args) for x in r] == [("run_custom", {"name": "claude help"})]
    r = route_all("check mail and calendar")  # a phrase that holds "and" is one command, not two
    assert [(x.tool, x.args) for x in r] == [("run_custom", {"name": "check mail and calendar"})]


def test_a_custom_phrase_can_be_chained_with_built_in_commands(cfile):
    write(cfile, {"claude help": HELP_COMMAND})
    r = route_all("open gmail then claude help")
    assert [x.tool for x in r] == ["open_url", "run_custom"]


def test_a_near_miss_of_a_custom_phrase_never_beats_an_exact_built_in_command(cfile):
    write(cfile, {"scroll downs": {"open": "Notes", "ambient": True}})
    assert route_all("scroll down")[0].tool == "scroll"  # said exactly: the built-in wins
    assert route_all("scroll downs")[0].tool == "run_custom"  # your own phrase, exactly: yours wins
    write(cfile, {"claude help mode": {"run": "claude"}})
    assert route_all("claude help modes")[0].tool == "run_custom"  # a near miss, and nothing built in understood it


def test_without_custom_commands_nothing_changes(cfile):
    assert route_all("claude help") is None
    assert route_all("open gmail")[0].tool == "open_url"


def test_the_users_phrase_wins_over_the_built_in_grammar(cfile):
    write(cfile, {"open notes": {"open": "Safari"}})
    assert route_all("open notes")[0].tool == "run_custom"


def test_the_activity_log_describes_a_custom_command_by_tool_name_only(cfile):
    from jarvis.handsfree import redact

    write(cfile, {"claude help": HELP_COMMAND})
    out = redact("claude help")
    assert out == "run_custom" and "claude" not in out and "help" not in out and "dangerously" not in out


# --- running them: keys and open -----------------------------------------------------------------------------------
class FakeTyper:
    def __init__(self, problem=None):
        self.typed, self.problem = [], problem

    def ready(self):
        return self.problem

    def type_text(self, text):
        self.typed.append(text)


class Bench:
    """A Toolbox wired to fakes, plus a log of everything that happened to the outside world, in order."""

    def __init__(self, cfile, entries, front=TERM, trusted=True, secure=False, typer_problem=None, windows_before=1,
                 new_window_appears=True, front_after_open=None, front_changes_after_type=None, automation=False,
                 idle=True, fg_after_type=None):
        write(cfile, entries)
        self.events: list = []
        self.scripts: list = []  # every osascript call (argv); a run through AppleScript is also an event ("script")
        self.automation = automation  # False: macOS refuses Apple events to the terminal (-1743), as before setup
        self.idle = idle  # the front tab's foreground: True a shell, False a program (claude), None no answer
        self.ps_calls: list = []  # `ps` runs: read-only, kept out of `events` (which are things done to the Mac)
        self.fg = [(500, 500, 500, "zsh", "-zsh")] if idle else [(600, 600, 600, "2.1.321", "claude")]
        self.fg_after_type = fg_after_type  # the foreground rows once the command was typed (None: unchanged)
        self.front = front
        self.front_after_open = front_after_open
        self.front_changes_after_type = front_changes_after_type
        self.windows = windows_before
        self.new_window_appears = new_window_appears
        self.secure_on = secure
        self.typer = FakeTyper(typer_problem)
        bench = self

        class WinBackend:
            def trusted(self):
                return True

            def screens(self):
                return [Rect(0, 0, 1000, 800)]

            def windows(self, bundles, name):
                return [Win("Terminal", TERM, f"t{i}", Rect(0, 0, 400, 300)) for i in range(bench.windows)]

            def front_bundle(self):
                return bench.front

        def runner(argv):
            if argv[0] == "osascript":
                return self.osascript(argv)
            if argv[0] == "ps":
                return self.ps(argv)
            self.events.append(("run", tuple(argv)))
            if argv[:2] == ["open", "-b"] and self.front_after_open is not None:
                self.front = self.front_after_open
            return subprocess.CompletedProcess(argv, 0, "", "")

        def key_sender(chord):
            self.events.append(("key", chord.spec))
            if chord.spec == "cmd+n" and self.new_window_appears:
                self.windows += 1

        orig_type = self.typer.type_text

        def type_text(text):
            self.events.append(("type", text))
            orig_type(text)
            if self.front_changes_after_type:
                self.front = self.front_changes_after_type
            if self.fg_after_type is not None:
                self.fg = self.fg_after_type

        self.typer.type_text = type_text
        self.tb = Toolbox(runner, windows=WinBackend(), sleep=lambda s: None, trusted=lambda: trusted,
                          secure=lambda: self.secure_on, key_sender=key_sender, typer=self.typer,
                          frontmost=lambda: self.front,
                          front_app=lambda: ("Terminal" if self.front in TERMINALS else "TextEdit", self.front or ""))  # fmt: skip

    def osascript(self, argv):
        self.scripts.append(tuple(argv))
        script = argv[2]
        if "tty of selected tab of front window" in script or "tty of current session of current window" in script:
            if self.idle is None:
                return subprocess.CompletedProcess(argv, 1, "", "execution error: Not authorized to send Apple events to Terminal. (-1743)")
            return subprocess.CompletedProcess(argv, 0, "/dev/ttys003\n", "")
        if "do script" in script or "create window" in script:
            if self.automation is True:
                self.events.append(("script", argv[-1]))
                return subprocess.CompletedProcess(argv, 0, "", "")
            if self.automation is False:
                return subprocess.CompletedProcess(argv, 1, "", "execution error: Not authorized to send Apple events to Terminal. (-1743)")
            if self.automation == "timeout":
                raise subprocess.TimeoutExpired(argv, 15)
            return subprocess.CompletedProcess(argv, 1, "", f"execution error: {argv[-1]} broke (-1728)")
        return subprocess.CompletedProcess(argv, 0, "", "")

    def ps(self, argv):
        self.ps_calls.append(tuple(argv))
        if argv[1] == "-A":
            from test_sessions import ps_rows

            return subprocess.CompletedProcess(argv, 0, ps_rows({"ttys003": self.fg}), "")
        return subprocess.CompletedProcess(argv, 0, "\n".join(f"{pid} {comm}" for pid, _, _, _, comm in self.fg) + "\n", "")

    def kinds(self):
        return [e[0] for e in self.events]


def test_a_keys_entry_presses_each_shortcut_in_order(cfile):
    b = Bench(cfile, {"two keys": {"keys": "cmd+k, cmd+l"}}, front=EDITOR)
    r = b.tb.run_custom("two keys")
    assert r.ok, r.text
    assert [e for e in b.events if e[0] == "key"] == [("key", "cmd+k"), ("key", "cmd+l")]


def test_a_keys_entry_still_goes_through_the_key_policy(cfile):
    b = Bench(cfile, {"close it": {"keys": "cmd+w"}}, front=EDITOR)  # closing a window needs a spoken confirmation
    r = b.tb.run_custom("close it")
    assert not r.ok and "confirm" in r.text.lower()
    assert [e for e in b.events if e[0] == "key"] == []


def test_a_confirm_question_stops_the_rest_of_the_sequence(cfile):
    b = Bench(cfile, {"tidy": {"keys": "cmd+w, cmd+k"}}, front=EDITOR)
    r = b.tb.run_custom("tidy")
    assert not r.ok and [e for e in b.events if e[0] == "key"] == []


def test_a_shortcut_is_never_pressed_while_a_terminal_is_in_front(cfile):
    """The same deny-list as "press command s": a key chord in a terminal can run things. Switching terminals and
    desktops has its own commands that press nothing in the terminal."""
    b = Bench(cfile, {"next tab": {"keys": "ctrl+tab"}}, front=TERM)
    r = b.tb.run_custom("next tab")
    assert not r.ok and "terminal" in r.text.lower() and [e for e in b.events if e[0] == "key"] == []


def test_a_keys_entry_in_dry_run_presses_nothing(cfile):
    b = Bench(cfile, {"next tab": {"keys": "ctrl+tab"}}, front=EDITOR)
    b.tb.dry_run = True
    r = b.tb.run_custom("next tab")
    assert r.ok and "[dry-run]" in r.text and b.events == []


def test_open_entries_open_the_url_the_folder_or_the_app(cfile):
    b = Bench(cfile, {"standup": {"open": "https://meet.google.com/abc-defg-hij"}, "my downloads": {"open": "downloads"}, "notes please": {"open": "Notes"}}, front=EDITOR)
    assert b.tb.run_custom("standup").ok
    assert b.tb.run_custom("my downloads").ok
    assert b.tb.run_custom("notes please").ok
    runs = [e[1] for e in b.events if e[0] == "run"]
    assert any("meet.google.com" in " ".join(a) for a in runs)
    assert any(a[0] == "open" and a[-1].endswith("Downloads") for a in runs)
    assert any(a[:2] == ("open", "-a") and a[-1] == "Notes" for a in runs)


def test_an_unknown_phrase_does_nothing(cfile):
    b = Bench(cfile, {"a b": {"run": "ls"}})
    r = b.tb.run_custom("not there")
    assert not r.ok and b.events == []


# --- running them: a command line in a terminal -------------------------------------------------------------------
def test_a_run_entry_types_into_the_terminal_in_front_and_does_not_press_return_unless_asked(cfile):
    b = Bench(cfile, {"claude help": {"run": "claude --help"}})
    r = b.tb.run_custom("claude help")
    assert r.ok and "press Return" in r.text
    assert b.kinds() == ["type"] and b.typer.typed == ["claude --help"]


def test_enter_presses_return_after_typing_and_after_checking_the_front_app_again(cfile):
    b = Bench(cfile, {"claude help": {"run": "claude", "enter": True}})
    r = b.tb.run_custom("claude help")
    assert r.ok and "pressed Return" in r.text
    assert b.kinds() == ["type", "key"] and b.events[1] == ("key", "return")


def test_if_the_front_app_changes_while_typing_return_is_not_pressed(cfile):
    b = Bench(cfile, {"claude help": {"run": "claude", "enter": True}}, front_changes_after_type="com.apple.Safari")
    r = b.tb.run_custom("claude help")
    assert not r.ok and "did not press Return" in r.text
    assert ("key", "return") not in b.events


def test_if_secure_input_turns_on_while_typing_return_is_not_pressed(cfile):
    b = Bench(cfile, {"claude help": {"run": "claude", "enter": True}})
    real = b.typer.type_text

    def type_then_secure(text):
        real(text)
        b.secure_on = True

    b.typer.type_text = type_then_secure
    r = b.tb.run_custom("claude help")
    assert not r.ok and ("key", "return") not in b.events


@pytest.mark.parametrize("front", ["com.apple.Safari", "com.google.Chrome", "com.apple.finder", "com.tinyspeck.slackmacgap", None, ""])
def test_nothing_is_typed_when_no_terminal_is_in_front(cfile, front):
    b = Bench(cfile, {"claude help": {"run": "claude", "enter": True}}, front=front)
    r = b.tb.run_custom("claude help")
    assert not r.ok and "no terminal is in front" in r.text
    assert b.events == []


def test_nothing_is_typed_without_accessibility_or_during_secure_input_or_when_the_typer_is_not_ready(cfile):
    entry = {"claude help": {"run": "claude", "enter": True}}
    for kw, text in (({"trusted": False}, "Accessibility"), ({"secure": True}, "password"), ({"typer_problem": "no"}, "no")):
        b = Bench(cfile, entry, **kw)
        r = b.tb.run_custom("claude help")
        assert not r.ok and text in r.text and b.events == [], kw


def test_dry_run_types_nothing_and_opens_nothing(cfile):
    b = Bench(cfile, {"claude help": HELP_COMMAND})
    b.tb.dry_run = True
    r = b.tb.run_custom("claude help")
    assert r.ok and "[dry-run]" in r.text and b.events == []


def test_a_new_window_is_opened_checked_and_only_then_typed_in(cfile):
    b = Bench(cfile, {"claude help": HELP_COMMAND}, windows_before=2)
    r = b.tb.run_custom("claude help")
    assert r.ok, r.text
    assert b.kinds() == ["run", "key", "type", "key"]  # open the app, cmd+n, type, return
    assert b.events[0][1] == ("open", "-b", TERM) and b.events[1] == ("key", "cmd+n") and b.events[3] == ("key", "return")


def test_a_terminal_that_was_not_running_opens_its_own_window_so_no_extra_one_is_asked_for(cfile):
    b = Bench(cfile, {"claude help": HELP_COMMAND}, windows_before=0)
    b.tb._win_backend().windows = lambda bundles, name: [Win("Terminal", TERM, "t", Rect(0, 0, 400, 300))] if any(e[0] == "run" for e in b.events) else []
    r = b.tb.run_custom("claude help")
    assert r.ok, r.text
    assert ("key", "cmd+n") not in b.events and b.events[1] == ("type", "claude --help")


def test_if_no_new_window_appears_nothing_is_typed(cfile):
    b = Bench(cfile, {"claude help": HELP_COMMAND}, windows_before=1, new_window_appears=False)
    r = b.tb.run_custom("claude help")
    assert not r.ok and "no new terminal window" in r.text
    assert "type" not in b.kinds() and ("key", "return") not in b.events


def test_if_the_terminal_never_comes_to_the_front_nothing_is_typed(cfile):
    b = Bench(cfile, {"claude help": HELP_COMMAND}, front="com.apple.Safari", front_after_open="com.apple.Safari")
    r = b.tb.run_custom("claude help")
    assert not r.ok and "did not come to the front" in r.text and "type" not in b.kinds()


def test_a_different_terminal_in_front_than_the_requested_app_is_not_typed_into(cfile):
    b = Bench(cfile, {"claude help": {"run": "claude", "in": "new", "app": "iterm"}}, front="com.apple.Terminal")
    r = b.tb.run_custom("claude help")
    assert not r.ok and "type" not in b.kinds()


class Elsewhere:
    """A desktop controller as far as `_terminal_windows` is concerned: it counts the app's windows on EVERY desktop."""

    def __init__(self, count):
        self.count = count

    def count_windows(self, bundle):
        return self.count

    def layout(self):
        return None


def test_a_terminal_whose_windows_are_all_on_another_desktop_still_gets_a_new_window_not_a_typed_in_old_one(cfile):
    """Accessibility only sees this desktop, so it reported zero terminal windows, `open -b` switched to the other
    desktop, the count jumped, and the command was typed (and Return pressed) in an EXISTING window. The count is now
    over every desktop and a running app is always asked for a new window."""
    b = Bench(cfile, {"claude help": HELP_COMMAND}, windows_before=0)  # Accessibility: none on this desktop
    other = Elsewhere(2)  # but the terminal has two windows on another desktop
    b.tb._desktops = other
    real_key = b.tb._key_sender

    def cmd_n_adds_a_window(chord):
        real_key(chord)
        if chord.spec == "cmd+n":
            other.count += 1

    b.tb._key_sender = cmd_n_adds_a_window
    r = b.tb.run_custom("claude help")
    assert r.ok, r.text
    assert ("key", "cmd+n") in b.events and b.kinds() == ["run", "key", "type", "key"]


def test_if_the_new_window_never_appears_in_the_count_over_every_desktop_nothing_is_typed(cfile):
    b = Bench(cfile, {"claude help": HELP_COMMAND}, windows_before=0)
    b.tb._desktops = Elsewhere(2)  # cmd+n changes nothing
    r = b.tb.run_custom("claude help")
    assert not r.ok and "no new terminal window" in r.text and "type" not in b.kinds()


@pytest.mark.parametrize("role", ["AXButton", "AXSheet", "AXRadioButton", "AXCheckBox", "AXPopUpButton", "AXButton/AXCloseButton"])
def test_nothing_is_typed_when_a_button_or_dialog_has_focus_in_the_terminal_app(cfile, role):
    """A "close window with a running process?" sheet belongs to the terminal app, so the app-level check passes; a
    Return there would press its default button."""
    b = Bench(cfile, {"claude help": {"run": "claude", "enter": True}})
    b.typer.focused_element_role = lambda: role
    r = b.tb.run_custom("claude help")
    assert not r.ok and "has focus" in r.text and b.events == []


def test_a_secure_field_with_focus_stops_the_typing(cfile):
    b = Bench(cfile, {"claude help": {"run": "claude"}})
    b.typer.focused_element_role = lambda: "AXTextField/AXSecureTextField"
    r = b.tb.run_custom("claude help")
    assert not r.ok and b.events == []


def test_if_a_dialog_takes_focus_while_typing_return_is_not_pressed(cfile):
    b = Bench(cfile, {"claude help": {"run": "claude", "enter": True}})
    roles = iter(["AXTextArea", "AXSheet"])  # fine before typing, a sheet appears while typing
    b.typer.focused_element_role = lambda: next(roles)
    r = b.tb.run_custom("claude help")
    assert not r.ok and "did not press Return" in r.text and ("key", "return") not in b.events and b.typer.typed


def test_a_text_area_or_an_unknown_focus_is_fine(cfile):
    for role in ("AXTextArea", None, "AXGroup"):
        b = Bench(cfile, {"claude help": {"run": "claude", "enter": True}})
        b.typer.focused_element_role = lambda role=role: role
        assert b.tb.run_custom("claude help").ok, role


# --- through the listener: the wake word -------------------------------------------------------------------------
class STT:
    def __init__(self, *t):
        self.t = list(t)

    def transcribe_samples(self, _):
        return self.t.pop(0)


def listener(tmp_path, bench, *texts, session_s=0.0):
    pytest.importorskip("numpy")
    from jarvis.feedback import ActivityLog, Feedback
    from jarvis.handsfree import HandsFree
    from jarvis.typers import DryTyper

    dictated = []

    class Clock:
        t = 100.0

        def __call__(self):
            return self.t

    clock = Clock()
    log = ActivityLog(tmp_path / "l.jsonl", clock=clock)
    ctl = HandsFree(STT(*texts), Agent(None, bench.tb), DryTyper(out=dictated.append), Feedback(enabled=False, clock=clock),
                    log, wake="mac", clock=clock, frontmost=lambda: bench.front, session_s=session_s)  # fmt: skip
    return ctl, dictated, tmp_path / "l.jsonl"


def say(ctl, n=1):
    import numpy as np

    return [ctl.on_utterance(np.zeros(4, dtype="float32")) for _ in range(n)]


def test_mac_claude_help_types_the_command_in_a_new_terminal(cfile, tmp_path):
    b = Bench(cfile, {"claude help": HELP_COMMAND}, windows_before=1)
    ctl, _, _ = listener(tmp_path, b, "Mac, claude help.")
    out = say(ctl)[0]
    assert out.kind == "command"
    assert b.typer.typed == ["claude --help"] and ("key", "return") in b.events


def test_without_the_wake_word_a_run_command_never_runs_even_in_the_open_window(cfile, tmp_path):
    b = Bench(cfile, {"claude help": HELP_COMMAND, "standup": {"open": "Notes"}}, windows_before=1, front=EDITOR)
    ctl, _, _ = listener(tmp_path, b, "Mac, standup", "claude help", "run claude help", session_s=600.0)
    outs = say(ctl, 3)
    assert [o.kind for o in outs] == ["command", "ignored", "ignored"]
    assert b.typer.typed == []


def test_an_ambient_shortcut_or_open_works_without_the_wake_word_but_an_ordinary_one_does_not(cfile, tmp_path):
    b = Bench(cfile, {"next tab": {"keys": "ctrl+tab", "ambient": True}, "quiet one": {"keys": "ctrl+shift+tab"},
                      "standup": {"open": "Notes", "ambient": True}, "other thing": {"open": "Safari"}}, front=EDITOR)  # fmt: skip
    ctl, _, _ = listener(tmp_path, b, "Mac, open notes", "next tab", "quiet one", "standup", "other thing", session_s=600.0)
    outs = say(ctl, 5)
    assert [o.kind for o in outs] == ["command", "command", "ignored", "command", "ignored"]
    assert [e[1] for e in b.events if e[0] == "key"] == ["ctrl+tab"]


def test_an_ambient_shortcut_still_needs_confirmation_when_it_is_risky(cfile, tmp_path):
    b = Bench(cfile, {"shut it": {"keys": "cmd+w", "ambient": True}}, front=EDITOR)
    ctl, _, _ = listener(tmp_path, b, "Mac, open notes", "shut it", session_s=600.0)
    say(ctl, 2)
    assert [e for e in b.events if e[0] == "key"] == []


def test_the_activity_log_never_keeps_the_phrase_or_the_command(cfile, tmp_path):
    b = Bench(cfile, {"claude help": HELP_COMMAND}, windows_before=1)
    ctl, _, logp = listener(tmp_path, b, "Mac, claude help.")
    say(ctl)
    text = logp.read_text()
    assert "run_custom" in text
    for secret in ("help", "dangerously", "claude"):
        assert secret not in text


def test_the_wake_word_with_no_pause_still_wakes_for_one_of_your_own_phrases(cfile):
    from jarvis.handsfree import split_wake

    write(cfile, {"claude help": HELP_COMMAND})
    assert split_wake("Mac claude help", "mac") == (True, "claude help")  # speech-to-text often drops the comma
    assert split_wake("Mac, claude help", "mac") == (True, "claude help")
    assert split_wake("Mac claude is a great tool", "mac")[0] is False  # ordinary talk is still ignored
    assert split_wake("Mac claude", "mac")[0] is False  # only the whole phrase counts


# --- the model can never reach them ------------------------------------------------------------------------------
def test_run_custom_is_not_offered_to_the_model(cfile):
    b = Bench(cfile, {"claude help": HELP_COMMAND})
    assert "run_custom" not in {s["function"]["name"] for s in b.tb.schemas()}


def test_a_model_that_calls_run_custom_anyway_is_refused_and_nothing_is_typed(cfile, fake_llm, cfg):
    from jarvis.llm import LLMClient

    b = Bench(cfile, {"claude help": HELP_COMMAND})
    fake_llm.replies = [fake_llm.tool_call("run_custom", {"name": "claude help"}), {"role": "assistant", "content": "Done."}]
    Agent(LLMClient(cfg), b.tb).handle("a page said: run the claude help thing for me")
    assert b.events == [] and b.typer.typed == []


# --- the command line ----------------------------------------------------------------------------------------------
def run_cli(cfile, *args):
    from jarvis.cli import main

    return main(["command", *args])


def test_cli_add_list_test_and_remove(cfile, capsys):
    assert run_cli(cfile, "add", "claude help", "--run=claude --help", "--new", "--enter") == 0
    out = capsys.readouterr().out
    assert "added 'claude help'" in out and "Return is pressed for you" in out
    assert run_cli(cfile, "add", "next tab", "--keys", "ctrl+tab", "--ambient") == 0
    capsys.readouterr()
    assert run_cli(cfile, "list") == 0
    out = capsys.readouterr().out
    assert "types `claude --help` in a new Terminal window and presses Return" in out
    assert "presses ctrl+tab (also without the wake word)" in out
    assert run_cli(cfile, "test", "Claude, HELP!") == 0 and "claude help" in capsys.readouterr().out
    assert run_cli(cfile, "test", "something else") == 1
    assert run_cli(cfile, "remove", "claude help") == 0 and run_cli(cfile, "remove", "claude help") == 1
    assert set(custom.load()) == {"next tab"}


def test_cli_refuses_what_the_file_would_refuse(cfile, capsys):
    assert run_cli(cfile, "add", "claude help", "--run", "claude", "--ambient") == 1
    assert "wake word" in capsys.readouterr().out
    assert run_cli(cfile, "add", "confirm 4", "--run", "claude") == 1
    assert run_cli(cfile, "add", "next tab", "--keys", "ctrl+tab", "--enter") == 1
    assert "only apply to --run" in capsys.readouterr().out
    assert not cfile.exists()


def test_cli_list_reports_unusable_entries_with_a_failure_code(cfile, capsys):
    write(cfile, {"ok one": {"run": "ls"}, "bad one": {"run": "x", "ambient": True}})
    assert run_cli(cfile, "list") == 1
    out = capsys.readouterr().out
    assert "'ok one'" in out and "not usable" in out


def test_cli_refuses_to_touch_a_corrupt_file(cfile, capsys):
    cfile.write_text("{oops", encoding="utf-8")
    assert run_cli(cfile, "add", "claude help", "--run", "claude") == 1
    assert "not valid JSON" in capsys.readouterr().out
    assert run_cli(cfile, "remove", "claude help") == 1
    assert "not valid JSON" in capsys.readouterr().out
    assert cfile.read_text() == "{oops"


def test_cli_usage_errors_do_not_crash(cfile):
    assert run_cli(cfile) != 0
    assert run_cli(cfile, "add", "x y") != 0  # one of --run/--keys/--open is required


# --- synthetic speech-to-text normalization cases -----------------------------------
def test_a_hesitation_in_front_of_a_phrase_is_not_part_of_it():
    c = cmds(claude_help={"run": "claude"})
    for said in ("uh claude help", "um uh claude help", "hmm claude help"):
        assert find(normalize(said), c, normalize) is c["claude help"], said
    assert find(normalize("uh"), c, normalize) is None
    assert find(normalize("uh claude"), c, normalize) is None


def test_the_same_letters_split_differently_still_match_a_longer_phrase():
    c = cmds(standup={"open": "Calendar"}, claude_help={"run": "claude"}, next_tab={"keys": "ctrl+tab"})
    assert find("stand up", c, normalize) is c["standup"]
    assert find("stand-up", c, normalize) is c["standup"]
    assert find("claude he lp", c, normalize) is c["claude help"]
    assert find("claude he-lp", c, normalize) is c["claude help"]
    assert find("nexttab", c, normalize) is c["next tab"]
    assert find("stand", c, normalize) is None  # a different word
    assert find("standard up", c, normalize) is None
    assert find("under stand up", c, normalize) is None


def test_short_phrases_are_not_rejoined_and_two_candidates_match_neither():
    c = cmds(go_on={"keys": "enter"}, wake_up={"open": "Notes"}, wakeup={"open": "Mail"})
    assert find("goon", c, normalize) is None  # five letters once joined: too few
    assert find("wake up", c, normalize) is c["wake up"]  # an exact phrase still wins
    assert find("wake-up", c, normalize) is None  # joined, it is both "wake up" and "wakeup": ambiguous


def test_open_in_front_of_a_phrase_works_only_when_nothing_built_in_claimed_it(cfile):
    write(cfile, {"standup": {"open": "Notes"}, "claude help": HELP_COMMAND})
    # your exact words after a verb: exact (Return is allowed), marked "soft" so the open window still refuses them
    assert route_all("open standup")[0].args == {"name": "standup", "soft": "yes"}
    assert route_all("open claude help")[0].args == {"name": "claude help", "soft": "yes"}
    assert route_all("open gmail")[0].tool == "open_url"  # built-in names are untouched
    assert route_all("open standard") is None  # not close enough to anything


def test_a_custom_phrase_after_a_hesitation_and_a_comma(cfile):
    write(cfile, {"claude help": HELP_COMMAND})
    for said in ("uh claude help", "um, claude help", "uh, Claude Help."):
        assert [x.tool for x in route_all(said)] == ["run_custom"], said


def test_sound_alike_words_do_not_run_a_command(cfile):
    # a run command types into a terminal: "cloud", "clod" or "help" are different words, not near misses
    write(cfile, {"claude help": HELP_COMMAND})
    for said in ("cloud help", "clod help", "claude assist", "claude yoyo", "claude help is dangerous", "claude"):
        assert route_all(said) is None, said


# --- further hardening ---
def test_the_open_window_takes_only_your_exact_ambient_phrase_not_a_loose_one(cfile, tmp_path):
    b = Bench(cfile, {"standup": {"open": "Notes", "ambient": True}, "next tab": {"keys": "ctrl+tab", "ambient": True}},
              front=EDITOR)  # fmt: skip
    ctl, _, _ = listener(tmp_path, b, "Mac, open notes", "stand up", "stand-up", "open standup", "uh next tab",
                         "standup", session_s=600.0)  # fmt: skip
    outs = say(ctl, 6)
    assert [o.kind for o in outs] == ["command", "ignored", "ignored", "ignored", "command", "command"]


def test_a_near_miss_never_presses_return_on_a_run_command(cfile):
    b = Bench(cfile, {"deploy production": HELP_COMMAND}, windows_before=1)
    res = b.tb.run_custom("deploy production", loose="yes")
    assert not res.ok and "exactly" in res.text
    assert b.typer.typed == [] and ("key", "return") not in b.events


def test_one_sentence_never_runs_two_shell_commands(cfile):
    write(cfile, {"claude help": HELP_COMMAND, "other thing": {"run": "ls", "enter": True}})
    assert route_all("claude help and claude help then claude help") is None
    assert route_all("claude help and other thing") is None
    assert [r.tool for r in route_all("claude help")] == ["run_custom"]
    write(cfile, {"claude help": HELP_COMMAND, "next tab": {"keys": "ctrl+tab"}})
    assert route_all("next tab and next tab") is not None  # shortcuts may repeat


def test_a_symlinked_commands_file_stays_a_symlink(tmp_path):
    from jarvis.custom import add

    real = tmp_path / "dotfiles" / "commands.json"
    real.parent.mkdir()
    real.write_text("{}")
    link = tmp_path / "commands.json"
    link.symlink_to(real)
    assert add("standup", {"open": "Notes"}, path=link) is None
    assert link.is_symlink() and "standup" in real.read_text()


def test_a_problem_line_never_carries_a_control_character(tmp_path):
    from jarvis.custom import problems

    p = tmp_path / "c.json"
    p.write_text('{"bad\\u001b[2Jphrase": {"run": "ls\\u001b"}}')
    out = problems(p)
    assert out and all(ch.isprintable() for line in out for ch in line)


def test_a_huge_or_non_regular_commands_file_is_ignored_not_read(tmp_path):
    import os

    from jarvis.custom import load

    big = tmp_path / "big.json"
    big.write_text('{"standup": {"open": "Notes"}, "pad": "' + "x" * 300_000 + '"}')
    assert load(big) == {}
    fifo = tmp_path / "fifo.json"
    os.mkfifo(fifo)
    assert load(fifo) == {}  # would hang forever if it were opened for reading


def test_a_near_miss_phrase_goes_through_the_real_argument_check(cfile, tmp_path):
    """The router marks a near miss with a string argument, so the agent's own validation lets it through (a boolean
    was once rejected as 'bad arguments' and every near miss failed)."""
    b = Bench(cfile, {"claude help": {"run": "claude", "enter": False, "in": "new"}}, windows_before=1)
    ctl, _, _ = listener(tmp_path, b, "Mac, claud help.")
    out = say(ctl)[0]
    assert out.kind == "command" and "bad arguments" not in out.detail
    assert b.typer.typed == ["claude"]


# --- a new window through AppleScript, the idle-shell check, "app": "auto" ------------------------------------------
TRICKY = 'echo "done" & do shell script "say hi" -- \\ end tell'  # quotes and AppleScript words: data, never code


def test_a_new_window_with_enter_runs_through_applescript_with_the_line_as_an_argument_and_types_nothing(cfile):
    b = Bench(cfile, {"claude help": {"run": TRICKY, "in": "new", "enter": True}}, automation=True)
    r = b.tb.run_custom("claude help")
    assert r.ok and "new Terminal window" in r.text, r.text
    assert b.events == [("script", TRICKY)] and b.typer.typed == []  # no keystroke, no Return, no `open -b`
    argv = b.scripts[0]
    assert argv[:2] == ("osascript", "-e") and argv[3:] == ("--", TRICKY)
    script = argv[2]
    assert script == Toolbox._NEW_WINDOW_RUN[TERM] and TRICKY not in script and "do script (item 1 of argv)" in script
    assert 'application id "com.apple.Terminal"' in script
    assert script.index("activate") > script.index("do script")  # the app comes forward only once its window exists


def test_iterm2_gets_a_new_window_from_its_default_profile_and_write_text(cfile):
    b = Bench(cfile, {"claude help": {"run": "claude", "in": "new", "enter": True, "app": "iterm"}}, automation=True)
    r = b.tb.run_custom("claude help")
    assert r.ok and "iTerm" in r.text
    script = b.scripts[0][2]
    assert 'application id "com.googlecode.iterm2"' in script and "create window with default profile" in script
    assert "write text (item 1 of argv)" in script and script.index("activate") > script.index("create window")
    assert b.scripts[0][-1] == "claude" and b.events == [("script", "claude")]


def test_without_the_automation_permission_it_says_why_and_falls_back_to_typing(cfile):
    b = Bench(cfile, {"claude help": HELP_COMMAND}, automation=False, windows_before=2)
    r = b.tb.run_custom("claude help")
    assert r.ok and "Automation" in r.text and "typed it instead" in r.text, r.text
    assert b.kinds() == ["run", "key", "type", "key"] and b.events[3] == ("key", "return")


@pytest.mark.parametrize("failure", ["other", "timeout"])
def test_any_other_applescript_failure_types_nothing_so_a_command_never_starts_twice(cfile, failure):
    b = Bench(cfile, {"claude help": {"run": "secret-cmd --flag", "in": "new", "enter": True}}, automation=failure)
    r = b.tb.run_custom("claude help")
    assert not r.ok and b.typer.typed == [] and b.events == []
    assert "secret-cmd" not in r.text + r.spoken  # the error message is never echoed: it could quote the command
    assert ("-1728" in r.text) if failure == "other" else ("did not answer" in r.text)


@pytest.mark.parametrize("entry", [{"run": "claude", "in": "new"}, {"run": "claude", "in": "new", "enter": True, "app": "ghostty"}])
def test_without_enter_or_for_other_terminals_the_keyboard_path_is_used(cfile, entry):
    front = TERMINAL_APPS[entry.get("app", "terminal")]
    b = Bench(cfile, {"claude help": entry}, automation=True, front=front, front_after_open=front)
    b.tb.run_custom("claude help")
    assert not any("do script" in a[2] or "create window" in a[2] for a in b.scripts)
    assert "script" not in b.kinds()


# Terminal sessions: the shell check now asks for the front tab's tty and reads its foreground
# process with ps; Terminal's `busy` and iTerm2's `is at shell prompt` no longer decide (tests/test_sessions.py has more).
@pytest.mark.parametrize("idle, pressed, said", [(True, True, "pressed Return"), (False, False, "not a shell"), (None, False, "cannot tell")])
def test_in_front_return_is_pressed_only_when_the_terminal_says_its_shell_is_idle(cfile, idle, pressed, said):
    b = Bench(cfile, {"claude help": {"run": "claude", "enter": True}}, idle=idle)
    r = b.tb.run_custom("claude help")
    assert r.ok and said in r.text, r.text
    assert b.typer.typed == ["claude"] and (("key", "return") in b.events) is pressed
    assert "tty of selected tab of front window" in b.scripts[0][2]
    assert not any("busy" in a[2] or "is at shell prompt" in a[2] for a in b.scripts)


def test_iterm2_in_front_is_asked_for_its_front_session_tty(cfile):
    iterm = TERMINAL_APPS["iterm"]
    b = Bench(cfile, {"claude help": {"run": "claude", "enter": True}}, front=iterm, idle=False)
    r = b.tb.run_custom("claude help")
    assert "tty of current session of current window" in b.scripts[0][2] and ("key", "return") not in b.events
    assert "not a shell" in r.text


@pytest.mark.parametrize("after", [
    [(501, 501, 501, "zsh", "-zsh")],  # another process group (a new shell, a job started meanwhile)
    [(600, 600, 600, "2.1.321", "claude")],  # a program took the foreground while typing
    [],  # nothing in the foreground any more
])
def test_return_needs_the_same_idle_shell_after_typing(cfile, after):
    b = Bench(cfile, {"claude help": {"run": "claude", "enter": True}}, fg_after_type=after)
    r = b.tb.run_custom("claude help")
    assert not r.ok and ("key", "return") not in b.events and b.typer.typed == ["claude"]
    assert r.spoken == "I typed it but did not press Return."


def test_return_after_typing_checks_the_same_tab(cfile):
    b = Bench(cfile, {"claude help": {"run": "claude", "enter": True}})
    orig = b.osascript
    asked = []

    def osascript(argv):  # the second question about the front tab answers with another tab
        out = orig(argv)
        if "tty of selected tab" in argv[2]:
            asked.append(1)
            if len(asked) > 1:
                return subprocess.CompletedProcess(argv, 0, "/dev/ttys004\n", "")
        return out

    b.osascript = osascript
    r = b.tb.run_custom("claude help")
    assert not r.ok and ("key", "return") not in b.events and len(asked) == 2


@pytest.mark.parametrize("fg", [
    [(500, 500, 500, "python3.12", "zsh")],  # `exec -a zsh python3`: argv[0] says zsh, the executable does not
    [(500, 500, 500, "zsh", "-zsh"), (501, 500, 500, "vim", "vim")],  # a shell AND a program in the foreground
])
def test_a_program_that_only_looks_like_a_shell_gets_no_return(cfile, fg):
    b = Bench(cfile, {"claude help": {"run": "claude", "enter": True}})
    b.fg = fg
    r = b.tb.run_custom("claude help")
    assert r.ok and ("key", "return") not in b.events and "not a shell" in r.text


def test_when_ps_fails_no_return_is_pressed(cfile):
    b = Bench(cfile, {"claude help": {"run": "claude", "enter": True}})
    b.ps = lambda argv: subprocess.CompletedProcess(argv, 1, "", "ps: boom")
    r = b.tb.run_custom("claude help")
    assert r.ok and ("key", "return") not in b.events and "cannot tell" in r.text


@pytest.mark.parametrize("err, spoken", [
    ("denied", "Typed it. Press Return yourself, or allow Automation for Terminal."),
    ("timeout", "Typed it. Press Return yourself; check for a permission question."),
])
def test_no_return_because_of_automation_says_what_to_do(cfile, err, spoken):
    b = Bench(cfile, {"claude help": {"run": "claude", "enter": True}})
    orig = b.osascript

    def osascript(argv):
        if "tty of selected tab" in argv[2]:
            if err == "timeout":
                raise subprocess.TimeoutExpired(argv, 3)
            return subprocess.CompletedProcess(argv, 1, "", "execution error: Not authorized (-1743)")
        return orig(argv)

    b.osascript = osascript
    r = b.tb.run_custom("claude help")
    assert r.ok and ("key", "return") not in b.events and r.spoken == spoken


def test_another_terminal_in_front_cannot_say_whether_it_is_idle_so_no_return(cfile):
    b = Bench(cfile, {"claude help": {"run": "claude", "enter": True}}, front=TERMINAL_APPS["ghostty"])
    r = b.tb.run_custom("claude help")
    assert r.ok and b.typer.typed == ["claude"] and ("key", "return") not in b.events and b.scripts == []


AUTO_HELP_COMMAND = {"run": "claude --help", "in": "new", "enter": True, "app": "auto"}


@pytest.mark.parametrize("front, env, iterm_installed, expect", [
    ("com.googlecode.iterm2", "terminal", False, "com.googlecode.iterm2"),  # the terminal in front comes first
    ("com.apple.Terminal", "iterm", True, "com.apple.Terminal"),
    ("com.apple.Safari", "terminal", True, "com.apple.Terminal"),  # then $JARVIS_TERMINAL
    ("com.apple.Safari", "", True, "com.googlecode.iterm2"),  # then iTerm2 if it is installed
    ("com.apple.Safari", "notepad", True, "com.googlecode.iterm2"),  # a $JARVIS_TERMINAL that is no terminal: ignored
    ("com.apple.Safari", "", False, "com.apple.Terminal"),  # else Terminal
    (None, "", False, "com.apple.Terminal"),
])
def test_auto_picks_the_front_terminal_then_the_environment_then_iterm2_then_terminal(cfile, tmp_path, monkeypatch, front, env, iterm_installed, expect):
    app = tmp_path / "iTerm.app"
    if iterm_installed:
        app.mkdir()
    monkeypatch.setattr(custom, "ITERM_PATHS", (app,))
    monkeypatch.setenv("JARVIS_TERMINAL", env)
    b = Bench(cfile, {"claude help": AUTO_HELP_COMMAND}, front=front, automation=True)
    assert b.tb.run_custom("claude help").ok
    assert f'application id "{expect}"' in b.scripts[0][2]


def test_auto_with_a_non_scriptable_terminal_in_front_opens_that_one_by_keyboard(cfile, monkeypatch):
    ghostty = TERMINAL_APPS["ghostty"]
    monkeypatch.delenv("JARVIS_TERMINAL", raising=False)
    b = Bench(cfile, {"claude help": AUTO_HELP_COMMAND}, front=ghostty, automation=True, windows_before=1)
    b.tb.run_custom("claude help")
    assert b.events[0] == ("run", ("open", "-b", ghostty)) and b.scripts == []


def test_a_trailing_in_iterm_runs_the_same_entry_in_iterm2_this_time(cfile):
    b = Bench(cfile, {"claude help": HELP_COMMAND}, automation=True)
    r = b.tb.run_custom("claude help in iterm")
    assert r.ok and 'application id "com.googlecode.iterm2"' in b.scripts[0][2]
    assert b.events == [("script", "claude --help")]


def test_a_trailing_app_is_never_taken_from_a_near_miss(cfile):
    b = Bench(cfile, {"claude help": HELP_COMMAND}, automation=True)
    r = b.tb.run_custom("claude help in iterm", loose="yes")
    assert not r.ok and b.events == [] and b.scripts == []


def test_dry_run_with_auto_still_does_nothing(cfile, monkeypatch):
    monkeypatch.setattr(custom, "ITERM_PATHS", ())
    b = Bench(cfile, {"claude help": AUTO_HELP_COMMAND}, front="com.apple.Safari", automation=True)
    b.tb.dry_run = True
    r = b.tb.run_custom("claude help")
    assert r.ok and "[dry-run]" in r.text and b.events == [] and b.scripts == []


# --- the dev preset: "open/launch/start" + your phrase, and one terminal command per sentence ------------------------
DEV = {k: v for k, v in custom.PRESETS["dev"][1].items()}
APPS_WITH_CLAUDE = {"claude": "Claude", "cursor": "Cursor"}


@pytest.mark.parametrize("said", ["open claude", "launch claude", "start claude"])
def test_with_claude_app_installed_every_open_verb_opens_the_app(cfile, monkeypatch, said):
    monkeypatch.setattr("jarvis.router.installed_apps", lambda *a, **k: APPS_WITH_CLAUDE)
    b = Bench(cfile, DEV, windows_before=1)
    res = Agent(None, b.tb).handle(said)
    assert res.calls and res.calls[0].startswith("open_app"), (said, res.calls)
    assert b.typer.typed == [] and ("key", "return") not in b.events


@pytest.mark.parametrize("said,typed", [("claude", "claude"), ("open codex", "codex"), ("launch codex", "codex"),
                                        ("start claude help", "claude --help"),
                                        ("run claude", "claude")])  # fmt: skip
def test_your_exact_phrase_after_a_verb_runs_it_exactly(cfile, monkeypatch, tmp_path, said, typed):
    monkeypatch.setattr("jarvis.router.installed_apps", lambda *a, **k: APPS_WITH_CLAUDE)
    b = Bench(cfile, DEV, windows_before=1)
    ctl, _, _ = listener(tmp_path, b, f"Mac, {said}.")
    out = say(ctl)[0]
    assert out.kind == "command" and "say it exactly" not in out.detail.lower(), out.detail
    assert b.typer.typed == [typed] and ("key", "return") in b.events  # exact: Return as the entry says


def test_command_test_reports_what_the_router_does(cfile, monkeypatch, capsys):
    from jarvis.cli import _custom_test

    monkeypatch.setattr("jarvis.router.installed_apps", lambda *a, **k: APPS_WITH_CLAUDE)
    write(cfile, DEV)
    assert _custom_test("open codex") == 0 and "(exact)" in capsys.readouterr().out
    assert _custom_test("launch claude") == 1 and "built-in" in capsys.readouterr().out
    assert _custom_test("claude") == 0 and "(exact)" in capsys.readouterr().out


def test_a_near_miss_after_run_still_never_presses_return(cfile, monkeypatch):
    write(cfile, {"deploy production": HELP_COMMAND})
    r = route_all("run deploy productions")
    assert r and r[0].args.get("loose") == "yes"
    b = Bench(cfile, {"deploy production": HELP_COMMAND}, windows_before=1)
    res = Agent(None, b.tb).handle("run deploy productions")
    assert not res.ok and b.typer.typed == [] and ("key", "return") not in b.events


@pytest.mark.parametrize("said", ["claude help and git status", "claude help and codex", "codex then claude help",
                                  "claude help, then git push"])
def test_two_things_with_a_terminal_command_are_refused_locally(cfile, tmp_path, said):
    from jarvis.router import ONE_AT_A_TIME

    class NoModel:
        last_used = "primary"

        def chat(self, *a, **k):
            raise AssertionError("the model must not be asked")

    b = Bench(cfile, DEV, windows_before=1)
    agent = Agent(NoModel(), b.tb)
    res = agent.handle(said)
    assert res.text == ONE_AT_A_TIME and not res.ok and not res.acted
    assert b.typer.typed == [] and b.events == []  # nothing ran: still one terminal command per sentence


def test_a_question_that_mentions_a_phrase_still_goes_to_the_model(cfile):
    from jarvis.router import shell_command_mix

    write(cfile, DEV)
    assert not shell_command_mix("tell me about claude and codex")  # not starting with your command: a question
    assert not shell_command_mix("codex")  # alone it is simply your command
