# ruff: noqa: E501
"""Desktops (macOS Spaces): the grammar, the controller and the tools, against a simulated desktop machine.

Nothing here touches the real Mac. The real thing (Control+Arrow, dragging a title bar, Mission Control's + button) is
checked by test_desktops_integration.py, which is opt-in and needs an unlocked Mac."""

import pytest

from jarvis.agent import Agent
from jarvis.desktops import (
    MAX_DESKTOPS,
    MAX_SPREAD,
    Desktops,
    Layout,
    MacDesktops,
    mission_control_shortcuts_on,
    parse_desktop_command,
    spread_plan,
)
from jarvis.router import route_all
from jarvis.tools import Toolbox
from jarvis.windows import Rect, Win

SCREEN = Rect(0, 25, 1440, 875)
INSTALLED = {"safari": "Safari", "finder": "Finder", "textedit": "TextEdit"}


# --- the grammar -----------------------------------------------------------------------------------------------
@pytest.mark.parametrize(
    "said, expected",
    [
        ("desktop two", ("goto_desktop", {"which": "2"})),
        ("desktop 3", ("goto_desktop", {"which": "3"})),
        ("go to desktop three", ("goto_desktop", {"which": "3"})),
        ("switch to the second desktop", ("goto_desktop", {"which": "2"})),
        ("open desktop four", ("goto_desktop", {"which": "4"})),
        ("show desktop 2", ("goto_desktop", {"which": "2"})),
        ("next desktop", ("goto_desktop", {"which": "next"})),
        ("go to the previous desktop", ("goto_desktop", {"which": "previous"})),
        ("desktop left", ("goto_desktop", {"which": "previous"})),
        ("right desktop", ("goto_desktop", {"which": "next"})),
        ("first desktop", ("goto_desktop", {"which": "1"})),
        ("last desktop", ("goto_desktop", {"which": "last"})),
        ("list desktops", ("list_desktops", {})),
        ("show my desktops", ("list_desktops", {})),
        ("how many desktops do i have", ("list_desktops", {})),
        ("which desktop am i on", ("list_desktops", {})),
        ("new desktop", ("add_desktop", {})),
        ("add a desktop", ("add_desktop", {})),
        ("create a new desktop", ("add_desktop", {})),
        ("make another desktop", ("add_desktop", {})),
        ("open a new desktop", ("add_desktop", {})),
        ("move this window to desktop three", ("move_to_desktop", {"which": "3"})),
        ("send this window to the next desktop", ("move_to_desktop", {"which": "next"})),
        ("move it to desktop 2", ("move_to_desktop", {"which": "2"})),
        ("put each terminal on its own desktop", ("spread_to_desktops", {"app": "terminals"})),
        ("put every terminal on a separate desktop", ("spread_to_desktops", {"app": "terminals"})),
        ("one terminal per desktop", ("spread_to_desktops", {"app": "terminals"})),
        ("spread the terminals across desktops", ("spread_to_desktops", {"app": "terminals"})),
        ("give each terminal its own desktop", ("spread_to_desktops", {"app": "terminals"})),
        ("separate desktop for each terminal", ("spread_to_desktops", {"app": "terminals"})),
        ("move each terminal to its own desktop", ("spread_to_desktops", {"app": "terminals"})),
        ("put each textedit window on its own desktop", ("spread_to_desktops", {"app": "TextEdit"})),
    ],
)
def test_spoken_desktop_commands(said, expected):
    assert parse_desktop_command(said, INSTALLED) == expected


@pytest.mark.parametrize(
    "said",
    [
        "open desktop",  # the Desktop FOLDER
        "show desktop",  # the macOS feature that hides every window
        "desktop",
        "what is on my desktop",
        "move to desktop",
        "the desktop is cluttered",
        "i like my desktop two much",
        "open the desktop folder",
        "put the terminal on the desktop",
        "move each terminal",  # no desktop named
        "arrange the terminals so each is on its own screen",  # screens, not desktops: the window command
        "switch to terminal",
        "next window",
        "desktop twenty",  # past the 16 macOS has
        "put each pizza on its own desktop",
        "arrange a meeting for each team on separate desktops",
        "desktop to",  # speech-to-text noise for "desktop two" with no verb must not switch desktops by itself
        "desktop for",
        "desktop too",
        "desktop two is where the music lives and desktop three is for work",
        "put each terminal on its own desktop and then reboot the server",  # a known shape followed by something else
        "give each terminal its own desktop wallpaper",
    ],
)
def test_ordinary_talk_is_not_a_desktop_command(said):
    assert parse_desktop_command(said, INSTALLED) is None


def test_the_router_sends_desktop_commands_to_the_desktop_tools_and_keeps_the_folder_command():
    def tools(t):
        r = route_all(t)
        return [(x.tool, x.args) for x in r] if r else None

    assert tools("desktop two") == [("goto_desktop", {"which": "2"})]
    assert tools("open desktop") == [("open_folder", {"name": "desktop"})]
    assert tools("put each terminal on its own desktop") == [("spread_to_desktops", {"app": "terminals"})]
    assert tools("next terminal") == [("focus_window", {"app": "terminals", "which": "next"})]
    assert tools("go to desktop 3.") == [("goto_desktop", {"which": "3"})]


