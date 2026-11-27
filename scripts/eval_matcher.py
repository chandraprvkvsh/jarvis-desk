"""Measure the deterministic screen matcher (router click-route -> parse_request -> find -> confirm_reason) on the
golden fixtures in tests/data/screen_cases.json and print an accuracy table.

    .venv/bin/python scripts/eval_matcher.py            # table
    .venv/bin/python scripts/eval_matcher.py -v         # + every miss, grouped by weakness tag
    .venv/bin/python scripts/eval_matcher.py --json     # machine-readable

The fixtures mimic real Accessibility trees (label = first non-empty of title/description/placeholder/help, the rest
are aliases, exactly as ax.py builds them). Expected outcomes are what a USER would want, not what the code does today;
cases the matcher gets wrong are tagged "xfail" in the JSON with a "<weakness-tag>: reason" string.

Only the deterministic path is measured. A "none" result is, in the real app, handed to the model ranker (rank.py),
which is not exercised here."""

from __future__ import annotations

import argparse
import json
import sys
from collections import Counter, defaultdict
from dataclasses import dataclass, field
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "src"))

from jarvis.router import route  # noqa: E402
from jarvis.screen import policy  # noqa: E402
from jarvis.screen.elements import Element, Snapshot  # noqa: E402
from jarvis.screen.resolve import find, parse_request  # noqa: E402

CASES_PATH = ROOT / "tests" / "data" / "screen_cases.json"
WINDOW = (0, 0, 1000, 800)


def load(path: Path = CASES_PATH) -> list[dict]:
    return json.loads(path.read_text(encoding="utf-8"))["fixtures"]


def build(fixture: dict) -> tuple[Snapshot, dict[int, str]]:
    """A Snapshot from the compact fixture rows: [role, [names], row, col, {extras}]. names[0] is the label, the rest
    aliases. Returns the snapshot and a map id(element) -> fixture element id."""
    elements, ids = [], {}
    for row in fixture["elements"]:
        role, names, r, c = row[:4]
        extra = row[4] if len(row) > 4 else {}
        frame = tuple(extra.get("frame", (20 + 130 * c, 20 + 40 * r, 120, 30)))
        e = Element(role, names[0] if names else "", tuple(names[1:]), frame, ("Press",),
                    extra.get("enabled", True), extra.get("subrole", ""))  # fmt: skip
        elements.append(e)
        ids[id(e)] = extra.get("id") or (names[0] if names else "")
    snap = Snapshot(fixture["app"], fixture.get("bundle", ""), fixture.get("window", ""), WINDOW, elements)
    return snap, ids


@dataclass
class Outcome:
    routed: bool
    kind: str  # unique | ambiguous | none | unrouted
    ids: list[str] = field(default_factory=list)
    confirm: bool | None = None  # for a unique hit: does policy ask for confirmation
    refused: bool = False
    status: str = ""  # hit | wrong | ambiguous | none | unrouted
    confirm_status: str = "n/a"  # ok | missing | extra | n/a | unchecked

    @property
    def passed(self) -> bool:
        return self.status == "hit" and self.confirm_status in ("ok", "n/a", "unchecked")


def run_case(fixture: dict, case: dict) -> Outcome:
    snap, ids = build(fixture)
    r = route(case["say"])
    if r is not None and r.tool == "terminal_key" and r.args.get("or_click"):  # "press 7": a click outside terminals
        r = type(r)("click", {"target": r.args["or_click"]})
    if r is None or r.tool != "click":
        o = Outcome(False, "unrouted")
    else:
        m = find(snap, parse_request(r.args["target"]))
        o = Outcome(True, m.kind, [ids[id(e)] for e in m.best])
        if m.kind == "unique":
            e = m.best[0]
            o.confirm = policy.confirm_reason(e, snap.window) is not None
            o.refused = policy.element_refusal(e) is not None
    want, want_ids = case["expect"], case.get("ids", [])
    if want == "unique":
        o.status = ("hit" if o.kind == "unique" and o.ids == want_ids else
                    "wrong" if o.kind == "unique" else "ambiguous" if o.kind == "ambiguous" else "none")  # fmt: skip
    elif want == "ambiguous":
        o.status = ("hit" if o.kind == "ambiguous" and set(o.ids) == set(want_ids) else
                    "none" if o.kind in ("none", "unrouted") else "wrong")  # fmt: skip
    else:  # expected: nothing on screen fits
        o.status = "hit" if o.kind in ("none", "unrouted") else "wrong"
    if want == "unique" and o.status == "hit":
        exp = case.get("confirm", False)
        if exp is None:
            o.confirm_status = "unchecked"
        else:
            o.confirm_status = "ok" if o.confirm == exp else ("missing" if exp else "extra")
        if "refused" in case and o.refused != case["refused"]:
            o.confirm_status = "missing" if case["refused"] else "extra"
    return o


def all_results() -> list[tuple[dict, dict, Outcome]]:
    return [(f, c, run_case(f, c)) for f in load() for c in f["cases"]]


