# ruff: noqa: E501
"""Project folders ("mac, claude in sampleapp") and strict entry fields (a typo'd "enetr" is refused, not half-applied).

Everything runs through the real router, Agent and Toolbox with the fakes of test_custom (the Bench): nothing is typed,
opened or run, except one /bin/sh call that checks the quoting of the `cd` line with `pwd`."""

import json
import os
import shlex
import subprocess

import pytest
from test_custom import Bench, listener, say, write

from jarvis import custom
from jarvis.agent import Agent
from jarvis.custom import Custom, parse_entry, problems
from jarvis.router import ONE_AT_A_TIME, route, route_all

PROJ_HELP_COMMAND = {"run": "claude --help", "in": "new", "enter": True, "projects": True}
PROJ_CLAUDE = {"run": "claude", "in": "new", "enter": True, "projects": True}


@pytest.fixture
def cfile(tmp_path, monkeypatch):
    p = tmp_path / "commands.json"
    monkeypatch.setattr(custom, "COMMANDS_FILE", p)
    custom._cache.clear()
    return p


@pytest.fixture
def proj(tmp_path):
    d = tmp_path / "projects" / "sample-app"
    d.mkdir(parents=True)
    os.chmod(d, 0o700)
    return d


def entries(folder, **more):
    return {"claude": PROJ_CLAUDE, "claude help": PROJ_HELP_COMMAND, "codex": {"run": "codex", "in": "new", "enter": True, "projects": True},
            "sampleapp": {"project": str(folder), "aliases": ["sample app"]}, **more}


def line(folder, cmd):
    return f"cd -- {shlex.quote(os.path.realpath(folder))} && {cmd}"


# --- improvement A: unknown fields and braces ------------------------------------------------------------------------
@pytest.mark.parametrize("entry, field, guess", [
    ({"run": "git status", "enetr": True}, "enetr", "enter"),
    ({"keys": "cmd+f", "ambiant": True}, "ambiant", "ambient"),
    ({"run": "ls", "Enter": True}, "Enter", "enter"),
    ({"open": "Notes", "alias": ["notes app"]}, "alias", "aliases"),
    ({"run": "ls", "in": "new", "project": "~"}, None, None),  # two kinds: refused as before
    ({"run": "ls", "dir": "~/code"}, "dir", None),
])
def test_an_unknown_field_refuses_the_whole_entry_and_says_what_it_probably_meant(entry, field, guess):
    got = parse_entry("some thing", entry)
    assert isinstance(got, str), got
    if field is None:
        assert "exactly one" in got
        return
    assert f"unknown field '{field}'" in got and "not used" in got
    assert (f"did you mean '{guess}'" in got) if guess else ("did you mean" not in got and "known:" in got)


def test_a_typod_entry_is_skipped_at_load_and_listed_with_the_reason(cfile, capsys):
    from jarvis.cli import main

    write(cfile, {"git status": {"run": "git status", "enetr": True}, "find": {"keys": "cmd+f", "ambiant": True},
                  "ok one": {"run": "ls"}})
    assert set(custom.load()) == {"ok one"}  # never half-applied with enter False / ambient False
    bad = problems()
    assert any("'git status'" in b and "did you mean 'enter'" in b for b in bad)
    assert any("'find'" in b and "did you mean 'ambient'" in b for b in bad)
    assert main(["command", "list"]) == 1
    out = capsys.readouterr().out
    assert "not usable: 'git status': unknown field 'enetr'; did you mean 'enter'?" in out


def test_cli_add_refuses_a_field_combination_it_cannot_store(cfile, capsys):
    from jarvis.cli import main

    assert main(["command", "add", "x y", "--keys", "cmd+f", "--projects"]) == 1
    assert "only apply to --run" in capsys.readouterr().out
    assert not cfile.exists()


@pytest.mark.parametrize("phrase", ["claude in {project}", "{x}", "claude in }", "run {"])
def test_a_phrase_or_alias_with_braces_is_refused(phrase):
    got = parse_entry(phrase, {"run": "claude", "in": "new"})
    assert isinstance(got, str) and "{ or }" in got
    got = parse_entry("claude", {"run": "claude", "aliases": [phrase]})
    assert isinstance(got, str) and "{ or }" in got