# --- pure helpers ----------------------------------------------------------------------------------------------
def test_layout_numbers_desktops_from_one_and_survives_an_unknown_active_id():
    lay = Layout((10, 20, 30), 20)
    assert (lay.count, lay.index, lay.index_of(30), lay.index_of(99)) == (3, 2, 3, 0)
    assert Layout((10,), 99).index == 0


def test_the_spread_plan_keeps_the_first_window_and_adds_one_desktop_for_each_other_one():
    assert spread_plan(5, 3, 2) == (4, [4, 5, 6, 7])
    assert spread_plan(1, 3, 1) == (0, [])
    assert spread_plan(0, 3, 1) == (0, [])
    need, targets = spread_plan(50, 3, 1)  # never more than MAX_SPREAD windows
    assert need == MAX_SPREAD - 1 and targets == list(range(4, 4 + MAX_SPREAD - 1))


# --- a simulated desktop machine ---------------------------------------------------------------------------------
class Machine:
    """Desktops with ids, the active one, windows on desktops, and a window held by the mouse. Control+Arrow moves the
    active desktop (and the held window with it), exactly as macOS does when you drag a window and press the shortcut."""

    def __init__(self, n=3, active=1, displays=1, shortcuts=True, add_ok=True, grab_ok=True, drop_first=0):
        self.spaces = [10 + i for i in range(n)]
        self.active = self.spaces[active - 1]
        self.displays, self.shortcuts, self.add_ok, self.grab_ok = displays, shortcuts, add_ok, grab_ok
        self.drop = drop_first  # how many Control+Arrow presses are lost, as when one arrives mid-animation
        self.win_space: dict[int, int] = {}
        self.wins: dict[int, Win] = {}
        self.held: Win | None = None
        self.downs = self.ups = self.steps = 0
        self.unreadable = False
        self.next_id = 100
        self.add_limit: int | None = None  # the + stops working after this many additions

    def make(self, wid, space_index, app="Terminal", bundle="com.apple.Terminal", title=None, x=10, y=40):
        w = Win(app, bundle, title or f"w{wid}", Rect(x, y, 600, 400), handle=wid)
        self.wins[wid] = w
        self.win_space[wid] = self.spaces[space_index - 1]
        return w

    # the DesktopBackend surface
    def layout(self):
        return None if self.unreadable else Layout(tuple(self.spaces), self.active, self.displays)

    def step(self, direction):
        self.steps += 1
        if self.drop > 0:
            self.drop -= 1
            return True
        if not self.shortcuts:
            return True
        i = self.spaces.index(self.active) + direction
        if 0 <= i < len(self.spaces):
            self.active = self.spaces[i]
            if self.held is not None:
                self.win_space[self.held.handle] = self.active
        return True

    def window_space(self, w):
        return self.win_space.get(w.handle)

    def drag_begin(self, w):
        if not self.grab_ok:
            return False
        self.held = w
        self.downs += 1
        return True

    def drag_end(self):
        if self.held is not None:
            self.ups += 1
        self.held = None

    def add_space(self):
        if self.add_ok and (self.add_limit is None or self.add_limit > 0):
            if self.add_limit is not None:
                self.add_limit -= 1
            self.spaces.append(self.next_id)
            self.next_id += 1
        return True

    def elsewhere(self, bundles, name):
        out = []
        for wid, w in self.wins.items():
            if self.win_space[wid] == self.active or w.minimized:  # CGWindowList has no desktop for a minimised window
                continue
            if bundles is not None and w.bundle not in bundles:
                continue
            if name is not None and w.app.lower() != name.lower():
                continue
            out.append((self.win_space[wid], w))
        return out

    # helpers for assertions
    def desk_of(self, wid):
        return self.spaces.index(self.win_space[wid]) + 1

    def here(self):
        return [w for wid, w in self.wins.items() if self.win_space[wid] == self.active]


def ctl_for(m):
    return Desktops(m, sleep=lambda s: None)


# --- switching ---------------------------------------------------------------------------------------------------
def test_go_to_a_number_steps_one_desktop_at_a_time_and_checks_it_arrived():
    m = Machine(n=4, active=1)
    r = ctl_for(m).go_to(3)
    assert r.ok and m.active == m.spaces[2] and m.steps == 2
    assert "desktop 3 of 4" in r.text


def test_going_to_the_desktop_you_are_on_does_nothing_and_says_so():
    m = Machine(n=3, active=2)
    r = ctl_for(m).go_to(2)
    assert r.ok and m.steps == 0 and "already" in r.text


@pytest.mark.parametrize("which, start, ends", [("next", 1, 2), ("previous", 3, 2), ("first", 3, 1), ("last", 1, 3), ("2", 1, 2)])
def test_goto_relative_and_absolute(which, start, ends):
    m = Machine(n=3, active=start)
    assert ctl_for(m).goto(which).ok and m.spaces.index(m.active) + 1 == ends


def test_next_at_the_last_desktop_and_previous_at_the_first_do_not_wrap_and_press_no_keys():
    m = Machine(n=3, active=3)
    r = ctl_for(m).goto("next")
    assert not r.ok and "last desktop" in r.text and m.steps == 0
    m = Machine(n=3, active=1)
    r = ctl_for(m).goto("previous")
    assert not r.ok and "first desktop" in r.text and m.steps == 0


