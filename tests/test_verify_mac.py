"""scripts/verify_mac.py with a fake Mac: the safety gates, cleanup on every failure, only its own windows closed, and
a report that holds no text. Nothing here touches the real Mac: no window, no key, no Apple event, no microphone."""

import importlib.util
import json
import re
import stat
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

from jarvis.sessions import Probe, Session

_SPEC = importlib.util.spec_from_file_location("verify_mac", Path(__file__).resolve().parent.parent / "scripts"
                                               / "verify_mac.py")
vm = importlib.util.module_from_spec(_SPEC)
sys.modules["verify_mac"] = vm
_SPEC.loader.exec_module(vm)

T, IT = vm.TERMINAL, vm.ITERM
FOREIGN = {T: 101, IT: 202}  # the user's own windows: must never be closed


class FakeToolbox:
    def __init__(self, mac):
        self.mac = mac

    def _open_terminal_window(self, c):
        self.mac.calls.append("keyboard_new_window")
        self.mac._make(T)
        return None

    def _bring_session(self, s, deadline):
        self.mac.front = (s.bundle, s.window_id)
        return None, None

    def _shell_idle(self, bundle):
        return self.mac.fg.get(self.mac._front_tty()) == "shell"

    def _custom_run(self, c):
        mac = self.mac
        mac.calls.append("custom_run")
        mac.check("custom_run")
        tty = mac._front_tty()
        text = c.value.split(" ", 1)[1]
        mac.screen[tty] = mac.screen.get(tty, "") + f"% {c.value}\n"
        if mac.fg.get(tty) == "shell":
            mac.screen[tty] += text + "\n"
            return SimpleNamespace(ok=True, text="typed the command in the terminal in front and pressed Return")
        return SimpleNamespace(ok=True, text="typed it, but a program runs there, so press Return yourself")


