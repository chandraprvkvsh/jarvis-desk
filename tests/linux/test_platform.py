from jarvis import platform as plat


def det(env, sysp="linux"):
    return plat.detect(env, sysp)


def test_detection_matrix():
    assert det({}, "darwin").kind == "macos"
    assert det({"XDG_SESSION_TYPE": "wayland", "WAYLAND_DISPLAY": "wayland-0", "DISPLAY": ":0"}).kind == "wayland"
    assert det({"XDG_SESSION_TYPE": "x11", "DISPLAY": ":0"}).kind == "x11"
    assert det({"DISPLAY": ":0"}).kind == "x11"
    assert det({"WAYLAND_DISPLAY": "wayland-0"}).kind == "wayland"
    assert det({}).kind == "other"
    assert det({}, "win32").kind == "other"
    assert det({"XDG_SESSION_TYPE": "tty"}).kind == "other"


def test_wayland_with_xwayland_is_flagged():
    s = det({"XDG_SESSION_TYPE": "wayland", "WAYLAND_DISPLAY": "wayland-0", "DISPLAY": ":0"})
    assert s.is_wayland and s.has_xwayland and s.is_linux and not s.is_macos


def test_override_wins():
    assert det({"JARVIS_PLATFORM": "macos", "DISPLAY": ":0"}).kind == "macos"
    assert det({"JARVIS_PLATFORM": "bogus", "DISPLAY": ":0"}).kind == "x11"


def test_where_is_platform_neutral(monkeypatch):
    monkeypatch.setenv("JARVIS_PLATFORM", "macos")
    assert plat.where() == "this Mac"
    monkeypatch.setenv("JARVIS_PLATFORM", "x11")
    assert plat.where() == "this computer" and "Mac" not in plat.label()


class P:
    def __init__(self, atspi=(True, ""), ydo=(True, ""), x=True):
        self._a, self._y, self._x = atspi, ydo, x

    def atspi(self):
        return self._a

    def ydotool_ready(self):
        return self._y

    def x_reachable(self):
        return self._x


def caps(kind, tools, **kw):
    s = plat.Session(kind, ":0", "wayland-0" if kind == "wayland" else "", kind)
    return {c.feature: c for c in plat.capabilities(s, which=lambda n: "/usr/bin/" + n if n in tools else None,
                                                   probes=P(**kw))}


ALL = {"gio", "xdg-open", "wmctrl", "xdotool", "scrot", "grim", "ydotool", "wl-copy", "xclip"}


def test_x11_all_present():
    c = caps("x11", ALL)
    for f in ("open apps", "windows", "desktops", "typing and keys", "screen click (AT-SPI)",
              "password-field guard", "screenshots (--vision)"):
        assert c[f].status == "ok", f
    assert c["highlight overlay"].status == "unavailable"


def test_x11_missing_tools_give_apt_hints():
    c = caps("x11", set())
    assert c["windows"].status == "unavailable" and "apt install wmctrl xdotool" in c["windows"].hint
    assert "xdotool" in c["typing and keys"].hint
    assert "xdg-utils" in c["open urls and folders"].hint
    assert "scrot" in c["screenshots (--vision)"].hint


def test_wayland_limits_are_stated():
    c = caps("wayland", ALL)
    assert c["windows"].status == "degraded" and "XWayland" in c["windows"].detail
    assert c["typing and keys"].status == "ok" and "ydotool" in c["typing and keys"].detail
    assert c["screenshots (--vision)"].detail == "grim"


def test_wayland_without_ydotool_daemon_is_unavailable_not_xdotool():
    c = caps("wayland", ALL, ydo=(False, "ydotoold is not running (no socket at /x)"))
    t = c["typing and keys"]
    assert t.status == "unavailable" and "ydotoold" in t.detail and "uinput" in t.hint


def test_no_atspi_fails_closed_in_the_report():
    c = caps("x11", ALL, atspi=(False, "python3-gi missing"))
    assert c["screen click (AT-SPI)"].status == "unavailable"
    assert "never clicks blindly" in c["screen click (AT-SPI)"].detail
    assert "fail closed" in c["password-field guard"].detail
    assert "python3-gi" in c["password-field guard"].hint


def test_doctor_lines_format():
    s = plat.Session("x11", ":0", "", "x11")
    lines = plat.doctor_lines(s, which=lambda n: None, probes=P(atspi=(False, "no"), x=False))
    assert any(ln.startswith("platform windows: NOT AVAILABLE") for ln in lines)
    assert any(ln.strip().startswith("fix: sudo apt install") for ln in lines)


def test_other_platform_report():
    c = plat.capabilities(plat.Session("other"))
    assert c[0].status == "unavailable"


def test_macos_report_is_trivial():
    assert plat.capabilities(plat.Session("macos"))[0].status == "ok"
