import pytest

from jarvis.feedback import SOUNDS, Feedback
from jarvis.typers import ACCESSIBILITY_HELP, KEYCODES, QuartzTyper, chunk_utf16, utf16_len


@pytest.mark.parametrize(
    "text",
    ["", "short", "a" * 20, "a" * 21, "a" * 95, "héllo wörld " * 8, "emoji 😀😀😀😀😀😀😀😀😀😀😀 here", "😀" * 30],
)
def test_chunks_respect_the_utf16_limit_and_rejoin_exactly(text):
    parts = chunk_utf16(text, 20)
    assert "".join(parts) == text
    assert all(utf16_len(p) <= 20 for p in parts)


def test_surrogate_pairs_are_never_split():
    for p in chunk_utf16("😀" * 11, 20):  # each emoji is 2 UTF-16 units; 10 fit per chunk
        assert p == "😀" * (len(p))


class FakeQuartz:
    kCGHIDEventTap = 0

    def __init__(self):
        self.events, self.posted = [], []

    def CGEventCreateKeyboardEvent(self, src, code, down):  # noqa: N802
        ev = {"code": code, "down": down, "text": None}
        self.events.append(ev)
        return ev

    def CGEventKeyboardSetUnicodeString(self, ev, n, text):  # noqa: N802
        assert n == len(text.encode("utf-16-le")) // 2 <= 20
        ev["text"] = text

    def CGEventSetFlags(self, ev, flags):  # noqa: N802
        ev["flags"] = flags

    def CGEventPost(self, tap, ev):  # noqa: N802
        self.posted.append(ev)


def typer(trusted=True, secure=False, app="com.apple.TextEdit"):
    q = FakeQuartz()
    t = QuartzTyper(quartz=q, trusted=lambda: trusted, secure=lambda: secure, sleep=lambda s: None,
                    frontmost=lambda: app)  # fmt: skip
    return t, q


def test_type_text_posts_unicode_down_and_up_events_in_chunks():
    t, q = typer()
    t.type_text("x" * 45)
    texts = [e["text"] for e in q.posted if e["down"]]
    assert "".join(texts) == "x" * 45 and len(texts) == 3
    assert [e["down"] for e in q.posted] == [True, False] * 3


def test_newlines_become_return_key_presses():
    t, q = typer()
    t.type_text("one\ntwo")
    assert [e["code"] for e in q.posted if e["down"] and e["text"] is None] == [KEYCODES["return"]]
    assert "".join(e["text"] for e in q.posted if e["down"] and e["text"]) == "onetwo"


def test_backspace_presses_delete_n_times():
    t, q = typer()
    t.backspace(4)
    assert [e["code"] for e in q.posted if e["down"]] == [KEYCODES["delete"]] * 4


def test_ready_reports_missing_accessibility_and_secure_input():
    assert typer(trusted=False)[0].ready() == ACCESSIBILITY_HELP
    assert "password" in typer(secure=True)[0].ready()
    assert typer()[0].ready() is None


def test_accessibility_check_has_priority_over_secure_input():
    assert typer(trusted=False, secure=True)[0].ready() == ACCESSIBILITY_HELP


# --- feedback --------------------------------------------------------------------------------------------------
class Clock:
    t = 0.0

    def __call__(self):
        return self.t


def test_cue_plays_a_system_sound_and_mutes_the_mic_for_its_length():
    clock, played = Clock(), []
    fb = Feedback(popen=lambda argv, **k: played.append(argv), clock=clock)
    fb.cue("start_typing")
    assert played == [["afplay", str(SOUNDS / "Glass.aiff")]] and fb.muted()
    clock.t = 5.0
    assert not fb.muted()


def test_disabled_feedback_is_silent_and_never_mutes():
    played = []
    fb = Feedback(enabled=False, popen=lambda argv, **k: played.append(argv), clock=Clock())
    fb.cue("ok")
    fb.say("hello")
    assert played == [] and not fb.muted()


def test_say_only_when_speak_is_on_and_mutes_longer_for_longer_text():
    clock, played = Clock(), []
    fb = Feedback(speak=True, popen=lambda argv, **k: played.append(argv), clock=clock)
    fb.say("ok")
    short = fb._muted_until
    fb.say("this is a considerably longer sentence to speak aloud now")
    assert fb._muted_until > short and played[0][:2] == ["say", "--"]
    assert Feedback(speak=False, popen=lambda *a, **k: played.append(1), clock=clock).say("x") is None


def test_unknown_cue_and_missing_binary_do_not_raise():
    def boom(*a, **k):
        raise FileNotFoundError

    fb = Feedback(popen=boom, clock=Clock())
    fb.cue("nonexistent")
    fb.cue("ok")
