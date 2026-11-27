"""REAL AT-SPI end-to-end: a GTK3 program on Xvfb + openbox + the accessibility bus. Click by label through the real
ScreenController and the real AtspiScreen, with the confirmation code, trust prompt and password refusal intact."""

from __future__ import annotations

import contextlib
import os
import subprocess
import sys
import time
from pathlib import Path

import pytest
from linux_helpers import requires_x

import jarvis.linux.atspi as at
from jarvis import platform as plat
from jarvis.linux.typer import LinuxTyper
from jarvis.linux.windows import LinuxWindows
from jarvis.screen.controller import ScreenController
from jarvis.screen.trust import TrustStore
from jarvis.tools import Toolbox

pytestmark = [requires_x, pytest.mark.linux_e2e]
APP = Path(__file__).with_name("gtk_app.py")


def wait(pred, timeout=10.0, step=0.1):
    end = time.monotonic() + timeout
    while time.monotonic() < end:
        got = pred()
        if got:
            return got
        time.sleep(step)
    return pred()


@pytest.fixture(autouse=True)
def real_session(monkeypatch):
    for k in ("JARVIS_PLATFORM", "WAYLAND_DISPLAY", "XDG_SESSION_TYPE"):
        monkeypatch.delenv(k, raising=False)


@pytest.fixture
def gtk(tmp_path, request):
    yield from _gtk(tmp_path, ())


@pytest.fixture
def gtk_nopw(tmp_path):
    yield from _gtk(tmp_path, ("nopw",))


def _gtk(tmp_path, extra):
    state = tmp_path / "state.log"
    p = subprocess.Popen([sys.executable, str(APP), str(state), *extra], stdout=subprocess.DEVNULL,
                         stderr=subprocess.PIPE)
    assert wait(lambda: state.exists() and "ready" in state.read_text()), "GTK program did not start"
    # the window must be the active one (openbox focuses a new window) and visible on the accessibility bus
    be = LinuxWindows()
    w = wait(lambda: next((x for x in be.windows(None, None) if "Jarvis test" in x.title), None))
    assert w is not None
    be.focus(w)
    assert wait(lambda: at.active_app() is not None and at.active_app()[0] == "jarvis-test-app"), at.active_app()

    class H:
        path = state

        def log(self):
            return state.read_text().splitlines() if state.exists() else []

        def cmd(self, c):
            Path(str(state) + ".cmd").write_text(c)
            wait(lambda: not Path(str(state) + ".cmd").exists())
            time.sleep(0.4)

    yield H()
    with contextlib.suppress(Exception):
        p.terminate()
        p.wait(timeout=3)


def controller(tmp_path, trusted=True):
    ts = TrustStore(tmp_path / "trust")
    if trusted:
        ts.add("jarvis-test-app", "jarvis-test-app")
    return ScreenController(at.AtspiScreen(), None, trust=ts)


def test_real_atspi_is_available():
    ok, why = at.availability()
    assert ok, why
    assert plat.make_screen_backend().__class__.__name__ == "AtspiScreen"


def test_snapshot_sees_the_real_controls(gtk, tmp_path):
    snap = at.AtspiScreen().snapshot()
    assert snap is not None and snap.app == "jarvis-test-app" and snap.window == "Jarvis test window"
    labels = {(e.role, e.label) for e in snap.elements}
    assert ("Button", "Open") in labels and ("Button", "Delete account") in labels, labels
    assert snap.has_password_field
    assert any(e.subrole == "SecureTextField" for e in snap.elements)


def test_click_by_label_presses_the_real_button(gtk_nopw, tmp_path):
    tb = Toolbox(screen=controller(tmp_path))
    r = tb.click("open")
    assert r.ok, r.text
    assert wait(lambda: "clicked:Open" in gtk_nopw.log()), gtk_nopw.log()


def test_a_window_with_a_password_field_confirms_every_click(gtk, tmp_path):
    """Same safety rule as macOS: even 'Open' needs the spoken code when the window holds a password field."""
    tb = Toolbox(screen=controller(tmp_path))
    r = tb.click("open")
    assert not r.ok and "password field" in r.text and "confirm" in r.text
    time.sleep(0.5)
    assert "clicked:Open" not in gtk.log()
    code = next(ch for ch in r.text if ch.isdigit())
    ok = tb.answer_pending(f"confirm {code}")
    assert ok is not None and ok.ok, ok.text if ok else None
    assert wait(lambda: "clicked:Open" in gtk.log()), gtk.log()


def test_risky_button_needs_the_code_and_a_wrong_code_does_nothing(gtk, tmp_path):
    tb = Toolbox(screen=controller(tmp_path))
    r = tb.click("delete account")
    assert not r.ok and "confirm" in r.text.lower()
    time.sleep(0.5)
    assert "clicked:Delete account" not in gtk.log()
    code = next(ch for ch in r.text if ch.isdigit())
    bad = tb.answer_pending(f"confirm {(int(code) % 9) + 1}")
    assert bad is not None and not bad.ok
    time.sleep(0.5)
    assert "clicked:Delete account" not in gtk.log()
    r2 = tb.click("delete account")
    code2 = next(ch for ch in r2.text if ch.isdigit())
    ok = tb.answer_pending(f"confirm {code2}")
    assert ok is not None and ok.ok, ok.text if ok else None
    assert wait(lambda: "clicked:Delete account" in gtk.log()), gtk.log()


def test_untrusted_app_is_asked_before_anything_is_read(gtk_nopw, tmp_path):
    gtk = gtk_nopw
    tb = Toolbox(screen=controller(tmp_path, trusted=False))
    r = tb.click("open")
    assert not r.ok and "allowed to click" in r.text
    time.sleep(0.5)
    assert "clicked:Open" not in gtk.log()


def test_typing_is_guarded_by_the_password_field(gtk, tmp_path):
    typer = LinuxTyper()
    gtk.cmd("focus-name")
    assert wait(lambda: at.focus_state() == ("normal", "")), at.focus_state()
    assert typer.ready() is None
    typer.type_text("hello")
    assert wait(lambda: "text:hello" in gtk.log()), gtk.log()
    gtk.cmd("focus-password")
    assert wait(lambda: at.focus_state()[0] == "password"), at.focus_state()
    why = typer.ready()
    assert why and "password field" in why
    assert at.focused_role() == "AXTextField/AXSecureTextField"
    # the Toolbox's own secure-input question agrees
    from jarvis.typers import secure_input_on

    assert secure_input_on() is True
    assert "password-changed" not in gtk.log()  # nothing was typed into the secret field


def test_keys_are_refused_in_the_password_field(gtk, tmp_path):
    gtk.cmd("focus-password")
    assert wait(lambda: at.focus_state()[0] == "password")
    sent = []
    tb = Toolbox(screen=controller(tmp_path), key_sender=sent.append)
    r = tb.press_keys("cmd+a")
    assert not r.ok and sent == [], r.text


def test_without_the_bus_everything_fails_closed(gtk_nopw, monkeypatch, tmp_path):
    gtk = gtk_nopw
    """Same machine, but AT-SPI is made unreachable: click says so, typing is refused outside terminals."""
    monkeypatch.setattr(at, "_A", None)
    monkeypatch.setattr(at, "_A_ERR", "simulated: bus unreachable")
    assert at.focus_state()[0] == "unknown"
    why = LinuxTyper().ready()
    assert why and "can't check" in why
    r = Toolbox().click("open")
    assert not r.ok and "not available on this session" in r.text
    time.sleep(0.3)
    assert "clicked:Open" not in gtk.log()
    assert os.environ.get("DISPLAY")
