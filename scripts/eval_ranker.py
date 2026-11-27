#!/usr/bin/env python3
"""Measure the model ranker (screen/rank.py) on the golden fixtures where the name matcher finds nothing.

    uv run python scripts/eval_ranker.py            # uses the configured model endpoint
    uv run python scripts/eval_ranker.py --json

Only SYNTHETIC fixture labels (tests/data/screen_cases.json) are sent: no real window is read and no screenshot is made.
For each case that expects exactly one control and where the deterministic matcher answers "none", the ranker gets the
same candidate list the app would give it. We report: right pick, wrong pick (the one that matters: the user is asked
to confirm every model pick, so a wrong one costs a refusal, not a click), and no pick. The API key is never printed."""

from __future__ import annotations

import argparse
import json
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "src"))
sys.path.insert(0, str(ROOT / "scripts"))

import eval_matcher as em  # noqa: E402

from jarvis.config import ConfigError, load_config  # noqa: E402
from jarvis.llm import LLMClient  # noqa: E402
from jarvis.router import route  # noqa: E402
from jarvis.screen.rank import rank  # noqa: E402
from jarvis.screen.resolve import find, parse_request  # noqa: E402


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--json", action="store_true")
    a = ap.parse_args()
    try:
        llm = LLMClient(load_config())
    except ConfigError as e:
        print(f"no model configured: {e}")
        return 2
    rows = []
    for f in em.load():
        snap, ids = em.build(f)
        for c in f["cases"]:
            if c["expect"] != "unique":
                continue
            r = route(c["say"])
            if r is None or r.tool != "click":
                continue
            m = find(snap, parse_request(r.args["target"]))
            if m.kind != "none" or not m.best:
                continue
            t0 = time.perf_counter()
            i = rank(llm, r.args["target"], snap.app, m.best)
            dt = time.perf_counter() - t0
            got = ids[id(m.best[i])] if i is not None else None
            want = c["ids"][0] if c.get("ids") else None
            rows.append({"fixture": f["name"], "say": c["say"], "want": want, "got": got, "s": round(dt, 2),
                         "result": "right" if got == want else "none" if got is None else "wrong"})
    n = len(rows)
    right = sum(r["result"] == "right" for r in rows)
    wrong = sum(r["result"] == "wrong" for r in rows)
    none = sum(r["result"] == "none" for r in rows)
    lat = sorted(r["s"] for r in rows)
    summary = {"cases": n, "right": right, "wrong": wrong, "no_pick": none,
               "median_s": lat[len(lat) // 2] if lat else None, "max_s": lat[-1] if lat else None}
    if a.json:
        print(json.dumps({"summary": summary, "rows": rows}, indent=1))
    else:
        for r in rows:
            print(f"{r['result']:6} {r['fixture']:<22} {r['say']!r:<42} want {r['want']!r} got {r['got']!r} "
                  f"({r['s']} s)")
        print(f"\n{n} cases the name matcher could not answer: right {right}, wrong {wrong}, no pick {none}; "
              f"median {summary['median_s']} s, max {summary['max_s']} s")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