class FakeMac:
    """Windows with tabs and ttys, a front window, foreground kinds per tty, and the safety readings."""

    def __init__(self, locked=False, idle=120.0, iterm=True, fail=None, fail_after=0, exc=RuntimeError):
        self._locked, self._idle, self.iterm = locked, idle, iterm
        self.win = {T: {FOREIGN[T]: {"tabs": ["ttys001"], "sel": 1}},
                    IT: {FOREIGN[IT]: {"tabs": ["ttys002"], "sel": 1}} if iterm else {}}
        self.front = (T, FOREIGN[T])
        self.fg = {"ttys001": "other", "ttys002": "shell"}
        self.screen = {}
        self.closed, self.calls, self.pressed = [], [], []
        self.fail, self.fail_after, self.exc, self._n = fail, fail_after, exc, 0
        self.next_tty = 10
        self.mods = 0
        self.desktops = 3
        self.shots = set()
        self.unlisted = False  # new_window makes the window but its answer cannot be read
        self.mouse = (10.0, 20.0)
        self.on_synthetic = None

    def check(self, name):
        if name == self.fail:
            self._n += 1
            if self._n > self.fail_after:
                raise self.exc(f"injected failure in {name}")

    def _tty(self):
        self.next_tty += 1
        return f"ttys{self.next_tty:03d}"

    def _make(self, bundle):
        wid = max([*self.win[T], *self.win[IT], 300]) + 1
        tty = self._tty()
        self.win[bundle][wid] = {"tabs": [tty], "sel": 1}
        self.fg[tty] = "shell"
        self.front = (bundle, wid)
        return wid, tty

    def _front_tty(self):
        b, w = self.front
        d = self.win[b].get(w)
        return d["tabs"][d["sel"] - 1] if d else None

    # safety readings
    def locked(self):
        return self._locked

    def mouse_pos(self):
        return self.mouse

    def idle_s(self):
        return self._idle

    def held_modifiers(self):
        return self.mods

    def desktop_count(self):
        return self.desktops

    def screenshots(self):
        return set(self.shots)

    def macos(self):
        return "27.2"

    # apps and windows
    def installed(self, bundle):
        return bundle == T or self.iterm

    def running(self, bundle):
        return bool(self.win[bundle]) or bundle == T

    def frontmost(self):
        return self.front[0]

    def window_ids(self, bundle):
        return set(self.win[bundle])

    def front_window(self, bundle):
        return self.front[1] if self.front[0] == bundle else None

    def front_tty(self, bundle):
        return self._front_tty() if self.front[0] == bundle else None

    def sessions(self):
        self.check("sessions")
        out = []
        for b, ws in self.win.items():
            for wid, d in ws.items():
                for i, tty in enumerate(d["tabs"], 1):
                    out.append(Session(vm.APP[b], b, wid, f"{wid}:{tty}", i, tty, kind=self.fg.get(tty, "unknown")))
        return Probe(out, [])

    def window_ttys(self, bundle, wid):
        self.check("sessions")  # the real one asks the session probe
        return list(self.win[bundle].get(wid, {}).get("tabs", []))

    def tabs(self, bundle, wid):
        self.check("tabs")
        d = self.win[bundle][wid]
        return len(d["tabs"]), d["sel"]

    def select_tab(self, bundle, wid, index):
        self.win[bundle][wid]["sel"] = index
        return True

    def close_tab(self, bundle, wid, index):
        self.check("close_tab")
        d = self.win[bundle][wid]
        del d["tabs"][index - 1]
        d["sel"] = min(d["sel"], len(d["tabs"]))
        return True

    def close_window(self, bundle, wid):
        self.closed.append((bundle, wid))
        assert wid != FOREIGN[bundle], "the harness closed a window it did not open"
        del self.win[bundle][wid]
        if self.front == (bundle, wid):
            self.front = (T, FOREIGN[T])

    def new_window(self, bundle):
        self.check("new_window")
        wid, tty = self._make(bundle)
        return None if self.unlisted else (wid, tty)

    def run_in(self, bundle, wid, text):
        self.check("run_in")
        tty = self.win[bundle][wid]["tabs"][self.win[bundle][wid]["sel"] - 1]
        if text == vm.STAND_IN:
            self.fg[tty] = "other"
        if text.startswith("echo ") and self.fg.get(tty) == "shell":
            self.screen[tty] = self.screen.get(tty, "") + f"% {text}\n{text[5:]}\n"
        m = re.search(r"HOME=(\S+) ", text)
        if m and "notify-hook claude" in text:
            p = Path(m.group(1).strip("'")) / ".local" / "state" / "jarvis" / "alerts.jsonl"
            p.parent.mkdir(parents=True)
            p.write_text(json.dumps({"v": 1, "src": "claude", "kind": "permission", "tty": tty, "proj": None,
                                     "ts": 1.0}) + "\n")

    def contents(self, bundle, wid):
        return self.screen.get(self.win[bundle][wid]["tabs"][0], "")

    def stop_stand_in(self, tty):
        if self.fg.get(tty) == "other" and not tty == "ttys001":
            self.fg[tty] = "shell"
        assert tty != "ttys001", "the harness stopped a process on a tty it did not open"

    def press(self, spec):
        self.check("press")
        self.pressed.append(spec)
        b, w = self.front
        assert w != FOREIGN[b], "a key went to a window the harness did not open"
        d = self.win[b][w]
        n = len(d["tabs"])
        if spec == "cmd+t":
            tty = self._tty()
            d["tabs"].append(tty)
            self.fg[tty] = "shell"
            d["sel"] = len(d["tabs"])
        elif spec == "cmd+shift+leftbracket":
            d["sel"] = (d["sel"] - 2) % n + 1
        elif spec == "cmd+shift+rightbracket":
            d["sel"] = d["sel"] % n + 1
        elif re.fullmatch(r"cmd\+[1-9]", spec) and int(spec[-1]) <= n:
            d["sel"] = int(spec[-1])

    def toolbox(self):
        self.check("toolbox")
        return FakeToolbox(self)

    def mic_probe(self, seconds):
        self.check("mic_probe")
        return {"opened": True, "blocks": 50, "any_nonzero": True, "closed": True}

    def desktop_tests(self):
        return 0, "6 passed in 41.20s"

    # what tests look at
    def own_left(self):
        return {b: set(ws) - {FOREIGN[b]} for b, ws in self.win.items() if set(ws) - {FOREIGN[b]}}


