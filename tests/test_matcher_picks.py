"""Matcher: the two confident wrong "last" picks, and the synonym and stem gaps."""

import pytest

from jarvis.router import route
from jarvis.screen.elements import Element, Snapshot
from jarvis.screen.resolve import find, normalise, parse_request

WIN = (0, 0, 1000, 800)


def snap(*rows):
    els = [Element(role, label, (), (20 + 130 * c, 20 + 40 * r, 120, 30), ("Press",)) for role, label, r, c in rows]
    return Snapshot("App", "com.example.app", "Window", WIN, els)


def pick(s, said):
    r = route(said)
    assert r is not None and r.tool == "click", said
    m = find(s, parse_request(r.args["target"]))
    return m.kind, [e.label for e in m.best][:3]


def test_radio_button_is_one_kind_not_a_radio_plus_any_button():
    s = snap(("RadioButton", "Light", 0, 0), ("RadioButton", "Dark", 0, 1), ("RadioButton", "Match system", 0, 2),
             ("Button", "Done", 2, 0))  # fmt: skip
    assert pick(s, "click the last radio button") == ("unique", ["Match system"])
    assert pick(s, "click the first radio button") == ("unique", ["Light"])


def test_last_option_means_the_biggest_group_of_one_kind():
    s = snap(("RadioButton", "Basic", 0, 0), ("RadioButton", "Pro", 1, 0), ("RadioButton", "Team", 2, 0),
             ("CheckBox", "Email me", 3, 0), ("CheckBox", "I agree", 4, 0), ("Link", "Terms", 5, 0),
             ("Link", "Privacy", 5, 1))  # fmt: skip
    assert pick(s, "select the last option") == ("unique", ["Team"])
    assert pick(s, "select the second option") == ("unique", ["Pro"])


def test_a_tie_between_groups_keeps_the_old_union():
    s = snap(("RadioButton", "A", 0, 0), ("RadioButton", "B", 1, 0), ("Link", "C", 2, 0), ("Link", "D", 3, 0))
    assert pick(s, "select the last option") == ("unique", ["D"])


@pytest.mark.parametrize("said,label", [
    ("click discard", "Don't Save"), ("click deny", "Don't Allow"), ("click overwrite", "Replace"),
    ("click dot", "Decimal"), ("click trash", "Delete"), ("click do not save", "Don't Save"),
    ("click favorite", "Add to favorites"), ("click for", "4"), ("click sign up", "Create account"),
])  # fmt: skip
def test_what_people_say_reaches_the_label_that_says_it_differently(said, label):
    s = snap(("Button", label, 0, 0), ("Button", "Cancel", 0, 1), ("Button", "OK", 0, 2))
    assert pick(s, said) == ("unique", [label])


def test_do_not_and_dont_are_the_same_words():
    assert normalise("do not save") == normalise("don't save") == "dont save"


# --- "the blue button" is answered from pixels on this Mac, not by a model -------------------------------
from test_screen_controller import FakeScreen, el  # noqa: E402

from jarvis.screen.controller import ScreenController  # noqa: E402


class CountingLLM:
    calls = 0

    def chat(self, *a, **k):
        CountingLLM.calls += 1
        return {"content": '{"choice": null}'}


def colour_ctl(screen, colours, **kw):
    """A controller whose screenshot and colour sampler are fakes: `colours` maps a control's x position to a colour."""
    shots = []

    def capture(pid):
        shots.append(pid)
        return b"png", (1000, 800)

    ctl = ScreenController(screen, clock=lambda: 0.0, capture=capture, vision=False, ask_model=False,
                           colour_of=lambda png, frame, size, win: colours.get(frame[0]), **kw)  # fmt: skip
    ctl.shots = shots
    return ctl


def three_buttons():
    return FakeScreen([el("Button", "Save", 10, 10), el("Button", "Print", 110, 10), el("Button", "Share", 210, 10)])


def test_the_blue_button_is_the_one_whose_pixels_are_blue():
    s = three_buttons()
    c = colour_ctl(s, {10: "gray", 110: "blue", 210: "green"})
    assert c.click("the blue button").ok and s.pressed == ["Print"]


def test_the_blue_one_works_without_the_word_button():
    s = three_buttons()
    assert colour_ctl(s, {10: "gray", 110: "blue", 210: "green"}).click("the blue one").ok and s.pressed == ["Print"]


def test_two_blue_buttons_still_ask_which_and_only_list_the_blue_ones():
    s = three_buttons()
    r = colour_ctl(s, {10: "blue", 110: "blue", 210: "green"}).click("the blue button")
    assert not r.ok and "Save" in r.text and "Print" in r.text and "Share" not in r.text and s.pressed == []


def test_a_colour_nobody_has_is_not_a_guess():
    s = three_buttons()
    r = colour_ctl(s, {10: "gray", 110: "gray", 210: "green"}).click("the red button")
    assert not r.ok and s.pressed == []


def test_a_label_that_says_the_colour_wins_without_any_screenshot():
    s = FakeScreen([el("Button", "Red", 10, 10), el("Button", "Blue", 110, 10)])
    c = colour_ctl(s, {})
    assert c.click("the red button").ok and s.pressed == ["Red"] and c.shots == []


def test_without_screen_recording_it_says_so_and_clicks_nothing():
    s = three_buttons()
    c = ScreenController(s, clock=lambda: 0.0, capture=lambda pid: None, ask_model=False)
    r = c.click("the blue button")
    assert not r.ok and "colour" in (r.text + r.spoken).lower() and s.pressed == []


def test_colour_pixels_never_reach_the_model():
    CountingLLM.calls = 0
    s = three_buttons()
    c = colour_ctl(s, {10: "gray", 110: "blue", 210: "green"}, llm=CountingLLM())
    c.click("the blue button")
    assert CountingLLM.calls == 0


def test_a_colour_pick_in_a_risky_label_still_asks_for_a_code():
    s = FakeScreen([el("Button", "Delete", 10, 10), el("Button", "Print", 110, 10)])
    r = colour_ctl(s, {10: "red", 110: "gray"}).click("the red button")
    assert not r.ok and s.pressed == [] and "confirm" in r.spoken.lower()
