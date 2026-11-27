from jarvis.linux.desktops import LinuxDesktopBackend, LinuxDesktops
from jarvis.windows import Rect, Win


class Fake:
    """A tiny EWMH window manager: n desktops, a current one, windows with a desktop each."""

    def __init__(self, n=3, cur=0, refuse_add=False, refuse_switch=False):
        self.n, self.cur, self.refuse_add, self.refuse_switch = n, cur, refuse_add, refuse_switch
        self.windows = {0x100: 0, 0x200: 0}
        self.calls: list[list[str]] = []

    def __call__(self, argv, input=None, timeout=5.0):
        import subprocess

        self.calls.append(list(argv))
        ok = lambda out="": subprocess.CompletedProcess(argv, 0, out, "")  # noqa: E731
        bad = subprocess.CompletedProcess(argv, 1, "", "refused")
        if argv[:2] == ["wmctrl", "-d"]:
            return ok("".join(f"{i}  {'*' if i == self.cur else '-'} DG: 1x1  VP: 0,0  WA: 0,0 1x1  d{i}\n"
                              for i in range(self.n)))
        if argv[:2] == ["wmctrl", "-s"]:
            if self.refuse_switch:
                return ok()  # accepted but nothing changes: the layout check must catch it
            self.cur = int(argv[2])
            return ok()
        if argv[:2] == ["wmctrl", "-n"]:
            if self.refuse_add:
                return bad
            self.n = int(argv[2])
            return ok()
        if argv[:3] == ["wmctrl", "-i", "-r"] and argv[4] == "-t":
            self.windows[int(argv[3], 16)] = int(argv[5])
            return ok()
        if argv[:2] == ["wmctrl", "-lGpx"]:
            return ok("".join(f"0x{w:08x}  {d} 9 0 0 300 300 xterm.XTerm  h t{w}\n" for w, d in self.windows.items()))
        if argv[:2] == ["xdotool", "getactivewindow"]:
            return ok("256\n")
        return ok()


def ctl(**kw):
    fk = Fake(**kw)
    return LinuxDesktops(run=fk, sleep=lambda s: None), fk


def test_layout_and_describe():
    c, _ = ctl()
    lay = c.layout()
    assert lay.count == 3 and lay.index == 1
    assert c.describe().text == "3 desktops; you are on desktop 1"


def test_goto_numbers_and_relative():
    c, fk = ctl()
    assert c.goto("2").ok and fk.cur == 1
    assert c.goto("next").ok and fk.cur == 2
    assert not c.goto("next").ok  # last desktop
    assert c.goto("first").ok and fk.cur == 0
    assert ["wmctrl", "-s", "1"] in fk.calls


def test_goto_out_of_range_and_garbage():
    c, fk = ctl()
    assert not c.goto("9").ok
    assert not c.goto("2; reboot").ok
    assert not any(a[:2] == ["wmctrl", "-s"] for a in fk.calls)


def test_a_wm_that_ignores_the_switch_is_reported_not_assumed():
    c, _ = ctl(refuse_switch=True)
    r = c.goto("3")
    assert not r.ok and "did not change" in r.text


def test_add_and_refusal():
    c, fk = ctl()
    assert c.add().ok and fk.n == 4
    c2, _ = ctl(refuse_add=True)
    assert not c2.add().ok


def test_move_window_follows_and_verifies():
    c, fk = ctl()
    w = Win("XTerm", "xterm", "t", Rect(0, 0, 1, 1), handle=0x100)
    r = c.move_window(w, 3)
    assert r.ok and fk.windows[0x100] == 2 and fk.cur == 2
    assert ["wmctrl", "-i", "-r", "0x00000100", "-t", "2"] in fk.calls


def test_move_window_bad_handle_and_range():
    c, fk = ctl()
    assert not c.move_window(Win("a", "a", "t", Rect(0, 0, 1, 1), handle="0x1;x"), 2).ok
    assert not c.move_window(Win("a", "a", "t", Rect(0, 0, 1, 1), handle=0x100), 9).ok
    assert fk.windows[0x100] == 0


def test_spread_puts_each_window_on_its_own_desktop():
    c, fk = ctl(n=1)
    wins = [Win("XTerm", "xterm", f"t{i}", Rect(0, 0, 1, 1), handle=h) for i, h in enumerate((0x100, 0x200))]
    r = c.spread(wins)
    assert r.ok, r.text
    assert fk.n == 2 and fk.windows[0x200] == 1 and fk.cur == 0  # ends where it started


def test_elsewhere_and_no_wm():
    c, fk = ctl()
    fk.windows[0x300] = 2
    got = c.elsewhere({"xterm"}, None)
    assert [(n, w.handle) for n, w in got] == [(3, 0x300)]

    import subprocess

    dead = LinuxDesktops(run=lambda a, input=None, timeout=5: subprocess.CompletedProcess(a, 127, "", ""),
                         sleep=lambda s: None)
    assert dead.layout() is None and "cannot read the desktops" in dead.describe().text
    assert "this computer" in dead.describe().text


def test_backend_step_clamps():
    fk = Fake(n=2, cur=1)
    be = LinuxDesktopBackend(fk)
    assert not be.step(1) and be.step(-1)