def test_a_number_past_the_end_says_how_many_there_are_and_presses_nothing():
    m = Machine(n=3)
    r = ctl_for(m).go_to(7)
    assert not r.ok and "only 3 desktops" in r.text and m.steps == 0
    assert "only 1 desktop" in ctl_for(Machine(n=1)).go_to(2).text


def test_a_bad_which_is_refused():
    assert not ctl_for(Machine()).goto("sideways").ok


def test_when_the_system_shortcut_is_off_it_says_so_instead_of_claiming_success():
    m = Machine(n=3, active=1, shortcuts=False)
    r = ctl_for(m).go_to(3)
    assert not r.ok and m.active == m.spaces[0]
    assert "Mission Control" in r.text and "shortcut" in r.text


def test_a_dropped_press_is_repeated_once_after_the_wait_shows_it_did_not_land():
    m = Machine(n=3, active=1, drop_first=1)
    r = ctl_for(m).go_to(2)
    assert r.ok and m.active == m.spaces[1] and m.steps == 2


def test_two_dropped_presses_in_a_row_fail_honestly():
    m = Machine(n=3, active=1, drop_first=2)
    r = ctl_for(m).go_to(2)
    assert not r.ok and m.active == m.spaces[0]


def test_unreadable_desktops_and_several_displays_are_refused_without_pressing_keys():
    m = Machine()
    m.unreadable = True
    r = ctl_for(m).go_to(2)
    assert not r.ok and "cannot read" in r.text and m.steps == 0
    m = Machine(displays=2)
    r = ctl_for(m).go_to(2)
    assert not r.ok and "one display" in r.text and m.steps == 0
    assert not ctl_for(m).add().ok and not ctl_for(m).spread([m.make(1, 1), m.make(2, 1)]).ok


def test_a_backend_that_raises_degrades_to_cannot_read():
    class Broken:
        def layout(self):
            raise OSError("symbol gone")

    r = Desktops(Broken(), sleep=lambda s: None).goto("2")
    assert not r.ok and "cannot read" in r.text


def test_describe_says_how_many_and_which():
    r = ctl_for(Machine(n=4, active=3)).describe()
    assert r.ok and "4 desktops" in r.text and "desktop 3" in r.text


# --- adding ------------------------------------------------------------------------------------------------------
def test_add_checks_that_there_is_one_more():
    m = Machine(n=3)
    r = ctl_for(m).add()
    assert r.ok and len(m.spaces) == 4 and "desktop 4" in r.text


def test_add_that_changed_nothing_is_a_failure_with_a_manual_way_out():
    m = Machine(n=3, add_ok=False)
    r = ctl_for(m).add()
    assert not r.ok and len(m.spaces) == 3 and "Mission Control" in r.text


def test_add_stops_at_the_macos_limit():
    m = Machine(n=MAX_DESKTOPS)
    r = ctl_for(m).add()
    assert not r.ok and len(m.spaces) == MAX_DESKTOPS


# --- moving a window ----------------------------------------------------------------------------------------------
def test_move_a_window_drags_it_along_and_checks_where_macos_put_it():
    m = Machine(n=4, active=1)
    w = m.make(1, 1)
    r = ctl_for(m).move_window(w, 3)
    assert r.ok and m.desk_of(1) == 3 and m.active == m.spaces[2]  # and we followed it there
    assert (m.downs, m.ups, m.held) == (1, 1, None)


def test_moving_left_works_too():
    m = Machine(n=4, active=4)
    w = m.make(1, 4)
    assert ctl_for(m).move_window(w, 2).ok and m.desk_of(1) == 2


def test_the_mouse_button_is_always_released_even_when_a_step_fails():
    m = Machine(n=3, active=1, shortcuts=False)
    w = m.make(1, 1)
    r = ctl_for(m).move_window(w, 2)
    assert not r.ok and m.downs == 1 and m.ups == 1 and m.held is None and m.desk_of(1) == 1


def test_the_mouse_button_is_released_even_when_something_blows_up_while_it_is_held():
    m = Machine(n=3, active=1)
    w = m.make(1, 1)

    def boom(_seconds):
        raise KeyboardInterrupt  # the user hits Ctrl-C, or any BaseException, while the window is held

    with pytest.raises(KeyboardInterrupt):
        Desktops(m, sleep=boom).move_window(w, 2)
    assert m.downs == 1 and m.ups == 1 and m.held is None


def test_a_key_post_that_raises_is_a_failed_step_not_a_crash():
    m = Machine(n=3, active=1)
    w = m.make(1, 1)

    def broken(_direction):
        raise OSError("Quartz is gone")

    m.step = broken
    r = ctl_for(m).move_window(w, 2)
    assert not r.ok and m.held is None and m.ups == 1
    assert not ctl_for(m).go_to(2).ok


def test_a_grab_that_fails_after_the_mouse_went_down_still_releases_the_button():
    m = Machine(n=3, active=1)
    w = m.make(1, 1)
    real = m.drag_begin

    def down_then_boom(win):
        real(win)  # the button is now down...
        raise OSError("the next event could not be posted")  # ...and then it fails

    m.drag_begin = down_then_boom
    r = ctl_for(m).move_window(w, 2)
    assert not r.ok and m.downs == 1 and m.ups == 1 and m.held is None and m.steps == 0


