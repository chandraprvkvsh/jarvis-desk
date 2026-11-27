"""Seeded random-input checks for every function that handles untrusted text. Fast (a few seconds) and deterministic.

They look for crashes, hangs and broken invariants, not for specific outputs. A failure prints the offending input.
"""

import random
import string
import time

import pytest

from jarvis.agent import AgentResult, parse_calls
from jarvis.config import ConfigError
from jarvis.dictation import DictationSession, grapheme_len, start_request
from jarvis.endpoint import normalize_base_url
from jarvis.feedback import speakable_text
from jarvis.handsfree import split_wake, wake_form
from jarvis.router import MAX_STEPS, normalize, route_all
from jarvis.tools import Toolbox, check_url, clean

WORDS = (
    "open launch start type volume mute new tab close reload go back switch to the my now please and then plus also "
    "computer gmail linkedin github finder notes telegram downloads documents folder app scratch that stop typing line "
    "paragraph up down louder quieter help what can i say hey ok computers commuter compute her"
).split()
NASTY = ["\x00", "\x1b[2J", "‮", "‍", "👨‍👩‍👧", "é", "٣", "İ", "ß", "﻿", "\n", "\t", "%s", "{0}", "\\", "'",
         '"', "[[slnc 9]]", "--", "- -", "../", "~", "$(x)", "`x`"]  # fmt: skip


def make_text(rng: random.Random) -> str:
    k = rng.random()
    if k < 0.35:
        return " ".join(rng.choice(WORDS) for _ in range(rng.randint(0, 12)))
    if k < 0.6:
        return "".join(rng.choice(string.printable) for _ in range(rng.randint(0, 80)))
    if k < 0.85:
        return " ".join(rng.choice(WORDS + NASTY) for _ in range(rng.randint(0, 20)))
    return "".join(chr(rng.randint(0, 0x2FFF)) for _ in range(rng.randint(0, 60)))


@pytest.fixture(scope="module")
def inputs():
    rng = random.Random(20261106)
    return [make_text(rng) for _ in range(2500)]


def test_text_functions_never_crash_and_keep_their_invariants(inputs):
    for s in inputs:
        assert isinstance(normalize(s), str)
        routes = route_all(s)
        assert routes is None or 1 <= len(routes) <= MAX_STEPS, s
        woke, rest = split_wake(s, "computer")
        assert isinstance(woke, bool) and isinstance(rest, str), s
        form, pause = wake_form(s, "computer")
        assert isinstance(form, str) and pause in (True, False, "split"), s
        starts, text = start_request(s)
        assert isinstance(starts, bool) and isinstance(text, str)
        say = speakable_text(s)
        assert "[[" not in say and not say.startswith("-") and len(say) <= 160 and "\n" not in say, (s, say)
        cleaned = clean(s)
        assert not any((ord(c) < 32 and c != "\n") or 0x7F <= ord(c) <= 0x9F for c in cleaned), s
        r = AgentResult(s)
        assert len(r.text) <= 300 and not any(ord(c) < 32 and c != "\n" for c in r.text), s
        assert grapheme_len(s) <= len(s)
        for fn in (check_url, normalize_base_url):
            try:
                fn(s)
            except (ValueError, ConfigError):
                pass  # refusing is the right answer; anything else would be a crash


def test_tools_refuse_junk_without_crashing_or_running_anything(inputs):
    ran = []
    tb = Toolbox(lambda argv: ran.append(argv), dry_run=True)
    for s in inputs[:800]:
        for res in (tb.open_app(s), tb.open_url(s), tb.switch_tab(s), tb.set_volume(s), tb.volume_step(s), tb.mute(s),
                    tb.chrome_tab(s), tb.open_folder(s), tb.draft_email(s, s, s)):  # fmt: skip
            assert isinstance(res.ok, bool) and isinstance(res.text, str)
    assert ran == []  # dry-run: no command was ever started


def test_dictation_never_deletes_more_than_it_typed(inputs):
    rng = random.Random(7)
    for _ in range(600):
        session = DictationSession()
        session.begin()
        typed = 0
        for _ in range(rng.randint(1, 6)):
            for a in session.feed(rng.choice(inputs)):
                if a.kind == "type":
                    typed += grapheme_len(a.text)
                elif a.kind == "key":
                    typed += 1
                elif a.kind == "backspace":
                    assert a.count <= typed + 1, "would delete text that was never typed"
                    typed = max(0, typed - a.count)


def test_tool_call_parsing_survives_garbage():
    rng = random.Random(3)
    junk = [None, 5, "x", [], {}, [None], ["x"], [{}], [{"function": None}], [{"function": {"name": 5}}],
            [{"function": {"name": "a", "arguments": 5}}], {"a": 1}]  # fmt: skip
    for _ in range(500):
        parse_calls(rng.choice(junk))  # must return a list or None, never raise
        parse_calls([rng.choice(junk) for _ in range(rng.randint(0, 4))])


@pytest.mark.parametrize(
    "big",
    ["open " + "a " * 5000, "computer " * 3000, "open " + "gmail and " * 2000, "x" * 100_000, "," * 20_000,
     "open " + "the " * 5000 + "gmail", "computer, " + "open gmail, " * 3000],
)
def test_adversarial_long_inputs_do_not_hang(big):
    t = time.perf_counter()
    route_all(big)
    split_wake(big, "computer")
    normalize(big)
    speakable_text(big)
    assert time.perf_counter() - t < 3.0, "catastrophic regex backtracking or quadratic behaviour"
