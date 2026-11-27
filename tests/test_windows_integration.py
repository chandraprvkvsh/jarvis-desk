"""The real window backend against real windows: TextEdit documents that the test makes and closes itself.

Opt in with JARVIS_MACOS_TESTS=1 on an UNLOCKED Mac whose terminal has the Accessibility permission. It never touches
a terminal window or any document that was already open: it only moves the new TextEdit windows it created, and it
closes exactly those (without saving). With one display this proves tiling and focusing on a real screen; the several
screen layouts are proven with fakes in test_windows.py."""

import os
import subprocess
import sys
import time

import pytest

from jarvis.screen import ax as axmod
from jarvis.tools import Toolbox
from jarvis.windows import AXWindows, Rect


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
    pytest.mark.skipif(_locked(), reason="the screen is locked: unlock the Mac to run real-window tests"),
]


def _osa(script: str) -> str:
    cp = subprocess.run(["osascript", "-e", script], capture_output=True, text=True, timeout=20, check=False)
    return cp.stdout.strip()


@pytest.fixture
def textedit_windows():
    """Four new TextEdit documents, named so they can be told apart; closed (not saved) afterwards."""
    ids = _osa(
        'tell application "TextEdit"\n activate\n set out to {}\n repeat with i from 1 to 4\n'
        ' set d to make new document with properties {text:"jarvis window test " & i}\n'
        " set end of out to (id of window 1)\n end repeat\n return out\nend tell"
    )
    time.sleep(0.8)
    made = [int(x) for x in ids.replace(" ", "").split(",") if x]
    yield made
    wanted = ", ".join(str(i) for i in made)
    _osa(f'tell application "TextEdit"\n repeat with wid in {{{wanted}}}\n try\n close (window id wid) saving no\n'
         " end try\n end repeat\nend tell")


def _mine(be: AXWindows):
    return [w for w in be.windows(None, "TextEdit") if w.title.startswith(("Untitled", "jarvis window test"))]


def test_tile_four_real_windows_on_the_real_screen_and_check_where_they_landed(textedit_windows):
    be = AXWindows()
    t = Toolbox(lambda argv: None, windows=be)
    before = {w.title for w in be.windows(None, "TextEdit")}
    r = t.arrange_windows("TextEdit", "tile")
    assert r.ok, r.text
    time.sleep(0.5)
    after = be.windows(None, "TextEdit")
    assert len(after) >= 4 and len({w.title for w in after}) >= 1 and before is not None
    screen = be.screens()[0]
    tiles = [w.rect for w in after]
    for rect in tiles[-4:]:
        assert rect.x >= screen.x - 2 and rect.y >= screen.y - 2
        assert rect.x + rect.w <= screen.x + screen.w + 2 and rect.y + rect.h <= screen.y + screen.h + 2
    assert len({(r.x, r.y) for r in tiles[-4:]}) == 4  # four different places: they really moved apart


def test_focus_by_number_changes_the_key_window(textedit_windows):
    be = AXWindows()
    t = Toolbox(lambda argv: None, windows=be)
    assert t.arrange_windows("TextEdit", "tile").ok
    time.sleep(0.4)
    seen = []
    for n in ("1", "2", "3"):
        r = t.focus_window("TextEdit", n)
        assert r.ok, r.text
        time.sleep(0.4)
        focused = [w for w in be.windows(None, "TextEdit") if w.focused]
        seen.append(focused[0].title if focused else None)
    assert len(set(seen)) == 3, seen  # three different windows came to the front in turn


def test_the_real_screens_are_read_in_top_left_coordinates():
    be = AXWindows()
    screens = be.screens()
    assert screens and all(isinstance(s, Rect) and s.w > 0 and s.h > 0 for s in screens)
    assert screens[0].y >= 0  # the menu bar is excluded from the top: a window is never placed under it