def test_a_failed_drag_says_where_the_user_ended_up():
    m = Machine(n=3, active=1)
    w = m.make(1, 1)
    real = m.step

    def one_step_then_dead(direction):
        out = real(direction)  # the first press works...
        m.shortcuts = False  # ...and then the shortcut stops working
        return out

    m.step = one_step_then_dead
    r = ctl_for(m).move_window(w, 3)
    assert not r.ok and "you are on desktop 2" in r.text and "in between" in r.text


def test_a_title_bar_that_cannot_be_grabbed_is_refused_and_nothing_moves():
    m = Machine(n=3, grab_ok=False)
    w = m.make(1, 1)
    r = ctl_for(m).move_window(w, 2)
    assert not r.ok and "grab" in r.spoken.lower() and m.steps == 0 and m.active == m.spaces[0]


def test_moving_to_the_desktop_it_is_already_on_or_a_missing_one_does_nothing():
    m = Machine(n=3, active=2)
    w = m.make(1, 2)
    assert ctl_for(m).move_window(w, 2).ok and m.downs == 0
    assert not ctl_for(m).move_window(w, 9).ok and m.downs == 0


def test_a_window_macos_does_not_show_on_the_target_is_a_failure():
    m = Machine(n=3, active=1)
    w = m.make(1, 1)
    m.window_space = lambda win: m.spaces[0]  # macOS says it never left
    r = ctl_for(m).move_window(w, 2)
    assert not r.ok and "does not show" in r.text


# --- spreading windows over desktops ------------------------------------------------------------------------------
def terminals(m, n, space_index=1):
    return [m.make(i + 1, space_index, title=f"term-{i + 1}") for i in range(n)]


def test_five_terminals_get_five_desktops_and_the_first_stays_put():
    m = Machine(n=1, active=1)
    ws = terminals(m, 5)
    r = ctl_for(m).spread(ws)
    assert r.ok, r.text
    assert len(m.spaces) == 5
    assert [m.desk_of(i) for i in range(1, 6)] == [1, 2, 3, 4, 5]
    assert m.active == m.spaces[0]  # the user is back where they started
    assert m.held is None and m.downs == m.ups == 4


def test_spread_appends_new_desktops_after_the_existing_ones_and_leaves_others_alone():
    m = Machine(n=3, active=2)  # the user has three desktops and is on the second
    ws = terminals(m, 3, space_index=2)
    m.make(99, 1, app="Safari", bundle="com.apple.Safari", title="browser")
    r = ctl_for(m).spread(ws)
    assert r.ok, r.text
    assert [m.desk_of(i) for i in (1, 2, 3)] == [2, 4, 5]  # first stays on desktop 2; the rest are NEW desktops 4 and 5
    assert m.desk_of(99) == 1  # an unrelated window never moves
    assert m.active == m.spaces[1]


def test_one_window_has_nothing_to_spread_and_touches_nothing():
    m = Machine(n=2)
    r = ctl_for(m).spread(terminals(m, 1))
    assert r.ok and "nothing to spread" in r.text and m.steps == 0 and len(m.spaces) == 2


def test_spread_is_capped_and_never_exceeds_the_macos_desktop_limit():
    m = Machine(n=1)
    ws = terminals(m, 12)
    r = ctl_for(m).spread(ws)
    assert r.ok and len(m.spaces) == MAX_SPREAD
    assert m.desk_of(MAX_SPREAD + 1) == 1  # a window past the cap is not touched
    m = Machine(n=MAX_DESKTOPS - 1)
    r = ctl_for(m).spread(terminals(m, 4))
    assert not r.ok and "allows" in r.text and len(m.spaces) == MAX_DESKTOPS - 1 and m.downs == 0


def test_when_adding_desktops_fails_part_way_it_moves_what_it_can_and_says_so():
    m = Machine(n=1)
    m.add_limit = 2  # the + works twice, then stops
    ws = terminals(m, 5)
    r = ctl_for(m).spread(ws)
    assert not r.ok and "only 2 of 4" in r.text
    assert [m.desk_of(i) for i in (1, 2, 3)] == [1, 2, 3] and m.desk_of(4) == 1 and m.desk_of(5) == 1
    assert m.active == m.spaces[0] and m.held is None


def test_when_a_window_cannot_be_grabbed_the_rest_are_not_attempted_and_it_returns_home():
    m = Machine(n=1)
    ws = terminals(m, 3)
    m.grab_ok = False
    r = ctl_for(m).spread(ws)
    assert not r.ok and m.downs == 0 and m.active == m.spaces[0] and "stopped" in r.text


def test_spread_returns_the_user_to_their_own_desktop_even_after_a_failure():
    m = Machine(n=2, active=2)
    ws = terminals(m, 3, space_index=2)
    m.shortcuts = False  # Control+Arrow stops working
    r = ctl_for(m).spread(ws)
    assert not r.ok and m.active == m.spaces[1] and m.held is None


