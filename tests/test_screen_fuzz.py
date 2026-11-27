"""Seeded, bounded fuzzing of the screen feature (router click path, resolve, policy, elements, rank, controller).

Like tests/test_fuzz.py these look for crashes, hangs and broken INVARIANTS, never for exact outputs. Every generator
is seeded, so a failure is reproducible and prints the offending input. Real bugs found while writing these are kept
as strict xfail tests at the bottom (they start failing loudly when the bug is fixed, so the marker gets removed).
"""

# ruff: noqa: B023  (the lambdas are called immediately, inside the loop that binds their variables)
from __future__ import annotations

import dataclasses
import os
import random
import re
import string
import time
import unicodedata

import pytest

from jarvis import router
from jarvis.router import MAX_STEPS, normalize, route_all
from jarvis.screen import policy
from jarvis.screen.controller import PENDING_S, ScreenController
from jarvis.screen.elements import (
    CLICKABLE_ROLES,
    FOCUSABLE_ROLES,
    SECURE_SUBROLES,
    Element,
    Snapshot,
    clean_label,
    safe_words,
)
from jarvis.screen.rank import parse_choice, rank
from jarvis.screen.resolve import _ORDINALS, _ROLE_WORDS, candidates, find, normalise, parse_request

N_TEXT = 15_000  # cheap pure functions
WIN = (0, 0, 1000, 800)

# ---------------------------------------------------------------------------------------------------------------
# generators
# ---------------------------------------------------------------------------------------------------------------
CLICK_VERBS = ["clicked", "click", "clicks", "clicking", "press", "pressed", "tap", "tapped", "hit", "push",
               "select", "selected", "choose"]  # fmt: skip
VOCAB = (
    "click send delete the second option button link tab menu field box bar last first third 3rd 10th one two seven "
    "ten twelve cancel ok save open close next back on my please this that icon to a an all everything up down enter "
    "escape space key and then plus also gmail finder notes compose archive reply search settings confirm buy pay "
    "post order share block allow"
).split()
_CTRL = [chr(c) for c in (*range(0, 32), *range(127, 160))]
_FMT = ["\u200b", "\u200c", "\u200d", "\u200e", "\u200f", "\u202a", "\u202b", "\u202c", "\u202d", "\u202e", "\u2060",
        "\u2066", "\u2067", "\u2068", "\u2069", "\ufeff", "\u00ad", "\u061c", "\U000e0041", "\U000e007f"]  # fmt: skip
_RTL = list("שלוםمرحباالعربية")
_EMOJI = ["👨‍👩‍👧", "🏳️‍🌈", "😀", "🇺🇸", "❤️", "👍🏽", "\u2764\ufe0f\u200d🔥"]
_COMB = ["\u0301", "\u0308", "\u0489", "\u20dd", "\u0e47", "\u0325"]
_ODD = ["İ", "ß", "ǅ", "ﬃ", "\u212a", "٣", "１２", "²", "Ａ", "Ｂｕｙ", "\u2028", "\u2029", "\u0085", "\u00a0",
        "\u3000",
        "\ud800", "\ue000", "\U0010ffff", "\u180e", "ı", "ǰ", "\u1e9e"]  # fmt: skip
_PUNCT = list("'\"\\{}[]()<>%$`~!?,.;:/-_=+*&^|@#") + ["%s", "{0}", "--", "../", "$(x)", "[[slnc 9]]"]


def _rng(seed: int) -> random.Random:
    """The seeded generator of one fuzz test. CI keeps the fixed seeds; JARVIS_FUZZ_SEED=<n> shifts all of them, so a
    local soak run explores new inputs. The seed in use is printed (pytest shows it with a failure)."""
    shift = int(os.environ.get("JARVIS_FUZZ_SEED", "0") or 0)
    print(f"fuzz seed {seed} (shift JARVIS_FUZZ_SEED={shift})")
    return random.Random(seed + shift)



def hostile(rng: random.Random, long_ok: bool = True) -> str:
    """Arbitrary text: control, format, bidi, emoji, combining, odd-case, astral, huge. Seeded by `rng`."""
    k = rng.random()
    if long_ok and k < 0.01:
        return rng.choice(["a", "click ", "\u200b", "é", "😀", "send "]) * rng.randint(500, 4000)
    if k < 0.30:
        return " ".join(rng.choice(VOCAB) for _ in range(rng.randint(0, 12)))
    if k < 0.45:
        return "".join(rng.choice(string.printable) for _ in range(rng.randint(0, 80)))
    pools = [VOCAB, _CTRL, _FMT, _RTL, _EMOJI, _COMB, _ODD, _PUNCT, list(string.ascii_letters), list(" \t\n  ")]
    if k < 0.85:
        return "".join(rng.choice(rng.choice(pools)) + rng.choice(["", " ", " "]) for _ in range(rng.randint(0, 30)))
    return "".join(
        chr(rng.choice((rng.randint(0, 0x2FFF), rng.randint(0, 0x10FFFF)))) for _ in range(rng.randint(0, 50))
    )


@pytest.fixture(scope="module")
def texts():
    rng = _rng(20261107)
    return [hostile(rng) for _ in range(N_TEXT)]


@pytest.fixture(autouse=True)
def _fixed_world(monkeypatch):
    """route_all reads the real installed apps and the user's sites file: pin both so runs are identical anywhere."""
    monkeypatch.setattr(router, "get_sites", lambda: {"gmail": "https://mail.google.com", "linkedin": "https://x.y"})
    monkeypatch.setattr(router, "installed_apps", lambda: {"notes": "Notes", "finder": "Finder"})


