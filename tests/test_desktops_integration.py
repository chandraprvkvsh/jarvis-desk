"""Real desktops (macOS Spaces) with real windows: TextEdit documents that the test makes, moves and closes itself.

Opt in with JARVIS_MACOS_TESTS=1 on an UNLOCKED Mac whose terminal has the Accessibility permission. It takes the
mouse and switches desktops for about half a minute: do not touch the mouse or keyboard while it runs. It adds desktops
and removes exactly the ones it added (Mission Control's x button, aimed by geometry; if that misses, it says so and
the extra empty desktops can be removed by hand). It never touches a terminal or an existing document: only the windows
it created are moved, and it closes exactly those without saving."""

import os
import subprocess
import sys
import time

import pytest

from jarvis.desktops import Desktops, MacDesktops
from jarvis.screen import ax as axmod
from jarvis.tools import Toolbox
from jarvis.windows import AXWindows


def _locked() -> bool:
    try:
        import Quartz

        d = Quartz.CGSessionCopyCurrentDictionary() or {}
        return bool(d.get("CGSSessionScreenIsLocked", False))
    except Exception:  # noqa: BLE001
        return True


pytestmark = [
    pytest.mark.skipif(sys.platform != "darwin", reason="needs macOS"),
    pytest.mark.skipif(os.environ.get("JARVIS_MACOS_TESTS") != "1", reason="set JARVIS_MACOS_TESTS=1 to run"),
    pytest.mark.skipif(not axmod.trusted(), reason="needs the Accessibility permission for this terminal"),
    pytest.mark.skipif(_locked(), reason="the screen is locked: unlock the Mac to run real-desktop tests"),
]


def _osa(script: str) -> str:
    cp = subprocess.run(["osascript", "-e", script], capture_output=True, text=True, timeout=30, check=False)
    return cp.stdout.strip()


def _remove_last_desktop(be: MacDesktops) -> bool:
    """Mission Control, hover the strip, click the x on the LAST desktop's thumbnail. Geometry is for one display size
    and may differ on others; the caller checks the count afterwards."""
    import Quartz

    lay = be.layout()
    if lay is None or lay.count < 2:
        return False
    b = Quartz.CGDisplayBounds(Quartz.CGMainDisplayID())
    w, h = float(b.size.width), float(b.size.height)
    spacing = 0.1156 * w
    cx = w / 2 + (lay.count - 1 - (lay.count - 1) / 2) * spacing
    cross = (cx - 0.049 * w, 0.0476 * h)
    subprocess.run(["open", "-a", "Mission Control"], check=False, timeout=10)
    try:
        time.sleep(1.6)
        be._mouse(Quartz.kCGEventMouseMoved, (w - 200.0, 60.0))
        time.sleep(0.6)
        be._mouse(Quartz.kCGEventMouseMoved, (cx, 0.07 * h))
        time.sleep(0.6)
        be._mouse(Quartz.kCGEventMouseMoved, cross)
        time.sleep(0.4)
        be._mouse(Quartz.kCGEventLeftMouseDown, cross)
        time.sleep(0.08)
        be._mouse(Quartz.kCGEventLeftMouseUp, cross)
        time.sleep(1.3)
    finally:
        be._key(53, 0)
        time.sleep(0.8)
    after = be.layout()
    return after is not None and after.count == lay.count - 1


@pytest.fixture
def desk():
    """A controller on the real Mac, the desktop the user was on, and a cleanup that puts everything back."""
    be = MacDesktops()
    ctl = Desktops(be)
    start = ctl.layout()
    assert start is not None and start.displays == 1, "this test needs one display"
    made: list[int] = []
    yield ctl, be, start, made
    ctl.go_to(start.index)
    if made:
        wanted = ", ".join(str(i) for i in made)
        _osa(f'tell application "TextEdit"\n repeat with wid in {{{wanted}}}\n try\n close (window id wid) saving no\n'
             " end try\n end repeat\nend tell")
        time.sleep(0.8)
    now = ctl.layout()
    extra = (now.count - start.count) if now else 0
    removed = 0
    for _ in range(max(0, extra)):
        removed += int(_remove_last_desktop(be))
    ctl.go_to(start.index)
    final = ctl.layout()
    if final is not None and final.count != start.count:
        pytest.fail(f"left {final.count - start.count} extra empty desktop(s) behind: remove them in Mission Control")