# --- windows of an app on the other desktops ----------------------------------------------------------------------
def test_elsewhere_numbers_desktops_like_the_layout_and_skips_the_current_one():
    m = Machine(n=3, active=1)
    m.make(1, 1)
    m.make(2, 3)
    m.make(3, 2, app="Safari", bundle="com.apple.Safari")
    got = ctl_for(m).elsewhere({"com.apple.Terminal"}, None)
    assert [(d, w.handle) for d, w in got] == [(3, 2)]
    assert [d for d, _ in ctl_for(m).elsewhere(None, "Safari")] == [2]


# --- the Toolbox tools ---------------------------------------------------------------------------------------------
class FakeWindows:
    """Accessibility as the real one behaves: it only sees the windows of the desktop that is showing."""

    def __init__(self, m, front="com.apple.Terminal", trusted=True):
        self.m, self.front, self._trusted = m, front, trusted
        self.focused: list[str] = []

    def trusted(self):
        return self._trusted

    def screens(self):
        return [SCREEN]

    def windows(self, bundles, name):
        out = []
        for w in self.m.here():
            if bundles is not None and w.bundle not in bundles:
                continue
            if name is not None and w.app.lower() != name.lower():
                continue
            if bundles is None and name is None and w.bundle != self.front:
                continue
            out.append(w)
        return out

    def move(self, w, rect):
        return True

    def focus(self, w):
        self.focused.append(w.title)
        self.front = w.bundle
        for x in self.m.wins.values():
            x.focused = x is w
        return True

    def front_bundle(self):
        return self.front


def toolbox(m, trusted=True, **kw):
    fw = FakeWindows(m)
    return Toolbox(lambda argv: None, windows=fw, desktops=ctl_for(m), sleep=lambda s: None, trusted=lambda: trusted, **kw), fw


def test_the_desktop_tools_validate_their_arguments():
    tb, _ = toolbox(Machine())
    for bad in ("", "sideways", "99999", "-1", "2; rm"):
        assert not tb.goto_desktop(bad).ok
        assert not tb.move_to_desktop(bad).ok


def test_dry_run_touches_nothing_and_does_not_even_build_a_controller():
    m = Machine()
    tb = Toolbox(lambda argv: None, dry_run=True, windows=FakeWindows(m), desktops=ctl_for(m), sleep=lambda s: None)
    for res in (tb.goto_desktop("2"), tb.list_desktops(), tb.add_desktop(), tb.spread_to_desktops("terminals"), tb.move_to_desktop("2")):
        assert res.ok and "[dry-run]" in res.text
    assert m.steps == 0 and len(m.spaces) == 3


def test_without_accessibility_nothing_is_pressed_and_it_says_why():
    m = Machine()
    tb, _ = toolbox(m, trusted=False)
    for res in (tb.goto_desktop("2"), tb.list_desktops(), tb.add_desktop()):
        assert not res.ok and "Accessibility" in res.text
    assert m.steps == 0


def test_a_toolbox_with_faked_windows_and_no_desktops_has_no_desktop_control():
    tb = Toolbox(lambda argv: None, windows=FakeWindows(Machine()), sleep=lambda s: None, trusted=lambda: True)
    r = tb.goto_desktop("2")
    assert not r.ok and "not available" in r.text


def test_tools_return_the_controller_text():
    m = Machine(n=3, active=1)
    tb, _ = toolbox(m)
    assert tb.goto_desktop("3").ok and m.active == m.spaces[2]
    assert "3 desktops" in tb.list_desktops().text
    assert tb.add_desktop().ok and len(m.spaces) == 4


def test_the_mouse_taking_tools_are_not_offered_to_the_model_but_switching_is():
    tb, _ = toolbox(Machine())
    names = {s["function"]["name"] if "function" in s else s["name"] for s in tb.schemas()}
    assert {"goto_desktop", "list_desktops"} <= names
    assert not ({"add_desktop", "spread_to_desktops", "move_to_desktop"} & names)


def test_spread_to_desktops_through_the_tool_moves_only_that_apps_windows():
    m = Machine(n=1)
    terminals(m, 3)
    m.make(50, 1, app="Safari", bundle="com.apple.Safari", title="browser")
    tb, _ = toolbox(m)
    r = tb.spread_to_desktops("terminals")
    assert r.ok, r.text
    assert [m.desk_of(i) for i in (1, 2, 3)] == [1, 2, 3] and m.desk_of(50) == 1


def test_spread_with_no_windows_says_so():
    tb, _ = toolbox(Machine())
    r = tb.spread_to_desktops("terminals")
    assert not r.ok and "no terminal windows" in r.text


def test_move_to_desktop_needs_accessibility_for_the_windows_too(tmp_path):
    m = Machine(n=3, active=1)
    m.make(1, 1)
    fw = FakeWindows(m, trusted=False)  # the key events may be allowed, but reading the front window is not
    tb = Toolbox(lambda argv: None, windows=fw, desktops=ctl_for(m), sleep=lambda s: None, trusted=lambda: True)
    r = tb.move_to_desktop("2")
    assert not r.ok and "Accessibility" in r.text and m.downs == 0 and m.steps == 0


def test_move_to_desktop_never_guesses_a_window(tmp_path):
    m = Machine(n=3, active=1)
    terminals(m, 2)  # two terminals, neither focused
    tb, _ = toolbox(m)
    r = tb.move_to_desktop("2")
    assert not r.ok and "no focused window" in r.text and m.downs == 0
    m.wins[1].focused = True
    m.wins[1].minimized = True  # a minimised window is not "the front window" either
    assert not tb.move_to_desktop("2").ok and m.downs == 0


