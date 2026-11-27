# ruff: noqa: E501
"""Natural ways of asking for a new-window `run` command ("new claude", "fire up codex", "claude in a new terminal"),
and the CLI/doc consistency fixes that came with them.

Everything goes through the real router, Agent, HandsFree and Toolbox with the fakes of test_custom (the Bench) on a
commands file under tmp_path: nothing is typed, opened or run."""

import json
import os
import shlex
from pathlib import Path

import pytest
from test_custom import Bench, listener, say, write

from jarvis import custom
from jarvis.agent import Agent
from jarvis.custom import PRESETS, Custom, find_phrased, parse_entry
from jarvis.router import ONE_AT_A_TIME, normalize, route, route_all

DEV = PRESETS["dev"][1]


@pytest.fixture
def cfile(tmp_path, monkeypatch):
    p = tmp_path / "commands.json"
    monkeypatch.setattr(custom, "COMMANDS_FILE", p)
    custom._cache.clear()
    return p


@pytest.fixture
def proj(tmp_path):
    d = tmp_path / "code" / "jarvis"
    d.mkdir(parents=True)
    os.chmod(d, 0o700)
    return d


def dev_with(folder=None, **more):
    data = dict(DEV)
    if folder is not None:
        data["jarvis"] = {"project": str(folder)}
    return data | more


def parsed(data):
    out = {}
    for k, v in data.items():
        c = parse_entry(k, v)
        assert isinstance(c, Custom), (k, c)
        out[c.phrase] = c
    return out


POSITIVES = {
    "new claude": "claude", "new codex": "codex", "claude in a new terminal": "claude",
    "launch a claude session": "claude", "start a claude session": "claude", "new claude session": "claude",
    "fire up claude": "claude", "open up claude in a new terminal": "claude", "spin up codex": "codex",
    "new claude help": "claude help", "start a new claude session": "claude", "codex in a new window": "codex",
    "launch claude help in a new terminal window": "claude help",
}


@pytest.mark.parametrize("apps", [{}, {"claude": "Claude", "codex": "Codex", "cursor": "Cursor"}])
@pytest.mark.parametrize("said", sorted(POSITIVES))
def test_natural_phrasings_route_exactly_to_the_new_window_entry(said, apps):
    r = route(said, sites={}, apps=apps, custom=parsed(DEV))
    assert r is not None and r.tool == "run_custom", (said, r)
    assert r.args == {"name": POSITIVES[said], "phrased": "yes"}, (said, r.args)  # never "loose"


@pytest.mark.parametrize("said, name", [("help claude", "claude help"), ("claude help mode", "claude help"), ("help codex", "codex help"), ("codex help mode", "codex help")])
def test_the_new_help_aliases_are_exact(said, name):
    r = route(said, sites={}, apps={}, custom=parsed(DEV))
    assert r.args == {"name": name}


def test_the_dev_pack_stays_within_the_alias_limit_and_has_no_clashes():
    cmds = parsed(DEV)
    assert custom.clashes(list(cmds.values())) == []
    assert 0 < len(cmds["claude help"].aliases) <= custom.MAX_ALIASES == 8
    assert {"help claude", "claude help mode"} <= set(cmds["claude help"].aliases)
    assert {"help codex", "codex help mode"} <= set(cmds["codex help"].aliases)


# --- the guards ---------------------------------------------------------------------------------------------------------
@pytest.mark.parametrize("said", ["new cursor", "fire up cursor", "spin up cursor", "new claude app", "start a cursor session",
                                  "new find", "new standup", "new git status", "fire up git status"])
def test_only_new_window_run_entries_are_reached_never_open_keys_or_front_run(said):
    cmds = parsed(dev_with(**{"find": {"keys": "cmd+f"}, "standup": {"open": "https://meet.google.com/abc-defg-hij"},
                              "git status": {"run": "git status", "enter": True}}))
    r = route(said, sites={}, apps={}, custom=cmds)
    assert r is None or r.tool != "run_custom", (said, r)
    assert find_phrased(normalize(said), cmds, normalize) is None


@pytest.mark.parametrize("said", ["start claude", "open claude", "launch claude"])
def test_start_claude_still_opens_the_claude_app_when_it_is_installed(said):
    r = route(said, sites={}, apps={"claude": "Claude"}, custom=parsed(DEV))
    assert (r.tool, r.args) == ("open_app", {"name": "Claude"})


@pytest.mark.parametrize("said", ["open up cursor", "new terminal", "new tab", "new session", "start a session",
                                  "claude said something", "tell claude to stop", "new claude window", "new chat in claude"])
def test_unrelated_sentences_are_not_changed(said):
    cmds = parsed(DEV)
    with_it = route(said, sites={}, apps={"cursor": "Cursor"}, custom=cmds)
    assert with_it is None or "phrased" not in with_it.args, (said, with_it)


def test_a_near_miss_after_rewriting_is_never_a_phrased_match():
    cmds = parsed(DEV)
    for said in ["new clawd", "spin up clawd", "fire up codecks session"]:
        r = route(said, sites={}, apps={}, custom=cmds)
        assert r is None or "phrased" not in r.args, (said, r)


