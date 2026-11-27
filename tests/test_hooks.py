"""`jarvis hooks status|install|uninstall [--write]`: what goes into ~/.claude/settings.json and ~/.codex/config.toml.

Every test works on tmp_path copies; the real files are never read or written (conftest points the defaults at a temp
dir and fails the run if the real ones change). Writing needs --write; it backs up first, keeps other hooks, refuses
symlinks and other users' files, validates, and replaces atomically."""

import json
import os
import stat
import tomllib

import pytest

from jarvis import cli, hooks

EXE = "/example/user/My Code/jarvis/.venv/bin/jarvis"  # a space: the command must quote it
CMD = "'/example/user/My Code/jarvis/.venv/bin/jarvis' notify-hook claude"
FOREIGN = {"hooks": {"Stop": [{"hooks": [{"type": "command", "command": "afplay /System/Library/Sounds/Glass.aiff"}]}],
                     "PreToolUse": [{"matcher": "Bash",
                                     "hooks": [{"type": "command", "command": "/usr/local/bin/guard"}]}]},
           "model": "chosen-model", "permissions": {"allow": ["Bash(ls:*)"]}}


def files(tmp_path, claude=None, codex=None):
    (tmp_path / ".claude").mkdir()
    (tmp_path / ".codex").mkdir()
    c, x = tmp_path / ".claude" / "settings.json", tmp_path / ".codex" / "config.toml"
    if claude is not None:
        c.write_text(claude if isinstance(claude, str) else json.dumps(claude, indent=2))
        os.chmod(c, 0o644)
    if codex is not None:
        x.write_text(codex)
        os.chmod(x, 0o600)
    return c, x


def run(action, c, x, write=False, exe=EXE):
    out = []
    rc = hooks.run(action, write=write, claude_path=c, codex_path=x, exe=exe, out=out.append)
    return rc, "\n".join(out)


def test_the_exact_config():
    snip = hooks.claude_snippet(EXE)
    assert snip == {"hooks": {
        "Notification": [{"matcher": "permission_prompt|idle_prompt",
                          "hooks": [{"type": "command", "command": CMD, "async": True, "timeout": 10}]}],
        "Stop": [{"hooks": [{"type": "command", "command": CMD, "async": True, "timeout": 10}]}]}}
    assert hooks.codex_line(EXE) == 'notify = ["/example/user/My Code/jarvis/.venv/bin/jarvis", "notify-hook", "codex"]'
    assert tomllib.loads(hooks.codex_line(EXE))["notify"] == [EXE, "notify-hook", "codex"]


def test_default_exe_is_the_absolute_venv_script():
    p = hooks.default_exe()
    assert p.is_absolute() and p.name == "jarvis" and p.parent.name == "bin"


@pytest.mark.parametrize("bad", ["relative/jarvis", "/x/com\npuse", "/x/\x1b[1m", ""])
def test_a_strange_exe_path_is_refused(tmp_path, bad):
    c, x = files(tmp_path)
    rc, out = run("install", c, x, write=True, exe=bad)
    assert rc == 1 and not c.exists() and not x.exists()


def test_install_without_write_only_prints(tmp_path):
    c, x = files(tmp_path, claude=FOREIGN, codex='model = "o4"\n\n[tui]\nnotifications = true\n')
    before = (c.read_bytes(), x.read_bytes())
    rc, out = run("install", c, x)
    assert rc == 0 and (c.read_bytes(), x.read_bytes()) == before
    assert CMD in out and hooks.codex_line(EXE) in out and "--write" in out and "before the first [table]" in out
    assert list(tmp_path.glob("**/*jarvis-bak*")) == []


