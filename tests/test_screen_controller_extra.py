from test_screen_controller import WIN, FakeScreen, el

from jarvis.screen.controller import ScreenController
from jarvis.screen.elements import Snapshot


class Clock:
    def __init__(self):
        self.t = 0.0

    def __call__(self):
        return self.t


def test_rate_limit_refuses_after_the_limit_and_recovers_after_a_minute():
    s, clk = FakeScreen([el("Button", "Compose", 10, 10)]), Clock()
    c = ScreenController(s, clock=clk, max_clicks_per_min=3)
    assert all(c.click("compose").ok for _ in range(3))
    r = c.click("compose")
    assert not r.ok and "many" in r.spoken.lower() and len(s.pressed) == 3
    clk.t = 61.0
    assert c.click("compose").ok and len(s.pressed) == 4


def test_dry_run_does_not_count_toward_the_limit():
    s = FakeScreen([el("Button", "Compose", 10, 10)])
    c = ScreenController(s, clock=Clock(), dry_run=True, max_clicks_per_min=1)
    assert all(c.click("compose").ok for _ in range(5))


def test_again_repeats_a_plain_click():
    s = FakeScreen([el("Button", "Compose", 10, 10)])
    c = ScreenController(s, clock=Clock())
    assert not c.repeat().ok  # nothing yet
    assert c.click("compose").ok
    assert c.repeat().ok and s.pressed == ["Compose", "Compose"]


def test_again_never_repeats_a_confirmed_click():
    s = FakeScreen([el("Button", "Send", 10, 10)])
    c = ScreenController(s, clock=Clock())
    c.click("send")
    assert c.answer(f"confirm {c.pending.code}").ok and s.pressed == ["Send"]
    r = c.repeat()
    assert not r.ok and s.pressed == ["Send"] and c.pending is None


def test_a_different_front_app_drops_the_question():
    s = FakeScreen([el("Button", "Send", 10, 10)])
    s.frontmost = lambda: ("Mail", "com.apple.mail", 42)
    c = ScreenController(s, clock=Clock())
    c.click("send")
    code = c.pending.code
    s.frontmost = lambda: ("Notes", "com.apple.Notes", 99)
    r = c.answer(f"confirm {code}")
    assert r is not None and not r.ok and c.pending is None and s.pressed == []


def test_a_changed_window_title_refuses_the_confirm():
    s = FakeScreen([el("Button", "Send", 10, 10)])
    c = ScreenController(s, clock=Clock())
    c.click("send")
    s.later = Snapshot("Mail", "com.apple.mail", "Another Message", WIN, [el("Button", "Send", 10, 10)], pid=42)
    r = c.answer(f"confirm {c.pending.code}")
    assert not r.ok and s.pressed == []


def test_spoken_prompts_are_short():
    long = "Send this very long label with lots and lots of extra words in it now"
    s = FakeScreen([el("Button", long, 10, 10)])
    c = ScreenController(s, clock=Clock())
    r = c.click(long)
    assert len(r.spoken.split()) <= 12 and c.pending.code in r.spoken
    amb = FakeScreen([el("Button", "OK", 10, 10), el("Button", "OK", 10, 100)])
    r2 = ScreenController(amb, clock=Clock()).click("ok")
    assert len(r2.spoken.split()) <= 12 and "number" in r2.spoken


def test_backend_exceptions_become_failed_results():
    class Boom(FakeScreen):
        def press(self, e):
            raise RuntimeError("ax died")

    s = Boom([el("Button", "Compose", 10, 10), el("Button", "Send", 100, 10)])
    c = ScreenController(s, clock=Clock())
    assert not c.click("compose").ok
    c.click("send")
    r = c.answer(f"confirm {c.pending.code}")
    assert r is not None and not r.ok and c.pending is None

    class Dead:
        def snapshot(self):
            raise OSError("gone")

    assert not ScreenController(Dead(), clock=Clock()).click("x").ok


def test_highlight_runs_before_the_reread(monkeypatch):
    import jarvis.screen.controller as mod

    monkeypatch.setattr(mod.time, "sleep", lambda _s: None)
    order = []
    s = FakeScreen([el("Button", "Compose", 10, 10)])
    real = s.snapshot
    s.snapshot = lambda: (order.append("read"), real())[1]
    c = ScreenController(s, highlight=lambda f: order.append("highlight"))
    c.click("compose")
    assert order.index("highlight") < len(order) - 1 and order[-1] == "read" and order.count("read") == 2
