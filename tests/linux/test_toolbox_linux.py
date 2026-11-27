"""The Toolbox on Linux: same gates, Linux backends. A fake AT-SPI tree stands in for a real desktop."""

import pytest
from fake_atspi import FakeA, FakeAcc, app_with_window, button

import jarvis.linux.atspi as at
from jarvis.screen.controller import ScreenController
from jarvis.screen.trust import TrustStore
from jarvis.tools import Toolbox


def screen_for(children, name="Notes App", trust=True, tmp=None):
    app, win = app_with_window(name, children)
    A = FakeA([app])
    ts = TrustStore(tmp / "trust")
    if trust:
        ts.add(name, at.ident(name))
    return ScreenController(at.AtspiScreen(A), None, trust=ts, highlight=None), A


def test_click_a_plain_button_presses_its_action(tmp_path, runner):
    save = button("Open", actions=["click"])
    sc, _ = screen_for([save], tmp=tmp_path)
    tb = Toolbox(runner=runner, screen=sc)
    r = tb.click("open")
    assert r.ok and save.done == [0], r.text


def test_risky_control_needs_the_confirmation_code(tmp_path, runner):
    delete = button("Delete account", actions=["click"])
    sc, _ = screen_for([delete], tmp=tmp_path)
    tb = Toolbox(runner=runner, screen=sc)
    r = tb.click("delete account")
    assert not r.ok and delete.done == [] and "confirm" in r.text.lower()
    code = next(ch for ch in r.text if ch.isdigit())
    wrong = tb.answer_pending("confirm 7" if code != "7" else "confirm 8")
    assert delete.done == [] and wrong is not None and not wrong.ok  # a wrong code cancels the question
    r2 = tb.click("delete account")  # asked again, with a fresh code
    code2 = next(ch for ch in r2.text if ch.isdigit())
    ok = tb.answer_pending(f"confirm {code2}")
    assert ok is not None and ok.ok and delete.done == [0]


def test_untrusted_app_is_asked_first_and_not_read(tmp_path, runner):
    b = button("Open")
    sc, _ = screen_for([b], trust=False, tmp=tmp_path)
    r = Toolbox(runner=runner, screen=sc).click("open")
    assert not r.ok and "allowed to click" in r.text and b.done == []


@pytest.mark.parametrize("app", ["gnome-terminal-server", "keepassxc", "xterm", "gnome-control-center", "pinentry"])
def test_denied_apps_are_refused_even_if_trusted(tmp_path, runner, app):
    b = button("Open")
    sc, _ = screen_for([b], name=app, tmp=tmp_path)
    r = Toolbox(runner=runner, screen=sc).click("open")
    assert not r.ok and b.done == []


def test_password_window_is_never_sent_to_the_model_and_field_is_not_clickable(tmp_path, runner):
    pw = FakeAcc("password-text", "Password", states=("SHOWING", "ENABLED", "EDITABLE"))
    sc, _ = screen_for([button("Open"), pw], tmp=tmp_path)
    r = Toolbox(runner=runner, screen=sc).click("password")
    assert not r.ok and pw.states.isdisjoint({"FOCUSED"})


def test_screen_without_atspi_says_not_available_and_never_clicks(runner, monkeypatch):
    monkeypatch.setattr(at, "availability", lambda A=None: (False, "no bus"))
    tb = Toolbox(runner=runner)
    r = tb.click("save")
    assert not r.ok and "not available on this session" in r.text
    assert tb.read_screen().ok is False
    assert not tb.press_keys("cmd+s").ok  # key presses go through the same switched-off gate
    assert runner.calls == []


def test_press_keys_refuses_in_a_password_field_and_in_terminals(monkeypatch, runner):
    sent = []
    tb = Toolbox(runner=runner, key_sender=sent.append, front_app=lambda: ("Firefox", "firefox"),
                 trusted=lambda: True, secure=lambda: True, screen=ScreenController(FakeAtspiNoop(), None))
    r = tb.press_keys("cmd+s")
    assert not r.ok and "password" in r.text and sent == []
    tb2 = Toolbox(runner=runner, key_sender=sent.append, front_app=lambda: ("XTerm", "xterm"),
                  trusted=lambda: True, secure=lambda: False, screen=ScreenController(FakeAtspiNoop(), None))
    assert not tb2.press_keys("cmd+s").ok and sent == []


class FakeAtspiNoop:
    def frontmost(self):
        return None

    def snapshot(self):
        return None


def test_messages_are_platform_neutral(runner, fake_run):
    from jarvis.linux.windows import LinuxWindows

    dead = LinuxWindows(fake_run({("wmctrl",): (127, "", "")}))
    r = Toolbox(runner=runner, windows=dead)._win_set("terminals")
    assert not r.ok and "Mac" not in r.text and "Accessibility" not in r.text and "xdotool" in r.text


def test_macos_only_tools_say_not_available(runner):
    tb = Toolbox(runner=runner)
    for name, args in (("list_tabs", {}), ("terminal_sessions", {}), ("chrome_tab", {"action": "new"})):
        r = tb.tools[name].fn(**args)
        assert not r.ok and "not available on Linux" in r.text
    assert runner.calls == []


def test_dry_run_path_needs_no_desktop(runner):
    tb = Toolbox(runner=runner, dry_run=True)
    assert tb.open_url("https://example.com/").text.startswith("[dry-run] xdg-open")
    assert tb.open_app("Firefox").ok and tb.goto_desktop("2").ok and tb.list_windows("terminals").ok
    assert runner.calls == []


def _xterm_toolbox(runner, sent):
    return Toolbox(runner=runner, key_sender=sent.append, front_app=lambda: ("XTerm", "xterm"),
                   trusted=lambda: True, secure=lambda: False, screen=ScreenController(FakeAtspiNoop(), None))


def test_a_key_refused_in_a_linux_terminal_does_not_name_macos_terminals(runner):
    sent = []
    r = _xterm_toolbox(runner, sent).press_keys("cmd+s")
    assert not r.ok and sent == []
    assert "iTerm2" not in r.text and "Terminal and" not in r.text and "XTerm" in r.text
    assert "iTerm2" not in r.spoken


def test_a_key_the_policy_refuses_gets_the_policy_reason_in_a_linux_terminal(runner):
    sent = []
    r = _xterm_toolbox(runner, sent).press_keys("alt+f4")
    assert not r.ok and sent == []
    assert "closes the window or quits the app" in r.text and "iTerm2" not in r.text
