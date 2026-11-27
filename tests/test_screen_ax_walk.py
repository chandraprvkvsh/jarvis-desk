"""AXScreen's walk against a fake Accessibility API: no window, no permission, no macOS needed.

Covers the bounds on a hostile or hung app (deadline checked inside label reads, stop on -25204, menu-bar cap,
off-window subtrees skipped), what goes into `full_text` (every name source, untruncated up to 600 characters), and
`Snapshot.has_password_field`."""

from __future__ import annotations

from types import SimpleNamespace

import pytest

from jarvis.screen import ax
from jarvis.screen.ax import AX_CANNOT_COMPLETE, AXScreen
from jarvis.screen.elements import Snapshot
from jarvis.screen.policy import confirm_reason

WIN = (0, 0, 800, 600)


class Node:
    """A fake AX element. `kids` are Nodes; `err` makes every attribute read fail with that code."""

    count = 0

    def __init__(self, role="Group", *, frame=(10, 10, 80, 30), kids=(), subrole="", title=None, desc=None, help=None,  # noqa: A002
                 value=None, placeholder=None, ident=None, err=0, action_err=0, enabled=True):  # fmt: skip
        self.role, self.frame, self.kids, self.subrole = role, frame, list(kids), subrole
        self.attrs = {"AXTitle": title, "AXDescription": desc, "AXHelp": help, "AXValue": value,
                      "AXPlaceholderValue": placeholder, "AXIdentifier": ident, "AXEnabled": enabled}  # fmt: skip
        self.err, self.action_err = err, action_err
        Node.count += 1
        self.name = f"{role}#{Node.count}"


class FakeAS:
    """Stands in for the ApplicationServices module. Every call costs `cost` seconds of fake time and is logged."""

    kAXValueCGPointType, kAXValueCGSizeType = "pt", "sz"

    def __init__(self, clock, cost=0.0):
        self.clock, self.cost, self.calls = clock, cost, []
        self.app = Node("Application")
        self.menubar: Node | None = None
        self.app_err = 0

    def _tick(self, what, el):
        self.calls.append((what, getattr(el, "name", None)))
        self.clock.t += self.cost

    # --- the subset of the API that ax.py uses ------------------------------------------------------------
    def AXIsProcessTrusted(self):  # noqa: N802
        return True

    def AXUIElementCreateApplication(self, pid):  # noqa: N802
        return self.app

    def AXUIElementSetMessagingTimeout(self, el, t):  # noqa: N802
        return 0

    def AXUIElementCopyMultipleAttributeValues(self, el, attrs, opts, ctx):  # noqa: N802
        self._tick("multi", el)
        if el.err:
            return el.err, None
        out = []
        for a in attrs:
            if a == "AXRole":
                out.append("AX" + el.role)
            elif a == "AXSubrole":
                out.append("AX" + el.subrole if el.subrole else None)
            elif a == "AXPosition":
                out.append(("pt", el.frame[0], el.frame[1]) if el.frame else None)
            elif a == "AXSize":
                out.append(("sz", el.frame[2], el.frame[3]) if el.frame else None)
            elif a == "AXChildren":
                out.append(list(el.kids) or None)
            else:
                out.append(el.attrs.get(a))
        return 0, out

    def AXUIElementCopyAttributeValue(self, el, name, ctx):  # noqa: N802
        self._tick(name, el)
        if el is self.app:
            if self.app_err:
                return self.app_err, None
            return (0, self.app.kids[0]) if name == "AXFocusedWindow" else (
                (0, self.menubar) if name == "AXMenuBar" and self.menubar else (-25205, None))
        return -25205, None

    def AXUIElementCopyActionNames(self, el, ctx):  # noqa: N802
        self._tick("actions", el)
        return (el.action_err, None) if el.action_err else (0, ["AXPress"])

    def AXValueGetValue(self, v, kind, ctx):  # noqa: N802
        if kind == "pt":
            return True, SimpleNamespace(x=v[1], y=v[2])
        return True, SimpleNamespace(width=v[1], height=v[2])

    # --- helpers for assertions ---------------------------------------------------------------------------
    def read(self, el):
        return sum(1 for what, n in self.calls if n == el.name and what == "multi")


