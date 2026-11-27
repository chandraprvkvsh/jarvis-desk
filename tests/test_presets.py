# ruff: noqa: E501
"""The starter pack (`jarvis command preset install dev`), aliases, "<phrase> in iterm", and `jarvis command test`.

Everything works on a commands file under tmp_path (conftest points custom.COMMANDS_FILE there for every test); nothing
is typed, opened or run."""

import json

import pytest

from jarvis import custom
from jarvis.custom import PRESETS, Custom, find, parse_entry
from jarvis.router import normalize, route, route_all


@pytest.fixture
def cfile(tmp_path, monkeypatch):
    p = tmp_path / "commands.json"
    monkeypatch.setattr(custom, "COMMANDS_FILE", p)
    custom._cache.clear()
    return p


def write(p, data):
    p.write_text(json.dumps(data), encoding="utf-8")
    custom._cache.clear()


DEV = PRESETS["dev"][1]


def parsed(entries):
    out = {}
    for k, v in entries.items():
        c = parse_entry(k, v)
        assert isinstance(c, Custom), (k, c)
        out[c.phrase] = c
    return out


# --- the pack itself -------------------------------------------------------------------------------------------------
def test_every_preset_entry_is_valid_never_ambient_and_no_two_are_said_alike():
    cmds = parsed(DEV)
    assert custom.clashes(list(cmds.values())) == []
    for c in cmds.values():
        assert not c.ambient and len(c.aliases) <= custom.MAX_ALIASES
        if c.kind == "run":
            assert (c.where, c.enter, c.app, c.projects) == ("new", True, "auto", True), c.phrase  # "claude in <project>"
    runs = {p: c.value for p, c in cmds.items() if c.kind == "run"}
    assert runs == {
        "claude": "claude", "claude help": "claude --help", "resume claude": "claude --resume",
        "continue claude": "claude --continue", "codex": "codex",
        "codex help": "codex --help",
    }
    assert {p: c.value for p, c in cmds.items() if c.kind == "open"} == {"claude app": "Claude", "cursor": "Cursor"}


def test_common_mishearings_are_aliases():
    cmds = parsed(DEV)
    assert {"cloud help", "clawed help"} <= set(cmds["claude help"].aliases)
    assert {"kodex", "code x"} <= set(cmds["codex"].aliases)


@pytest.mark.parametrize("phrase", [p for p in DEV] + [a for v in DEV.values() for a in v.get("aliases", [])])
def test_every_preset_phrase_and_alias_routes_exactly_to_its_command(phrase):
    cmds = parsed(DEV)
    r = route(phrase, sites={}, apps={}, custom=cmds)
    assert r is not None and r.tool == "run_custom" and "loose" not in r.args, (phrase, r)


SHELL = PRESETS["shell"][1]


def test_the_shell_pack_is_read_only_front_terminal_lines_that_never_run_ambiently():
    cmds = parsed(SHELL)
    assert custom.clashes(list(cmds.values())) == []
    assert {p: c.value for p, c in cmds.items()} == {
        "git status": "git status", "git diff": "git diff --stat", "git log": "git log --oneline -n 15",
        "git branch": "git branch --show-current", "clear screen": "clear", "where am i": "pwd",
    }
    for c in cmds.values():
        assert (c.kind, c.where, c.enter, c.ambient) == ("run", "front", True, False), c.phrase


@pytest.mark.parametrize("phrase", [p for p in SHELL] + [a for v in SHELL.values() for a in v.get("aliases", [])])
def test_every_shell_phrase_and_alias_routes_exactly_to_its_command(phrase):
    r = route(phrase, sites={}, apps={}, custom=parsed(SHELL))
    assert r is not None and r.tool == "run_custom" and "loose" not in r.args, (phrase, r)


def test_the_shell_pack_installs_alongside_dev_without_clashes(cfile):
    assert custom.install_preset("dev").added and custom.install_preset("shell").added
    assert custom.problems() == [] and len(custom.load()) == len(DEV) + len(SHELL)


# --- installing ------------------------------------------------------------------------------------------------------
def test_install_into_no_file_adds_everything_in_one_private_write(cfile, monkeypatch):
    writes = []
    real = custom._write
    monkeypatch.setattr(custom, "_write", lambda data, path: (writes.append(dict(data)), real(data, path)))
    res = custom.install_preset("dev")
    assert res.error is None and res.skipped == [] and sorted(res.added) == sorted(DEV)
    assert len(writes) == 1  # all or nothing on disk
    assert json.loads(cfile.read_text()) == DEV
    assert oct(cfile.stat().st_mode & 0o777) == "0o600"
    assert set(custom.load()) == set(DEV)


def test_installing_twice_changes_nothing_and_says_so(cfile):
    custom.install_preset("dev")
    before = cfile.read_text()
    res = custom.install_preset("DEV")
    assert res.added == [] and len(res.skipped) == len(DEV) and all("already have" in why for _, why in res.skipped)
    assert cfile.read_text() == before


