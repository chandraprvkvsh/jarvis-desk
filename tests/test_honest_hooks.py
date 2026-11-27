"""`jarvis hooks` says the truth about what is there: a hand-merged quoted path is installed, one event of two is
"partly installed", print mode with an old entry says to remove it, and a file that cannot be read is "unreadable".
tmp_path copies only (conftest keeps the real files untouched)."""

import json

import pytest
from test_hooks import CMD, EXE, FOREIGN, files, run

from jarvis import hooks


def _handler(cmd):
    return {"type": "command", "command": cmd, "async": True, "timeout": 10}


@pytest.mark.parametrize("cmd", [
    '"/example/user/My Code/jarvis/.venv/bin/jarvis" notify-hook claude',  # double quotes, as a person would write it
    "/example/user/My\\ Code/jarvis/.venv/bin/jarvis notify-hook claude",  # a backslash-escaped space
    "'/example/user/My Code/jarvis/.venv/bin/jarvis'  notify-hook   claude",  # extra spaces
])  # fmt: skip
def test_a_hand_merged_quoted_path_counts_as_installed(cmd):
    data = {"hooks": {"Notification": [{"matcher": hooks.MATCHER, "hooks": [_handler(cmd)]}],
                      "Stop": [{"hooks": [_handler(cmd)]}]}}  # fmt: skip
    assert hooks.claude_status(data, EXE) == "installed"
    assert hooks.claude_merge(data, EXE) == data  # nothing is added twice


def test_a_different_path_is_still_stale_not_installed():
    other = "'/example/user/Other/jarvis/.venv/bin/jarvis' notify-hook claude"
    data = {"hooks": {"Notification": [{"matcher": hooks.MATCHER, "hooks": [_handler(other)]}],
                      "Stop": [{"hooks": [_handler(other)]}]}}  # fmt: skip
    assert hooks.claude_status(data, EXE) == "stale"


def test_only_one_event_is_partly_installed(tmp_path):
    data = {"hooks": {"Stop": [{"hooks": [_handler(CMD)]}]}}
    assert hooks.claude_status(data, EXE) == "partial"
    c, x = files(tmp_path, claude=data, codex="")
    rc, out = run("status", c, x)
    assert "partly installed" in out and "jarvis hooks install" in out
    rc, out = run("install", c, x)  # print mode: only the missing event is shown, so nothing is merged twice
    shown = out.split("(your other hooks stay as they are):\n", 1)[1].split("\ncodex:", 1)[0]
    assert json.loads(shown) == {"hooks": {"Notification": [{"matcher": hooks.MATCHER, "hooks": [_handler(CMD)]}]}}
    rc, out = run("install", c, x, write=True)
    after = json.loads(c.read_text())
    assert rc == 0 and hooks.claude_status(after, EXE) == "installed"
    assert [h["command"] for ev in after["hooks"].values() for g in ev for h in g["hooks"]] == [CMD, CMD]


def test_partly_installed_in_the_doctor_line(tmp_path, monkeypatch):
    monkeypatch.setattr(hooks, "default_exe", lambda: EXE)  # doctor checks for the jarvis that is running
    c, x = files(tmp_path, claude={"hooks": {"Stop": [{"hooks": [_handler(CMD)]}]}}, codex="")
    line = hooks.doctor_line(c, x)
    assert "Claude Code hooks partly installed" in line and "jarvis hooks install" in line


def test_print_mode_with_a_stale_entry_says_to_remove_the_old_one(tmp_path):
    c, x = files(tmp_path, claude=FOREIGN, codex='model = "o4"\n')
    run("install", c, x, write=True, exe="/old/.venv/bin/jarvis")
    rc, out = run("install", c, x)  # print only
    claude_part, codex_part = out.split("\ncodex:", 1)
    assert "remove the old jarvis notify-hook entries" in claude_part
    assert "replace the old jarvis notify line" in codex_part
    assert "/old/" in json.loads(c.read_text())["hooks"]["Stop"][-1]["hooks"][0]["command"]  # nothing written


