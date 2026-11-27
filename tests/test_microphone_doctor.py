"""A microphone that delivers only zeros is a lost microphone; `jarvis doctor` checks Automation.

Fakes only: no microphone is opened, no Apple event is sent, no app is launched."""

import subprocess
import sys
import types

import pytest

from jarvis import audio, cli
from jarvis.audio import BlockStream

try:
    import numpy as np
except ImportError:  # the Linux CI job has no numpy: only the microphone tests need it
    np = None
needs_numpy = pytest.mark.skipif(np is None, reason="needs numpy (the voice extra)")

REAL_AUTOMATION_RUNNER = cli._automation_runner  # captured before conftest swaps it for a fake

LOST = "I lost the microphone, reconnecting."
BACK = "The microphone is back."


class FakeTime:
    def __init__(self):
        self.t = 0.0
        self._set = False

    def clock(self):
        return self.t

    def is_set(self):
        return self._set

    def set(self):
        self._set = True

    def wait(self, s=None):
        self.t += s or 0
        return self._set


class LiveMic:
    """A stream that delivers a 30 ms block whenever the reader asks and the queue is empty. `sound(t)` says whether
    that block holds audio (True) or exact zeros (False)."""

    def __init__(self, cb, sound):
        self.cb, self.sound, self.closed, self.active = cb, sound, False, True

    def __enter__(self):
        return self

    def __exit__(self, *a):
        self.closed = True
        return False

    def produce(self, t):
        if not self.closed:
            data = np.full((480, 1), 0.01 if self.sound(t) else 0.0, dtype="float32")
            self.cb(data, 480, None, None)


def live_queue(monkeypatch, ft, made):
    """Queue.get: an empty queue costs 30 ms of simulated time and the newest open stream delivers one block."""
    real = audio.queue.Queue.get

    def get(self, block=True, timeout=None):
        try:
            return real(self, block=False)
        except audio.queue.Empty:
            ft.t += 0.03
            if made and not made[-1].closed:
                made[-1].produce(ft.t)
                return real(self, block=False)
            ft.t += (timeout or 0) - 0.03
            raise

    monkeypatch.setattr(audio.queue.Queue, "get", get)


def factory_for(ft, plans):
    """plans: one sound(t) per open; the last one repeats."""
    made = []

    def factory(cb):
        made.append(LiveMic(cb, plans[min(len(made), len(plans) - 1)]))
        return made[-1]

    return factory, made


def drive(bs, ft, until):
    yields = 0
    for _ in bs.blocks(ft):
        yields += 1
        if ft.t > until:
            ft.set()
    return yields


@needs_numpy
def test_a_stream_that_turns_to_exact_zeros_is_lost_and_reopened_and_back_when_audio_returns(monkeypatch):
    ft = FakeTime()
    plans = [lambda t: t < 2.0, lambda t: True]  # audio, then the device switched under it: zeros forever
    factory, made = factory_for(ft, plans)
    live_queue(monkeypatch, ft, made)
    told = []
    bs = BlockStream(stream_factory=factory, on_problem=told.append, clock=ft.clock)
    drive(bs, ft, 30)
    assert told == [LOST, BACK]
    assert bs.reconnects == 1 and made[0].closed
    lost_at = 2.0 + audio.ZERO_STALL_S
    assert made[0].closed and lost_at - 0.1 <= ft.t  # noticed after about four seconds of zeros


@needs_numpy
def test_zeros_shorter_than_the_limit_are_just_a_quiet_moment(monkeypatch):
    ft = FakeTime()
    factory, made = factory_for(ft, [lambda t: not (1.0 < t < 4.5)])  # 3.5 s of exact zeros, then audio
    live_queue(monkeypatch, ft, made)
    told = []
    bs = BlockStream(stream_factory=factory, on_problem=told.append, clock=ft.clock)
    drive(bs, ft, 20)
    assert told == [] and bs.reconnects == 0 and len(made) == 1


@needs_numpy
def test_a_hardware_mute_switch_is_announced_once_retried_with_backoff_and_never_busy_loops(monkeypatch):
    ft = FakeTime()
    opened_at = []
    factory, made = factory_for(ft, [lambda t: t < 1.0, lambda t: False])  # muted: true zeros on every reopen

    def tracking(cb):
        opened_at.append(ft.t)
        return factory(cb)

    live_queue(monkeypatch, ft, made)
    told = []
    bs = BlockStream(stream_factory=tracking, on_problem=told.append, clock=ft.clock)
    yields = drive(bs, ft, 300)
    assert told == [LOST]  # once per outage, and never "back" for zeros
    assert 5 <= len(opened_at) < 15  # the pause still doubles: an open that only yields zeros is no recovery
    gaps = [b - a for a, b in zip(opened_at[1:], opened_at[2:], strict=False)]
    assert all(b >= a - 0.1 for a, b in zip(gaps, gaps[1:], strict=False)), gaps  # never shrinks while muted
    assert yields / ft.t < 50  # 30 ms blocks plus a few ticks: bounded, not a spin


@needs_numpy
def test_zeros_from_the_very_first_block_add_the_permission_hint_once(monkeypatch):
    ft = FakeTime()
    factory, made = factory_for(ft, [lambda t: False])  # never a non-zero sample: what a denied microphone gives
    live_queue(monkeypatch, ft, made)
    told = []
    bs = BlockStream(stream_factory=factory, on_problem=told.append, clock=ft.clock)
    drive(bs, ft, 120)
    assert told == [LOST + audio.NO_AUDIO_HINT]
    assert len(audio.NO_AUDIO_HINT.split()) <= 12