def budget(seconds: float):
    """A context manager that fails the test if its body uses more than `seconds` of CPU time (so a busy machine does
    not fail it) or more than three times that on the wall clock (a hang or a sleep)."""

    class _B:
        def __enter__(self):
            self.t, self.c = time.perf_counter(), time.process_time()

        def __exit__(self, et, ev, tb):
            if et is None:
                took, cpu = time.perf_counter() - self.t, time.process_time() - self.c
                scale = 4 if os.environ.get("CI") else 1  # shared CI machines are several times slower
                assert cpu < seconds * scale, f"used {cpu:.2f}s of CPU (limit {seconds * scale}s)"
                assert took < seconds * scale * 3, f"took {took:.2f}s of wall clock (limit {seconds * scale * 3}s)"

    return _B()


# ---------------------------------------------------------------------------------------------------------------
# text functions: never raise, bounded time, shape invariants
# ---------------------------------------------------------------------------------------------------------------
WORDS_RE = re.compile(r"(?:[a-z0-9]+(?: [a-z0-9]+)*)?")


def test_parse_request_and_normalise_hold_their_invariants(texts):
    known_kinds = set().union(*_ROLE_WORDS.values())
    with budget(4.0):
        for s in texts:
            n = normalise(s)
            assert WORDS_RE.fullmatch(n), repr(s)
            n3 = normalise(normalise(n))
            assert WORDS_RE.fullmatch(n3) and len(n3) <= len(n), repr(s)  # a second pass can only glue "don t"
            req = parse_request(s)
            assert WORDS_RE.fullmatch(req.target), repr(s)
            assert isinstance(req.kinds, frozenset) and set(req.kinds) <= known_kinds, repr(s)
            assert req.ordinal is None or req.ordinal in set(_ORDINALS.values()), repr(s)
            assert isinstance(req.choice, bool)
            assert not req.choice or req.ordinal is not None, repr(s)  # "choose by position" needs a position
            assert req.ordinal is None or req.target or req.choice, repr(s)
            if not re.search(r"\bn t\b|n t\b", n):  # no "don t" glue to apply: re-parsing changes nothing
                assert parse_request(n).target == req.target and parse_request(n).kinds == req.kinds, repr(s)


def test_router_normalize_is_total_and_tidy(texts):
    with budget(3.0):
        for s in texts:
            n = normalize(s)
            assert isinstance(n, str) and n == n.strip() and "  " not in n, repr(s)


def test_clean_label_output_is_one_bounded_line_without_control_or_format_characters(texts):
    junk = [None, 5, 5.5, b"bytes", ["a"], {"a": 1}, ("t",), object, True]
    with budget(4.0):
        for x in junk:
            assert clean_label(x) == ""
        for s in texts:
            out = clean_label(s)
            assert isinstance(out, str) and len(out) <= 80, repr(s)
            assert all(unicodedata.category(c)[0] != "C" for c in out), repr(s)  # no Cc, Cf, Cs, Co, Cn
            assert "\n" not in out and "\t" not in out and "  " not in out and not out.startswith(" "), repr(s)
            assert set(out) <= set(s) | {" "}, repr(s)  # nothing is invented


def test_safe_words_is_only_ascii_letters_digits_and_spaces_within_its_limit(texts):
    rng = _rng(5)
    with budget(4.0):
        for s in texts:
            limit = rng.choice([0, 1, 5, 20, 30, 60, 200])
            out = safe_words(s, limit)
            assert re.fullmatch(r"[A-Za-z0-9 ]*", out), repr(s)
            assert len(out) <= limit, (repr(s), limit)
            assert "  " not in out and not out.startswith(" "), repr(s)
            assert safe_words(s) == safe_words(s, 30) and len(safe_words(s)) <= 30


def test_parse_choice_only_ever_returns_an_index_inside_the_list(texts):
    rng = _rng(11)
    weird = [None, 5, 3.5, b'{"choice": 1}', ["choice"], {"choice": 1}, True, object(), ""]
    nums = ["0", "1", "2", "3", "7", "40", "99", "100", "999", "1000", "007", "-1", "1e3", "01", "٣", "１２", "null",
            "1.5", "+2", "0x2", "NaN", "2 ", '"2"', "²"]  # fmt: skip
    with budget(4.0):
        for x in weird:
            for n in (-3, 0, 1, 40, 10**6):
                assert parse_choice(x, n) is None
        for i in range(N_TEXT):
            n = rng.choice([-5, 0, 1, 2, 3, 5, 10, 40, 41, 100, 1000])
            body = rng.choice(nums)
            content = rng.choice([
                f'{{"choice": {body}}}', f'{{"choice":{body},"x":1}}', f'junk {{ "choice" : {body} }} junk',
                texts[i] + f'"choice": {body}', texts[i], f'"choice": {body}' + texts[i],
            ])  # fmt: skip
            got = parse_choice(content, n)
            assert got is None or (isinstance(got, int) and 0 <= got < n), (content, n, got)
    with budget(1.0):
        assert parse_choice('"choice": ' + "9" * 500_000, 5) is None
        assert parse_choice("x" * 2_000_000, 5) is None
        assert parse_choice('"choice":' + " " * 1_000_000 + "3", 5) in (None, 2)


