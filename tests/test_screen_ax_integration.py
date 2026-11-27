"""The real Accessibility backend against a real window we control (tests/screen_harness_app.py), not a fake.

Opt in with JARVIS_MACOS_TESTS=1 on a Mac whose terminal has the Accessibility permission. The harness runs as a
SUBPROCESS because asking Accessibility about your own process deadlocks. These tests bring a window to the front
and (one test) move the real mouse, so they are never part of a default run."""

import contextlib
import os
import subprocess
import sys
import time
from pathlib import Path

import pytest

from jarvis.screen import ax as axmod
from jarvis.screen.ax import AXScreen, frontmost_app
from jarvis.screen.resolve import find, parse_request

pytestmark = [
    pytest.mark.skipif(sys.platform != "darwin", reason="needs macOS"),
    pytest.mark.skipif(os.environ.get("JARVIS_MACOS_TESTS") != "1", reason="set JARVIS_MACOS_TESTS=1 to run"),
    pytest.mark.skipif(not axmod.trusted(), reason="needs the Accessibility permission for this terminal"),
]

HARNESS = Path(__file__).with_name("screen_harness_app.py")
WINDOW = "JarvisHarness"


def _activate(pid: int) -> None:
    from AppKit import NSApplicationActivateIgnoringOtherApps, NSRunningApplication

    app = NSRunningApplication.runningApplicationWithProcessIdentifier_(pid)
    if app is not None:
        app.activateWithOptions_(NSApplicationActivateIgnoringOtherApps)


class Harness:
    def __init__(self, proc: subprocess.Popen, clicks: Path):
        self.proc, self.clicks, self.pid = proc, clicks, proc.pid
        self.ax = AXScreen()

    def front_snapshot(self, tries: int = 40):
        """Bring the harness to the front (other programs can take it back at any time) and read it."""
        for _ in range(tries):
            _activate(self.pid)
            front = frontmost_app()
            if front is not None and front[2] == self.pid:
                snap = self.ax.snapshot()
                if snap is not None and snap.window == WINDOW and len(snap.elements) >= 10:
                    return snap
            time.sleep(0.25)
        pytest.fail(f"the harness never became the frontmost app with its window readable; front is {frontmost_app()}")

    def clicked(self) -> list[str]:
        return self.clicks.read_text().split() if self.clicks.exists() else []

    def clicked_lines(self) -> list[str]:
        return self.clicks.read_text().splitlines() if self.clicks.exists() else []

    def wait_for_click(self, before: int, timeout: float = 4.0) -> list[str]:
        end = time.monotonic() + timeout
        while time.monotonic() < end:
            lines = self.clicked_lines()
            if len(lines) > before:
                return lines[before:]
            time.sleep(0.05)
        return []


@contextlib.contextmanager
def launch_harness(tmp_path: Path):
    tmp_path.mkdir(parents=True, exist_ok=True)
    clicks, quit_file, ready = tmp_path / "clicks.txt", tmp_path / "quit", tmp_path / "ready"
    proc = subprocess.Popen([sys.executable, str(HARNESS), str(clicks), str(quit_file), str(ready)],
                            stdout=subprocess.DEVNULL, stderr=subprocess.PIPE)
    try:
        end = time.monotonic() + 15
        while not ready.exists():
            if proc.poll() is not None:
                pytest.fail(f"harness exited early: {proc.stderr.read().decode()[:500]}")
            if time.monotonic() > end:
                pytest.fail("harness did not start in 15 s")
            time.sleep(0.1)
        yield Harness(proc, clicks)
    finally:  # always stop it, even when the test failed or was interrupted
        quit_file.touch()
        try:
            proc.wait(timeout=5)
        except subprocess.TimeoutExpired:
            proc.terminate()
            try:
                proc.wait(timeout=3)
            except subprocess.TimeoutExpired:
                proc.kill()
        if proc.stderr:
            proc.stderr.close()


@pytest.fixture(scope="module")
def harness(tmp_path_factory):
    with launch_harness(tmp_path_factory.mktemp("harness")) as h:
        yield h


def _by(snap, role: str, label: str):
    hits = [e for e in snap.elements if e.role == role and e.label == label]
    assert len(hits) == 1, f"{role} {label!r}: {len(hits)} found among {[(e.role, e.label) for e in snap.elements]}"
    return hits[0]


