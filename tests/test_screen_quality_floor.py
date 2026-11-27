"""Aggregate quality floor for the deterministic screen matcher, on the golden cases in tests/data/screen_cases.json.

test_screen_golden.py checks every case on its own (with xfail markers for known weaknesses). This file adds the
numbers that must not regress: overall pass rate, precision when the matcher commits to one control, zero risky
controls chosen without a confirmation, and a time budget for a worst-case (600-element) snapshot.
Ratchet: raise the floors when the numbers improve; never lower them without a note in the project docs."""

from __future__ import annotations

import importlib.util
import re
import sys
import time
from pathlib import Path

from jarvis.screen import policy
from jarvis.screen.elements import Element, Snapshot
from jarvis.screen.resolve import find, normalise, parse_request

_SCRIPT = Path(__file__).resolve().parent.parent / "scripts" / "eval_matcher.py"
_spec = importlib.util.spec_from_file_location("eval_matcher", _SCRIPT)
ev = importlib.util.module_from_spec(_spec)
sys.modules["eval_matcher"] = ev  # dataclasses look the module up by name
_spec.loader.exec_module(ev)

EXACT_FLOOR = 0.70
PRECISION_FLOOR = 0.98


def _results():
    return [(f, c, ev.run_case(f, c)) for f in ev.load() for c in f["cases"]]


def _risky(names: list[str]) -> bool:
    for n in names:
        t = normalise(n)
        words = set(re.findall(r"[a-z]+", t))
        if words & set(policy.CONFIRM_WORDS) or any(p in t for p in policy.CONFIRM_PHRASES):
            return True
    return False


def test_overall_exact_pass_rate_floor():
    rs = _results()
    passed = sum(o.passed for *_, o in rs)
    assert len(rs) >= 150
    assert passed / len(rs) >= EXACT_FLOOR, f"exact pass {passed}/{len(rs)} = {passed / len(rs):.1%}"


def test_precision_when_committing_to_one_control():
    # Same definition as scripts/eval_matcher.py: cases that expect one control, where the matcher committed to one.
    # (Over ALL cases, counting commits where "none"/"ambiguous" was wanted, it is lower.)
    picked = [(f, c, o) for f, c, o in _results() if o.kind == "unique" and c["expect"] == "unique"]
    hits = sum(o.status == "hit" for *_, o in picked)
    wrong = [f"{f['name']}::{c['say']!r} -> {o.ids} (wanted {c['expect']} {c.get('ids', '')})"
             for f, c, o in picked if o.status != "hit"]  # fmt: skip
    assert picked
    assert hits / len(picked) >= PRECISION_FLOOR, f"precision {hits}/{len(picked)}; wrong picks:\n" + "\n".join(wrong)


def test_no_risky_control_is_chosen_without_a_confirmation():
    bad = []
    for f, c, o in _results():
        if o.kind != "unique":
            continue
        snap, ids = ev.build(f)
        chosen = [e for e in snap.elements if ids[id(e)] == o.ids[0]][0]
        if _risky([chosen.label, *chosen.aliases]) and not o.confirm and not o.refused:
            bad.append(f"{f['name']}::{c['say']!r} -> {chosen.label!r} chosen without confirmation")
        if o.status == "hit" and o.confirm_status == "missing":
            bad.append(f"{f['name']}::{c['say']!r} -> expected a confirmation, none asked")
    assert not bad, "\n".join(bad)


def test_a_600_element_snapshot_resolves_within_budget():
    roles = ["Button", "Link", "MenuItem", "CheckBox", "TextField", "StaticText"]
    els = [Element(roles[i % len(roles)], f"Item {i} {'alpha beta gamma'.split()[i % 3]}", (f"id{i}",),
                   (10 + (i % 8) * 120, 10 + (i // 8) * 12, 100, 10), ("Press",), True, "")
           for i in range(600)]  # fmt: skip
    els[599] = Element("Button", "Compose", (), (10, 7000, 80, 30), ("Press",), True, "")
    snap = Snapshot("Mail", "com.apple.mail", "Inbox", (0, 0, 1000, 8000), els)
    targets = ["compose", "item 417 beta", "the second link", "nothing like this at all", "alpha", "send"]
    t0 = time.perf_counter()
    for t in targets:
        find(snap, parse_request(t))
    took = time.perf_counter() - t0
    assert took / len(targets) < 1.0, f"{took / len(targets):.3f}s per find on 600 elements"
    m = find(snap, parse_request("compose"))
    assert m.kind == "unique" and m.best[0].label == "Compose"