def run(argv, mac, monkeypatch=None):
    lines = []
    rc = vm.main(argv, mac=mac, out=lines.append, sleep=lambda s: None)
    return rc, "\n".join(lines)


# --- the gates ----------------------------------------------------------------------------------------------------
def test_without_yes_it_prints_the_plan_and_why_and_touches_nothing():
    mac = FakeMac()
    rc, out = run([], mac)
    assert rc == 2 and "This will, on THIS Mac" in out and "--yes was not given" in out
    assert mac.calls == [] and mac.pressed == [] and mac.closed == [] and mac.own_left() == {}


@pytest.mark.parametrize("locked,idle,why", [(True, 300.0, "locked"), (None, 300.0, "locked"),
                                            (False, 44.9, "idle 45 s"), (False, None, "idle unknown")])
def test_a_locked_or_busy_or_unknown_mac_is_refused(locked, idle, why):
    mac = FakeMac(locked=locked, idle=idle)
    rc, out = run(["--yes"], mac)
    assert rc == 2 and "Not starting" in out and why in out
    assert mac.pressed == [] and mac.own_left() == {} and mac.closed == []


def test_the_gate_needs_all_three():
    assert vm.gate_problems(True, False, 45.0) == []
    assert len(vm.gate_problems(False, True, 0.0)) == 3
    assert vm.gate_problems(True, False, 44.0) and vm.gate_problems(True, True, 100.0)


def test_wait_polls_until_idle_and_gives_up_after_the_limit():
    mac = FakeMac(idle=10.0)
    t = [0.0]
    idles = iter([10.0, 20.0, 50.0])
    mac.idle_s = lambda: next(idles)
    assert vm.wait_for_idle(mac, 1, sleep=lambda s: t.__setitem__(0, t[0] + s), clock=lambda: t[0], out=lambda m: 0)
    mac.idle_s = lambda: 5.0
    t[0] = 0.0
    assert not vm.wait_for_idle(mac, 1, sleep=lambda s: t.__setitem__(0, t[0] + s), clock=lambda: t[0],
                                out=lambda m: 0)
    assert t[0] >= 60  # waited the whole minute, in 5 s steps (no spin)


def test_wait_lets_a_run_start_once_the_mac_is_idle():
    mac = FakeMac(idle=0.0)
    idles = iter([0.0, 0.0, 60.0])
    mac.idle_s = lambda: next(idles, 60.0)
    rc, out = run(["--yes", "--wait", "1"], mac)
    assert "waiting up to 1 min" in out and "Not starting" not in out and rc == 0, out


def test_a_modifier_held_at_the_start_refuses():
    mac = FakeMac()
    mac.mods = 0x100000
    rc, out = run(["--yes"], mac)
    assert rc == 2 and "modifier key is held" in out and mac.pressed == []


# --- a full run on the fake -----------------------------------------------------------------------------------------
def test_a_full_run_passes_and_leaves_only_the_owners_windows():
    mac = FakeMac()
    rc, out = run(["--yes", "--desktops"], mac)
    assert rc == 0, out
    assert mac.own_left() == {} and all(w != FOREIGN[b] for b, w in mac.closed)
    assert set(mac.win[T]) == {FOREIGN[T]} and set(mac.win[IT]) == {FOREIGN[IT]}
    for n in range(1, 10):
        assert re.search(rf"^ ?{n}  .*PASS", out, re.M), (n, out)
    assert "Observed on macOS by scripts/verify_mac.py" in out and "STOPPED" not in out


