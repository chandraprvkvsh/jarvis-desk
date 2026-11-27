"""macOS wording is byte-identical: tool descriptions and schemas, the system prompt, the help lines, dry-run chord
text and `--help`, compared with constants captured before the Linux wording work
(tests/data/macos_wording_snapshot.json and macos_cli_help.txt). Change the macOS text on purpose and these
fail, so that cannot happen by accident."""

from __future__ import annotations

import json
import os
from pathlib import Path

import pytest

from jarvis import agent, cli
from jarvis.screen import keys
from jarvis.tools import _HELP, Toolbox

DATA = Path(__file__).parent / "data"
CHORDS = ["cmd+w", "cmd+c", "cmd+z", "cmd+s", "ctrl+c", "cmd+shift+t", "opt+left", "cmd+ctrl+q", "escape", "cmd+left"]


@pytest.fixture(scope="module")
def snap():
    return json.loads((DATA / "macos_wording_snapshot.json").read_text(encoding="utf-8"))


def test_tool_descriptions_and_schemas_are_unchanged(snap):
    tb = Toolbox(dry_run=True)
    now = {n: [t.description, json.dumps(t.parameters, sort_keys=True)] for n, t in tb.tools.items()}
    assert now == snap["tools"]


def test_system_prompt_is_unchanged(snap):
    assert agent.SYSTEM_PROMPT == snap["SYSTEM_PROMPT"] and agent.system_prompt() == snap["system_prompt"]


def test_help_lines_are_unchanged(snap):
    assert dict(_HELP) == snap["help"]
    from jarvis.tools import _help_text

    assert {k: _help_text(k) for k in _HELP} == snap["help"]


def test_dry_run_and_spoken_chords_are_unchanged(snap):
    tb = Toolbox(dry_run=True)
    assert {c: tb.press_keys(c).text for c in CHORDS} == snap["dry_chords"]
    assert {c: keys.parse_chord(c).spoken for c in CHORDS} == snap["chord_spoken"]
    assert {a: tb.tab_nav(a).text for a in ("next_tab", "close_tab", "new_tab", "split", "tab")} == snap["tab_nav_dry"]
    assert tb.list_windows("terminals").text == snap["win_list_dry"]


def test_cli_help_is_unchanged(monkeypatch, capsys):
    monkeypatch.setenv("COLUMNS", "100")
    with pytest.raises(SystemExit):
        cli.main(["--help"])
    assert capsys.readouterr().out == (DATA / "macos_cli_help.txt").read_text(encoding="utf-8")
    assert os.environ["JARVIS_PLATFORM"] == "macos"