@pytest.fixture
def rig(monkeypatch):
    clock = SimpleNamespace(t=0.0)
    fake_time = SimpleNamespace(monotonic=lambda: clock.t, sleep=lambda s: setattr(clock, "t", clock.t + s))
    api = FakeAS(clock)
    monkeypatch.setattr(ax, "_api", lambda: api)
    monkeypatch.setattr(ax, "time", fake_time)
    monkeypatch.setattr(ax, "frontmost_app", lambda: ("Fake", "com.example.fake", 4242))
    monkeypatch.setattr(AXScreen, "_enable_web", lambda self, app, pid, bundle="": None)  # no real wait

    def build(*top, cost=0.0, win_frame=WIN, **kw):
        api.cost = cost
        api.app.kids = [Node("Window", frame=win_frame, kids=top, title="Fake window")]
        return api, AXScreen(**kw)

    return build


def snap(rig, *top, **kw):
    api, screen = rig(*top, **{k: kw.pop(k) for k in ("cost", "win_frame") if k in kw}, **kw)
    return api, screen, screen.snapshot()


def menubar(n):
    return Node("MenuBar", kids=[Node("MenuBarItem", frame=(10 * i, 0, 9, 20), title=f"m{i}") for i in range(n)])


def by_role(s: Snapshot, role: str):
    return [e for e in s.elements if e.role == role]


# --- full_text ------------------------------------------------------------------------------------------------
def test_full_text_holds_every_name_source_and_the_policy_sees_a_late_risky_word(rig):
    long_value = "Continue" + "." * 120 + " and delete my account"  # the 80-char label cuts this off
    btn = Node("Button", title="Continue", desc="desc-words", help="help-words", value=long_value,
               placeholder="placeholder-words", ident="SubmitOrderForm",
               kids=[Node("StaticText", frame=(0, 0, 5, 5), value="first child"),
                     Node("Group", kids=[Node("StaticText", frame=(0, 0, 5, 5), value="nested child")])])  # fmt: skip
    _, _, s = snap(rig, btn)
    (e,) = by_role(s, "Button")
    assert len(e.label) <= 80
    for part in ("Continue", "desc-words", "help-words", "placeholder-words", "Submit Order Form", "first child",
                 "nested child", "and delete my account"):
        assert part in e.full_text
    assert len(e.full_text) <= 600
    assert confirm_reason(e) is not None  # "delete" is past char 80 of the AXValue and only in full_text


def test_a_risky_word_in_a_second_static_text_child_is_seen(rig):
    kid = lambda t: Node("StaticText", frame=(0, 0, 5, 5), value=t)  # noqa: E731
    link = Node("Link", kids=[kid("Continue"), kid("and delete my account")])
    _, _, s = snap(rig, link)
    (e,) = by_role(s, "Link")
    assert e.label == "Continue"  # the label is still the first text
    assert "delete" in e.full_text and confirm_reason(e) is not None


def test_one_huge_source_cannot_crowd_a_short_one_out_of_full_text(rig):
    btn = Node("Button", title="Go " + "x" * 5000, help="this will delete everything", desc="y" * 3000)
    _, _, s = snap(rig, btn)
    (e,) = by_role(s, "Button")
    assert len(e.full_text) <= 600 and "delete" in e.full_text


def test_whitespace_padding_cannot_push_a_word_out_of_full_text(rig):
    _, _, s = snap(rig, Node("Button", title="Continue" + " \n\t" * 900 + "delete"))
    assert "delete" in by_role(s, "Button")[0].full_text


def test_a_password_fields_value_is_never_copied(rig):
    field = Node("TextField", subrole="SecureTextField", value="hunter2-secret", title="Password")
    _, _, s = snap(rig, field)
    (e,) = by_role(s, "TextField")
    assert "hunter2" not in e.full_text and "Password" in e.full_text


def test_label_matching_is_unchanged_for_title_and_identifier(rig):
    _, _, s = snap(rig, Node("Button", title="Send", desc="Send message", ident="SendButton"),
                   Node("Button", ident="_NS:42"))  # fmt: skip
    first, second = by_role(s, "Button")
    assert first.label == "Send" and first.aliases == ("Send message", "Send Button")
    assert second.label == "" and second.full_text == ""


# --- deadline inside the label reads ---------------------------------------------------------------------------
def test_the_deadline_is_checked_inside_child_text_reads(rig):
    kids = [Node("StaticText", frame=(0, 0, 5, 5), value=f"t{i}") for i in range(12)]
    link = Node("Link", kids=kids)
    api, screen = rig(link, cost=0.3)
    deadline = ax.time.monotonic() + 1.0  # room for about three 0.3 s reads
    out: list = []
    screen._hung = False
    assert screen._walk(api.app.kids[0], out, deadline, win=WIN) is True
    child_reads = sum(api.read(k) for k in kids)
    assert child_reads <= 3 and not out  # the half-read label did not become an element
    assert ax.time.monotonic() - 0.0 <= 1.0 + 0.3 * 3  # bounded: a few reads past the deadline at most