# --- reading -------------------------------------------------------------------------------------------------
def test_snapshot_reads_window_and_controls(harness):
    snap = harness.front_snapshot()
    assert snap.pid == harness.pid
    assert snap.window == WINDOW
    assert snap.truncated is False
    wx, wy, ww, _wh = snap.window_frame
    assert (wx, ww) == (200, 420)  # what the harness asked for, in top-left-origin points

    expected = [("Button", "Send"), ("Button", "Cancel"), ("Button", "Send later"), ("CheckBox", "Subscribe"),
                ("RadioButton", "Small"), ("RadioButton", "Medium"), ("RadioButton", "Large"),
                ("TextField", "Search"), ("TextField", "Password")]
    for role, label in expected:
        e = _by(snap, role, label)
        assert e.enabled
        assert e.frame[2] > 0 and e.frame[3] > 0
        assert wx <= e.frame[0] and e.frame[0] + e.frame[2] <= wx + ww  # inside the window horizontally
        if role != "TextField":
            assert "Press" in e.actions, (role, label, e.actions)


def test_repeat_snapshots_of_a_small_native_window_are_fast(harness):
    """A window with few controls looks like a not-yet-built web tree; the wait for one must not repeat every time."""
    harness.front_snapshot()  # the first read may probe for a web tree
    t0 = time.monotonic()
    snap = harness.ax.snapshot()
    assert snap is not None and snap.window == WINDOW
    assert time.monotonic() - t0 < 1.5


def test_frames_are_screen_points_with_top_left_origin(harness):
    snap = harness.front_snapshot()
    send, cancel, later = (_by(snap, "Button", n) for n in ("Send", "Cancel", "Send later"))
    search, secret = _by(snap, "TextField", "Search"), _by(snap, "TextField", "Password")
    radios = [_by(snap, "RadioButton", n) for n in ("Small", "Medium", "Large")]
    box = _by(snap, "CheckBox", "Subscribe")
    # the harness put the search field at the TOP and the buttons at the BOTTOM (Cocoa origin is bottom-left);
    # Accessibility frames have a top-left origin, so y must grow downwards
    column = [search, secret, *radios, box, send]
    assert [e.frame[1] for e in column] == sorted(e.frame[1] for e in column)
    assert len({e.frame[1] for e in column}) == len(column)
    assert send.frame[0] < cancel.frame[0] < later.frame[0] and send.frame[1] == cancel.frame[1] == later.frame[1]
    # and the sizes follow the layout: a 300 pt wide field, about 20 pt (plus focus-ring padding) from the left edge
    assert 290 <= search.frame[2] <= 320 and abs(search.frame[0] - (200 + 20)) <= 8
    assert abs(send.frame[0] - (200 + 20)) <= 12


def test_secure_field_is_exposed_as_secure_text_field(harness):
    snap = harness.front_snapshot()
    secret = _by(snap, "TextField", "Password")
    assert secret.subrole == "SecureTextField"
    assert _by(snap, "TextField", "Search").subrole == ""
    # nothing about the field's contents is ever read into the snapshot
    assert not any("SecureTextField" in n for n in secret.names())


def test_label_sources(harness):
    snap = harness.front_snapshot()
    # a text field has no title: its name is the placeholder
    assert _by(snap, "TextField", "Search").aliases == ()
    # the window chrome buttons carry no text; they must not be mistaken for named controls
    chrome = [e for e in snap.elements if e.subrole in ("CloseButton", "MinimizeButton", "ZoomButton")]
    assert len(chrome) == 3
    assert not any(e.label.lower() in ("send", "cancel") for e in chrome)


# --- resolving a spoken phrase against the real tree -----------------------------------------------------------
@pytest.mark.parametrize("phrase,role,label", [
    ("send", "Button", "Send"),
    ("cancel", "Button", "Cancel"),
    ("the second option", "RadioButton", "Medium"),
    ("send later", "Button", "Send later"),
    ("search field", "TextField", "Search"),
    ("the large radio", "RadioButton", "Large"),
    ("subscribe", "CheckBox", "Subscribe"),
])
def test_find_resolves_spoken_phrase(harness, phrase, role, label):
    snap = harness.front_snapshot()
    m = find(snap, parse_request(phrase))
    assert m.kind == "unique", (phrase, m.kind, [(e.role, e.label) for e in m.best])
    assert (m.best[0].role, m.best[0].label) == (role, label)


def test_find_does_not_invent_a_control(harness):
    snap = harness.front_snapshot()
    assert find(snap, parse_request("the purple elephant")).kind == "none"


