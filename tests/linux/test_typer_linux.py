import pytest

from jarvis.linux.typer import (
    LinuxTyper,
    TypingUnavailable,
    send_chord,
    xdotool_chord,
    ydotool_chord,
)
from jarvis.screen import keys


def typer(fake_run, front=("XTerm", "xterm", 1), focus=("normal", ""), session=None, **kw):
    f = fake_run(kw.get("script"))
    t = LinuxTyper(run=f, session=session, front=lambda: front, focus=lambda: focus, sleep=lambda s: None)
    return t, f


# --- injection: text is data ---
HOSTILE = ["-rf /", "--version", "$(reboot)", "`id`", "a'b\"c", "; rm -rf ~ #", "-", "\\x41", "tab\there"]


@pytest.mark.parametrize("text", HOSTILE)
def test_xdotool_text_is_after_double_dash_as_one_argv_item(fake_run, text):
    t, f = typer(fake_run)
    t.type_text(text)
    assert f.argvs == [["xdotool", "type", "--clearmodifiers", "--delay", "6", "--", text]]


@pytest.mark.session("wayland")
@pytest.mark.parametrize("text", [h for h in HOSTILE])
def test_ydotool_text_goes_on_stdin_not_argv(fake_run, text, monkeypatch):
    t, f = typer(fake_run, front=("Editor", "gedit", 1))
    t.type_text(text)
    argv, stdin = f.calls[0]
    assert argv == ["ydotool", "type", "--key-delay", "6", "--file", "-"] and stdin == text


@pytest.mark.session("wayland")
def test_ydotool_refuses_non_ascii_and_types_nothing(fake_run):
    t, f = typer(fake_run)
    with pytest.raises(TypingUnavailable):
        t.type_text("café")
    assert f.calls == []


def test_xdotool_types_unicode(fake_run):
    t, f = typer(fake_run)
    t.type_text("café \U0001f600")
    assert f.argvs[0][-1] == "café \U0001f600"


def test_newline_becomes_a_guarded_return_not_a_raw_newline(fake_run):
    t, f = typer(fake_run, front=("XTerm", "xterm", 1))
    t.type_text("ls\nwhoami")
    assert [a[-1] for a in f.argvs] == ["ls", " ", "whoami"]  # in a terminal Return is a space: nothing runs
    assert not any("\n" in a for argv in f.argvs for a in argv)


def test_return_is_real_only_in_a_safe_editor(fake_run):
    t, f = typer(fake_run, front=("Text Editor", "gedit", 1))
    t.press("return")
    assert f.argvs == [["xdotool", "key", "--clearmodifiers", "--", "Return"]]


def test_return_in_chat_app_is_shift_return(fake_run):
    t, f = typer(fake_run, front=("Slack", "slack", 1))
    t.press("return")
    assert f.argvs == [["xdotool", "key", "--clearmodifiers", "--", "shift+Return"]]


@pytest.mark.parametrize("app", ["firefox", "unknown-app", "xterm", "code", ""])
def test_return_elsewhere_is_a_space(fake_run, app):
    t, f = typer(fake_run, front=("X", app, 1))
    t.press("return")
    assert f.argvs[0][-1] == " " and f.argvs[0][1] == "type"


def test_press_rejects_unknown_keys(fake_run):
    t, f = typer(fake_run)
    with pytest.raises(ValueError):
        t.press("ctrl+alt+delete")
    assert f.calls == []


def test_backspace(fake_run):
    t, f = typer(fake_run)
    t.backspace(3)
    assert f.argvs == [["xdotool", "key", "--clearmodifiers", "--", "BackSpace"]] * 3


# --- the gates (fail closed) ---
def test_ready_ok_in_terminal_even_without_atspi(fake_run):
    t, _ = typer(fake_run, front=("XTerm", "xterm", 1), focus=("unknown", "no bus"))
    assert t.ready() is None


def test_password_field_refuses(fake_run):
    t, _ = typer(fake_run, front=("Firefox", "firefox", 1), focus=("password", ""))
    assert "password field" in t.ready()


def test_atspi_unavailable_refuses_outside_terminals(fake_run):
    t, _ = typer(fake_run, front=("Firefox", "firefox", 1), focus=("unknown", "gi missing"))
    r = t.ready()
    assert r and "can't check" in r and "at-spi2-core" in r


def test_no_focus_visible_refuses_outside_terminals(fake_run):
    t, _ = typer(fake_run, front=("Qt App", "qtapp", 1), focus=("none", "x"))
    assert "can't see which field" in t.ready()


def test_unknown_front_app_refuses(fake_run):
    t, _ = typer(fake_run, front=None)
    assert "can't tell which app" in t.ready()


@pytest.mark.parametrize("app", ["gnome-screensaver", "i3lock", "swaylock", "pinentry-gtk-2",
                                 "polkit-gnome-authentication-agent-1", "gdm-password"])
def test_lock_screens_and_auth_prompts_refuse(fake_run, app):
    t, _ = typer(fake_run, front=("x", app, 1), focus=("normal", ""))
    assert "locked" in t.ready() or "sign-in" in t.ready()


def test_normal_field_in_normal_app_is_ok(fake_run):
    t, _ = typer(fake_run, front=("Firefox", "firefox", 1), focus=("normal", ""))
    assert t.ready() is None