def _new_textedit(n: int) -> list[int]:
    ids = _osa(
        'tell application "TextEdit"\n activate\n set out to {}\n repeat with i from 1 to ' + str(n) + "\n"
        ' make new document with properties {text:"jarvis desktop test " & i}\n'
        " set end of out to (id of window 1)\n end repeat\n return out\nend tell"
    )
    time.sleep(0.8)
    return [int(x) for x in ids.replace(" ", "").split(",") if x]


def _front_wid() -> int:
    return int(_osa('tell application "TextEdit" to return id of window 1'))


def test_the_real_layout_is_readable_and_switching_by_number_lands_on_that_desktop(desk):
    ctl, _, start, _ = desk
    assert start.index >= 1 and start.count >= 1
    other = 1 if start.index != 1 else min(2, start.count)
    r = ctl.go_to(other)
    assert r.ok, r.text
    lay = ctl.layout()
    assert lay is not None and lay.index == other
    r = ctl.go_to(start.index)
    assert r.ok, r.text
    assert ctl.layout().index == start.index


def _held_modifiers() -> int:
    import Quartz

    return Quartz.CGEventSourceFlagsState(Quartz.kCGEventSourceStateHIDSystemState) & 0x00FF0000


def test_switching_desktops_leaves_no_modifier_held_in_the_system_input_state(desk):
    """Regression, measured on a recent macOS: a synthetic Control+Arrow whose key-up still carried Control left Control
    held in the system input state, so every later click was a Control-click (window drags silently stopped). Nothing
    may remain held after a desktop switch or after the repo's own key sender."""
    import Quartz

    from jarvis.screen import keys

    ctl, _, start, _ = desk
    clear = Quartz.CGEventCreate(None)
    Quartz.CGEventSetType(clear, Quartz.kCGEventFlagsChanged)
    Quartz.CGEventSetFlags(clear, 0)
    Quartz.CGEventPost(Quartz.kCGHIDEventTap, clear)
    time.sleep(0.2)
    assert _held_modifiers() == 0, "a modifier was already held before the test: release it and rerun"
    other = 1 if start.index != 1 else min(2, start.count)
    assert ctl.go_to(other).ok and ctl.go_to(start.index).ok
    time.sleep(0.2)
    assert _held_modifiers() == 0
    keys.send(keys.parse_chord("ctrl+f12"))
    time.sleep(0.2)
    assert _held_modifiers() == 0


def test_next_and_previous_do_not_wrap_and_say_so(desk):
    ctl, _, start, _ = desk
    last = ctl.goto("last")
    assert last.ok, last.text
    assert not ctl.goto("next").ok  # no desktop after the last one
    assert ctl.goto("first").ok and not ctl.goto("previous").ok


def test_move_one_real_window_to_another_desktop_and_ask_macos_where_it_is(desk):
    ctl, be, start, made = desk
    ids = _new_textedit(1)
    made.extend(ids)
    wins = [w for w in AXWindows().windows(None, "TextEdit") if be._wid(w) in ids]  # noqa: SLF001
    assert len(wins) == 1
    target = 1 if start.index != 1 else 2
    assert target <= start.count
    r = ctl.move_window(wins[0], target)
    assert r.ok, r.text
    assert ctl.layout().index == target  # followed it, as a person dragging would
    assert be._spaces_of_wid(ids[0]) == [ctl.layout().active]  # noqa: SLF001  macOS agrees: the window is here
    back = ctl.go_to(start.index)
    assert back.ok, back.text
    assert be._spaces_of_wid(ids[0]) != [ctl.layout().active]  # noqa: SLF001  and not on the desktop we left