def test_non_utf8_settings_are_refused_untouched_and_status_says_unreadable(tmp_path):
    c, x = files(tmp_path, codex="")
    c.write_bytes(b'{"model": "\xff\xfe"}')
    rc, out = run("install", c, x, write=True)
    assert rc == 1 and "not UTF-8" in out and c.read_bytes() == b'{"model": "\xff\xfe"}'
    rc, out = run("status", c, x)
    assert "unreadable" in out and "not UTF-8" in out


def test_doctor_line_says_unreadable(tmp_path):
    c, x = files(tmp_path, claude="{not json", codex="[[[")
    line = hooks.doctor_line(c, x)
    assert line.startswith("alerts:") and line.count("unreadable") == 2


def test_doctor_line_when_a_file_cannot_be_opened(tmp_path, monkeypatch):
    c, x = files(tmp_path, claude="{}", codex="")

    def denied(*a, **k):
        raise PermissionError(13, "Permission denied")

    monkeypatch.setattr(hooks.os, "open", denied)
    line = hooks.doctor_line(c, x)
    assert line.count("unreadable") == 2 and "Permission denied" in line


def test_file_changed_right_before_the_swap_removes_the_temp_file(tmp_path, monkeypatch):
    """The second check (after the temp file is written, before os.replace) catches a save the first one missed."""
    c, x = files(tmp_path, claude='{"a": 1}', codex="")
    real = hooks._unchanged
    calls = []

    def second_call_races(path, expect):
        calls.append(path)
        if len(calls) == 2:
            path.write_text('{"a": 2}')
        return real(path, expect)

    monkeypatch.setattr(hooks, "_unchanged", second_call_races)
    with pytest.raises(hooks.Refused, match="changed while"):
        hooks.safe_write(c, '{"b": 1}\n', hooks._valid_json, expect=c.read_bytes())
    assert json.loads(c.read_text()) == {"a": 2} and len(calls) == 2
    assert not [p for p in c.parent.iterdir() if "jarvis-tmp" in p.name]  # no temp file left behind


@pytest.mark.parametrize("tail", ["notify-hook\nclaude", "notify-hook claude\r", "notify-hook\tclaude",
                                  "notify-hook claude\x00", "notify-hook claude\x85", "notify-hook claude "])
def test_a_command_with_a_control_character_is_never_ours(tail):
    """A shell runs `...jarvis notify-hook` and then `claude` for a newline: that is not our command."""
    cmd = "/example/user/My\\ Code/jarvis/.venv/bin/jarvis " + tail
    data = {"hooks": {"Notification": [{"matcher": hooks.MATCHER, "hooks": [_handler(cmd)]}],
                      "Stop": [{"hooks": [_handler(cmd)]}]}}  # fmt: skip
    assert not hooks._ours(_handler(cmd))
    assert hooks.claude_status(data, EXE) == "missing"
    assert hooks.claude_remove(data) == data  # uninstall leaves it alone: it is not something we wrote


def test_stale_print_mode_shows_only_what_this_path_lacks(tmp_path):
    """Notification is ours for this path, Stop is ours for another: print only Stop, never a second Notification."""
    old = "/old/.venv/bin/jarvis notify-hook claude"
    data = {"hooks": {"Notification": [{"matcher": hooks.MATCHER, "hooks": [_handler(CMD)]}],
                      "Stop": [{"hooks": [_handler(old)]}]}}  # fmt: skip
    assert hooks.claude_status(data, EXE) == "stale"
    c, x = files(tmp_path, claude=data, codex="")
    rc, out = run("install", c, x)
    assert "remove the old jarvis notify-hook entries" in out
    shown = out.split("(your other hooks stay as they are):\n", 1)[1].split("\ncodex:", 1)[0]
    assert json.loads(shown) == {"hooks": {"Stop": [{"hooks": [_handler(CMD)]}]}}