def test_iterm_is_skipped_and_never_launched_when_not_running():
    mac = FakeMac(iterm=False)
    rc, out = run(["--yes"], mac)
    assert rc == 0 and re.search(r"^ 5  iTerm2 tab chords\s+SKIP", out, re.M)
    assert not mac.win[IT]


def test_chords_that_do_not_work_are_recorded_as_such():
    mac = FakeMac()
    real = mac.press

    def press(spec):
        if spec != "cmd+shift+rightbracket":
            real(spec)

    mac.press = press
    rc, out = run(["--yes", "--only", "4"], mac)
    assert rc == 1 and "cmd_shift_rightbracket=False" in out and "cmd_1=True" in out
    assert mac.own_left() == {}


def test_keys_are_never_pressed_when_the_own_window_is_not_in_front():
    mac = FakeMac()
    real = mac._make

    def make(bundle):
        wid, tty = real(bundle)
        mac.front = (T, FOREIGN[T])  # something else came forward
        return wid, tty

    mac._make = make
    rc, out = run(["--yes", "--only", "4"], mac)
    assert rc == 1 and "not in front; nothing was pressed" in out
    assert mac.pressed == [] and mac.own_left() == {}


# --- cleanup always runs ----------------------------------------------------------------------------------------
STEPS = ["sessions", "tabs", "close_tab", "run_in", "press", "toolbox", "custom_run", "new_window"]


@pytest.mark.parametrize("step", STEPS)
@pytest.mark.parametrize("after", [0, 1, 3])
def test_a_failure_in_any_step_still_closes_every_own_window_and_nothing_else(step, after):
    mac = FakeMac(fail=step, fail_after=after)
    rc, out = run(["--yes"], mac)
    assert mac.own_left() == {}, (step, out)
    assert all(w != FOREIGN[b] for b, w in mac.closed)
    assert "STOPPED" not in out  # a failed check is a FAIL line, not a safety stop
    if f"injected failure in {step}" not in out:  # never the exception's message: it could hold terminal text
        assert "injected" not in out


def test_ctrl_c_in_the_middle_of_a_check_still_closes_the_own_windows_and_stops():
    mac = FakeMac(fail="press", exc=KeyboardInterrupt)
    with pytest.raises(KeyboardInterrupt):
        run(["--yes"], mac)
    assert mac.own_left() == {} and all(w != FOREIGN[b] for b, w in mac.closed)


def test_only_own_windows_can_be_closed():
    h = vm.Harness(FakeMac(), out=lambda m: 0, sleep=lambda s: None)
    with pytest.raises(vm.SafetyStop, match="did not open it"):
        h.close_own(T, FOREIGN[T])
    assert h.mac.closed == [] and FOREIGN[T] in h.mac.win[T]


def test_keys_are_refused_for_a_window_that_is_not_ours():
    mac = FakeMac()
    h = vm.Harness(mac, out=lambda m: 0, sleep=lambda s: None)
    with pytest.raises(vm.SafetyStop):
        h.press(T, FOREIGN[T], "cmd+t")
    assert mac.pressed == []


# --- safety anomalies stop the run ----------------------------------------------------------------------------------
@pytest.mark.parametrize("anomaly,said", [("mods", "modifier key is still held"), ("desk", "number of desktops"),
                                          ("shot", "new screenshot"), ("lock", "screen locked"),
                                          ("foreign", "did not open is gone")])
def test_the_first_safety_anomaly_stops_the_run(anomaly, said):
    mac = FakeMac()
    real = mac.mic_probe if anomaly else None

    def toolbox_then_anomaly():
        if anomaly == "mods":
            mac.mods = 0x40000
        elif anomaly == "desk":
            mac.desktops = 4
        elif anomaly == "shot":
            mac.shots.add("Screenshot 2000-01-01 at 10.00.00.png")
        elif anomaly == "lock":
            mac._locked = True
        else:
            del mac.win[T][FOREIGN[T]]
        return FakeToolbox(mac)

    mac.toolbox = toolbox_then_anomaly  # first used in check 1
    rc, out = run(["--yes"], mac)
    assert rc == 1 and "STOPPED for safety" in out and said in out
    assert re.search(r"^ 2  .*NOT RUN", out, re.M), out  # nothing after the anomaly ran
    assert mac.own_left() == {} and real is not None