def test_a_phrase_you_already_have_is_never_overwritten(cfile):
    mine = {"claude": {"run": "claude --model chosen-model", "in": "new"}, "Codex HELP": {"keys": "cmd+k"}}
    write(cfile, mine)
    res = custom.install_preset("dev")
    assert {p for p, _ in res.skipped} == {"claude", "codex help"}
    data = json.loads(cfile.read_text())
    assert data["claude"] == mine["claude"] and data["Codex HELP"] == mine["Codex HELP"] and "codex help" not in data
    assert "claude help" in data


def test_an_alias_that_is_already_one_of_your_phrases_is_left_out_with_a_note(cfile):
    write(cfile, {"cloud": {"open": "iCloud Drive"}})
    res = custom.install_preset("dev")
    assert "claude" in res.added and any("'cloud'" in n for n in res.notes)
    data = json.loads(cfile.read_text())
    assert "cloud" not in data["claude"]["aliases"] and "clawed" in data["claude"]["aliases"]
    assert custom.problems() == []
    assert find("cloud", custom.load(), normalize).phrase == "cloud"  # yours still wins


def test_a_preset_phrase_that_is_one_of_your_aliases_is_skipped(cfile):
    write(cfile, {"my codex": {"run": "codex --model x", "in": "new", "aliases": ["codex"]}})
    res = custom.install_preset("dev")
    assert dict(res.skipped)["codex"].startswith("it would be heard as your command 'my codex'")


def test_a_corrupt_file_is_never_written_over(cfile):
    cfile.write_text("{oops", encoding="utf-8")
    res = custom.install_preset("dev")
    assert res.error and "not valid JSON" in res.error and res.added == []
    assert cfile.read_text() == "{oops"


def test_an_unknown_preset_writes_nothing(cfile):
    res = custom.install_preset("nope")
    assert res.error and "dev" in res.error and not cfile.exists()


def test_the_command_limit_still_holds(cfile):
    write(cfile, {f"thing {i}": {"keys": "cmd+k"} for i in range(custom.MAX_COMMANDS - 2)})
    res = custom.install_preset("dev")
    assert len(res.added) == 2 and len(json.loads(cfile.read_text())) == custom.MAX_COMMANDS
    assert all("at most" in why for _, why in res.skipped)


# --- aliases -------------------------------------------------------------------------------------------------------
def test_an_alias_is_exact_only_never_a_near_miss():
    cmds = parsed({"claude help": {"run": "x", "in": "new", "enter": True, "aliases": ["cloud help"]}})
    assert find("cloud help", cmds, normalize).phrase == "claude help"
    assert find("claude helps", cmds, normalize) is not None  # the phrase itself may be a near miss (no Return then)
    assert find("cloud helps", cmds, normalize) is None  # an alias never is
    assert find("cloud help", cmds, normalize, exact_only=True).phrase == "claude help"


def test_a_phrase_beats_another_entrys_alias_and_a_shared_alias_matches_neither():
    cmds = parsed({"cloud": {"open": "Notes"}, "claude": {"run": "claude", "in": "new", "aliases": ["cloud", "clod"]},
                   "codex": {"run": "codex", "in": "new", "aliases": ["clod"]}})
    assert find("cloud", cmds, normalize).phrase == "cloud"
    assert find("clod", cmds, normalize) is None
    bad = custom.clashes(list(cmds.values()))
    assert len(bad) == 3 and all("ignored" in b for b in bad)


def test_add_refuses_an_alias_or_phrase_that_another_command_is_said_as(cfile):
    assert custom.add("claude", {"run": "claude", "in": "new", "aliases": ["cloud"]}) is None
    why = custom.add("weather", {"open": "Weather", "aliases": ["cloud"]})
    assert why and "already said for 'claude'" in why
    why = custom.add("the cloud", {"open": "Weather"})  # "the" is dropped when matching: it would be heard as "cloud"
    assert why and "claude" in why
    assert custom.add("claude", {"run": "claude --resume", "in": "new", "aliases": ["cloud"]}) is None  # replacing itself is fine
    assert set(custom.load()) == {"claude"}


def test_a_hand_written_clash_is_reported_and_the_entry_still_works(cfile):
    write(cfile, {"claude": {"run": "claude", "in": "new", "aliases": ["kodex"]}, "codex": {"run": "codex", "in": "new", "aliases": ["kodex"]}})
    assert len(custom.problems()) == 2 and set(custom.load()) == {"claude", "codex"}


# --- a trailing "in iterm" / "in terminal" ----------------------------------------------------------------------------
def test_a_trailing_app_works_after_a_new_window_run_phrase_or_alias_only():
    cmds = parsed({"claude help": {"run": "x", "in": "new", "enter": True, "aliases": ["cloud help"]},
                   "here": {"run": "ls"}, "find it": {"keys": "cmd+f"}})
    for said, app in (("claude help in iterm", "iterm"), ("cloud help in iterm 2", "iterm"), ("claude help in the terminal", "terminal"),
                      ("claude help in iTerm2", "iterm")):
        hit = find(normalize(said), cmds, normalize, exact_only=True)
        assert hit is not None and (hit.phrase, hit.app) == (f"claude help in {app}", app), said
    for said in ("here in iterm", "find it in terminal", "claude helps in iterm", "claude help in warp", "claude help in terminal two"):
        assert find(normalize(said), cmds, normalize, exact_only=True) is None, said