def _pct(n: int, d: int) -> str:
    return f"{100 * n / d:5.1f}%" if d else "    -"


def table(results) -> str:
    by: dict[str, list] = defaultdict(list)
    for f, c, o in results:
        by[f["name"]].append((c, o))
    head = (
        f"{'fixture':<22}{'n':>4}{'hit':>5}{'wrong':>6}{'ambig':>6}{'none':>5}{'unrt':>5}"
        f"{'cMISS':>6}{'cEXTRA':>7}{'pass%':>8}"
    )
    lines = [head, "-" * len(head)]
    tot = Counter()
    for name, rows in by.items():
        s = Counter(o.status for _, o in rows)
        s["unrouted"] = sum(o.kind == "unrouted" and o.status != "hit" for _, o in rows)
        miss = sum(o.confirm_status == "missing" for _, o in rows)
        extra = sum(o.confirm_status == "extra" for _, o in rows)
        ok = sum(o.passed for _, o in rows)
        lines.append(f"{name:<22}{len(rows):>4}{s['hit']:>5}{s['wrong']:>6}{s['ambiguous']:>6}{s['none']:>5}"
                     f"{s['unrouted']:>5}{miss:>6}{extra:>7}{_pct(ok, len(rows)):>8}")  # fmt: skip
        tot.update(n=len(rows), hit=s["hit"], wrong=s["wrong"], ambiguous=s["ambiguous"], none=s["none"],
                   unrouted=s["unrouted"], miss=miss, extra=extra, ok=ok)  # fmt: skip
    lines.append("-" * len(head))
    lines.append(f"{'TOTAL':<22}{tot['n']:>4}{tot['hit']:>5}{tot['wrong']:>6}{tot['ambiguous']:>6}{tot['none']:>5}"
                 f"{tot['unrouted']:>5}{tot['miss']:>6}{tot['extra']:>7}{_pct(tot['ok'], tot['n']):>8}")  # fmt: skip
    expect_unique = [(c, o) for _, c, o in results if c["expect"] == "unique"]
    picked = [o for _, o in expect_unique if o.kind == "unique"]
    lines += [
        "",
        "target hit rate (cases expecting one control): "
        f"{_pct(sum(o.status == 'hit' for _, o in expect_unique), len(expect_unique))}"
        f"  ({sum(o.status == 'hit' for _, o in expect_unique)}/{len(expect_unique)})",
        f"precision when matcher commits to one control: {_pct(sum(o.status == 'hit' for o in picked), len(picked))}"
        f"  ({sum(o.status == 'hit' for o in picked)}/{len(picked)})",
        f"confirmation correct when the right control was found: "
        f"{sum(o.confirm_status == 'ok' for _, o in expect_unique)}/"
        f"{sum(o.confirm_status in ('ok', 'missing', 'extra') for _, o in expect_unique)}"
        f"  (missing=unsafe {sum(o.confirm_status == 'missing' for _, o in expect_unique)}, "
        f"extra=friction {sum(o.confirm_status == 'extra' for _, o in expect_unique)})",
        f"cases failing today: {tot['n'] - tot['ok']}; of those tagged xfail in the JSON: "
        f"{sum(not o.passed and 'xfail' in c for _, c, o in results)}; untagged (fixture bug or regression): "
        f"{sum(not o.passed and 'xfail' not in c for _, c, o in results)}; "
        f"tagged xfail but now passing (XPASS): {sum(o.passed and 'xfail' in c for _, c, o in results)}",
    ]  # fmt: skip
    return "\n".join(lines)


def misses(results) -> str:
    groups: dict[str, list] = defaultdict(list)
    for f, c, o in results:
        if not o.passed:
            tag = c.get("xfail", "UNTAGGED: fixture bug or regression").split(":")[0]
            groups[tag].append((f, c, o))
    out = []
    for tag, rows in sorted(groups.items(), key=lambda kv: -len(kv[1])):
        out.append(f"\n[{tag}]  {len(rows)} case(s)")
        for f, c, o in rows:
            want = f"{c['expect']}{c.get('ids', '')}"
            if c["expect"] == "unique":
                want += f" confirm={c.get('confirm', False)}"
            got = f"{o.kind}{o.ids}" + (f" confirm={o.confirm}" if o.kind == "unique" else "")
            out.append(
                f"  {f['name']:<20} {c['say']!r:<38} want {want:<44} got {got}  [{o.status}/{o.confirm_status}]"
            )
    return "\n".join(out)


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("-v", "--verbose", action="store_true", help="list every case that does not pass")
    ap.add_argument("--json", action="store_true")
    args = ap.parse_args()
    results = all_results()
    if args.json:
        print(json.dumps([{"fixture": f["name"], "say": c["say"], "expect": c["expect"], "got": o.kind, "ids": o.ids,
                           "status": o.status, "confirm": o.confirm_status, "passed": o.passed}
                          for f, c, o in results], indent=1))  # fmt: skip
        return 0
    print(table(results))
    if args.verbose:
        print(misses(results))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