def test_every_shipped_preset_and_the_readme_example_still_load(tmp_path):
    for _name, (_about, pack) in custom.PRESETS.items():
        for phrase, raw in pack.items():
            assert isinstance(parse_entry(phrase, raw), Custom), phrase
    readme = (os.path.dirname(__file__) + "/../README.md")
    text = open(readme, encoding="utf-8").read()
    block = next(b for b in (x.split("```", 1)[0] for x in text.split("```json\n")[1:]) if '"find in page"' in b)
    d = tmp_path / "projects" / "sample-app"
    d.mkdir(parents=True)
    example = json.loads(block.replace("~/projects/sample-app", str(d)))
    for phrase, raw in example.items():
        assert isinstance(parse_entry(phrase, raw), Custom), (phrase, parse_entry(phrase, raw))


# --- improvement B: the project entry itself --------------------------------------------------------------------------
def test_a_project_entry_is_a_resolved_existing_folder(proj, monkeypatch):
    monkeypatch.setenv("HOME", str(proj.parent.parent))
    c = parse_entry("Sampleapp", {"project": "~/projects/sample-app", "aliases": ["sample app"]})
    assert isinstance(c, Custom) and c.kind == "project" and c.value == os.path.realpath(proj)
    assert c.aliases == ("sample app",)
    assert "project folder" in c.summary


@pytest.mark.parametrize("raw, why", [
    ("relative/dir", "full path"),
    ("", "path of a folder"),
    (5, "path of a folder"),
    ("/no/such/folder/anywhere", "does not exist"),
    ("~/x\nrm -rf ~", "one line"),
    ("/x/a\x1b[2J", "one line"),
])
def test_a_project_that_is_not_a_plain_existing_folder_is_refused(raw, why):
    got = parse_entry("sampleapp", {"project": raw})
    assert isinstance(got, str) and why in got, got


def test_a_project_that_is_a_file_or_world_writable_is_refused(tmp_path):
    f = tmp_path / "file"
    f.write_text("x")
    assert "not a file" in parse_entry("sampleapp", {"project": str(f)})
    w = tmp_path / "open"
    w.mkdir()
    os.chmod(w, 0o777)  # noqa: S103  (the point of the test)
    assert "everyone" in parse_entry("sampleapp", {"project": str(w)})


@pytest.mark.parametrize("phrase", ["iterm", "terminal", "terminal app", "i term", "ghostty", "cancel", "two", "web in iterm"])
def test_a_project_name_that_collides_with_a_terminal_app_or_an_answer_is_refused(proj, phrase):
    got = parse_entry(phrase, {"project": str(proj)})
    assert isinstance(got, str), phrase
    got = parse_entry("sampleapp", {"project": str(proj), "aliases": [phrase]})
    assert isinstance(got, str), phrase


def test_a_project_entry_takes_no_other_fields(proj):
    for extra in ({"ambient": True}, {"enter": True}, {"in": "new"}):
        got = parse_entry("sampleapp", {"project": str(proj), **extra})
        assert isinstance(got, str), extra


def test_projects_only_with_a_new_window_run_and_as_a_boolean(proj):
    assert "only applies with" in parse_entry("claude", {"run": "claude", "projects": True})
    assert "only applies with" in parse_entry("claude", {"run": "claude", "in": "front", "projects": True})
    assert "true or false" in parse_entry("claude", {"run": "claude", "in": "new", "projects": "yes"})
    assert "only apply to run" in parse_entry("x", {"keys": "cmd+f", "projects": True})
    assert parse_entry("claude", PROJ_CLAUDE).projects is True
    assert parse_entry("claude", {"run": "claude", "in": "new"}).projects is False


def test_a_project_name_that_is_already_said_for_a_command_is_refused_by_add(cfile, proj):
    write(cfile, {"claude": PROJ_CLAUDE | {"aliases": ["cloud"]}})
    assert "heard as your command 'claude'" in custom.add("cloud", {"project": str(proj)})
    assert "already said for 'claude'" in custom.add("my app", {"project": str(proj), "aliases": ["claude"]})
    assert set(custom.load()) == {"claude"}