def test_text_below_makes_no_call_once_the_deadline_has_passed(rig):
    kid = Node("StaticText", frame=(0, 0, 5, 5), value="hello")
    api, screen = rig(Node("Link", kids=[kid]))
    assert screen._text_below([kid], 2, deadline=ax.time.monotonic() - 1) == ""
    assert api.calls == []
    assert screen._text_below([kid], 2) == "hello"  # no deadline: as before


def test_a_slow_walk_stops_at_the_budget_and_reports_truncated(rig):
    rows = [Node("Button", frame=(10, 10 + 20 * i, 80, 18), title=f"b{i}") for i in range(30)]
    api, screen = rig(*rows, cost=0.2, budget_s=1.0)
    screen._probed.add(4242)  # one walk only: the web-tree retry has a budget of its own
    s = screen.snapshot()
    assert s.truncated is True
    assert len(by_role(s, "Button")) < 30
    assert api.clock.t < 1.0 + 0.2 * 4  # the budget plus at most one element's reads, not 30 x 3 calls at 0.2 s


# --- -25204: the app is not answering --------------------------------------------------------------------------
def test_an_error_25204_stops_the_walk_at_once(rig):
    a, b = Node("Button", title="A"), Node("Button", title="B")
    hung = Node("Button", title="Hung", err=AX_CANNOT_COMPLETE)
    c = Node("Group", kids=[Node("Button", frame=(10, 100, 80, 20), title="C")])
    api, screen, s = snap(rig, a, hung, b, c)
    assert s.truncated is True
    assert [e.label for e in by_role(s, "Button")] == ["A"]
    assert api.read(b) == 0 and api.read(c) == 0  # nothing after the failure was asked
    assert not any(what == "AXMenuBar" for what, _ in api.calls)  # and the menu bar is not tried either


def test_an_error_25204_inside_a_child_text_read_stops_the_walk(rig):
    bad = Node("StaticText", frame=(0, 0, 5, 5), value="x", err=AX_CANNOT_COMPLETE)
    after = Node("StaticText", frame=(0, 0, 5, 5), value="y")
    nxt = Node("Button", frame=(10, 100, 80, 20), title="Next")
    api, screen, s = snap(rig, Node("Link", kids=[bad, after]), nxt)
    assert s.truncated is True and api.read(after) == 0 and api.read(nxt) == 0
    assert s.elements == []  # the half-read Link was dropped, not listed with a wrong label


def test_an_error_25204_from_action_names_stops_the_walk(rig):
    first = Node("Button", title="First", action_err=AX_CANNOT_COMPLETE)
    second = Node("Button", frame=(10, 100, 80, 20), title="Second")
    api, screen, s = snap(rig, first, second)
    assert s.truncated is True and api.read(second) == 0 and s.elements == []


def test_a_hung_window_lookup_is_truncated_not_no_window(rig):
    api, screen = rig(Node("Button", title="A"))
    api.app_err = AX_CANNOT_COMPLETE
    s = screen.snapshot()
    assert s.truncated is True and s.elements == []


def test_the_hang_flag_is_reset_for_the_next_snapshot(rig):
    api, screen = rig(Node("Button", title="Fine"))
    api.app.kids[0].kids.insert(0, Node("Button", title="Hung", err=AX_CANNOT_COMPLETE))
    assert screen.snapshot().truncated is True
    api.app.kids[0].kids.pop(0)  # the app recovered
    s = screen.snapshot()
    assert s.truncated is False and [e.label for e in s.elements] == ["Fine"]


# --- menu bar ----------------------------------------------------------------------------------------------------
def test_the_menu_bar_is_capped_at_40_items(rig):
    api, screen = rig(Node("Button", title="A"))
    api.menubar = menubar(100)
    s = screen.snapshot()
    items = by_role(s, "MenuBarItem")
    assert len(items) == 40 and items[-1].label == "m39"
    assert s.truncated is True  # the rest of the bar was not read


def test_a_menu_bar_within_the_cap_is_complete_and_not_truncated(rig):
    api, screen = rig(Node("Button", title="A"))
    api.menubar = menubar(8)
    s = screen.snapshot()
    assert len(by_role(s, "MenuBarItem")) == 8 and s.truncated is False