def test_move_to_desktop_with_unreadable_desktops_says_so():
    m = Machine(n=3, active=1)
    terminals(m, 1)[0].focused = True
    m.unreadable = True
    tb, _ = toolbox(m)
    r = tb.move_to_desktop("2")
    assert not r.ok and "cannot read" in r.text


def test_move_to_desktop_moves_the_focused_front_window():
    m = Machine(n=3, active=1)
    a, b = terminals(m, 2)
    b.focused = True
    tb, _ = toolbox(m)
    r = tb.move_to_desktop("next")
    assert r.ok, r.text
    assert m.desk_of(2) == 2 and m.desk_of(1) == 1


# --- numbering and focusing terminals across desktops --------------------------------------------------------------
def spread_world():
    """Terminals: 1 and 2 on desktop 1 (two rows), 3 on desktop 2, 4 on desktop 3. The user is on desktop 1."""
    m = Machine(n=3, active=1)
    m.make(1, 1, title="alpha", y=40)
    m.make(2, 1, title="beta", y=500)
    m.make(3, 2, title="gamma", y=40)
    m.make(4, 3, title="delta", y=40)
    return m


def test_terminals_on_every_desktop_are_listed_desktop_by_desktop():
    m = spread_world()
    tb, _ = toolbox(m)
    r = tb.list_windows("terminals")
    lines = r.text.splitlines()
    assert [ln.split(": ")[0] for ln in lines] == ["1", "2", "3", "4"]
    assert "alpha" in lines[0] and "[desktop 1" in lines[0]
    assert "gamma" in lines[2] and "[desktop 2]" in lines[2]
    assert "delta" in lines[3] and "[desktop 3]" in lines[3]
    assert "4 terminal windows on 3 desktops" in r.spoken


def test_focus_by_number_on_another_desktop_switches_there_first_then_focuses_that_window():
    m = spread_world()
    tb, fw = toolbox(m)
    r = tb.focus_window("terminals", "3")
    assert r.ok, r.text
    assert m.active == m.spaces[1] and fw.focused == ["gamma"] and "desktop 2" in r.text
    r = tb.focus_window("terminals", "4")
    assert r.ok and m.active == m.spaces[2] and fw.focused[-1] == "delta"
    r = tb.focus_window("terminals", "1")
    assert r.ok and m.active == m.spaces[0] and fw.focused[-1] == "alpha"


def test_next_terminal_walks_across_desktops_in_order_and_wraps():
    m = spread_world()
    tb, fw = toolbox(m)
    assert tb.focus_window("terminals", "1").ok
    seen = [fw.focused[-1]]
    for _ in range(4):
        assert tb.focus_window("terminals", "next").ok
        seen.append(fw.focused[-1])
    assert seen == ["alpha", "beta", "gamma", "delta", "alpha"]
    assert m.active == m.spaces[0]


def test_previous_and_last_across_desktops():
    m = spread_world()
    tb, fw = toolbox(m)
    assert tb.focus_window("terminals", "last").ok and fw.focused[-1] == "delta" and m.active == m.spaces[2]
    assert tb.focus_window("terminals", "previous").ok and fw.focused[-1] == "gamma" and m.active == m.spaces[1]


def test_a_number_past_the_end_counts_windows_on_every_desktop():
    m = spread_world()
    tb, fw = toolbox(m)
    r = tb.focus_window("terminals", "9")
    assert not r.ok and "only 4" in r.text and m.steps == 0 and fw.focused == []


def test_if_the_desktop_cannot_be_reached_nothing_is_focused():
    m = spread_world()
    m.shortcuts = False
    tb, fw = toolbox(m)
    r = tb.focus_window("terminals", "3")
    assert not r.ok and fw.focused == [] and m.active == m.spaces[0]


def test_focus_ignores_other_apps_windows_on_other_desktops():
    m = spread_world()
    m.make(60, 3, app="Safari", bundle="com.apple.Safari", title="browser")
    tb, _ = toolbox(m)
    assert tb.list_windows("terminals").text.count("\n") == 3  # still four terminals


def test_minimised_windows_do_not_shift_the_numbering_across_desktops():
    m = spread_world()
    m.make(7, 2, title="hidden-on-desktop-2", y=5).minimized = True  # CG cannot see it from the other desktops
    m.make(8, 1, title="hidden-here", y=5).minimized = True
    tb, fw = toolbox(m)
    lines = tb.list_windows("terminals").text.splitlines()
    assert [ln.split(": ")[0] for ln in lines] == ["1", "2", "3", "4"] and all("hidden" not in ln for ln in lines)
    assert tb.focus_window("terminals", "3").ok and fw.focused[-1] == "gamma" and m.active == m.spaces[1]


def test_with_all_windows_on_one_desktop_nothing_changes_and_no_key_is_pressed():
    m = Machine(n=3, active=1)
    terminals(m, 3)
    tb, fw = toolbox(m)
    r = tb.focus_window("terminals", "2")
    assert r.ok and fw.focused == ["term-2"] and m.steps == 0 and "desktop" not in r.text
    assert "[screen 1]" in tb.list_windows("terminals").text