def test_spread_three_windows_over_three_desktops_then_switch_between_them_by_voice_commands(desk):
    ctl, be, start, made = desk
    ids = _new_textedit(3)
    made.extend(ids)
    mine = [w for w in AXWindows().windows(None, "TextEdit") if be._wid(w) in ids]  # noqa: SLF001
    assert len(mine) == 3
    r = ctl.spread(mine)
    assert r.ok, r.text
    lay = ctl.layout()
    assert lay.count == start.count + 2 and lay.index == start.index  # two added, user back where they started
    homes = {be._spaces_of_wid(i)[0] for i in ids}  # noqa: SLF001
    assert len(homes) == 3, "each of the three windows must sit on its own desktop"
    # now the voice-level tools: "terminal two" style focus reaches windows on other desktops
    tb = Toolbox(desktops=ctl)
    listing = tb.list_windows("TextEdit")
    assert listing.ok and "desktop" in listing.text, listing.text
    wid_by_desktop = {lay.index_of(be._spaces_of_wid(i)[0]): i for i in ids}  # noqa: SLF001
    for desktop_number, wid in sorted(wid_by_desktop.items()):
        if desktop_number == start.index:
            continue  # the user's own TextEdit window may share this desktop: its line could be theirs
        assert ctl.go_to(start.index).ok
        lines = [ln for ln in listing.text.splitlines() if f"desktop {desktop_number}" in ln]
        assert lines, (desktop_number, listing.text)
        n = int(lines[0].split(":")[0])
        res = tb.focus_window("TextEdit", str(n))
        assert res.ok, res.text
        time.sleep(0.5)
        assert ctl.layout().index == desktop_number
        assert _front_wid() == wid


def test_add_a_desktop_through_mission_control_and_see_the_count_grow(desk):
    """The + button is not in the Accessibility tree: the click is aimed by geometry, sent only when the Dock owns the
    point (Mission Control is really up), and the result is checked by counting. The fixture removes what this adds."""
    ctl, _, start, _ = desk
    r = ctl.add()
    assert r.ok, r.text
    lay = ctl.layout()
    assert lay is not None and lay.count == start.count + 1 and lay.index == start.index


def _focused_value() -> str:
    import ApplicationServices as AS

    sysw = AS.AXUIElementCreateSystemWide()
    err, el = AS.AXUIElementCopyAttributeValue(sysw, "AXFocusedUIElement", None)
    if err != 0 or el is None:
        return ""
    err, val = AS.AXUIElementCopyAttributeValue(el, "AXValue", None)
    return str(val) if err == 0 and val is not None else ""


def _close_front_window_with_its_close_button() -> None:
    import ApplicationServices as AS

    sysw = AS.AXUIElementCreateSystemWide()
    _, app = AS.AXUIElementCopyAttributeValue(sysw, "AXFocusedApplication", None)
    _, win = AS.AXUIElementCopyAttributeValue(app, "AXFocusedWindow", None)
    _, btn = AS.AXUIElementCopyAttributeValue(win, "AXCloseButton", None)
    AS.AXUIElementPerformAction(btn, "AXPress")


def test_a_custom_run_command_types_into_a_new_real_terminal_window_and_does_not_press_return(tmp_path, monkeypatch):
    """End to end with everything real: the phrase, the router, the Toolbox, a new Terminal window, real typing. No
    Return is pressed, so the text must sit at the prompt (once), unexecuted. Only the window it opened is closed."""
    from jarvis import custom
    from jarvis.router import route_all

    monkeypatch.setattr(custom, "COMMANDS_FILE", tmp_path / "commands.json")
    custom._cache.clear()
    probe = "echo jarvis-probe-4711"
    assert custom.add("integration probe", {"run": probe, "in": "new"}) is None
    routes = route_all("integration probe")
    assert routes and routes[0].tool == "run_custom"
    be = MacDesktops()
    before = be.count_windows("com.apple.Terminal")
    tb = Toolbox()
    opened = False
    try:
        r = tb.run_custom(routes[0].args["name"])
        opened = be.count_windows("com.apple.Terminal") == before + 1
        assert r.ok, r.text
        assert opened, "exactly one new Terminal window should exist"
        time.sleep(0.6)
        text = _focused_value()
        assert text.count("jarvis-probe-4711") == 1, text[-300:]  # typed once, never run (a run would print it twice)
    finally:
        if opened:
            _close_front_window_with_its_close_button()
            time.sleep(0.8)
    assert be.count_windows("com.apple.Terminal") == before
