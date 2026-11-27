# ruff: noqa: E501
"""Golden-master test: the router's answer for ~130 recorded phrases must not change unnoticed.

A failure means a route changed. If the change is intended, run `.venv/bin/python tests/make_golden.py`, READ the diff of
tests/data/router_golden.json, and commit it. If it is not intended, you just caught a regression (the last two reviews
found several by comparing old and new routing by hand).
"""

import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import make_golden  # noqa: E402

GOLDEN = json.loads((Path(__file__).resolve().parent / "data" / "router_golden.json").read_text())


def test_every_phrase_has_a_recorded_answer_and_vice_versa():
    assert set(make_golden.phrases()) == set(GOLDEN), "run tests/make_golden.py after editing router_phrases.txt"


def test_no_route_has_changed():
    changed = {p: (GOLDEN[p], make_golden.answer(p)) for p in GOLDEN if make_golden.answer(p) != GOLDEN[p]}
    assert not changed, f"routes changed (recorded -> now): {json.dumps(changed, indent=1)[:1500]}"
    make_golden.router.installed_apps = lambda *a, **k: {}  # leave the module as the isolation fixture expects


def test_the_golden_file_contains_the_guarantees_that_matter_most():
    # A few anchors, so an accidental blanket re-record cannot silently bless a regression.
    assert GOLDEN["open item"] is None and GOLDEN["open terminl"] is None and GOLDEN["open password"] is None
    assert GOLDEN["open terminals"] == [["open_app", {"name": "Terminal"}]]
    assert GOLDEN["go to hell then close this tab"] is None and GOLDEN["take me to church"] is None
    assert GOLDEN["Open Downloads and Finder."] == [["open_folder", {"name": "downloads"}], ["open_app", {"name": "Finder"}]]
    assert GOLDEN["openai.com"] == [["open_url", {"url": "https://openai.com"}]]
    assert GOLDEN["open, gmail"] == [["open_url", {"url": "https://mail.google.com/"}]]