# --- the report -------------------------------------------------------------------------------------------------
def test_the_report_holds_no_text_beyond_markers_and_is_owner_only(tmp_path, monkeypatch):
    monkeypatch.setattr(vm, "REPORT_DIR", tmp_path / "state")
    mac = FakeMac()
    mac.screen["ttys011"] = "secret window title\nAPI_KEY=sk-live-123\n"
    rc, out = run(["--yes", "--report"], mac)
    files = list((tmp_path / "state").glob("verify-mac-*.json"))
    assert rc == 0 and len(files) == 1
    raw = files[0].read_text()
    assert stat.S_IMODE(files[0].stat().st_mode) == 0o600
    assert stat.S_IMODE((tmp_path / "state").stat().st_mode) == 0o700
    doc = json.loads(raw)
    assert doc["v"] == 1 and len(doc["checks"]) == 9
    for bad in ("secret", "sk-live", "API_KEY", "title", vm.MARK_SECRET, str(tmp_path)):
        assert bad not in raw and bad not in out.split("report:")[0], bad


def test_report_values_are_reduced_to_numbers_booleans_and_fixed_tokens():
    m = vm.clean_measured({"tty": "ttys012", "title": "My Secret Project — vim", "n": 3, "ok": True,
                           "Bad Key": 1, "nested": {"a": 1}, "chords": ["cmd+t", "Some Title"]})
    assert m == {"tty": "ttys012", "title": "[dropped]", "n": 3, "ok": True, "nested": "[dropped]",
                 "chords": ["cmd+t", "[dropped]"]}


def test_without_report_nothing_is_written(tmp_path, monkeypatch):
    monkeypatch.setattr(vm, "REPORT_DIR", tmp_path / "state")
    run(["--yes"], FakeMac())
    assert not (tmp_path / "state").exists()


def test_the_report_refuses_a_symlinked_folder(tmp_path):
    real = tmp_path / "elsewhere"
    real.mkdir()
    (tmp_path / "state").symlink_to(real)
    with pytest.raises(OSError):
        vm.write_report({"when": "2000-01-01T00:00:00Z", "checks": []}, tmp_path / "state")
    assert list(real.iterdir()) == []


# --- arguments ----------------------------------------------------------------------------------------------------
def test_arguments():
    a = vm.parse_args(["--yes", "--wait", "5", "--report", "--only", "1,4"])
    assert a.yes and a.wait == 5 and a.report and a.only_set == {1, 4} and not a.desktops
    assert vm.parse_args([]).only_set is None and not vm.parse_args([]).yes
    for bad in (["--only", "x"], ["--only", "10"], ["--wait", "-1"], ["--wait", "61"], ["--nope"]):
        with pytest.raises(SystemExit):
            vm.parse_args(bad)


def test_only_runs_the_selected_checks():
    mac = FakeMac()
    rc, out = run(["--yes", "--only", "8"], mac)
    assert rc == 0 and mac.pressed == [] and mac.closed == []
    assert re.search(r"^ 8  .*PASS", out, re.M) and re.search(r"^ 1  .*SKIP.*not selected", out, re.M)


def test_the_desktop_check_with_everything_skipped_is_not_a_pass():
    mac = FakeMac()
    mac.desktop_tests = lambda: (0, "7 skipped in 0.10s")
    rc, out = run(["--yes", "--only", "9", "--desktops"], mac)
    assert re.search(r"^ 9  .*SKIP", out, re.M)


def test_help_runs(capsys):
    with pytest.raises(SystemExit) as e:
        vm.parse_args(["--help"])
    assert e.value.code == 0 and "--wait" in capsys.readouterr().out