def test_install_write_merges_and_keeps_foreign_hooks(tmp_path):
    c, x = files(tmp_path, claude=FOREIGN, codex='model = "o4"\n\n[tui]\nnotifications = true\n')
    rc, out = run("install", c, x, write=True)
    assert rc == 0, out
    data = json.loads(c.read_text())
    assert data["model"] == "chosen-model" and data["permissions"] == FOREIGN["permissions"]
    assert data["hooks"]["PreToolUse"] == FOREIGN["hooks"]["PreToolUse"]
    assert data["hooks"]["Stop"][0] == FOREIGN["hooks"]["Stop"][0]  # theirs first and untouched
    assert data["hooks"]["Stop"][1]["hooks"][0]["command"] == CMD
    assert data["hooks"]["Notification"][0]["matcher"] == "permission_prompt|idle_prompt"
    assert hooks.claude_status(data, EXE) == "installed"
    assert stat.S_IMODE(c.stat().st_mode) == 0o644  # the file keeps its mode
    t = x.read_text()
    assert t.index("notify = ") < t.index("[tui]")
    parsed = tomllib.loads(t)
    assert parsed["notify"] == [EXE, "notify-hook", "codex"] and parsed["tui"] == {"notifications": True}
    assert parsed["model"] == "o4"


def test_install_is_idempotent(tmp_path):
    c, x = files(tmp_path, claude=FOREIGN, codex='model = "o4"\n')
    run("install", c, x, write=True)
    once = (c.read_text(), x.read_text())
    rc, out = run("install", c, x, write=True)
    assert rc == 0 and (c.read_text(), x.read_text()) == once and "already" in out
    assert len(list(tmp_path.glob("**/*jarvis-bak*"))) == 2  # no new backups for a no-op


def test_backup_is_made_first_and_private(tmp_path):
    c, x = files(tmp_path, claude=FOREIGN, codex='model = "o4"\n')
    orig = c.read_bytes(), x.read_bytes()
    run("install", c, x, write=True)
    (cb,) = list((tmp_path / ".claude").glob("settings.json.jarvis-bak-*"))
    (xb,) = list((tmp_path / ".codex").glob("config.toml.jarvis-bak-*"))
    assert (cb.read_bytes(), xb.read_bytes()) == orig
    assert stat.S_IMODE(cb.stat().st_mode) == 0o600 and stat.S_IMODE(xb.stat().st_mode) == 0o600


def test_missing_files_are_created_private(tmp_path):
    c, x = files(tmp_path)
    rc, out = run("install", c, x, write=True)
    assert rc == 0, out
    assert hooks.claude_status(json.loads(c.read_text()), EXE) == "installed"
    assert tomllib.loads(x.read_text())["notify"][1:] == ["notify-hook", "codex"]
    assert stat.S_IMODE(c.stat().st_mode) == 0o600 and stat.S_IMODE(x.stat().st_mode) == 0o600


def test_missing_app_folders_are_not_created(tmp_path):
    c, x = tmp_path / ".claude" / "settings.json", tmp_path / ".codex" / "config.toml"
    rc, out = run("install", c, x, write=True)
    assert rc == 1 and not (tmp_path / ".claude").exists() and not (tmp_path / ".codex").exists()


@pytest.mark.parametrize("which", ["claude", "codex"])
def test_a_symlink_is_refused(tmp_path, which):
    c, x = files(tmp_path)
    real = tmp_path / "dotfiles"
    real.write_text("{}" if which == "claude" else "")
    (c if which == "claude" else x).symlink_to(real)
    rc, out = run("install", c, x, write=True)
    assert rc == 1 and "is a symlink; edit the file it points to by hand" in out and real.read_text() in ("{}", "")


def test_a_file_of_another_user_is_refused(tmp_path, monkeypatch):
    c, x = files(tmp_path, claude={}, codex="")
    monkeypatch.setattr(hooks, "_uid", lambda: os.getuid() + 1)
    rc, out = run("install", c, x, write=True)
    assert rc == 1 and "not yours" in out and c.read_text() == "{}" and x.read_text() == ""