# --- through the Agent and the listener ----------------------------------------------------------------------------
def test_new_claude_runs_the_claude_entry_in_a_new_window(cfile):
    b = Bench(cfile, dev_with(), automation=True)
    r = Agent(None, b.tb).handle("new claude")
    assert r.ok and b.events == [("script", "claude")], (r.text, b.events)


def test_fire_up_claude_in_a_project_starts_in_that_folder(cfile, proj, tmp_path):
    b = Bench(cfile, dev_with(proj), automation=True)
    ctl, _, _ = listener(tmp_path, b, "Mac, fire up claude in jarvis.")
    assert say(ctl)[0].kind == "command"
    assert b.events == [("script", f"cd -- {shlex.quote(os.path.realpath(proj))} && claude")]


def test_spin_up_codex_in_iterm_picks_iterm(cfile):
    b = Bench(cfile, dev_with(), automation=True)
    r = Agent(None, b.tb).handle("spin up codex in iterm")
    assert r.ok and b.events == [("script", "codex")]
    assert 'application id "com.googlecode.iterm2"' in b.scripts[0][2]


def test_wake_word_then_a_phrasing_without_a_pause_runs(cfile, tmp_path):
    b = Bench(cfile, dev_with(), automation=True)
    ctl, _, _ = listener(tmp_path, b, "Mac claude in a new terminal")
    assert say(ctl)[0].kind == "command" and b.events == [("script", "claude")]


def test_the_open_window_never_runs_a_phrased_command(cfile, tmp_path):
    b = Bench(cfile, dev_with(), automation=True, front="com.apple.TextEdit")
    ctl, _, _ = listener(tmp_path, b, "Mac, open notes", "new claude", "fire up codex", session_s=600.0)
    outs = say(ctl, 3)
    assert [o.kind for o in outs] == ["command", "ignored", "ignored"]
    assert b.scripts == [] and b.typer.typed == []


def test_one_terminal_command_per_sentence_with_phrasings(cfile):
    class NoModel:
        last_used = "primary"

        def chat(self, *a, **k):
            raise AssertionError("the model must not be asked")

    b = Bench(cfile, dev_with(**{"git status": {"run": "git status", "enter": True}}), automation=True)
    assert route_all("new claude and new codex") is None
    for said in ["new claude and git status", "new claude and new codex", "fire up claude then git status"]:
        r = Agent(NoModel(), b.tb).handle(said)
        assert not r.ok and r.text == ONE_AT_A_TIME, (said, r.text)
    assert b.events == [] and b.typer.typed == []


def test_a_phrased_match_with_return_presses_it_like_an_exact_one(cfile):
    b = Bench(cfile, dev_with(), automation=False, windows_before=2)  # no Automation: the keyboard path
    r = Agent(None, b.tb).handle("new claude")
    assert r.ok and b.typer.typed == ["claude"] and ("key", "return") in b.events


# --- CLI and docs ------------------------------------------------------------------------------------------------------
def run_cli(*args):
    from jarvis.cli import main

    return main(["command", *args])


def test_command_test_refuses_two_terminal_commands_like_the_listener(cfile, capsys):
    write(cfile, dev_with(**{"git status": {"run": "git status", "enter": True}}))
    assert run_cli("test", "claude help and git status") == 1
    out = capsys.readouterr().out
    assert "One terminal command at a time" in out and "language model" not in out
    assert run_cli("test", "new claude") == 0
    assert "your command 'claude' (exact, said another way)" in capsys.readouterr().out
    assert run_cli("test", "write a poem about the sea") == 1
    assert "language model" in capsys.readouterr().out


def test_the_message_after_preset_install_is_true_for_that_pack(cfile, capsys):
    assert run_cli("preset", "install", "shell") == 0
    out = capsys.readouterr().out
    assert "terminal in FRONT" in out and "opens a new terminal window" not in out
    assert run_cli("preset", "install", "dev") == 0
    out = capsys.readouterr().out
    assert "opens a new terminal window" in out and "in iterm" in out


def test_help_and_hints_name_both_packs():
    from jarvis import cli

    assert "preset install dev" in cli.NO_COMMANDS_HINT and "preset install shell" in cli.NO_COMMANDS_HINT
    assert "dev|shell" in (cli._custom_cli.__doc__ or "")


def test_auto_says_jarvis_terminal():
    c = parse_entry("claude", DEV["claude"])
    assert "$JARVIS_TERMINAL" in c.summary


def test_jarvis_help_describes_the_audio_cues(capsys):
    from jarvis.cli import main

    with pytest.raises(SystemExit):
        main(["--help"])
    out = " ".join(capsys.readouterr().out.split())
    assert "failed command also says what went wrong" in out and "--quiet turns all sound off" in out


README = (Path(__file__).resolve().parents[1] / "README.md").read_text(encoding="utf-8")


def test_readme_matches_the_behaviour():
    assert "Audio cues" in README and "spoken by default" in README
    assert "spoken confirmation (not built)" not in README and "Accessibility is not granted" not in README
    assert "always on" in README


def test_commands_file_round_trip_keeps_the_new_aliases(cfile):
    custom.install_preset("dev")
    data = json.loads(cfile.read_text())
    assert "help claude" in data["claude help"]["aliases"]