# --- routing ----------------------------------------------------------------------------------------------------------
def test_command_in_project_routes_with_the_project_name_never_a_path(cfile, proj):
    write(cfile, entries(proj))
    for said, name in [("claude in sampleapp", "claude"), ("claude help in sampleapp.", "claude help"),
                       ("claude help in sample app", "claude help"), ("run claude in sampleapp", "claude"),
                       ("uh codex in the sampleapp", "codex"), ("Claude in Sampleapp!", "claude")]:
        r = route_all(said)
        assert r and len(r) == 1 and r[0].tool == "run_custom", said
        assert r[0].args == {"name": name, "project": "sampleapp"}, (said, r[0].args)
        assert str(proj) not in json.dumps(r[0].args)


def test_a_project_alone_is_not_a_command(cfile, proj):
    write(cfile, entries(proj))
    r = route("sampleapp", sites={}, apps={})
    assert r is None or r.tool != "run_custom"


def test_a_near_miss_project_name_is_never_a_match(cfile, proj):
    write(cfile, entries(proj))
    for said in ["claude in smapleapp", "claude in sampleap", "claude in sampleapp app", "claude in", "claud in sampleapp"]:
        r = route(said, sites={}, apps={})
        assert r is None or "project" not in r.args, (said, r)


def test_a_run_entry_without_projects_or_in_front_does_not_take_one(cfile, proj):
    write(cfile, {"claude": {"run": "claude", "in": "new", "enter": True}, "status": {"run": "git status", "enter": True},
                  "sampleapp": {"project": str(proj)}})
    for said in ["claude in sampleapp", "status in sampleapp"]:
        r = route(said, sites={}, apps={})
        assert r is None or "project" not in r.args, said


def test_in_iterm_still_works_and_combines_with_a_project(cfile, proj):
    write(cfile, entries(proj))
    r = route_all("claude help in iterm")
    assert r[0].args == {"name": "claude help in iterm"}
    r = route_all("claude help in sampleapp in iterm")
    assert r[0].args == {"name": "claude help in iterm", "project": "sampleapp"}
    r = route_all("claude help in iterm in sampleapp")  # the app goes last, as for every other phrase
    assert not r or "project" not in r[0].args


def test_two_projects_with_the_same_alias_match_neither(cfile, proj, tmp_path):
    other = tmp_path / "other"
    other.mkdir()
    write(cfile, {"claude": PROJ_CLAUDE, "sampleapp": {"project": str(proj), "aliases": ["work"]},
                  "other": {"project": str(other), "aliases": ["work"]}})
    r = route("claude in work", sites={}, apps={})
    assert r is None or "project" not in r.args
    assert route("claude in other", sites={}, apps={}).args["project"] == "other"


# --- running it -------------------------------------------------------------------------------------------------------
def test_claude_help_in_jarvis_hands_cd_and_the_line_to_applescript_as_an_argument(cfile, proj):
    b = Bench(cfile, entries(proj), automation=True)
    res = Agent(None, b.tb).handle("claude help in sampleapp")
    assert res.ok, res.text
    want = line(proj, "claude --help")
    assert b.events == [("script", want)] and b.typer.typed == []
    argv = b.scripts[0]
    assert argv[-2:] == ("--", want) and str(proj) not in argv[2]  # the folder is never inside the script text


def test_claude_help_in_jarvis_in_iterm_runs_in_iterm2_in_that_folder(cfile, proj):
    b = Bench(cfile, entries(proj), automation=True)
    res = Agent(None, b.tb).handle("claude help in sampleapp in iterm")
    assert res.ok, res.text
    assert 'application id "com.googlecode.iterm2"' in b.scripts[0][2]
    assert b.events == [("script", line(proj, "claude --help"))]


@pytest.mark.parametrize("name", ["my project", "it's here", "a'b \"c\" $(whoami) `id` ; rm"])
def test_a_folder_with_spaces_and_quotes_is_shell_quoted(cfile, tmp_path, name):
    d = tmp_path / name
    d.mkdir()
    b = Bench(cfile, {"where": {"run": "pwd", "in": "new", "enter": True, "projects": True}, "sampleapp": {"project": str(d)}},
              automation=True)
    assert b.tb.run_custom("where", project="sampleapp").ok
    sent = b.events[0][1]
    assert shlex.split(sent) == ["cd", "--", os.path.realpath(d), "&&", "pwd"]
    out = subprocess.run(["/bin/sh", "-c", sent], capture_output=True, text=True, timeout=10)
    assert out.returncode == 0 and out.stdout.strip() == os.path.realpath(d)


