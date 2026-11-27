from jarvis.linux.windows import LinuxWindows, app_id, front_app
from jarvis.windows import Rect

WMCTRL = (
    "0x04200003  0 1234 10 20 800 600 xterm.XTerm  host build; rm -rf /\n"
    "0x04200004  0 1235 900 20 800 600 gnome-terminal-server.Gnome-terminal  host -rf \"quoted\" 'single' $(id)\n"
    "0x04200005  1 1236 0 0 500 400 Navigator.firefox  host other desktop\n"
    "0x04200006 -1 1237 0 0 1920 30 xfce4-panel.Xfce4-panel  host panel\n"
    "garbage line that is not a window\n"
    "0x04200007  0 1238 5 5 10 10 tiny.Tiny  host too small\n"
)
DESK = ("0  * DG: 1920x1080  VP: 0,0  WA: 0,0 1920x1050  one\n"
        "1  - DG: 1920x1080  VP: N/A  WA: 0,0 1920x1050  two\n")


def be(fake_run, active="69206019"):  # 0x04200003
    return LinuxWindows(fake_run({
        ("wmctrl", "-lGpx"): WMCTRL, ("wmctrl", "-d"): DESK, ("xdotool", "getactivewindow"): active + "\n",
        ("xrandr", "--listmonitors"): "Monitors: 1\n 0: +*Virt-1 1920/500x1080/280+0+0  Virt-1\n"}))


def test_app_id():
    assert app_id("xterm.XTerm") == ("XTerm", "xterm")
    assert app_id("weird name.Cls") == ("Cls", "cls")


def test_list_current_desktop_only_and_skips_panels(fake_run):
    ws = be(fake_run).windows({"xterm", "gnome-terminal", "firefox"}, None)
    # firefox is on desktop 2; the panel and the tiny window are skipped
    assert [w.bundle for w in ws] == ["xterm", "gnome-terminal"]
    assert ws[0].focused and not ws[1].focused
    assert ws[0].rect == Rect(10, 20, 800, 600) and ws[0].handle == 0x04200003


def test_hostile_titles_are_data_never_argv(fake_run):
    f = fake_run({("wmctrl", "-lGpx"): WMCTRL, ("wmctrl", "-d"): DESK, ("xdotool", "getactivewindow"): "69206019"})
    b = LinuxWindows(f)
    ws = b.windows({"xterm", "gnome-terminal"}, None)
    assert "rm -rf" in ws[0].title and '"quoted"' in ws[1].title and "$(id)" in ws[1].title
    b.focus(ws[1])
    b.move(ws[1], Rect(1, 2, 3, 4))
    b.close(ws[1])
    b.minimize(ws[1])
    for argv in f.argvs:
        assert not any("rm -rf" in a or "quoted" in a or "$(id)" in a for a in argv), argv


def test_exact_argv_for_actions(fake_run):
    f = fake_run()
    b = LinuxWindows(f)
    from jarvis.windows import Win

    w = Win("XTerm", "xterm", "t", Rect(0, 0, 10, 10), handle=0x4200003)
    assert b.focus(w) and b.move(w, Rect(5, 6, 700, 500)) and b.close(w) and b.minimize(w)
    assert f.argvs == [
        ["wmctrl", "-i", "-a", "0x04200003"],
        ["wmctrl", "-i", "-r", "0x04200003", "-b", "remove,maximized_vert,maximized_horz"],
        ["wmctrl", "-i", "-r", "0x04200003", "-e", "0,5,6,700,500"],
        ["wmctrl", "-i", "-c", "0x04200003"],
        ["xdotool", "windowminimize", "69206019"],
    ]


def test_bad_handle_never_runs(fake_run):
    from jarvis.windows import Win

    f = fake_run()
    b = LinuxWindows(f)
    for h in (None, "0x1; reboot", -5, 0):
        w = Win("a", "a", "t", Rect(0, 0, 1, 1), handle=h)
        assert not (b.focus(w) or b.move(w, Rect(0, 0, 1, 1)) or b.close(w))
    assert f.calls == []


def test_elsewhere_and_current_desktop(fake_run):
    b = be(fake_run)
    assert b.current_desktop() == 0
    assert [(d, w.bundle) for d, w in b.elsewhere(None, None)] == [(1, "firefox")]


def test_front_bundle_and_unknown_active_fails_closed(fake_run):
    assert be(fake_run).front_bundle() == "xterm"
    f = fake_run({("wmctrl", "-lGpx"): WMCTRL, ("xdotool", "getactivewindow"): (1, "", "no active")})
    assert front_app(f) is None


def test_screens_clip_to_work_area(fake_run):
    assert be(fake_run).screens() == [Rect(0, 0, 1920, 1050)]


def test_missing_wmctrl_is_untrusted(fake_run):
    f = fake_run({("wmctrl",): (127, "", "not installed")})
    b = LinuxWindows(f)
    assert not b.trusted() and b.windows(None, None) == []


def test_wayland_front_app_uses_atspi_not_stale_x(fake_run, monkeypatch):
    import jarvis.linux.atspi as atspi
    from jarvis import platform as plat

    monkeypatch.setenv("JARVIS_PLATFORM", "wayland")
    f = fake_run({("xdotool", "getactivewindow"): "69206019", ("wmctrl", "-lGpx"): WMCTRL})
    monkeypatch.setattr(atspi, "active_app", lambda A=None: ("Files", "org.gnome.nautilus", 77))
    assert front_app(f, plat.current()) == ("Files", "org.gnome.nautilus", 77)
    assert f.calls == []  # the possibly stale XWayland answer was never consulted
    monkeypatch.setattr(atspi, "active_app", lambda A=None: None)
    assert front_app(f, plat.current()) is None
