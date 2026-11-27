"""REAL end-to-end tests: a real X server (Xvfb), a real window manager (openbox), real xdotool/wmctrl/xterm, and a real
AT-SPI bus with a GTK3 program. Nothing is faked. They run only in the Docker image (scripts/Dockerfile.linux-e2e,
scripts/linux_e2e.sh) and are skipped anywhere else (no DISPLAY, no tools, JARVIS_LINUX_E2E unset)."""

from __future__ import annotations

import contextlib
import os
import subprocess
import sys
import time
from pathlib import Path

import pytest
from linux_helpers import requires_x

from jarvis import platform as plat
from jarvis.linux.capture import capture_window_png, png_size
from jarvis.linux.typer import LinuxTyper, send_chord
from jarvis.linux.windows import LinuxWindows
from jarvis.screen import keys
from jarvis.tools import Toolbox

pytestmark = [requires_x, pytest.mark.linux_e2e]
ROOT = Path(__file__).resolve().parents[2]
PWNED = Path("/tmp/jarvis-pwned")  # noqa: S108  must never exist: proves nothing reached a shell


@pytest.fixture(autouse=True)
def real_session(monkeypatch):
    """The real environment decides (no JARVIS_PLATFORM): this is how a user's run is detected."""
    monkeypatch.delenv("JARVIS_PLATFORM", raising=False)
    monkeypatch.delenv("WAYLAND_DISPLAY", raising=False)
    monkeypatch.delenv("XDG_SESSION_TYPE", raising=False)


def wait(pred, timeout=8.0, step=0.1):
    end = time.monotonic() + timeout
    while time.monotonic() < end:
        got = pred()
        if got:
            return got
        time.sleep(step)
    return pred()


@pytest.fixture
def procs():
    started: list[subprocess.Popen] = []
    yield started
    for p in started:
        with contextlib.suppress(Exception):
            p.terminate()
            p.wait(timeout=3)
    subprocess.run(["wmctrl", "-d"], capture_output=True, check=False)


