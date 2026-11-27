"""Golden cases for the deterministic screen matcher (router click-route -> parse_request -> find -> confirm_reason).

Fixtures live in tests/data/screen_cases.json: realistic Accessibility-tree control lists with spoken variants as a
speech-to-text would write them. Expectations are what a USER wants. Where the matcher does not deliver yet the case
carries an "xfail": "<weakness-tag>: reason" and runs as xfail(strict=True): when someone fixes the weakness the case
XPASSes, strict mode fails the run, and the marker must be deleted from the JSON. Nothing is skipped or hidden.

The same runner prints the accuracy table: .venv/bin/python scripts/eval_matcher.py -v"""

from __future__ import annotations

import importlib.util
import json
import sys
from pathlib import Path

import pytest

_SCRIPT = Path(__file__).resolve().parent.parent / "scripts" / "eval_matcher.py"
_spec = importlib.util.spec_from_file_location("eval_matcher", _SCRIPT)
ev = importlib.util.module_from_spec(_spec)
sys.modules["eval_matcher"] = ev  # dataclasses look the module up by name
_spec.loader.exec_module(ev)

FIXTURES = ev.load()
CASES = [(f, c) for f in FIXTURES for c in f["cases"]]


def _param(f: dict, c: dict):
    marks = []
    if c.get("xfail"):
        marks.append(pytest.mark.xfail(strict=True, reason=c["xfail"]))
    return pytest.param(f, c, id=f"{f['name']}::{c['say']}", marks=marks)


@pytest.mark.parametrize("fixture,case", [_param(f, c) for f, c in CASES])
def test_golden_case(fixture, case):
    o = ev.run_case(fixture, case)
    want = f"{case['expect']} {case.get('ids', '')}".strip()
    got = f"{o.kind} {o.ids} confirm={o.confirm}"
    assert o.status == "hit", f"{case['say']!r}: wanted {want}, got {got}"
    assert o.confirm_status in ("ok", "n/a", "unchecked"), (
        f"{case['say']!r}: right control but confirmation is {o.confirm_status} "
        f"(wanted confirm={case.get('confirm', False)}, got {o.confirm})")  # fmt: skip


def test_fixtures_are_well_formed():
    assert len(FIXTURES) >= 12
    assert len(CASES) >= 150
    names = [f["name"] for f in FIXTURES]
    assert len(names) == len(set(names))
    for f in FIXTURES:
        ids = []
        for row in f["elements"]:
            role, labels, r, c = row[:4]
            extra = row[4] if len(row) > 4 else {}
            ids.append(extra.get("id") or (labels[0] if labels else ""))
            assert isinstance(labels, list) and isinstance(r, int) and isinstance(c, int)
            assert c <= 7, f"{f['name']}: column {c} would sit outside the 1000pt window"
        assert len(ids) == len(set(ids)), f"{f['name']}: duplicate element ids"
        for case in f["cases"]:
            assert case["expect"] in ("unique", "ambiguous", "none"), case
            assert set(case.get("ids", [])) <= set(ids), f"{f['name']}: {case['say']!r} names an unknown element id"
            assert (case["expect"] == "none") == ("ids" not in case), case
            if case["expect"] == "unique":
                assert len(case["ids"]) == 1, case
            if "xfail" in case:
                tag, _, why = case["xfail"].partition(":")
                assert tag.strip() and why.strip(), f"xfail needs '<tag>: reason': {case}"


def test_fixture_file_is_valid_utf8_json():
    raw = ev.CASES_PATH.read_text(encoding="utf-8")
    assert json.loads(raw)["fixtures"]
    assert "’" in raw  # macOS labels use the curly apostrophe; the fixtures must keep it