def test_invalid_json_is_refused_and_untouched(tmp_path):
    c, x = files(tmp_path, claude='{"hooks": {,}', codex="")
    rc, out = run("install", c, x, write=True)
    assert rc == 1 and c.read_text() == '{"hooks": {,}'


@pytest.mark.parametrize("shape", [[], {"hooks": []}, {"hooks": {"Stop": {}}}, {"hooks": {"Stop": [5]}}])
def test_unexpected_shapes_are_refused(tmp_path, shape):
    c, x = files(tmp_path, claude=shape, codex="")
    before = c.read_text()
    rc, out = run("install", c, x, write=True)
    assert c.read_text() == before and "Claude" in out and rc == 1


def test_a_foreign_codex_notify_is_refused_and_the_line_printed(tmp_path):
    toml = 'notify = ["/usr/local/bin/notify-me", "--loud"]\nmodel = "o4"\n'
    c, x = files(tmp_path, codex=toml)
    rc, out = run("install", c, x, write=True)
    assert rc == 1 and x.read_text() == toml and hooks.codex_line(EXE) in out and "notify-me" not in out.split("\n")[-1]
    assert hooks.codex_status(toml, EXE) == "foreign"
    assert json.loads(c.read_text())  # Claude was still installed


@pytest.mark.parametrize("toml", [
    '[profiles.x]\nmodel = "a"\n',
    'model = "o4"\n[[mcp]]\nname = "a"\n',
    'arr = [\n[1, 2],\n[3],\n]\n[t]\nk = 1\n',  # a line starting with "[" inside an array is not a table
    'msg = """\n[not a table]\n"""\n[t]\nk = 1\n',
    'model = "o4"',  # no newline at the end, no table
    '',
    '# only a comment\n',
])
def test_notify_goes_before_the_first_table(tmp_path, toml):
    c, x = files(tmp_path, codex=toml)
    rc, out = run("install", c, x, write=True)
    assert rc == 0, out
    new = tomllib.loads(x.read_text())
    assert new.pop("notify") == [EXE, "notify-hook", "codex"]
    assert new == tomllib.loads(toml)  # everything else means exactly what it meant


def test_invalid_toml_is_refused(tmp_path):
    c, x = files(tmp_path, codex="model = \n[[[\n")
    rc, out = run("install", c, x, write=True)
    assert rc == 1 and x.read_text() == "model = \n[[[\n"


def test_status(tmp_path):
    c, x = files(tmp_path, claude=FOREIGN, codex='model = "o4"\n')
    rc, out = run("status", c, x)
    assert rc == 0 and "not installed" in out
    run("install", c, x, write=True)
    rc, out = run("status", c, x)
    assert out.count(": installed") == 2
    rc, out = run("status", c, x, exe="/elsewhere/.venv/bin/jarvis")  # the venv moved
    assert "another jarvis" in out


def test_stale_entries_are_replaced_by_install(tmp_path):
    c, x = files(tmp_path, claude=FOREIGN, codex='model = "o4"\n')
    run("install", c, x, write=True, exe="/old/.venv/bin/jarvis")
    rc, out = run("install", c, x, write=True)
    assert rc == 0, out
    data = json.loads(c.read_text())
    cmds = [h["command"] for ev in data["hooks"].values() for g in ev for h in g["hooks"]]
    assert "/old/" not in " ".join(cmds) and cmds.count(CMD) == 2 and hooks.claude_status(data, EXE) == "installed"
    assert tomllib.loads(x.read_text())["notify"][0] == EXE


def test_uninstall_removes_only_ours(tmp_path):
    toml = 'model = "o4"\n\n[tui]\nnotifications = true\n'
    c, x = files(tmp_path, claude=FOREIGN, codex=toml)
    run("install", c, x, write=True)
    rc, out = run("uninstall", c, x)  # print only
    assert rc == 0 and CMD in json.dumps(json.loads(c.read_text()))
    rc, out = run("uninstall", c, x, write=True)
    assert rc == 0, out
    assert json.loads(c.read_text()) == FOREIGN
    assert tomllib.loads(x.read_text()) == tomllib.loads(toml)
    assert "notify" not in x.read_text()
    rc, out = run("uninstall", c, x, write=True)  # again: nothing to do, no new backup
    assert rc == 0 and "not installed" in out


