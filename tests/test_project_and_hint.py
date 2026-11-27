# ruff: noqa: E501
""""claude and sampleapp": speech-to-text often writes "and" for "in". When the sentence is exactly one of your new-window
`run` phrases that takes projects plus a project's exact name, the answer is a hint ("Did you mean 'claude in
sampleapp'?"), never "one terminal command at a time", and nothing runs. Fakes only (the Bench of test_custom)."""

import pytest
from test_custom import Bench, listener, say, write
from test_projects import cfile, entries, proj  # noqa: F401  (fixtures)

from jarvis import custom
from jarvis.agent import Agent
from jarvis.router import ONE_AT_A_TIME, project_and_hint, route_all

HINT = "Did you mean 'claude in sampleapp'? Say it with 'in'."


class NoModel:
    last_used = "primary"

    def chat(self, *a, **k):
        raise AssertionError("the model must not be asked")


@pytest.mark.parametrize("said, hint", [
    ("claude and sampleapp", HINT),
    ("claude, and sampleapp", HINT),
    ("claude, sampleapp", HINT),
    ("Claude and Sampleapp.", HINT),
    ("claude help and sampleapp", "Did you mean 'claude help in sampleapp'? Say it with 'in'."),
    ("codex and sample app", "Did you mean 'codex in sampleapp'? Say it with 'in'."),  # the project's alias: its name
    ("cloud and sampleapp", HINT),  # the command's alias: its phrase
])
def test_a_projects_command_and_a_project_is_a_hint(cfile, proj, said, hint):  # noqa: F811
    write(cfile, entries(proj, claude={"run": "claude", "in": "new", "enter": True, "projects": True, "aliases": ["cloud"]}))
    assert route_all(said) is None
    assert project_and_hint(said) == hint, said


@pytest.mark.parametrize("said", [
    "claude and jarvise",  # a near miss of the project is not a project
    "claude and git status",  # a second command: still one at a time
    "claude and sampleapp and codex",  # three parts
    "sampleapp and claude",  # the order matters
    "clod and sampleapp",  # a near miss of the command
    "claude in iterm and sampleapp",
    "tell me about claude and sampleapp",
])
def test_anything_else_is_not_a_hint(cfile, proj, said):  # noqa: F811
    write(cfile, entries(proj, **{"git status": {"run": "git status", "in": "front"}}))
    assert project_and_hint(said) is None, said


def test_a_command_without_projects_or_a_front_command_gets_no_hint(cfile, proj):  # noqa: F811
    write(cfile, {"claude": {"run": "claude", "in": "new", "enter": True}, "git status": {"run": "git status"},
                  "sampleapp": {"project": str(proj)}})  # fmt: skip
    assert project_and_hint("claude and sampleapp") is None
    assert project_and_hint("git status and sampleapp") is None


def test_no_commands_file_no_hint(cfile):  # noqa: F811
    assert project_and_hint("claude and sampleapp") is None


def test_two_projects_sharing_the_name_match_neither(cfile, proj, tmp_path):  # noqa: F811
    other = tmp_path / "other"
    other.mkdir()
    write(cfile, entries(proj, other={"project": str(other), "aliases": ["sampleapp"]}))
    assert project_and_hint("claude and sampleapp") is None


@pytest.mark.parametrize("said", ["claude and sampleapp", "claude, and sampleapp", "claude help and sample app"])
def test_the_agent_answers_the_hint_and_runs_nothing(cfile, proj, said):  # noqa: F811
    b = Bench(cfile, entries(proj), automation=True)
    res = Agent(NoModel(), b.tb).handle(said)
    assert res.text.startswith("Did you mean '") and res.text != ONE_AT_A_TIME, res.text
    assert res.spoken == res.text and not res.ok and not res.acted
    assert b.events == [] and b.scripts == [] and b.typer.typed == []


def test_two_commands_with_a_project_are_still_one_at_a_time(cfile, proj):  # noqa: F811
    b = Bench(cfile, entries(proj), automation=True)
    for said in ["claude and codex", "claude in sampleapp and sampleapp", "claude and sampleapp and codex"]:
        assert Agent(NoModel(), b.tb).handle(said).text == ONE_AT_A_TIME, said
    assert b.events == [] and b.scripts == []


def test_custom_wake_project_hint_presses_nothing(cfile, proj, tmp_path):  # noqa: F811
    b = Bench(cfile, entries(proj), automation=True)
    ctl, _, logp = listener(tmp_path, b, "Mac, claude and sampleapp.")
    out = say(ctl)[0]
    assert out.kind == "command" and HINT in out.detail, out
    assert b.events == [] and b.scripts == [] and b.typer.typed == []
    assert not ctl._model_cmds  # answered locally (shell_command_mix holds it too): not a model command
    assert "sampleapp" not in logp.read_text()


def test_the_open_window_never_answers_it(cfile, proj, tmp_path):  # noqa: F811
    b = Bench(cfile, entries(proj), automation=True, front="com.apple.TextEdit")
    ctl, _, _ = listener(tmp_path, b, "Mac, open notes", "claude and sampleapp", session_s=600.0)
    outs = say(ctl, 2)
    assert outs[1].kind == "ignored", outs
    assert b.scripts == [] and b.typer.typed == []


def test_a_project_alias_that_is_also_a_command_keeps_the_one_at_a_time_refusal(cfile, proj):  # noqa: F811
    both = entries(proj, **{"deploy it": {"run": "make deploy", "in": "front"},
                            "sampleapp": {"project": str(proj), "aliases": ["deploy it"]}})  # fmt: skip
    write(cfile, both)
    assert project_and_hint("claude and deploy it") is None
    assert project_and_hint("claude and sampleapp") == HINT
    b = Bench(cfile, both, automation=True)
    assert Agent(NoModel(), b.tb).handle("claude and deploy it").text == ONE_AT_A_TIME
    assert b.events == [] and b.scripts == []


def test_command_test_prints_the_hint(cfile, proj, capsys):  # noqa: F811
    from jarvis.cli import main

    write(cfile, entries(proj))
    assert main(["command", "test", "claude and sampleapp"]) == 1
    out = capsys.readouterr().out
    assert HINT in out and "nothing would run" in out
    custom._cache.clear()