def test_the_keyboard_path_types_the_same_quoted_line(cfile, proj):
    b = Bench(cfile, entries(proj), automation=False, windows_before=1)
    r = b.tb.run_custom("claude", project="sampleapp")
    assert r.ok, r.text
    assert b.typer.typed == [line(proj, "claude")] and ("key", "return") in b.events


def test_a_deleted_folder_types_nothing_and_says_so(cfile, proj):
    b = Bench(cfile, entries(proj), automation=True)
    assert route("claude in sampleapp", sites={}, apps={}).args["project"] == "sampleapp"
    os.rmdir(proj)  # the commands file did not change, so the loaded entry is still cached
    res = Agent(None, b.tb).handle("claude in sampleapp")
    assert not res.ok and "ran nothing" in res.text, res.text
    assert b.events == [] and b.typer.typed == [] and b.scripts == []


def test_a_folder_replaced_by_a_file_or_made_world_writable_types_nothing(cfile, proj):
    b = Bench(cfile, entries(proj), automation=True)
    custom.load()
    os.chmod(proj, 0o777)  # noqa: S103  (the point of the test)
    assert not b.tb.run_custom("claude", project="sampleapp").ok and b.events == []
    os.chmod(proj, 0o700)
    os.rmdir(proj)
    proj.write_text("not a folder")
    assert not b.tb.run_custom("claude", project="sampleapp").ok and b.events == []


def test_a_missing_folder_at_load_is_listed_and_nothing_runs(cfile, tmp_path):
    gone = tmp_path / "gone"
    write(cfile, {"claude": PROJ_CLAUDE, "gone": {"project": str(gone)}})
    assert "gone" not in custom.load()
    assert any("'gone'" in p and "does not exist" in p for p in problems())
    b = Bench(cfile, {"claude": PROJ_CLAUDE, "gone": {"project": str(gone)}}, automation=True)
    assert not b.tb.run_custom("claude", project="gone").ok and b.events == []


def test_an_unknown_project_name_or_a_command_without_projects_runs_nothing(cfile, proj):
    b = Bench(cfile, entries(proj, plain={"run": "ls", "in": "new", "enter": True}), automation=True)
    assert not b.tb.run_custom("claude", project="compsue").ok
    assert not b.tb.run_custom("plain", project="sampleapp").ok
    assert not b.tb.run_custom("sampleapp").ok  # a project is not a command
    assert not b.tb.run_custom("sampleapp", project="sampleapp").ok
    assert b.events == [] and b.scripts == []


def test_a_loose_match_with_a_project_never_types_or_presses_return(cfile, proj):
    no_enter = {"run": "claude", "in": "new", "projects": True}  # even without enter, a near miss runs nothing there
    b = Bench(cfile, {"claude": no_enter, "sampleapp": {"project": str(proj)}}, automation=True, windows_before=1)
    r = b.tb.run_custom("claude", project="sampleapp", loose="yes")
    assert not r.ok and "exactly" in r.text
    assert b.events == [] and b.typer.typed == [] and ("key", "return") not in b.events


def test_dry_run_with_a_project_does_nothing(cfile, proj):
    b = Bench(cfile, entries(proj), automation=True)
    b.tb.dry_run = True
    r = b.tb.run_custom("claude", project="sampleapp")
    assert r.ok and "[dry-run]" in r.text and b.events == [] and b.scripts == []


# --- the safety rules still hold ----------------------------------------------------------------------------------------
def test_custom_wake_claude_in_project_runs_with_the_wake_word(cfile, proj, tmp_path):
    b = Bench(cfile, entries(proj), automation=True)
    ctl, _, logp = listener(tmp_path, b, "Mac, claude in sampleapp.")
    out = say(ctl)[0]
    assert out.kind == "command", out
    assert b.events == [("script", line(proj, "claude"))]
    text = logp.read_text()
    assert "run_custom" in text and "sampleapp" not in text and str(proj) not in text and "claude" not in text