def test_uninstall_keeps_your_hooks_that_share_a_group_with_ours(tmp_path):
    mine = {"type": "command", "command": "afplay /System/Library/Sounds/Glass.aiff"}
    ours = {"type": "command", "command": CMD, "async": True, "timeout": 10}
    c, x = files(tmp_path, claude={"hooks": {"Stop": [{"hooks": [mine, ours]}]}}, codex="")
    rc, out = run("uninstall", c, x, write=True)
    assert rc == 0, out
    assert json.loads(c.read_text()) == {"hooks": {"Stop": [{"hooks": [mine]}]}}


def test_uninstall_leaves_a_foreign_notify_alone(tmp_path):
    toml = 'notify = ["/usr/local/bin/notify-me"]\n'
    c, x = files(tmp_path, codex=toml)
    rc, out = run("uninstall", c, x, write=True)
    assert x.read_text() == toml


def test_cli_hooks_print_only_by_default_and_never_touch_the_real_files(tmp_path, monkeypatch, capsys):
    c, x = files(tmp_path)
    monkeypatch.setattr(hooks, "CLAUDE_SETTINGS", c)
    monkeypatch.setattr(hooks, "CODEX_CONFIG", x)
    assert cli.main(["hooks", "install"]) == 0
    assert not c.exists() and not x.exists()
    assert "notify-hook claude" in capsys.readouterr().out
    assert cli.main(["hooks", "status"]) == 0
    assert cli.main(["hooks", "bogus"]) == 2
    assert cli.main(["hooks", "install", "--write"]) == 0
    assert hooks.claude_status(json.loads(c.read_text()), hooks.default_exe()) == "installed"


def test_doctor_has_one_alerts_line(tmp_path, monkeypatch, capsys):
    c, x = files(tmp_path)
    monkeypatch.setattr(hooks, "CLAUDE_SETTINGS", c)
    monkeypatch.setattr(hooks, "CODEX_CONFIG", x)
    cli._doctor_local()
    lines = [ln for ln in capsys.readouterr().out.splitlines() if ln.startswith("alerts:")]
    assert len(lines) == 1 and "not installed" in lines[0] and "jarvis hooks install" in lines[0]
    hooks.run("install", write=True, claude_path=c, codex_path=x, out=lambda s: None)
    cli._doctor_local()
    lines = [ln for ln in capsys.readouterr().out.splitlines() if ln.startswith("alerts:")]
    assert len(lines) == 1 and "Claude Code hooks installed" in lines[0] and "codex notify installed" in lines[0]


# --- lost update, strict "ours", no Infinity, codex placement ------------------------------------------
def test_lost_update_between_read_and_write(tmp_path, monkeypatch):
    """Claude Code saves a permission between our read and our write: refuse, never overwrite its change."""
    c, x = files(tmp_path, claude={"permissions": {"allow": []}}, codex="")
    real_merge = hooks.claude_merge

    def merge_then_race(data, exe):
        new = real_merge(data, exe)
        c.write_text('{"permissions": {"allow": ["Bash(ls)"]}, "model": "x"}')  # same size or not: content differs
        return new

    monkeypatch.setattr(hooks, "claude_merge", merge_then_race)
    rc, out = run("install", c, x, write=True)
    assert rc == 1 and "changed while" in out
    assert json.loads(c.read_text())["model"] == "x"