@needs_numpy
def test_each_reopen_asks_sounddevice_for_the_current_default_input(monkeypatch):
    ft = FakeTime()
    calls = {"terminate": 0, "initialize": 0}
    defaults = iter([{"index": 1, "name": "Built-in Microphone"}, {"index": 4, "name": "USB Headset"}])
    current = {"dev": None}
    made = []

    class InputStream:
        def __init__(self, **kw):
            self.kw, self.closed, self.active = kw, False, True
            made.append(self)

        def __enter__(self):
            return self

        def __exit__(self, *a):
            self.closed = True

        def produce(self, t):
            if not self.closed:
                loud = self.kw["device"] == 4 or t < 1.0  # the built-in mic goes to zeros, the headset has audio
                self.kw["callback"](np.full((480, 1), 0.01 if loud else 0.0, dtype="float32"), 480, None, None)

    def query_devices(kind=None):
        assert kind == "input"
        current["dev"] = next(defaults, current["dev"])
        return current["dev"]

    fake = types.SimpleNamespace(InputStream=InputStream, query_devices=query_devices,
                                 _terminate=lambda: calls.__setitem__("terminate", calls["terminate"] + 1),
                                 _initialize=lambda: calls.__setitem__("initialize", calls["initialize"] + 1))
    monkeypatch.setitem(sys.modules, "sounddevice", fake)
    live_queue(monkeypatch, ft, made)
    told = []
    bs = BlockStream(on_problem=told.append, clock=ft.clock)
    drive(bs, ft, 20)
    assert [m.kw["device"] for m in made] == [1, 4]  # reopened on the new default, not the old device
    assert calls == {"terminate": 1, "initialize": 1}  # the device list was refreshed before asking
    assert told == [LOST, BACK]


def test_an_unreadable_default_input_falls_back_to_portaudios_own_default(monkeypatch):
    def broken(kind=None):
        raise RuntimeError("no default input")

    assert BlockStream._default_input(types.SimpleNamespace(query_devices=broken)) is None
    assert BlockStream._default_input(types.SimpleNamespace(query_devices=lambda kind=None: {"index": -1})) is None
    assert BlockStream._default_input(types.SimpleNamespace(query_devices=lambda kind=None: {"index": 2})) == 2


# --- doctor: Automation -------------------------------------------------------------------------------------------
def cp(rc=0, out="", err=""):
    return subprocess.CompletedProcess(["osascript"], rc, out, err)


def test_automation_is_not_asked_of_an_app_that_is_not_installed_or_not_running():
    seen = []

    def runner(argv):
        seen.append(argv)
        return cp(out="not running\n")

    lines = cli.automation_lines(runner=runner, installed=lambda b: b == "com.apple.Terminal")
    assert lines == ["automation: Terminal not running (not checked; nothing was launched)",
                     "automation: iTerm2 not installed"]
    assert len(seen) == 1
    script = seen[0][2]
    assert 'is not running then return' in script and "launch" not in script and "activate" not in script
    assert script.index("is not running") < script.index("count windows")  # asked only after the running check


def test_automation_ok_denied_and_timeout_are_reported_with_what_to_do():
    answers = {"com.apple.Terminal": cp(out="2\n"),
               "com.googlecode.iterm2": cp(1, err="execution error: Not authorized to send Apple events to iTerm2. "
                                                  "(-1743)")}

    def runner(argv):
        return answers["com.googlecode.iterm2" if "iterm2" in argv[2] else "com.apple.Terminal"]

    lines = cli.automation_lines(runner=runner, installed=lambda b: True)
    assert lines[0] == "automation: Terminal ok"
    assert lines[1].startswith("automation: iTerm2 NOT ALLOWED (-1743)")
    assert "System Settings > Privacy & Security > Automation" in lines[1]

    def slow(argv):
        raise subprocess.TimeoutExpired(argv, 3)

    lines = cli.automation_lines(runner=slow, installed=lambda b: True)
    assert all("timed out" in ln and "permission question" in ln for ln in lines)


def test_automation_other_errors_show_only_the_error_number():
    lines = cli.automation_lines(runner=lambda argv: cp(1, err="secret window title (-1728)"),
                                 installed=lambda b: b == "com.apple.Terminal")
    assert lines[0] == "automation: Terminal answered with AppleScript error -1728"
    assert "secret" not in " ".join(lines)
    lines = cli.automation_lines(runner=lambda argv: (_ for _ in ()).throw(OSError("x")),
                                 installed=lambda b: b == "com.apple.Terminal")
    assert lines[0] == "automation: cannot check Terminal (osascript could not start)"


def test_the_automation_check_uses_a_three_second_timeout(monkeypatch):
    got = {}

    def run(argv, **kw):
        got.update(kw)
        return cp(out="not running\n")

    monkeypatch.setattr(cli.subprocess, "run", run)
    cli.automation_lines(runner=REAL_AUTOMATION_RUNNER, installed=lambda b: b == "com.apple.Terminal")
    assert got["timeout"] == 3.0 and got["capture_output"] is True


def test_doctor_prints_the_automation_lines_and_they_never_fail_the_doctor(monkeypatch, capsys, fake_llm):
    monkeypatch.setenv("JARVIS_LLM_BASE_URL", fake_llm.url)
    monkeypatch.setenv("JARVIS_LLM_API_KEY", "test-secret-key")
    monkeypatch.setenv("JARVIS_MODEL", "test-model")
    monkeypatch.setattr("jarvis.desktops.mission_control_shortcuts_on", lambda: True)
    monkeypatch.setattr(cli, "automation_lines", lambda: ["automation: Terminal NOT ALLOWED (-1743): allow it"])
    assert cli.doctor() == 0
    assert "automation: Terminal NOT ALLOWED" in capsys.readouterr().out