def test_every_key_press_rechecks_that_the_own_window_is_still_in_front():
    mac = FakeMac()
    real_press, real_tabs = mac.press, mac.tabs
    wrong = []

    def press(spec):
        b, w = mac.front
        if w == FOREIGN[b]:
            wrong.append(spec)  # recorded, not raised: the harness must never get here
            return
        real_press(spec)

    def tabs(bundle, wid):
        got = real_tabs(bundle, wid)
        if mac.pressed:
            mac.front = (T, FOREIGN[T])  # the user's window came forward between two keys
        return got

    mac.press, mac.tabs = press, tabs
    rc, out = run(["--yes", "--only", "4"], mac)
    assert wrong == [] and mac.pressed == ["cmd+t"]
    assert rc == 1 and "not in front; nothing was pressed" in out and mac.own_left() == {}


# --- the user comes back, windows opened by someone else, focus moving during a key ---------------
def _mac(**kw):
    m = FakeMac(**kw)
    m.toolbox = lambda: FakeToolbox(m)
    return m


def test_user_activity_mid_run_stops_the_run():
    mac = _mac()
    h = vm.Harness(mac, out=lambda s: None, sleep=lambda s: None)
    orig = h.c1_new_window

    def c1(r):
        orig(r)
        mac._idle = 0.0  # the user touched the keyboard during check 1

    h.c1_new_window = c1
    results, stop = h.run_all({1, 2}, False)
    assert stop, "no anomaly for user activity"
    assert results[1].status != vm.PASS, "check 2 ran (and pressed/typed) after the user came back"


def test_window_opened_by_someone_else_meanwhile_is_not_closed():
    mac = _mac()
    real_new = mac.new_window

    def new_window(bundle):
        got = real_new(bundle)
        mac.win[T][999] = {"tabs": ["ttys001"], "sel": 1}  # the user (or jarvis) opened a window at the same moment
        return got

    mac.new_window = new_window
    h = vm.Harness(mac, out=lambda s: None, sleep=lambda s: None)
    h.run_all({2}, False)
    assert (T, 999) not in mac.closed, "closed a window the harness did not open"


def test_the_mouse_moving_stops_the_run_with_the_fixed_line_and_cleans_up():
    mac = FakeMac()
    real = mac.run_in

    def run_in(bundle, wid, text):
        real(bundle, wid, text)
        mac.mouse = (500.0, 300.0)  # the user grabbed the mouse during check 2

    mac.run_in = run_in
    rc, out = run(["--yes"], mac)
    assert rc == 1 and "You touched the Mac; stopped. Nothing was left open." in out
    assert re.search(r"^ 3  .*NOT RUN", out, re.M) and mac.own_left() == {}


def test_idle_dropping_below_the_time_since_our_own_last_key_stops_before_the_next_key():
    mac = FakeMac()
    real = mac.press
    t = [1000.0]

    def press(spec):
        real(spec)
        mac.last_input = t[0]  # our own synthetic key resets HID idle

    mac.press = press

    def tabs(bundle, wid):
        if mac.pressed:  # after our first key: five seconds pass, and the user types one second before the next key
            t[0] += 5.0
            mac.last_input = t[0] - 1.0
        d = mac.win[bundle][wid]
        return len(d["tabs"]), d["sel"]

    mac.tabs = tabs
    mac.idle_s = lambda: t[0] - mac.last_input
    mac.last_input = t[0] - 120.0
    rc, out = run_clock(["--yes", "--only", "4"], mac, t)
    assert rc == 1 and "You touched the Mac" in out and mac.pressed == ["cmd+t"] and mac.own_left() == {}


def test_our_own_keys_do_not_count_as_the_owner_coming_back():
    mac = FakeMac()
    real = mac.press
    t = [1000.0]

    def press(spec):
        real(spec)
        mac.last_input = t[0]

    mac.press = press
    mac.idle_s = lambda: t[0] - mac.last_input
    mac.last_input = t[0] - 120.0
    rc, out = run_clock(["--yes"], mac, t, step=0.3)
    assert rc == 0 and vm.TOUCHED not in out, out
    assert len(mac.pressed) >= 8