def test_lost_update_same_size_same_mtime_is_still_caught(tmp_path, monkeypatch):
    c, x = files(tmp_path, claude='{"a": 1}', codex="")
    st = c.stat()
    real_merge = hooks.claude_merge

    def race(data, exe):
        new = real_merge(data, exe)
        c.write_text('{"a": 2}')
        os.utime(c, ns=(st.st_atime_ns, st.st_mtime_ns))  # a writer that keeps size and time
        return new

    monkeypatch.setattr(hooks, "claude_merge", race)
    rc, out = run("install", c, x, write=True)
    assert rc == 1 and json.loads(c.read_text()) == {"a": 2}


@pytest.mark.parametrize("cmd", [
    "/usr/local/bin/acme-notify-hook claude --sound",
    "/usr/local/bin/notify-hook claude",
    "'/x/.venv/bin/jarvis' notify-hook claude --extra",
    "/x/.venv/bin/jarvis notify-hook codex",
    "echo jarvis notify-hook claude",
    "/x/bin/jarvis-wrapper notify-hook claude",
    "/x/.venv/bin/jarvis notify-hook claude; rm -rf ~",
    "'unterminated notify-hook claude",
])
def test_uninstall_keeps_foreign_hooks_that_merely_look_like_ours(tmp_path, cmd):
    other = {"type": "command", "command": cmd}
    data = {"hooks": {"Stop": [{"hooks": [other]}]}}
    assert hooks.claude_remove(data) == data
    assert hooks.claude_status(data, EXE) == "missing"
    merged = hooks.claude_merge(data, EXE)
    assert other in merged["hooks"]["Stop"][0]["hooks"]  # a stale-looking foreign entry is never replaced


def test_ours_from_another_path_is_still_ours():
    for cmd in ("'/old place/.venv/bin/jarvis' notify-hook claude", "/old/.venv/bin/jarvis notify-hook claude"):
        data = {"hooks": {"Stop": [{"hooks": [{"type": "command", "command": cmd}]}]}}
        assert hooks.claude_status(data, EXE) == "stale" and hooks.claude_remove(data) == {}


def test_codex_ours_is_strict():
    assert hooks._ours_notify([EXE, "notify-hook", "codex"])
    for v in (["/usr/bin/acme-notify-hook", "codex"], ["/x/notify", "notify-hook", "codex"],
              [EXE, "notify-hook", "codex", "--x"], [EXE, "codex", "notify-hook"], "x"):
        assert not hooks._ours_notify(v)


@pytest.mark.parametrize("raw", ['{"x": 1e400}', '{"x": NaN}', '{"x": -Infinity}', '{"x": [Infinity]}'])
def test_non_finite_numbers_are_refused(tmp_path, raw):
    c, x = files(tmp_path, claude=raw, codex="")
    rc, out = run("install", c, x, write=True)
    assert rc == 1 and "infinity" in out.lower() and c.read_text() == raw
    assert not hooks._valid_json('{"x": Infinity}') and not hooks._valid_json('{"x": 1e400}')
    with pytest.raises(ValueError):
        hooks._dump_json({"x": float("inf")})


def test_notify_goes_before_a_tables_leading_comment(tmp_path):
    toml = 'model = "o4"\n\n# my profile settings\n# second line\n[profiles.x]\nmodel = "a"\n'
    c, x = files(tmp_path, codex=toml)
    run("install", c, x, write=True)
    t = x.read_text()
    assert t.index("notify = ") < t.index("# my profile settings") < t.index("[profiles.x]")
    assert "# second line\n[profiles.x]" in t


@pytest.mark.parametrize("toml", ['model = "o4"\n\n[tui]\nnotifications = true\n', '[t]\nk = 1\n', 'a = 1\n', '',
                                  'model = "o4"\n\n# about t\n[t]\nk = 1\n'])
def test_codex_install_then_uninstall_is_byte_identical(tmp_path, toml):
    c, x = files(tmp_path, codex=toml)
    run("install", c, x, write=True)
    run("uninstall", c, x, write=True)
    assert x.read_text() == toml