def test_the_menu_bar_has_a_deadline_too(rig):
    api, screen = rig(Node("Button", title="A"), cost=0.4)
    api.menubar = menubar(40)
    s = screen.snapshot()
    assert len(by_role(s, "MenuBarItem")) < 10 and s.truncated is True


# --- off-window subtrees -----------------------------------------------------------------------------------------
def test_off_window_subtrees_are_not_read_or_counted(rig):
    rows = [Node("Button", frame=(10, 5000 + 20 * i, 80, 18), title=f"row{i}") for i in range(300)]
    far = Node("Group", frame=(0, 4000, 800, 6000), kids=rows)  # a scrolled-out list container
    visible = Node("Button", frame=(10, 10, 80, 20), title="Visible")
    api, screen, s = snap(rig, far, visible, max_elements=5)
    assert [e.label for e in by_role(s, "Button")] == ["Visible"]
    assert api.read(far) >= 1 and not any(api.read(r) for r in rows)  # the container was read, never its rows
    assert s.truncated is False  # skipping them is not a truncation, and they did not use up the cap


def test_a_container_that_overlaps_the_window_is_still_walked(rig):
    inner = Node("Button", frame=(700, 500, 60, 30), title="Inside")
    out = Node("Button", frame=(1500, 1500, 5, 5), title="Out")
    outer = Node("Group", frame=(600, 400, 2000, 2000), kids=[inner, out])
    _, _, s = snap(rig, outer)
    assert [e.label for e in by_role(s, "Button")] == ["Inside"]


def test_an_empty_or_missing_frame_is_never_a_reason_to_skip(rig):
    deep = Node("Button", title="Deep")
    zero = Node("Group", frame=(9000, 9000, 0, 0), kids=[deep])
    nofr = Node("Group", frame=None, kids=[Node("Button", title="Framed")])
    _, _, s = snap(rig, zero, nofr)
    assert sorted(e.label for e in by_role(s, "Button")) == ["Deep", "Framed"]


def test_the_window_itself_is_never_skipped_even_with_an_odd_frame(rig):
    _, _, s = snap(rig, Node("Button", title="X"), win_frame=(0, 0, 800, 600))
    assert [e.label for e in s.elements] == ["X"]


@pytest.mark.parametrize("frame,outside", [((900, 10, 50, 50), True), ((-100, 10, 100, 50), True),
                                          ((10, 700, 50, 50), True), ((10, -80, 50, 80), True),
                                          ((790, 590, 50, 50), False), ((-5, -5, 10, 10), False),
                                          ((10, 10, 0, 0), False), (None, False)])  # fmt: skip
def test_outside_geometry(frame, outside):
    assert AXScreen._outside(frame, WIN) is outside
    assert AXScreen._outside(frame, None) is False and AXScreen._outside(frame, (0, 0, 0, 0)) is False


# --- has_password_field --------------------------------------------------------------------------------------------
def test_has_password_field_is_set_when_a_secure_text_field_is_seen(rig):
    _, _, s = snap(rig, Node("TextField", subrole="SecureTextField", title="Password"), Node("Button", title="OK"))
    assert s.has_password_field is True


def test_has_password_field_is_false_without_one(rig):
    _, _, s = snap(rig, Node("TextField", title="Search"), Node("Button", title="OK"))
    assert s.has_password_field is False


def test_a_secure_field_nested_in_a_group_is_seen(rig):
    _, _, s = snap(rig, Node("Group", kids=[Node("Group", kids=[Node("TextField", subrole="SecureTextField")])]))
    assert s.has_password_field is True


def test_a_secure_field_in_an_off_window_subtree_is_not_read(rig):
    secret = Node("TextField", frame=(0, 5000, 80, 20), subrole="SecureTextField")
    far = Node("Group", frame=(0, 5000, 800, 100), kids=[secret])
    _, _, s = snap(rig, far, Node("Button", title="OK"))
    assert s.has_password_field is False  # the subtree is skipped, so it is not seen (documented limit)


def test_the_flag_does_not_leak_from_one_snapshot_to_the_next(rig):
    api, screen = rig(Node("TextField", subrole="SecureTextField"))
    assert screen.snapshot().has_password_field is True
    api.app.kids[0].kids = [Node("Button", title="OK")]
    assert screen.snapshot().has_password_field is False


def test_snapshot_defaults_are_backwards_compatible():
    s = Snapshot("A", "b", "w", (0, 0, 1, 1), [])
    assert s.has_password_field is False and s.truncated is False and s.secure_input is False