def test_the_name_with_a_trailing_app_resolves_everywhere_a_name_is_looked_up(cfile):
    write(cfile, {"claude help": {"run": "x", "in": "new", "enter": True}, "here": {"run": "ls"}})
    got = custom.load().get("claude help in iterm")
    assert got is not None and (got.kind, got.app, got.value) == ("run", "iterm", "x")
    assert custom.load().get("here in iterm") is None and custom.load().get("nothing in iterm") is None
    assert "claude help in iterm" not in custom.load()  # `command list` shows your entries only


def test_one_shell_command_per_sentence_also_with_a_trailing_app(cfile):
    write(cfile, {"claude help": {"run": "x", "in": "new", "enter": True}, "codex": {"run": "codex", "in": "new", "enter": True}})
    assert route_all("claude help in iterm and codex") is None
    assert route_all("claude help in iterm")[0].args == {"name": "claude help in iterm"}


# --- the command line ----------------------------------------------------------------------------------------------
def run_cli(*args):
    from jarvis.cli import main

    return main(["command", *args])


def test_cli_preset_list_and_install(cfile, capsys):
    assert run_cli("preset", "list") == 0
    out = capsys.readouterr().out
    assert "dev:" in out and "'claude help'" in out and "cloud help" in out and not cfile.exists()
    assert run_cli("preset", "install", "dev") == 0
    out = capsys.readouterr().out
    assert "added 'claude help'" in out and f"{len(DEV)} added, 0 skipped" in out
    assert run_cli("preset", "install", "dev") == 0
    assert f"0 added, {len(DEV)} skipped" in capsys.readouterr().out
    assert run_cli("preset", "install") == 2 and run_cli("preset", "install", "nope") == 1


def test_cli_add_with_aliases_and_auto(cfile, capsys):
    assert run_cli("add", "claude help", "--run=claude --help", "--new", "--enter", "--app", "auto",
                   "--alias", "cloud help", "--alias", "clawed help") == 0
    c = custom.load()["claude help"]
    assert (c.app, c.aliases) == ("auto", ("cloud help", "clawed help"))
    capsys.readouterr()
    assert run_cli("add", "x", "--run", "ls", "--app", "iterm") == 1  # app without --new: refused, not ignored
    assert "only applies with" in capsys.readouterr().out


def test_cli_test_reports_what_the_router_really_does(cfile, capsys):
    write(cfile, {"claude help": {"run": "x", "in": "new", "enter": True, "aliases": ["cloud help"]}})
    assert run_cli("test", "Cloud, HELP!") == 0
    assert "your command 'claude help' (exact)" in capsys.readouterr().out
    assert run_cli("test", "claude helps") == 0
    out = capsys.readouterr().out
    assert "heard loosely" in out and "would NOT run" in out
    assert run_cli("test", "volume up") == 1
    assert "built-in command" in capsys.readouterr().out
    assert run_cli("test", "write a poem about the sea") == 1
    assert "language model" in capsys.readouterr().out


def test_doctor_and_listen_point_at_the_preset_when_there_are_no_commands(cfile, capsys, monkeypatch):
    from jarvis import cli

    monkeypatch.setattr(cli, "_mic_inputs", lambda: ["mic"])
    monkeypatch.setattr(cli, "_desktop_layout", lambda: None)
    monkeypatch.setattr("jarvis.desktops.mission_control_shortcuts_on", lambda: True)
    cli._doctor_local()
    assert "preset install dev" in capsys.readouterr().out
    custom.install_preset("dev")
    cli._doctor_local()
    out = capsys.readouterr().out
    cmd_lines = "\n".join(ln for ln in out.splitlines() if ln.startswith("commands:"))
    assert "preset install dev" not in out and "auto" not in cmd_lines  # "auto" is no missing app


def test_listen_says_once_at_start_where_the_preset_is_when_there_are_no_commands(cfile, capsys, runner):
    pytest.importorskip("numpy")  # _listen imports the segmenter; the Linux CI job has no numpy
    from types import SimpleNamespace

    from jarvis import cli
    from jarvis.agent import Agent
    from jarvis.tools import Toolbox

    class STT:
        def transcribe_samples(self, _):
            return ""

    class NoMic:
        on_problem = None

        def blocks(self, stop):
            return iter(())

        def flush(self):
            pass

    args = SimpleNamespace(dry_run=True, quiet=True, speak=False, no_wake=False, wake="mac", show_heard=False, session_minutes=10.0)
    assert cli._listen(Agent(None, Toolbox(runner)), STT(), args, NoMic()) == 0
    assert capsys.readouterr().out.count("preset install dev") == 1
    custom.install_preset("dev")
    assert cli._listen(Agent(None, Toolbox(runner)), STT(), args, NoMic()) == 0
    assert "preset install dev" not in capsys.readouterr().out