# --- acting: real presses, checked against what the app itself recorded -------------------------------------------
@pytest.mark.parametrize("role,label", [
    ("Button", "Send"), ("Button", "Cancel"), ("Button", "Send later"), ("RadioButton", "Medium"),
    ("CheckBox", "Subscribe"),
])
def test_press_really_clicks_the_named_control(harness, role, label):
    snap = harness.front_snapshot()
    target = _by(snap, role, label)
    before = len(harness.clicked_lines())
    assert harness.ax.press(target) is True
    assert harness.wait_for_click(before) == [label]  # exactly this control, exactly once


def test_press_only_the_resolved_control_not_a_lookalike(harness):
    """'send' must press Send, never 'Send later' (which contains the same word)."""
    snap = harness.front_snapshot()
    m = find(snap, parse_request("send"))
    before = len(harness.clicked_lines())
    assert harness.ax.press(m.best[0])
    assert harness.wait_for_click(before) == ["Send"]
    time.sleep(0.3)
    assert harness.clicked_lines()[before:] == ["Send"]


def test_focus_moves_keyboard_focus_to_a_field(harness):
    snap = harness.front_snapshot()
    assert harness.ax.focus(_by(snap, "TextField", "Search")) is True


# --- hit-testing -----------------------------------------------------------------------------------------------
@pytest.mark.parametrize("role,label", [("Button", "Send"), ("Button", "Send later"), ("RadioButton", "Large"),
                                         ("CheckBox", "Subscribe"), ("TextField", "Search")])
def test_element_at_centre_of_a_control_returns_that_control(harness, role, label):
    snap = harness.front_snapshot()
    target = _by(snap, role, label)
    under = harness.ax.element_at(*target.center, harness.pid)
    assert under is not None
    assert under.key == target.key and under.frame == target.frame


def test_element_at_secure_field_reports_the_secure_subrole(harness):
    snap = harness.front_snapshot()
    secret = _by(snap, "TextField", "Password")
    under = harness.ax.element_at(*secret.center, harness.pid)
    assert under is not None and under.subrole == "SecureTextField"