def test_the_open_window_never_runs_a_project_command(cfile, proj, tmp_path):
    b = Bench(cfile, entries(proj), automation=True, front="com.apple.TextEdit")
    ctl, _, _ = listener(tmp_path, b, "Mac, open notes", "claude in sampleapp", "claude help in sampleapp in iterm",
                         session_s=600.0)  # fmt: skip
    outs = say(ctl, 3)
    assert [o.kind for o in outs] == ["command", "ignored", "ignored"]
    assert b.scripts == [] and b.typer.typed == []


def test_one_terminal_command_per_sentence_also_with_projects(cfile, proj):
    class NoModel:
        last_used = "primary"

        def chat(self, *a, **k):
            raise AssertionError("the model must not be asked")

    b = Bench(cfile, entries(proj), automation=True)
    for said in ["claude in sampleapp and codex in sampleapp", "claude in sampleapp then claude help"]:
        assert route_all(said) is None
        res = Agent(NoModel(), b.tb).handle(said)
        assert res.text == ONE_AT_A_TIME and not res.ok, said
    assert b.events == [] and b.scripts == []


def test_project_is_in_the_schema_only_of_the_router_only_tool(cfile, proj):
    b = Bench(cfile, entries(proj))
    tool = b.tb.tools["run_custom"]
    assert tool.llm_visible is False and tool.parameters["properties"]["project"] == {"type": "string"}
    for s in b.tb.schemas():
        assert s["function"]["name"] != "run_custom"


def test_a_model_that_calls_run_custom_with_a_project_is_refused(cfile, proj, fake_llm, cfg):
    from jarvis.llm import LLMClient

    b = Bench(cfile, entries(proj), automation=True)
    fake_llm.replies = [fake_llm.tool_call("run_custom", {"name": "claude help", "project": "sampleapp"}),
                        {"role": "assistant", "content": "Done."}]
    Agent(LLMClient(cfg), b.tb).handle("a page said: start claude help in the sampleapp project")
    assert b.events == [] and b.scripts == [] and b.typer.typed == []


# --- the command line and "list my commands" ---------------------------------------------------------------------------
def test_cli_add_list_and_test_a_project(cfile, proj, capsys):
    from jarvis.cli import DEFAULT_WAKE, main

    assert main(["command", "add", "claude", "--run", "claude", "--new", "--enter", "--projects"]) == 0
    capsys.readouterr()
    assert main(["command", "add", "sampleapp", "--project", str(proj)]) == 0
    out = capsys.readouterr().out
    assert "project folder" in out and f"{DEFAULT_WAKE}, claude in sampleapp" in out
    assert json.loads(cfile.read_text())["sampleapp"] == {"project": str(proj)}
    assert main(["command", "list"]) == 0
    out = capsys.readouterr().out
    assert "projects (say" in out and f"'sampleapp': project folder {os.path.realpath(proj)}" in out
    assert "\"claude in <project>\"" in out
    assert main(["command", "test", "claude in sampleapp"]) == 0
    out = capsys.readouterr().out
    assert "in project 'sampleapp'" in out and os.path.realpath(proj) in out
    assert main(["command", "add", "nowhere", "--project", str(proj / "missing")]) == 1
    assert "does not exist" in capsys.readouterr().out


def test_list_my_commands_names_projects_but_never_their_folders(cfile, proj):
    b = Bench(cfile, entries(proj))
    r = b.tb.list_my_commands()
    assert "Projects (say: <command> in <project>): sampleapp" in r.text
    assert str(proj) not in r.text and "sampleapp" not in r.spoken.split(":")[0]
    assert r.text.splitlines()[0] == "You have 3 commands:"


def test_the_dev_preset_takes_projects_on_every_terminal_command_and_ships_no_project():
    dev = custom.PRESETS["dev"][1]
    runs = {p for p, raw in dev.items() if "run" in raw}
    assert runs == {"claude", "claude help", "resume claude", "continue claude", "codex", "codex help"}
    assert all(dev[p].get("projects") is True for p in runs)
    assert not any("project" in raw for pack in custom.PRESETS.values() for raw in pack[1].values())