def run_clock(argv, mac, t, step=0.0):
    def sleep(s):
        t[0] += s + step

    lines = []
    rc = vm.main(argv, mac=mac, out=lines.append, sleep=sleep, clock=lambda: t[0])
    return rc, "\n".join(lines)


def test_two_new_windows_after_cmd_n_are_both_left_alone_and_the_run_stops():
    mac = FakeMac()

    class TwoWindows(FakeToolbox):
        def _open_terminal_window(self, c):
            self.mac._make(T)
            self.mac._make(T)  # Cmd+N, and a window restored by Terminal at the same moment
            return None

    mac.toolbox = lambda: TwoWindows(mac)
    rc, out = run(["--yes", "--only", "1"], mac)
    assert rc == 1 and "STOPPED" in out and "exactly one" in out
    left = mac.own_left()[T]
    assert len(left) == 2 and not any(w in left for _, w in mac.closed)  # neither was touched


def test_a_window_whose_id_cannot_be_matched_is_not_guessed():
    mac = FakeMac()
    mac.unlisted = True
    rc, out = run(["--yes", "--only", "2"], mac)
    assert rc == 1 and "STOPPED" in out and "touched none" in out
    assert len(mac.own_left()[T]) == 1 and mac.closed == []


def test_a_key_whose_window_lost_the_front_is_reported_by_chord_name_and_stops():
    mac = FakeMac()
    real = mac.press

    def press(spec):
        real(spec)
        if spec == "cmd+t":
            mac.front = (T, FOREIGN[T])  # focus moved while the key was in flight

    mac.press = press
    rc, out = run(["--yes", "--only", "4"], mac)
    assert rc == 1 and "STOPPED" in out and "cmd+t" in out and mac.pressed == ["cmd+t"]
    assert mac.own_left() == {}


def test_the_idle_shell_check_types_no_keys_at_all():
    mac = FakeMac()
    rc, out = run(["--yes", "--only", "6"], mac)
    assert rc == 0 and mac.pressed == [] and "custom_run" not in mac.calls
    assert "gate_idle=True" in out and "marker_ran=True" in out and "gate_with_stand_in=False" in out


def test_a_ctrl_c_between_key_down_and_key_up_still_releases_the_modifiers():
    posted = []

    class Q:
        kCGHIDEventTap = 0
        kCGEventFlagsChanged = 12

        def CGEventCreateKeyboardEvent(self, src, code, down):
            return {"code": code, "down": down}

        def CGEventCreate(self, src):
            return {}

        def CGEventSetType(self, ev, t):
            ev["type"] = t

        def CGEventSetFlags(self, ev, f):
            ev["flags"] = f

        def CGEventPost(self, tap, ev):
            posted.append(dict(ev))

    def boom(s):
        raise KeyboardInterrupt

    with pytest.raises(KeyboardInterrupt):
        vm.send_chord("cmd+shift+t", quartz=Q(), sleep=boom)
    assert posted[0]["down"] is True and posted[-1].get("flags") == 0
    assert any(p.get("down") is False for p in posted)


def test_a_refused_close_during_cleanup_is_reported_as_a_stop_and_the_other_cleanups_still_run():
    mac = FakeMac()
    h = vm.Harness(mac, out=lambda m: 0, sleep=lambda s: None)
    h.take_baseline()
    ran = []

    def check(r):
        h._cleanups.append(lambda: ran.append("first"))
        h._cleanups.append(lambda: h.close_own(T, FOREIGN[T]))  # a bug that would close the user's window
        h._cleanups.append(lambda: ran.append("last"))

    res = h.run_check(1, "x", check)
    assert res.status == vm.FAIL and "did not open it" in res.stop
    assert ran == ["last", "first"] and mac.closed == []
