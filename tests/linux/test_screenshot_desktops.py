"""Which screenshot tool is right depends on the Wayland desktop, not only on which tools are installed.
GNOME and KDE do not implement the wlroots screencopy protocol that grim needs, and scrot/import on a Wayland session
only see the X root window (black on GNOME), so they must never stand in for a Wayland capture."""
from jarvis import platform as plat
from jarvis.linux import capture

PATH = "shot.png"


def sess(kind="wayland", desktop=""):
    return plat.Session(kind, ":0", "wayland-0" if kind == "wayland" else "", kind, desktop)


def have(*tools):
    return lambda n: "/usr/bin/" + n if n in tools else None


def test_detect_reads_the_desktop_name():
    s = plat.detect({"XDG_SESSION_TYPE": "wayland", "WAYLAND_DISPLAY": "wayland-0", "DISPLAY": ":0",
                     "XDG_CURRENT_DESKTOP": "ubuntu:GNOME"}, "linux")
    assert s.desktop == "ubuntu:gnome"


def test_gnome_wayland_uses_the_portal_never_grim_or_scrot():
    argv = capture.capture_argv(sess(desktop="ubuntu:gnome"), PATH, have("grim", "scrot", "gdbus"))
    assert argv[0] == plat.PORTAL_PYTHON and argv[1].endswith("portal_shot.py") and argv[2] == PATH


def test_gnome_wayland_without_gdbus_has_no_tool():
    assert capture.capture_argv(sess(desktop="gnome"), PATH, have("grim", "scrot", "import")) is None


def test_kde_wayland_uses_spectacle():
    argv = capture.capture_argv(sess(desktop="kde"), PATH, have("grim", "spectacle"))
    assert argv[0] == "spectacle" and PATH in argv


def test_wlroots_or_unknown_wayland_still_uses_grim():
    for d in ("sway", "hyprland", ""):
        assert capture.capture_argv(sess(desktop=d), PATH, have("grim", "scrot"))[0] == "grim"


def test_wayland_never_falls_back_to_x_root_capture():
    assert capture.capture_argv(sess(desktop="sway"), PATH, have("scrot", "import")) is None


def test_x11_unchanged():
    assert capture.capture_argv(sess("x11"), PATH, have("scrot"))[0] == "scrot"
    assert capture.capture_argv(sess("x11"), PATH, have("import"))[0] == "import"


class P:
    def atspi(self):
        return (True, "")

    def ydotool_ready(self):
        return (True, "")

    def x_reachable(self):
        return True


def caps(s, tools):
    return {c.feature: c for c in plat.capabilities(s, which=have(*tools), probes=P())}


def test_doctor_on_gnome_does_not_claim_grim_works():
    c = caps(sess(desktop="ubuntu:gnome"), {"grim", "scrot", "gio", "xdg-open", "wmctrl", "xdotool", "ydotool"})
    shot = c["screenshots (--vision)"]
    assert shot.status == "unavailable"
    assert "xdg-desktop-portal-gnome" in shot.hint and "grim" in shot.detail.lower()


def test_doctor_on_gnome_with_the_portal_stack_is_ok():
    c = caps(sess(desktop="ubuntu:gnome"), {"gdbus", "gio", "xdg-open"})
    assert c["screenshots (--vision)"].status == "ok" and "portal" in c["screenshots (--vision)"].detail