def test_element_at_blank_window_area_is_not_a_control(harness):
    snap = harness.front_snapshot()
    wx, wy, ww, wh = snap.window_frame
    blank = (wx + ww - 25, wy + wh // 2)  # right of every control, inside the window
    under = harness.ax.element_at(*blank, harness.pid)
    assert under is not None
    assert under.role == "Window" and under.label == WINDOW
    assert not any(under.key == e.key for e in snap.elements if e.role != "Window")


def test_element_at_between_two_buttons_is_not_either_button(harness):
    snap = harness.front_snapshot()
    send, cancel = _by(snap, "Button", "Send"), _by(snap, "Button", "Cancel")
    gap_x = (send.frame[0] + send.frame[2] + cancel.frame[0]) // 2
    under = harness.ax.element_at(gap_x, send.center[1], harness.pid)
    assert under is None or under.role not in ("Button",)


def _owner_pid(element) -> int:
    err, pid = axmod._api().AXUIElementGetPid(element.handle, None)
    assert err == 0
    return pid


def test_element_at_sees_another_window_covering_the_target(harness, tmp_path):
    """A second window on top of the first (same place) must be what hit-testing reports, not the covered button."""
    snap = harness.front_snapshot()
    target = _by(snap, "Button", "Send")
    assert _owner_pid(harness.ax.element_at(*target.center, harness.pid)) == harness.pid
    with launch_harness(tmp_path) as top:  # another process's window, created later so it is drawn over the first
        time.sleep(0.8)  # let it appear
        under = harness.ax.element_at(*target.center, harness.pid)  # asked about the COVERED harness
        assert under is not None
        assert _owner_pid(under) == top.pid, "hit-test reported the covered control, so a click would hit the top one"


# --- a real mouse click at a point (guarded exactly as the controller guards it) -------------------------------
def test_click_at_the_centre_of_a_control_after_hit_test(harness):
    snap = harness.front_snapshot()
    cancel = _by(snap, "Button", "Cancel")
    under = harness.ax.element_at(*cancel.center, harness.pid)
    if under is None or under.key != cancel.key:  # something covers it: do NOT click blindly
        pytest.skip(f"something else is under the point: {under}")
    before = len(harness.clicked_lines())
    assert harness.ax.click_at(*cancel.center) is True
    assert harness.wait_for_click(before) == ["Cancel"]


# --- the front app is read fresh, not from a cache that only a run loop refreshes -------------------------
def _front_via_osascript(app: str) -> None:
    """Bring a system app forward from a child process, so THIS process never pumps a run loop (a pumped loop would
    refresh NSWorkspace's cache and hide the very bug under test)."""
    subprocess.run(["osascript", "-e", f'tell application "{app}" to activate'], check=False, timeout=15,
                   capture_output=True)  # fmt: skip


def test_frontmost_app_follows_a_window_switch_without_a_run_loop():
    def front_is(bundle: str, seconds: float) -> bool:
        end = time.monotonic() + seconds
        while time.monotonic() < end:
            f = frontmost_app()
            if f is not None and f[1] == bundle:
                return True
            time.sleep(0.05)
        return False

    seq = [("Calculator", "com.apple.calculator"), ("Finder", "com.apple.finder")] * 2
    for app, bundle in seq:
        _front_via_osascript(app)
        assert front_is(bundle, 2.0), f"after switching to {app} the lookup still answered {frontmost_app()}"


# --- end to end: a real alert sheet. Whatever its buttons say, "OK" asks for a code; "Cancel" does not -
def _open_sheet(harness):
    from jarvis.screen.controller import ScreenController

    harness.front_snapshot()
    c = ScreenController(harness.ax)
    before = len(harness.clicked_lines())
    asked = c.click("show sheet")  # the harness window has a password field, so every click in it asks first
    assert not asked.ok and c.answer("confirm " + asked.spoken.split("confirm ")[1][0]).ok
    assert before == len(harness.clicked_lines())  # opening the sheet logs nothing: only its buttons do
    end = time.monotonic() + 6
    while time.monotonic() < end:  # the sheet animates in
        snap = harness.ax.snapshot()
        if snap is not None and any(e.in_dialog and e.label == "OK" for e in snap.elements):
            return c, snap
        time.sleep(0.2)
    pytest.fail("the alert sheet never appeared in the Accessibility tree")


def test_a_real_sheets_ok_button_asks_for_a_code_and_cancel_does_not(tmp_path):
    with launch_harness(tmp_path / "sheet") as h:
        c, snap = _open_sheet(h)  # while the sheet is open it is the focused window, with no title
        ok = next(e for e in snap.elements if e.label == "OK")
        assert ok.in_dialog
        before = len(h.clicked_lines())
        asked = c.click("ok")
        assert not asked.ok and "confirm" in asked.spoken.lower()
        assert h.clicked_lines()[before:] == []  # nothing pressed yet
        code = asked.spoken.split("confirm ")[1][0]
        assert c.answer(f"confirm {code}").ok
        assert h.wait_for_click(before) == ["sheet:OK"]


def test_cancel_in_a_real_sheet_needs_no_code(tmp_path):
    with launch_harness(tmp_path / "sheet2") as h:
        c, _snap = _open_sheet(h)
        before = len(h.clicked_lines())
        assert c.click("cancel").ok
        assert h.wait_for_click(before) == ["sheet:Cancel"]


# --- the production wiring end to end: Agent -> router -> Toolbox(trust) -> controller -> real Accessibility ---
def test_spoken_flow_with_the_trust_gate_on_a_real_window(tmp_path):
    import re

    from test_screen_controller import Brain

    from jarvis.agent import Agent
    from jarvis.screen.trust import TrustStore
    from jarvis.tools import Toolbox

    with launch_harness(tmp_path / "flow") as h:
        h.front_snapshot()
        store = TrustStore(tmp_path / "apps")
        agent = Agent(Brain('{"choice": null}'), Toolbox(trust=store, dry_run=False))
        agent.toolbox.screen.backend = h.ax
        agent.toolbox.screen.highlight = None
        first = agent.handle("click cancel")  # the harness app is not on the trust list yet
        assert not first.ok and "allow" in first.spoken.lower()
        assert agent.handle("confirm " + re.search(r"confirm (\d)", first.text).group(1)).ok
        assert store.entries()
        second = agent.handle("click cancel")  # now trusted; the window has a password field, so it asks to confirm
        assert not second.ok and "click" in second.spoken.lower()
        before = len(h.clicked_lines())
        assert agent.handle("confirm " + re.search(r"confirm (\d)", second.text).group(1)).ok
        assert h.wait_for_click(before) == ["Cancel"]