def test_missing_xdotool_is_reported_with_install_hint(fake_run):
    t, _ = typer(fake_run, script={("xdotool", "version"): (127, "", "")})
    assert "xdotool" in t.ready()


def test_no_display_is_reported(fake_run, monkeypatch):
    monkeypatch.delenv("DISPLAY")
    t, _ = typer(fake_run)
    assert "DISPLAY" in t.ready()


@pytest.mark.session("wayland")
def test_wayland_without_daemon_is_not_ready(fake_run, monkeypatch, tmp_path):
    monkeypatch.setenv("YDOTOOL_SOCKET", str(tmp_path / "nothing"))
    monkeypatch.setattr("shutil.which", lambda n: "/usr/bin/ydotool")
    t, _ = typer(fake_run)
    assert "ydotool" in t.ready() and "ydotoold" in t.ready()


# --- chords ---
def test_chord_translation_cmd_is_ctrl():
    c = keys.parse_chord("cmd+shift+t")
    assert xdotool_chord(c) == "ctrl+shift+t"
    assert xdotool_chord(keys.parse_chord("opt+left")) == "alt+Left"
    assert xdotool_chord(keys.parse_chord("cmd+ctrl+c")) == "ctrl+c"  # no duplicate modifiers
    assert xdotool_chord(keys.parse_chord("f5")) == "F5"
    assert xdotool_chord(keys.parse_chord("escape")) == "Escape"


def test_ydotool_codes_press_and_release_in_order():
    assert ydotool_chord(keys.parse_chord("cmd+s")) == ["29:1", "31:1", "31:0", "29:0"]
    assert ydotool_chord(keys.parse_chord("cmd+shift+t")) == ["29:1", "42:1", "20:1", "20:0", "42:0", "29:0"]


def test_every_chord_key_has_both_translations():
    for name in keys.KEYCODES:
        c = keys.Chord((), name)
        assert xdotool_chord(c) and ydotool_chord(c)


def test_send_chord_argv_and_failure(fake_run):
    f = fake_run()
    send_chord(keys.parse_chord("cmd+s"), run=f)
    assert f.argvs == [["xdotool", "key", "--clearmodifiers", "--", "ctrl+s"]]
    with pytest.raises(OSError):
        send_chord(keys.parse_chord("cmd+s"), run=fake_run({("xdotool",): (1, "", "x")}))


def test_focused_role_strings_match_the_dictation_guard(monkeypatch):
    import jarvis.linux.atspi as at
    from jarvis.dictation import is_secure_role

    assert is_secure_role(at.ax_role_of("password-text"))
    assert at.ax_role_of("push-button") == "AXButton" and at.ax_role_of("entry") == "AXTextField"


# --- terminal-named apps: the field check is skipped only for a real terminal (fake AT-SPI) ---
def _atspi_world(monkeypatch, focused_role, app="Some App"):
    from fake_atspi import FakeA, FakeAcc, app_with_window

    import jarvis.linux.atspi as at

    kids = []
    if focused_role:
        kids.append(FakeAcc(focused_role, "f", states=("SHOWING", "ENABLED", "EDITABLE", "FOCUSED")))
    a, win = app_with_window(app, kids)
    monkeypatch.setattr(at, "_load", lambda: FakeA([a]))


def real_focus_typer(fake_run, ident):
    # the real AT-SPI focus reader (no `focus=` stub), so the role of the focused control is what decides
    return LinuxTyper(run=fake_run(None), front=lambda: ("Terminal", ident, 1), sleep=lambda s: None)


def test_terminal_named_app_with_password_field_is_refused(fake_run, monkeypatch):
    _atspi_world(monkeypatch, "password-text")
    assert "password field" in real_focus_typer(fake_run, "xterm").guard_reason()
    assert "password field" in real_focus_typer(fake_run, "kitty").guard_reason()


def test_terminal_named_app_with_a_plain_entry_takes_the_strict_path(fake_run, monkeypatch):
    _atspi_world(monkeypatch, "entry")
    # not a terminal role: not exempt from the field check; a normal field is fine, anything else is refused
    assert real_focus_typer(fake_run, "xterm").guard_reason() is None


def test_real_terminal_role_is_exempt(fake_run, monkeypatch):
    _atspi_world(monkeypatch, "terminal")
    assert real_focus_typer(fake_run, "gnome-terminal-server").guard_reason() is None


def test_terminal_named_app_whose_tree_has_no_focus_still_works(fake_run, monkeypatch):
    _atspi_world(monkeypatch, None)  # xterm and friends publish no accessible tree
    assert real_focus_typer(fake_run, "xterm").guard_reason() is None


def test_terminal_name_with_unreadable_focus_role_is_not_trusted_on_a_password_state(fake_run):
    t, _ = typer(fake_run, front=("x", "xterm", 1), focus=("password", ""))
    assert "password field" in t.guard_reason()


def test_non_allowlisted_terminal_like_names_get_no_exemption(fake_run):
    for ident in ("my-terminal", "terminal", "xterm2", "konsole-evil", "xterm "):
        t, _ = typer(fake_run, front=("x", ident, 1), focus=("unknown", "gi missing"))
        assert t.guard_reason() is not None, ident


def test_allowlisted_name_with_atspi_unavailable_is_still_allowed(fake_run):
    t, _ = typer(fake_run, front=("x", "xterm", 1), focus=("unknown", "gi missing"))
    assert t.guard_reason() is None  # documented limit: no AT-SPI, so the name is all there is
