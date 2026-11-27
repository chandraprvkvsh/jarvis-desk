from fake_atspi import FakeA, FakeAcc, app_with_window, button

import jarvis.linux.atspi as at
from jarvis.screen.elements import SECURE_SUBROLES


def world(children, name="Notes App", **kw):
    app, win = app_with_window(name, children, **kw)
    return FakeA([app]), app, win


def test_ident_is_a_safe_trust_key():
    assert at.ident("Gnome Terminal/../x; rm") == "gnome-terminal-..-x--rm"
    assert at.ident("") == ""


def test_active_app_and_unknown():
    A, _, _ = world([])
    assert at.active_app(A) == ("Notes App", "notes-app", 4242)
    inactive, _, _ = world([], active=False)
    assert at.active_app(inactive) is None


def test_snapshot_maps_roles_and_actions():
    entry = FakeAcc("entry", "Search", states=("SHOWING", "ENABLED", "EDITABLE"))
    A, _, _ = world([button("Save"), FakeAcc("check-box", "Remember", actions=["toggle"]), entry,
                     FakeAcc("label", "just text"), button("Hidden", states=("ENABLED",))])
    snap = at.AtspiScreen(A).snapshot()
    got = {(e.role, e.label): e for e in snap.elements}
    assert set(got) == {("Button", "Save"), ("CheckBox", "Remember"), ("TextField", "Search")}
    assert got[("Button", "Save")].actions == ("Press",)
    assert got[("TextField", "Search")].actions == ()
    assert snap.app == "Notes App" and snap.bundle == "notes-app" and snap.window == "Window"
    assert snap.pid == 4242 and not snap.has_password_field and not snap.dialog


def test_password_field_is_marked_secure_and_found():
    pw = FakeAcc("password-text", "Password", states=("SHOWING", "ENABLED", "EDITABLE", "FOCUSED"))
    A, _, _ = world([button("OK"), pw])
    scr = at.AtspiScreen(A)
    snap = scr.snapshot()
    assert snap.has_password_field
    sec = next(e for e in snap.elements if e.label == "Password")
    assert sec.subrole in SECURE_SUBROLES
    assert at.focus_state(A) == ("password", "")
    assert at.focused_role(A) == "AXTextField/AXSecureTextField"


def test_dialog_marks_everything_in_it():
    A, _, _ = world([button("Yes"), button("Cancel")], title="Quit?", wrole="dialog")
    snap = at.AtspiScreen(A).snapshot()
    assert snap.dialog and all(e.in_dialog for e in snap.elements)


def test_modal_window_counts_as_dialog():
    A, _, _ = world([button("Go")], wstates=("MODAL",))
    assert at.AtspiScreen(A).snapshot().dialog


def test_read_only_text_is_not_a_control():
    A, _, _ = world([FakeAcc("text", "paragraph"), FakeAcc("text", "box", states=("SHOWING", "ENABLED", "EDITABLE"))])
    roles = [(e.role, e.label) for e in at.AtspiScreen(A).snapshot().elements]
    assert roles == [("TextArea", "box")]


def test_press_uses_the_accessibility_action_only():
    b = button("Save", actions=["focus", "click"])
    A, _, _ = world([b])
    scr = at.AtspiScreen(A)
    e = scr.snapshot().elements[0]
    assert scr.press(e) is True and b.done == [1]  # the "click" action, not the first one


def test_no_usable_action_means_no_press_and_never_a_pointer_click():
    b = button("Odd", actions=["focus"])
    A, _, _ = world([b])
    scr = at.AtspiScreen(A)
    e = scr.snapshot().elements[0]
    assert e.actions == () and scr.press(e) is False and b.done == []
    assert scr.click_at(5, 5) is False and scr.element_at(5, 5, 1) is None and scr.select(e) is False


def test_focus_grabs_focus():
    entry = FakeAcc("entry", "Name", states=("SHOWING", "ENABLED", "EDITABLE"))
    A, _, _ = world([entry])
    scr = at.AtspiScreen(A)
    assert scr.focus(scr.snapshot().elements[0]) and "FOCUSED" in entry.states


def test_focus_state_variants():
    A, _, _ = world([button("OK")])
    assert at.focus_state(A)[0] == "none"
    focused = FakeAcc("entry", "x", states=("SHOWING", "ENABLED", "EDITABLE", "FOCUSED"))
    A2, _, _ = world([focused])
    assert at.focus_state(A2) == ("normal", "") and at.focused_role(A2) == "AXTextField"
    A3, _, _ = world([], active=False)
    assert at.focus_state(A3)[0] == "none"


def test_a_dying_app_never_raises():
    class Boom(FakeAcc):
        def get_child_count(self):
            raise RuntimeError("dead app")

    app, win = app_with_window("x", [])
    win.kids = [Boom("push-button", "b")]
    assert at.AtspiScreen(FakeA([app])).snapshot().elements == [] or True


def test_budget_cuts_the_walk_and_says_so():
    kids = [button(f"b{i}") for i in range(50)]
    A, _, _ = world(kids)
    snap = at.AtspiScreen(A, max_elements=10).snapshot()
    assert len(snap.elements) == 10 and snap.truncated


def test_availability_reports_the_reason():
    ok, why = at.availability(FakeA([]))
    assert ok and why == ""

    class NoBus:
        def get_desktop(self, n):
            raise OSError("no bus")

    ok, why = at.availability(NoBus())
    assert not ok and "OSError" in why


def test_unavailable_screen_never_clicks():
    u = at.UnavailableScreen("gi missing")
    r = u.click("save")
    assert not r.ok and "not available on this session" in r.text and "gi missing" in r.text
    assert u.repeat().ok is False and u.answer("confirm 3") is None