def test_the_front_app_is_not_searched_on_other_desktops():
    m = spread_world()
    tb, _ = toolbox(m)
    assert tb._windows_elsewhere("") == []  # "the front app" means this desktop's front app


# --- speaking, through the listener -------------------------------------------------------------------------------
class STT:
    def __init__(self, *t):
        self.t = list(t)

    def transcribe_samples(self, _):
        return self.t.pop(0)


def listener(tmp_path, m, *texts, session_s=0.0, front="com.apple.Terminal"):
    pytest.importorskip("numpy")
    from jarvis.feedback import ActivityLog, Feedback
    from jarvis.handsfree import HandsFree
    from jarvis.typers import DryTyper

    typed = []

    class Clock:
        t = 100.0

        def __call__(self):
            return self.t

    clock = Clock()
    tb, fw = toolbox(m)
    ctl = HandsFree(STT(*texts), Agent(None, tb), DryTyper(out=typed.append), Feedback(enabled=False, clock=clock),
                    ActivityLog(tmp_path / "l.jsonl", clock=clock), wake="mac", clock=clock,
                    frontmost=lambda: fw.front, session_s=session_s)  # fmt: skip
    return ctl, typed, fw


def say(ctl, n=1):
    import numpy as np

    return [ctl.on_utterance(np.zeros(4, dtype="float32")) for _ in range(n)]


def test_desktop_two_by_voice_switches_the_desktop(tmp_path):
    m = spread_world()
    ctl, _, _ = listener(tmp_path, m, "Mac, desktop two.")
    out = say(ctl)[0]
    assert out.kind == "command" and m.active == m.spaces[1]


def test_in_terminal_three_type_goes_to_its_desktop_and_types_there(tmp_path):
    m = spread_world()
    ctl, typed, fw = listener(tmp_path, m, "Mac, in terminal three, type git status.")
    out = say(ctl)[0]
    assert (out.kind, out.detail) == ("dictation_stopped", "once") and not ctl.session.active
    assert m.active == m.spaces[1] and fw.focused == ["gamma"]
    assert typed == ["[type] 'git status'"]


def test_switching_and_listing_desktops_need_no_wake_word_inside_the_open_window(tmp_path):
    m = spread_world()
    ctl, _, fw = listener(tmp_path, m, "Mac, list desktops.", "desktop three", "terminal three", "previous desktop",
                          session_s=600.0)  # fmt: skip
    assert say(ctl)[0].kind == "command" and m.active == m.spaces[0]  # listing only looks
    out = say(ctl)[0]
    assert out.kind == "command" and m.active == m.spaces[2]  # "desktop three" with no wake word
    out = say(ctl)[0]
    assert out.kind == "command" and m.active == m.spaces[1] and fw.focused == ["gamma"]  # terminal three is on desktop 2
    out = say(ctl)[0]
    assert out.kind == "command" and m.active == m.spaces[0]  # previous desktop


def test_commands_that_take_the_mouse_still_need_the_wake_word_in_the_open_window(tmp_path):
    m = Machine(n=2)
    terminals(m, 3)
    ctl, _, _ = listener(tmp_path, m, "Mac, list desktops.", "new desktop", "put each terminal on its own desktop",
                         "move this window to desktop two", session_s=600.0)  # fmt: skip
    outs = say(ctl, 4)
    assert outs[0].kind == "command"
    assert [o.kind for o in outs[1:]] == ["ignored"] * 3
    assert len(m.spaces) == 2 and m.downs == 0 and m.steps == 0


def test_with_the_wake_word_the_mouse_taking_commands_do_run(tmp_path):
    m = Machine(n=1)
    terminals(m, 3)
    ctl, _, _ = listener(tmp_path, m, "Mac, put each terminal on its own desktop.")
    out = say(ctl)[0]
    assert out.kind == "command" and len(m.spaces) == 3 and [m.desk_of(i) for i in (1, 2, 3)] == [1, 2, 3]


# --- the real backend, without touching the screen -----------------------------------------------------------------
def test_the_real_backend_imports_without_pyobjc_being_needed_at_import_time():
    be = MacDesktops(sleep=lambda s: None)
    assert be._sl is None and be._grab is None  # nothing is loaded until it is used


def test_the_shortcut_check_reads_the_system_preferences(tmp_path, monkeypatch):
    import plistlib
    from pathlib import Path

    lib = tmp_path / "Library" / "Preferences"
    lib.mkdir(parents=True)
    monkeypatch.setattr(Path, "home", classmethod(lambda cls: tmp_path))
    assert mission_control_shortcuts_on() is None  # no file: cannot tell
    (lib / "com.apple.symbolichotkeys.plist").write_bytes(plistlib.dumps({"AppleSymbolicHotKeys": {"79": {"enabled": True}, "81": {"enabled": True}}}))
    assert mission_control_shortcuts_on() is True
    (lib / "com.apple.symbolichotkeys.plist").write_bytes(plistlib.dumps({"AppleSymbolicHotKeys": {"79": {"enabled": True}, "81": {"enabled": False}}}))
    assert mission_control_shortcuts_on() is False
    (lib / "com.apple.symbolichotkeys.plist").write_bytes(plistlib.dumps({"AppleSymbolicHotKeys": {}}))
    assert mission_control_shortcuts_on() is True  # absent entries are the defaults, which are on