def xterm(procs, title, script, geometry="60x12+40+40"):
    """An xterm running a fixed shell script (trusted constants only: test code, never untrusted text)."""
    p = subprocess.Popen(["xterm", "-u8", "-T", title, "-geometry", geometry, "-e", "sh", "-c", script],
                         stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    procs.append(p)
    be = LinuxWindows()
    w = wait(lambda: next((x for x in be.windows({"xterm"}, None) if x.title == title), None))
    assert w is not None, f"xterm {title!r} did not appear"
    return w, be


def focus_and_wait(be, w):
    assert be.focus(w)
    assert wait(lambda: be.active_id() == w.handle), "window did not become active"
    time.sleep(0.3)


def test_session_is_detected_as_x11():
    s = plat.current()
    assert s.kind == "x11" and s.display, s


def test_doctor_lists_real_capabilities():
    cp = subprocess.run([sys.executable, "-c", "from jarvis.cli import main; main(['doctor'])"], capture_output=True,
                        text=True, timeout=60, cwd="/", env={**os.environ, "PYTHONPATH": str(ROOT / "src")},
                        check=False)
    out = cp.stdout
    print(out)
    assert "platform: Linux (X11)" in out
    for feature in ("windows", "desktops", "typing and keys", "open apps", "screen click (AT-SPI)",
                    "password-field guard", "screenshots (--vision)"):
        assert f"platform {feature}: ok" in out, feature
    assert "platform highlight overlay: NOT AVAILABLE" in out
    assert "Mac" not in out and "Accessibility" not in out


def test_open_app_tool_opens_a_real_xterm(procs):
    be = LinuxWindows()
    before = {w.handle for w in be.windows({"xterm"}, None)}
    tb = Toolbox()
    r = tb.open_app("XTerm")
    assert r.ok, r.text
    new = wait(lambda: [w for w in be.windows({"xterm"}, None) if w.handle not in before])
    assert new, "gio launch did not produce an xterm window"
    subprocess.run(["wmctrl", "-i", "-c", f"0x{new[0].handle:08x}"], check=False)


def test_open_app_unknown_and_injection_names_do_nothing():
    tb = Toolbox()
    assert not tb.open_app("definitely-not-installed").ok
    assert not tb.open_app("-rf").ok
    assert not tb.open_app("xterm; touch /tmp/jarvis-pwned").ok
    assert not PWNED.exists()


def test_list_focus_move_windows(procs):
    a, be = xterm(procs, "e2e-win-A", "sleep 60", "50x10+30+30")
    b, _ = xterm(procs, "e2e-win-B", "sleep 60", "50x10+600+300")
    titles = {w.title for w in be.windows({"xterm"}, None)}
    assert {"e2e-win-A", "e2e-win-B"} <= titles
    focus_and_wait(be, a)
    assert be.active_id() == a.handle
    focus_and_wait(be, b)
    assert be.active_id() == b.handle
    # move: geometry changes to what we asked (decorations shift it by a few pixels at most)
    from jarvis.windows import Rect

    assert be.move(b, Rect(120, 100, 640, 400))
    moved = wait(lambda: next((w for w in be.windows({"xterm"}, None) if w.handle == b.handle
                               and abs(w.rect.x - 120) <= 30 and abs(w.rect.y - 100) <= 40), None))
    assert moved is not None, [w.rect for w in be.windows({"xterm"}, None)]
    # through the tools (the real Toolbox path): numbered list in reading order
    tb = Toolbox()
    listing = tb.list_windows("terminals")
    assert listing.ok and "e2e-win-A" in listing.text and "e2e-win-B" in listing.text, listing.text
    r = tb.focus_window("terminals", "1")
    assert r.ok, r.text
    arranged = tb.arrange_windows("terminals", "tile")
    assert arranged.ok, arranged.text


def test_windows_close(procs):
    a, be = xterm(procs, "e2e-close-me", "sleep 60")
    assert be.close(a)
    assert wait(lambda: not any(w.handle == a.handle for w in be.windows({"xterm"}, None)))


def test_type_text_into_a_real_xterm_and_read_it_back(procs, tmp_path):
    out = tmp_path / "typed.txt"
    text = "hello jarvis -rf; $(touch /tmp/jarvis-pwned) `id` 'q' \"d\" café"
    n = len(text.encode())
    w, be = xterm(procs, "e2e-type", f"stty raw -echo; head -c {n} > {out}")
    focus_and_wait(be, w)
    typer = LinuxTyper()
    assert typer.ready() is None, typer.ready()
    typer.type_text(text)
    assert wait(lambda: out.exists() and out.read_bytes() == text.encode()), out.read_bytes() if out.exists() else None
    assert not PWNED.exists()


def test_return_in_a_terminal_is_a_space_not_a_key(procs, tmp_path):
    out = tmp_path / "ret.txt"
    w, be = xterm(procs, "e2e-return", f"stty raw -echo; head -c 5 > {out}")
    focus_and_wait(be, w)
    LinuxTyper().type_text("ab\ncd")
    assert wait(lambda: out.exists() and out.read_bytes() == b"ab cd"), out.read_bytes() if out.exists() else None


def test_key_chords_reach_the_focused_window(procs, tmp_path):
    out = tmp_path / "chords.txt"
    w, be = xterm(procs, "e2e-keys", f"stty raw -echo; head -c 3 > {out}")
    focus_and_wait(be, w)
    send_chord(keys.parse_chord("cmd+a"))  # "command" is ctrl on Linux: byte 0x01
    send_chord(keys.parse_chord("escape"))
    send_chord(keys.parse_chord("tab"))
    assert wait(lambda: out.exists() and out.read_bytes() == b"\x01\x1b\t"), out.read_bytes() if out.exists() else None


def test_press_keys_tool_refuses_in_a_terminal(procs):
    w, be = xterm(procs, "e2e-gate", "sleep 60")
    focus_and_wait(be, w)
    r = Toolbox().press_keys("cmd+s")
    assert not r.ok, r.text  # xterm is a terminal: the deny-list holds on Linux as on macOS


def test_virtual_desktops(procs):
    tb = Toolbox()
    desc = tb.list_desktops()
    assert desc.ok and "desktops" in desc.text, desc.text
    lay_before = plat.make_desktop_controller().layout()
    assert lay_before.count >= 2 and lay_before.index == 1
    assert tb.goto_desktop("2").ok
    assert plat.make_desktop_controller().layout().index == 2
    assert tb.goto_desktop("first").ok
    assert not tb.goto_desktop("99").ok
    # move a window to desktop 3 and back
    w, be = xterm(procs, "e2e-desk", "sleep 60")
    focus_and_wait(be, w)
    assert tb.move_to_desktop("3").ok
    assert plat.make_desktop_controller().layout().index == 3
    assert be.desktop_of(w) == 2
    assert tb.goto_desktop("1").ok
    assert not any(x.handle == w.handle for x in be.windows({"xterm"}, None))  # it is on another desktop now
    # adding a desktop
    n = plat.make_desktop_controller().layout().count
    assert tb.add_desktop().ok
    assert plat.make_desktop_controller().layout().count == n + 1


def test_screenshot_is_a_real_png():
    got = capture_window_png(0)
    assert got is not None
    data, size = got
    assert data[:8] == b"\x89PNG\r\n\x1a\n" and png_size(data) == size == (1280, 800), size


def jarvis(*args, timeout=60):
    return subprocess.run([sys.executable, "-c", "import sys; from jarvis.cli import main; sys.exit(main())", *args],
                          capture_output=True, text=True, timeout=timeout, cwd="/", check=False,
                          env={**os.environ, "PYTHONPATH": str(ROOT / "src")})


def test_cli_dry_run_routes_to_the_linux_tool():
    cp = jarvis("--dry-run", "--offline", "open xterm")
    print(cp.stdout, cp.stderr)
    assert cp.returncode == 0 and "dry-run" in cp.stdout.lower()
    cp = jarvis("--dry-run", "--offline", "open github")
    assert cp.returncode == 0 and "xdg-open" in cp.stdout


def test_cli_real_run_opens_a_window_and_lists_it(procs):
    be = LinuxWindows()
    before = {w.handle for w in be.windows({"xterm"}, None)}
    cp = jarvis("--offline", "open xterm")
    print(cp.stdout, cp.stderr)
    assert cp.returncode == 0, cp.stdout + cp.stderr
    new = wait(lambda: [w for w in be.windows({"xterm"}, None) if w.handle not in before])
    assert new
    cp = jarvis("--offline", "list terminals")
    print(cp.stdout)
    assert cp.returncode == 0 and "XTerm" in cp.stdout or "xterm" in cp.stdout.lower()
    subprocess.run(["wmctrl", "-i", "-c", f"0x{new[0].handle:08x}"], check=False)