def test_huge_and_pathological_strings_finish_quickly_in_every_text_function():
    kinds = ["a", "click ", "\u200b", "é", "😀", "send ", " ", ",", "and ", "\x00", "ab\u0301" * 3, "‮", "9"]
    for unit in kinds:
        big = unit * (200_000 // len(unit))
        with budget(2.0):
            normalise(big)
            parse_request(big)
            clean_label(big)
            safe_words(big)
            safe_words(big, 10**6)
            parse_choice(big, 5)
            normalize(big)
            route_all("click " + big)
            route_all(big)
            policy.confirm_reason(Element("Button", big, (big,)), big)


# ---------------------------------------------------------------------------------------------------------------
# find(): random snapshots
# ---------------------------------------------------------------------------------------------------------------
ROLES = sorted(CLICKABLE_ROLES | FOCUSABLE_ROLES) + ["StaticText", "Group", "Window", "", "AXButton", "button"]


def rand_frame(rng):
    k = rng.random()
    if k < 0.7:
        return (rng.randint(0, 950), rng.randint(0, 750), rng.randint(1, 120), rng.randint(1, 60))
    if k < 0.8:
        return (rng.randint(0, 950), rng.randint(0, 750), rng.choice([0, -5]), rng.randint(-5, 60))
    if k < 0.9:
        return (rng.randint(-5000, 5000), rng.randint(-5000, 5000), rng.randint(0, 3000), rng.randint(0, 3000))
    return (rng.choice([-(2**40), 2**40, 0]), rng.choice([-(2**40), 2**40, 0]), rng.choice([0, 2**40]), 2**40)


def rand_label(rng, pool):
    return rng.choice([lambda: hostile(rng, False)[:100], lambda: rng.choice(pool), lambda: rng.choice(pool).upper(),
                       lambda: " ".join(rng.choice(pool) for _ in range(rng.randint(1, 5))), lambda: ""])()  # fmt: skip


def rand_snapshot(rng, n, pool):
    els = [Element(rng.choice(ROLES), rand_label(rng, pool),
        tuple(rand_label(rng, pool) for _ in range(rng.randint(0, 3))),
                   rand_frame(rng), ("Press",) if rng.random() < 0.7 else (), rng.random() < 0.85,
                   rng.choice(["", "", "SecureTextField", "Weird"]), handle=object()) for _ in range(n)]  # fmt: skip
    if els and rng.random() < 0.3:
        els.append(els[rng.randrange(len(els))])  # a parent and child that repeat
    window = rng.choice([WIN, WIN, (0, 0, 0, 0), (-10, -10, 5, 5), (500, 400, 100, 100)])
    return Snapshot(rng.choice(["Mail", "", "Safari"]), "com.x", rng.choice(["", "w", "Bank"]), window, els)


def check_match(snap, req, m):
    assert m.kind in {"unique", "ambiguous", "none"}
    visible = {id(e) for e in candidates(snap, True)}
    for e in m.best:
        assert id(e) in visible, "find() returned an element that is not a visible clickable one"
        assert e.enabled and e.frame[2] > 0 and e.frame[3] > 0
        if req.kinds and e.role not in req.kinds:
            # the one legitimate way past the kind filter: the kind word ("new TAB", "copy LINK") is part of a label
            # somewhere on screen. (Weaker than it should be, see test_bug_kind_word_in_an_unrelated_label below.)
            on_screen = {w for c in candidates(snap, True) for n in c.names() for w in normalise(n).split()}
            assert set(req.kind_words) & on_screen, "find() ignored the kind of control the user named"
    if m.kind == "unique":
        assert len(m.best) == 1
    elif m.kind == "ambiguous":
        assert 2 <= len(m.best) <= 6
    else:
        assert len(m.best) <= 40


def test_find_returns_only_visible_enabled_controls_of_the_requested_kind():
    rng = _rng(77)
    pool = [w for w in VOCAB if w.isalpha()]
    with budget(4.5):
        for _ in range(2500):
            snap = rand_snapshot(rng, rng.randint(0, 9), pool)
            labels = [e.label for e in snap.elements if e.label] or ["x"]
            target = rng.choice([
                lambda: hostile(rng, False), lambda: rng.choice(labels), lambda: rng.choice(labels).lower(),
                lambda: f"the {rng.choice(list(_ORDINALS))} {rng.choice(labels)}",
                lambda: f"the {rng.choice(list(_ORDINALS))} {rng.choice(list(_ROLE_WORDS))}",
                lambda: f"{rng.choice(list(_ORDINALS))} option",
                lambda: f"{rng.choice(labels)} {rng.choice(list(_ROLE_WORDS))}",
            ])()  # fmt: skip
            req = parse_request(target)
            m = find(snap, req)
            check_match(snap, req, m)
            m2 = find(snap, req)
            assert (m.kind, [id(e) for e in m.best]) == (m2.kind, [id(e) for e in m2.best]), "not deterministic"
            if not snap.elements:
                assert m.kind == "none" and m.best == []


def _big_snapshot(rng, n=600, with_aliases=True, label_len=80):
    words = ["send", "message", "compose", "archive", "reply", "settings", "profile", "search", "new", "item"]

    def long_label():
        s = ""
        while len(s) < label_len:
            s += rng.choice(words) + rng.choice(["", "", " ", "-", " ·"])
        return clean_label(s)

    els = [Element(rng.choice(["Button", "Link", "Tab", "MenuItem", "TextField", "CheckBox"]), long_label(),
                   tuple(long_label() for _ in range(3)) if with_aliases else (),
                   (i % 30 * 32, i // 30 * 14, 30, 12), ("Press",), True, "", handle=object())
           for i in range(n)]  # fmt: skip
    return Snapshot("App", "com.x", "w", (0, 0, 2000, 2000), els, truncated=True)


def test_find_on_a_full_snapshot_of_long_labels_stays_under_a_second():
    rng = _rng(3)
    snap = _big_snapshot(rng)
    assert len(snap.elements) == 600 and max(len(e.label) for e in snap.elements) <= 80
    targets = ["send", "send message", "the second send button", "last link", "compose archive reply settings",
               "zzz nothing like it", snap.elements[5].label, snap.elements[400].label[:60], "x " * 10,
               "ordinal 3rd tab", "the 10th option", "", "é" * 60,
               "send message compose archive reply settings profile search new item item"]  # fmt: skip
    for t in targets:
        req = parse_request(t)
        t0 = time.perf_counter()
        m = find(snap, req)
        took = time.perf_counter() - t0
        check_match(snap, req, m)
        assert took < 1.0, f"find({t!r}) took {took:.2f}s on 600 elements"


def test_find_on_a_full_snapshot_random_requests_stay_under_a_second():
    rng = _rng(4)
    snap = _big_snapshot(rng, label_len=70)
    worst = 0.0
    for _ in range(12):
        req = parse_request(" ".join(rng.choice(VOCAB) for _ in range(rng.randint(1, 6))))
        t0 = time.perf_counter()
        find(snap, req)
        worst = max(worst, time.perf_counter() - t0)
    assert worst < 1.0, f"slowest find() took {worst:.2f}s"


# ---------------------------------------------------------------------------------------------------------------
# policy.confirm_reason
# ---------------------------------------------------------------------------------------------------------------
REASONS = {
    "it looks irreversible",
    "its name mixes alphabets",
    "this window looks like money or sign-in",
    "I am guessing which control you mean",
    "its name is in a script I can't check",
    "its name is only symbols",
    "it has no name",
    "its name is too long for me to check",
    "closing a window can lose unsaved work",
    "it answers a question box",
}
RISKY = sorted(policy.CONFIRM_WORDS)
INNOCENT = (
    "compose archive reply search settings save open close next back done cancel ok print copy paste undo "
    "redo zoom help view edit file window profile home inbox draft star flag mute play stop skip like "
    "download upload rename move new add more less"
).split()


def _truthy(label, title="", inferred=False):
    return policy.confirm_reason(Element("Button", label), title, inferred) is not None


def test_confirm_reason_never_raises_and_only_ever_adds_reasons(texts):
    rng = _rng(9)
    with budget(4.5):
        for i, s in enumerate(texts):
            e = Element(rng.choice(ROLES), s, (texts[i - 1], texts[i - 2]) if i % 3 == 0 else (),
                        subrole=rng.choice(["", "x"]))  # fmt: skip
            title = texts[i - 3] if i % 2 else ""
            r = policy.confirm_reason(e, title)
            assert r is None or r in REASONS, (s, r)
            r_inf = policy.confirm_reason(e, title, inferred=True)
            assert r is None or r_inf is not None, "guessing must never LOWER the bar"
            assert r_inf is not None, "an inferred control always needs confirmation"
            assert policy.confirm_reason(e, "My bank " + title) is not None  # a money window: everything confirms


def test_confirm_reason_flags_every_risky_word_in_every_ordinary_form():
    seps = [" ", "  ", "\u00a0", "-", "_", ".", ",", ":", "/", "(", ")", "!", "1", "9"]
    rng = _rng(21)
    forms = 0
    for w in RISKY:
        for label in (w, w.upper(), w.title(), w.capitalize(), f"  {w}  ", f"{w}!", f"({w})", f"my{w.title()}",
                      f"{w}All", f"{w.title()}All", f"x {w} y", f"{w}123", f"{w.upper()}_NOW", f"btn_{w}",
                      f"{w.title()}Button", f"go to {w} page"):  # fmt: skip
            forms += 1
            assert _truthy(label), f"{label!r} must need confirmation"
            assert policy.confirm_reason(Element("Button", "OK", (label,))) is not None, f"alias {label!r}"
        for _ in range(40):
            a = "".join(rng.choice(INNOCENT[:20]) for _ in range(rng.randint(0, 2)))
            s1, s2 = rng.choice(seps), rng.choice(seps)
            assert _truthy(f"{a.title()}{s1}{w}{s2}{rng.choice(INNOCENT)}"), (w, s1, s2)
    for p in policy.CONFIRM_PHRASES:
        assert _truthy(p) and _truthy(p.upper()) and _truthy(p.title())
    assert forms > 500


def test_confirm_reason_is_invariant_under_case_extra_spaces_and_camel_case_splitting():
    rng = _rng(33)
    vocab = [w for w in INNOCENT + RISKY if w not in ("log", "in")]  # "log in" is covered by the xfail below
    checked = 0
    for _ in range(6000):
        ws = [rng.choice(vocab) for _ in range(rng.randint(1, 4))]
        spaced = " ".join(ws)
        base = _truthy(spaced)
        gap = rng.choice(["  ", "   ", "\u00a0", " \u00a0 "])
        variants = [spaced.upper(), spaced.lower(), spaced.title(), spaced.capitalize(), f"  {spaced}  ",
                    gap.join(ws), f"{gap}{spaced}{gap}", "".join(w.title() for w in ws),  # PascalCase
                    ws[0] + "".join(w.title() for w in ws[1:])]  # camelCase  # fmt: skip
        for v in variants:
            checked += 1
            assert _truthy(v) == base, f"{spaced!r} -> {base} but {v!r} -> {not base}"
        assert (policy.confirm_reason(Element("Button", "", (spaced,))) is not None) == base  # alias == label
        assert _truthy(spaced, "Bank statement") is True  # a window title / the inferred flag only ever add reasons
        assert _truthy(spaced, "", True) is True
    assert checked > 50_000


def test_spacing_tricks_do_not_hide_long_risky_words():
    rng = _rng(8)
    for w in [x for x in RISKY if len(x) >= 6] + ["send"]:
        for _ in range(25):
            spaced = "".join(c + rng.choice(["", " ", "-", "_", "\u00a0", "."]) for c in w)
            assert _truthy(spaced.upper()) and _truthy(spaced), repr(spaced)


# ---------------------------------------------------------------------------------------------------------------
# router: click verbs
# ---------------------------------------------------------------------------------------------------------------
_TOOLS = {"click", "open_url", "open_app", "open_folder", "switch_tab", "chrome_tab", "set_volume",
          "volume_step", "mute", "show_help", "press_keys", "tab_nav", "terminal_key"}  # fmt: skip
_SEPS = [", ", " and ", " then ", " plus ", " also ", ",", " and then ", " "]
_SEGS = ["open gmail", "send", "the second option", "enter", "all", "everything", "up", "down", "ok", "volume up",
         "new tab", "switch to gmail tab", "press enter", "click send", "tap", "on", ""]  # fmt: skip


def _click_utterance(rng):
    verb = rng.choice(CLICK_VERBS)
    verb = rng.choice([verb, verb.upper(), verb.title(), "  " + verb, verb + " on", verb + "  on"])
    segs = [
        rng.choice(
            [
                lambda: hostile(rng, False)[:60],
                lambda: rng.choice(_SEGS),
                lambda: " ".join(rng.choice(VOCAB) for _ in range(rng.randint(1, 9))),
            ]
        )()  # fmt: skip
        for _ in range(rng.randint(0, 6))
    ]
    out = verb + (" " + segs[0] if segs else "")
    for sg in segs[1:]:
        out += rng.choice(_SEPS) + sg
    return out


def check_routes(utt, routes):
    assert routes is None or 1 <= len(routes) <= MAX_STEPS, utt
    for r in routes or []:
        assert r.tool in _TOOLS, (utt, r)
        if r.tool == "terminal_key":  # "press one": the digit in a terminal, else the click it always was
            assert r.args["key"] in ("ctrl+c", "1", "2", "3", "4", "5", "6", "7", "8", "9"), (utt, r)
            r = type(r)("click", {"target": r.args["or_click"]}) if r.args.get("or_click") else None
            if r is None:
                continue
        if r.tool == "click":
            tgt = r.args["target"]
            assert set(r.args) == {"target"} and isinstance(tgt, str), (utt, r)
            assert 1 <= len(tgt.split()) <= 6, (utt, tgt)
            assert tgt == " ".join(tgt.split()) and re.fullmatch(r"[\w ./-]+", tgt), (utt, tgt)
            assert tgt not in router._KEYS and not re.fullmatch(r"(?:all|everything|up|down)", tgt), (utt, tgt)


def test_route_all_on_click_verbs_returns_short_click_targets_or_none():
    rng = _rng(1234)
    single = got_click = 0
    with budget(4.5):
        for _ in range(N_TEXT):
            utt = _click_utterance(rng)
            routes = route_all(utt)
            check_routes(utt, routes)
            if routes:
                # the first step starts with a click verb; "press enter" and "select all" are key presses, not clicks
                assert routes[0].tool in ("click", "press_keys", "terminal_key"), utt  # "press one": digit or click
                got_click += 1
                if len(router._SPLIT.split(utt)) == 1:
                    single += 1
                    assert len(routes) == 1, utt
    assert got_click > 500 and single > 200  # the generator really exercises the success path


def test_route_all_never_raises_on_arbitrary_text(texts):
    with budget(4.5):
        for s in texts:
            check_routes(s, route_all(s))
            check_routes(s, route_all(CLICK_VERBS[sum(map(ord, s[:8])) % len(CLICK_VERBS)] + " " + s))


def test_route_all_click_boundary_of_six_words():
    for n in range(1, 11):
        routes = route_all("click " + " ".join(f"w{i}" for i in range(n)))
        if n <= 6:
            assert routes and routes[0].args["target"].count(" ") == n - 1
        else:
            assert routes is None  # too long to be a control name: left for the model


# ---------------------------------------------------------------------------------------------------------------
# controller with a fake backend
# ---------------------------------------------------------------------------------------------------------------
class Clock:
    def __init__(self):
        self.t = 1000.0

    def __call__(self):
        return self.t


class FuzzBackend:
    """Records every action. With chaos, the SECOND read of an operation may be None / another window / moved."""

    def __init__(self, rng, snap, chaos=0.0, press_ok=0.9, click_ok=0.9):
        self.rng, self.snap, self.chaos, self.press_ok, self.click_ok = rng, snap, chaos, press_ok, click_ok
        self.calls: list[tuple[str, Element | None, bool]] = []
        self.reads = 0

    def snapshot(self):
        self.reads += 1
        if self.reads % 2 == 1 or self.rng.random() >= self.chaos:
            return self.snap
        k, s = self.rng.random(), self.snap
        if k < 0.25:
            return None
        if k < 0.5:
            return Snapshot(s.app, s.bundle, s.window + "!", s.window_frame, s.elements, s.pid)
        if k < 0.75:
            moved = [Element(e.role, e.label, e.aliases, (e.frame[0] + 50, *e.frame[1:]), e.actions, e.enabled,
                             e.subrole, handle=e.handle) for e in s.elements]  # fmt: skip
            return Snapshot(s.app, s.bundle, s.window, s.window_frame, moved, s.pid)
        return Snapshot(s.app, s.bundle, s.window, s.window_frame, [], s.pid + 1)

    def _at(self, x, y):
        return next((e for e in self.snap.elements if e.frame[0] <= x <= e.frame[0] + e.frame[2]
                     and e.frame[1] <= y <= e.frame[1] + e.frame[3]), None)  # fmt: skip

    def element_at(self, x, y, pid):
        return self._at(x, y) if self.rng.random() < 0.9 else None

    def press(self, e):
        ok = self.rng.random() < self.press_ok
        self.calls.append(("press", e, ok))
        return ok

    def focus(self, e):
        ok = self.rng.random() < self.press_ok
        self.calls.append(("focus", e, ok))
        return ok

    def click_at(self, x, y):
        ok = self.rng.random() < self.click_ok
        self.calls.append(("click_at", self._at(x, y), ok))
        return ok


class FuzzLLM:
    def __init__(self, rng):
        self.rng = rng

    def chat(self, messages, tools=None, max_tokens=None):
        k = self.rng.random()
        if k < 0.15:
            raise RuntimeError("model down")
        if k < 0.25:
            return "not a dict"
        return {"content": self.rng.choice(['{"choice": 1}', '{"choice": 2}', '{"choice": 7}', '{"choice": null}',
                                            "garbage", '{"choice": 40}', None, '{"choice": 0}'])}  # fmt: skip


LABELS_OK = ["Compose", "Archive", "Reply", "OK", "Cancel", "Search", "Settings", "Open", "Close", "Next", "Back",
             "Save", "Print", "Done", "Profile", "Inbox", "Star", "Mute"]  # fmt: skip


def risky_label(rng):
    w = rng.choice(RISKY)
    return rng.choice(
        [
            w.title(),
            w.upper(),
            w,
            f"{w.title()} all",
            f"{w.title()}All",
            f"{w} now please",
            f"Really {w}",
            f"{w.title()} message",
            f"my {w.title()}",
            f"{w.title()}-{rng.choice(LABELS_OK)}",
        ]
    )


def controller_snapshot(rng, n):
    roles = ["Button"] * 5 + ["Link", "CheckBox", "RadioButton", "MenuItem", "Tab", "TextField", "SearchField",
                              "StaticText", "Group"]  # fmt: skip
    els = []
    for i in range(n):
        label = risky_label(rng) if rng.random() < 0.35 else rng.choice(LABELS_OK)
        if rng.random() < 0.6:
            label += f" {i}"  # mostly distinct names, so a click can be unique and reach the press path
        if rng.random() < 0.1:
            label = ""
        aliases = tuple(rng.choice([risky_label(rng), rng.choice(LABELS_OK), hostile(rng, False)[:40]])
                        for _ in range(rng.randint(0, 2)))  # fmt: skip
        role = rng.choice(roles)
        sub = "SecureTextField" if role == "TextField" and rng.random() < 0.4 else ""
        els.append(
            Element(
                role,
                label,
                aliases,
                (i % 8 * 120 + 5, i // 8 * 40 + 5, 100, 30),
                ("Press",) if rng.random() < 0.8 else (),
                rng.random() < 0.9,
                sub,
                handle=object(),
            )
        )
    if len(els) > 3 and rng.random() < 0.35:  # equally good matches: the "which one?" path
        twin = rng.choice(els)
        for j in rng.sample(range(len(els)), rng.randint(1, 3)):
            els[j] = dataclasses.replace(els[j], role=twin.role, label=twin.label)
    app, bundle = rng.choice([("Mail", "com.apple.mail")] * 4 + [("Safari", "com.apple.Safari")] * 4 + [
        ("Terminal", "x"), ("1Password", "com.1password"), ("", ""), ("Notes", "com.apple.Notes")])  # fmt: skip
    title = rng.choice(
        [
            "New Message",
            "Inbox",
            "",
            "Notes",
            "Draft",
            "Example banking",
            "Sign in",
            "Invoice 3",
            hostile(rng, False)[:30],
        ]
    )
    return Snapshot(app, bundle, title, WIN, els, pid=7)


def _naive_risky(e, title):
    """An oracle that does not share policy.py's splitting code: any confirm word in the labels, split or not."""
    raw = " ".join(e.names())
    words = set(re.findall(r"[a-z]+", raw.lower())) | set(
        re.findall(r"[a-z]+", re.sub(r"(?<=[a-z])(?=[A-Z])", " ", raw).lower())
    )
    return bool(words & policy.CONFIRM_WORDS) or policy.confirm_reason(e, title, False) is not None


_CONFIRM_SAY = re.compile(r"^(?:yes |i )?confirm(?: click)?(?: (\d))?$")  # what normalise() leaves of a confirm
_ANSWERS = ["confirm", "Confirm.", "CONFIRM!", "yes, confirm", "confirmed", "cancel", "no", "never mind", "one", "two",
            "three", "2", "5", "7", "the second", "first", "", "computer confirm", "ok", "click", "yes",
            "confirm 0", "confirm 10", "confirm one"]  # fmt: skip


def _answer_text(rng, armed):
    """Mostly junk or bare words, but often the RIGHT code or a wrong one, so the press path is reached."""
    k = rng.random()
    if armed is not None and armed.kind == "confirm" and k < 0.45:
        code = armed.code if rng.random() < 0.6 else str(rng.randint(0, 9))
        return rng.choice([f"confirm {code}", f"Confirm {code}.", f"yes, confirm {code}", f"I confirm {code}"])
    if armed is not None and armed.kind == "choose" and k < 0.5:
        return rng.choice(["one", "two", "three", "four", "five", "1", "2", "3", "6", "number two", "the second one"])
    return rng.choice(_ANSWERS) if k < 0.85 else hostile(rng, False)


def _same_el(a, b):
    return a is not None and b is not None and a.key == b.key and a.frame == b.frame


def _run_scenario(rng, *, dry_run=False, chaos=0.0, ask_model=True, snap=None, stats=None):
    snap = snap or controller_snapshot(rng, rng.randint(0, 20))
    back = FuzzBackend(rng, snap, chaos=chaos)
    clock = Clock()
    ctl = ScreenController(back, FuzzLLM(rng) if rng.random() < 0.7 else None, dry_run=dry_run, ask_model=ask_model,
                           clock=clock)  # fmt: skip
    labels = [e.label for e in snap.elements if e.label] or ["send"]
    refused = policy.app_refusal(snap.app, snap.bundle) is not None
    presses = 0
    for _ in range(rng.randint(1, 7)):
        before, armed = len(back.calls), ctl.pending
        back.reads = 0
        if rng.random() < 0.2:
            clock.t += rng.choice([1, PENDING_S - 0.1, PENDING_S + 0.1, 100])
        expired = armed is not None and clock.t > armed.expires
        if rng.random() < 0.5:
            op = "click"
            target = rng.choice([
                lambda: rng.choice(labels), lambda: rng.choice(labels).lower(), lambda: hostile(rng, False),
                lambda: rng.choice(RISKY), lambda: f"the {rng.choice(list(_ORDINALS))} one",
                lambda: f"the {rng.choice(list(_ORDINALS))} {rng.choice(list(_ROLE_WORDS))}",
                lambda: f"{rng.choice(labels)} {rng.choice(list(_ROLE_WORDS))}", lambda: "",
            ])()  # fmt: skip
            res = ctl.click(target)
            assert res is not None and isinstance(res.ok, bool)
            tgt_match = find(snap, parse_request(target)) if snap.elements else None
        else:
            op = "answer"
            target = _answer_text(rng, armed)
            res = ctl.answer(target)
            assert res is None or isinstance(res.ok, bool)
            if ctl.pending is not None:
                # Allowed only when the reply was an ANSWER that still needs something: a numbered choice that leads
                # to a confirm question, or a "confirm" with the wrong/missing code (same question kept open).
                assert armed is not None and res is not None and not res.ok, ("pending survived an answer()", target)
                assert (armed.kind == "choose" and ctl.pending.kind == "confirm") or (
                    ctl.pending is armed and armed.kind == "confirm" and _CONFIRM_SAY.match(normalise(target))
                ), target
            if res is None or res.ok:
                assert ctl.pending is None, "an answered or unrelated reply left the question open"
        calls = back.calls[before:]
        assert len(calls) <= 2, "more than two backend actions in one command"
        assert sum(1 for _, _, ok in calls if ok) <= 1, "pressed more than once in one command"
        if len(calls) == 2:
            assert calls[0][0] == "press" and not calls[0][2] and calls[1][0] == "click_at", calls
        if not calls:
            continue
        _, el, _ = calls[-1]
        presses += 1
        assert not refused, "acted inside a denied app"
        assert not dry_run, "acted during a dry run"
        assert el is not None, "clicked a point with nothing under it"
        assert el.subrole not in SECURE_SUBROLES, "touched a password field"
        assert el.enabled and el.role in (CLICKABLE_ROLES | FOCUSABLE_ROLES)
        assert snap.elements, "pressed something on an empty label list"
        risky = _naive_risky(el, snap.window)
        if op == "click":
            assert tgt_match is not None and tgt_match.kind == "unique", (
                "a click acted on a guess or an ambiguous match without asking", target)  # fmt: skip
            assert _same_el(el, tgt_match.best[0]) and not risky, ("risky control clicked without confirm", el.label)
            if stats is not None:
                stats["click"] = stats.get("click", 0) + 1
        else:
            assert armed is not None and not expired, "answer() acted with nothing pending (or an expired question)"
            if stats is not None:
                stats[armed.kind] = stats.get(armed.kind, 0) + 1
            if armed.kind == "confirm":
                m = _CONFIRM_SAY.match(normalise(target))
                assert m and m.group(1) == armed.code and _same_el(el, armed.items[0]), (target, el.label)
            else:
                assert any(_same_el(el, x) for x in armed.items) and not risky, (target, el.label)
    return back, presses


def test_controller_random_sessions_obey_the_safety_invariants():
    rng = _rng(555)
    stats: dict[str, int] = {}
    with budget(4.5):
        for _ in range(5000):
            _run_scenario(rng, stats=stats)
    # the generator must really reach every way of pressing, or the invariants above proved nothing
    assert stats.get("click", 0) > 200 and stats.get("confirm", 0) > 30 and stats.get("choose", 0) >= 1, stats


def test_controller_random_sessions_with_a_changing_screen_and_no_model():
    rng = _rng(556)
    with budget(4.5):
        for i in range(4000):
            _run_scenario(rng, chaos=0.5, ask_model=bool(i % 2))


def test_controller_never_acts_on_an_empty_screen_or_with_nothing_visible():
    rng = _rng(557)
    dead = [Element("Button", "Send", (), (5, 5, 0, 0), ("Press",), True, "", handle=object()),
            Element("Button", "Delete", (), (5, 5, 50, 20), ("Press",), False, "", handle=object()),
            Element("Button", "Pay", (), (5000, 5000, 50, 20), ("Press",), True, "", handle=object()),
            Element("TextField", "Password", (), (5, 5, 50, 20), (), True, "SecureTextField", handle=object()),
            Element("StaticText", "Send", (), (5, 5, 50, 20), (), True, "", handle=object())]  # fmt: skip
    with budget(4.5):
        for i in range(3000):
            els = [] if i % 2 == 0 else rng.sample(dead, rng.randint(1, len(dead)))
            snap = Snapshot("Mail", "com.apple.mail", "w", WIN, els, pid=1)
            back, p = _run_scenario(rng, snap=snap)
            assert back.calls == [] and p == 0, "something was pressed although no clickable control was visible"


def test_controller_never_acts_in_a_dry_run_and_never_on_an_unreadable_screen():
    rng = _rng(558)
    with budget(4.0):
        for _ in range(3000):
            back, _ = _run_scenario(rng, dry_run=True)
            assert back.calls == []

    class Blind:
        def snapshot(self):
            return None

    c = ScreenController(Blind(), clock=Clock())
    for t in ("send", "", "the first one", "\x00"):
        assert not c.click(t).ok and c.pending is None
    assert c.answer("confirm") is None


def test_every_spoken_line_is_plain_ascii_even_when_the_screen_is_hostile():
    rng = _rng(559)
    ok = re.compile(r"[A-Za-z0-9 ,.?!:'()]*")
    with budget(4.5):
        for _ in range(3000):
            snap = controller_snapshot(rng, rng.randint(1, 12))
            c = ScreenController(FuzzBackend(rng, snap), FuzzLLM(rng), clock=Clock())
            for t in [hostile(rng, False), rng.choice([e.label for e in snap.elements] or ["x"]), "the first one"]:
                r = c.click(t)
                assert ok.fullmatch(r.spoken), repr(r.spoken)
                a = c.answer(_answer_text(rng, c.pending))
                assert a is None or ok.fullmatch(a.spoken), repr(a.spoken)


def test_rank_never_raises_and_only_returns_offered_indices():
    rng = _rng(560)
    els = [Element("Button", hostile(rng, False)[:50], (), (i * 10, 0, 9, 9)) for i in range(60)]
    with budget(3.0):
        for _ in range(3000):
            n = rng.choice([0, 1, 5, 40, 41, 60])
            got = rank(FuzzLLM(rng) if rng.random() < 0.9 else None, hostile(rng, False), hostile(rng, False), els[:n])
            assert got is None or 0 <= got < min(n, 40)


# ---------------------------------------------------------------------------------------------------------------
# Regression tests for bugs these fuzzers found and that have since been fixed in src/
# ---------------------------------------------------------------------------------------------------------------
@pytest.mark.parametrize(
    "label",
    [
        "Ｂｕｙ",
        "Ｄｅｌｅｔｅ",
        "Ｓｅｎｄ",
        "Sеnd",
        "Ꭰelete",
        "Log\u00a0in",
        "Log\nin",
        "signout",
    ]  # look-alikes, spacing
    + ["bUY", "pAY", "pOST", "aLLOW", "gRANT", "oRDER", "sIGN", "rESET", "bLOCK", "aGREE"]  # mixed case
    + ["LogIn", "Log  in", "PAYNOW", "BUYNOW", "play\tpost\tlike", "Back9agree\nlike", "ok\x0bblock\x0bnow"],
)
def test_disguised_risky_words_still_need_confirmation(label):
    assert _truthy(label), f"{label!r} would be clicked with no confirmation"


def test_the_controller_rechecks_policy_on_the_second_read():
    harmless = Element("Button", "OK", (), (10, 10, 80, 30), ("Press",), True, "", handle="h")
    turned = Element("Button", "OK", ("Delete my account",), (10, 10, 80, 30), ("Press",), True, "", handle="h")

    class Swap:
        def __init__(self):
            self.n, self.pressed = 0, []

        def snapshot(self):
            self.n += 1
            return Snapshot("Mail", "com.apple.mail", "w", WIN, [turned if self.n > 1 else harmless], pid=1)

        def element_at(self, x, y, pid):
            return turned

        def press(self, e):
            self.pressed.append(e.label)
            return True

        def click_at(self, x, y):
            return True

    b = Swap()
    ScreenController(b, clock=Clock()).click("ok")
    assert b.pressed == [], "pressed a control whose names became 'Delete my account' between the two reads"


# ---------------------------------------------------------------------------------------------------------------
# REAL BUGS still present when this was written. Strict xfail: fixing the bug makes the test XPASS (an error), so the
# marker must then be deleted. Do not "fix" these tests; fix src/.
# ---------------------------------------------------------------------------------------------------------------
@pytest.mark.xfail(
    strict=True,
    reason="BUG: find() cost grows linearly with the TARGET length (SequenceMatcher over every label, three passes) "
    "and the target is never bounded: ~2.5 s for 500 chars and ~12 s for 5000 chars on 600 elements. The click "
    "tool takes the target from the model",
)
def test_bug_find_time_must_not_grow_with_target_length():
    snap = _big_snapshot(_rng(3))
    req = parse_request(("zz " * 170).strip())
    t0 = time.perf_counter()
    find(snap, req)
    assert time.perf_counter() - t0 < 1.0


def test_bug_kind_word_in_an_unrelated_label_must_not_drop_the_kind_filter():
    els = [
        Element("Button", "Archive", (), (10, 10, 80, 30), ("Press",), handle=object()),
        Element("Link", "New Tab", (), (110, 10, 80, 30), ("Press",), handle=object()),
    ]
    m = find(Snapshot("App", "b", "w", WIN, els), parse_request("archive tab"))
    assert [e.role for e in m.best] != ["Button"], "asked for a TAB, got the Archive BUTTON"


def test_bug_parse_choice_rejects_non_integer_numbers():
    assert parse_choice('{"choice": 1.5}', 3) is None