# --- what speech-to-text really writes (measured with a ~390 utterance corpus) -----------------------------------
@pytest.mark.parametrize(
    "said, expected",
    [
        ("uh desktop two", ("goto_desktop", {"which": "2"})),  # a spoken hesitation in front
        ("um next desktop", ("goto_desktop", {"which": "next"})),
        ("okay desktop 3", ("goto_desktop", {"which": "3"})),
        ("let s go to desktop two", ("goto_desktop", {"which": "2"})),  # "let's" after normalising
        ("i want to go to desktop two", ("goto_desktop", {"which": "2"})),
        ("switch desktop two", ("goto_desktop", {"which": "2"})),
        ("2nd desktop", ("goto_desktop", {"which": "2"})),  # numbered ordinals
        ("go to the 3rd desktop", ("goto_desktop", {"which": "3"})),
        ("workspace two", ("goto_desktop", {"which": "2"})),  # Linux and Windows word for a desktop
        ("next workspace", ("goto_desktop", {"which": "next"})),
        ("virtual desktop two", ("goto_desktop", {"which": "2"})),
        ("go to space two", ("goto_desktop", {"which": "2"})),  # "space" needs a verb: it is too ordinary alone
        ("switch to the next space", ("goto_desktop", {"which": "next"})),
        ("put this window on desktop three", ("move_to_desktop", {"which": "3"})),
        ("move this window to the third desktop", ("move_to_desktop", {"which": "3"})),
        ("move this window to the 2nd desktop", ("move_to_desktop", {"which": "2"})),
    ],
)
def test_realistic_speech_to_text_variants_are_understood(said, expected):
    assert parse_desktop_command(said, INSTALLED) == expected


@pytest.mark.parametrize(
    "said",
    [
        "space two",  # a bare "space" is not a desktop
        "next space",
        "previous space",
        "press space two times",
        "how much space two",
        "screen two",  # a screen is a display: the window commands own that word
        "go to screen two",
        "new desktop computer",
        "uh desktop",
        "uh desktop to",
        "so desktop two is where the music lives",
        "i want desktop two",
        "put it on the desktop",
        "put this window on the desktop",
        "move this window to the second monitor",
        "1st desktop computer",
    ],
)
def test_variants_that_are_ordinary_talk_stay_ordinary_talk(said):
    assert parse_desktop_command(said, INSTALLED) is None


def test_a_desktop_computer_is_not_a_new_desktop():
    # normalize() used to drop "computer" (the old wake word) wherever it stood, which turned this into "new desktop"
    assert route_all("new desktop computer") is None
    assert route_all("mac new desktop computer") is None
    assert [x.tool for x in route_all("new desktop")] == ["add_desktop"]


def test_a_hesitation_set_off_by_a_comma_is_not_a_step():
    assert [(x.tool, x.args) for x in route_all("um, desktop two")] == [("goto_desktop", {"which": "2"})]
    assert [(x.tool, x.args) for x in route_all("uh, go to desktop two")] == [("goto_desktop", {"which": "2"})]


def test_the_wake_word_without_a_pause_still_wakes_for_a_whole_desktop_command_and_for_nothing_else():
    from jarvis.handsfree import split_wake

    assert split_wake("Mac desktop two", "mac") == (True, "desktop two")
    assert split_wake("mac next desktop.", "mac") == (True, "next desktop.")
    assert split_wake("mac... desktop two", "mac") == (True, "desktop two")  # an ellipsis is a pause
    assert split_wake("mac… next desktop", "mac") == (True, "next desktop")
    for talk in ("mac desktop is slow", "mac desktop to the left of the window", "mac next desktop computer",
                 "mac space two"):  # fmt: skip
        assert split_wake(talk, "mac") == (False, talk)


# --- focus by title on another desktop: matched again by title after the switch -------------------------------------
def test_focus_by_title_on_another_desktop_rematches_the_title_after_switching():
    m = spread_world()
    m.make(5, 2, title="zsh - codex", y=500)  # desktop 2 now holds gamma and the codex window
    tb, fw = toolbox(m)
    r = tb.focus_window("terminals", "next", title="codex")
    assert r.ok and fw.focused == ["zsh - codex"]


def test_focus_by_title_focuses_nothing_if_the_window_changed_while_switching():
    m = spread_world()
    m.make(5, 2, title="zsh - codex", y=500)
    orig = m.step

    def step(direction):  # codex exits while the desktop slides: its window is now just "zsh"
        m.wins[5] = Win("Terminal", "com.apple.Terminal", "zsh", m.wins[5].rect, handle=5)
        return orig(direction)

    m.step = step
    tb, fw = toolbox(m)
    r = tb.focus_window("terminals", "next", title="codex")
    assert not r.ok and fw.focused == [] and "focused nothing" in r.text  # never "the window in its old place"


def test_focus_by_title_matches_whole_words():
    m = spread_world()
    m.make(5, 1, title="vs code", y=900)
    m.make(6, 1, title="codex", y=950)
    tb, fw = toolbox(m)
    assert tb.focus_window("terminals", "next", title="codex").ok and fw.focused == ["codex"]
    assert tb.focus_window("terminals", "next", title="code").ok and fw.focused[-1] == "vs code"
