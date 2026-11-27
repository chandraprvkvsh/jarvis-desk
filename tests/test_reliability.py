# ruff: noqa: E501
"""Reliability: a lost microphone, a broken commands file, a tool that raises, a slow model, and the desktop error paths.

Everything runs against fakes: no microphone is opened, no mouse moves, no key is posted, no desktop is switched."""

import json
import os
import sys
import threading
import time
import types
from http.server import BaseHTTPRequestHandler, HTTPServer
from types import SimpleNamespace

import pytest
from test_desktops import Machine

from jarvis import audio, cli, custom, desktops
from jarvis.agent import Agent
from jarvis.audio import BlockStream, MicError
from jarvis.config import VOICE_BUDGET_S, VOICE_FALLBACK_TIMEOUT_S, VOICE_TIMEOUT_S, Config
from jarvis.desktops import Desktops, Layout, MacDesktops
from jarvis.llm import FallbackLLM, LLMClient, LLMError
from jarvis.tools import Toolbox

np = pytest.importorskip("numpy")


# --- the microphone ------------------------------------------------------------------------------------------------
class FakeTime:
    """A clock and a stop event that share simulated time: waiting advances the clock and returns at once."""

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


class FakeMic:
    """A stream that delivers `blocks` on enter and then nothing (a device that went away), or raises on enter."""

    def __init__(self, cb, blocks=0, fail=False, active=True):
        self.cb, self.blocks, self.fail, self.active = cb, blocks, fail, active
        self.closed = False

    def __enter__(self):
        if self.fail:
            raise OSError("PortAudioError: device unavailable")
        for _ in range(self.blocks):
            self.cb(np.ones((480, 1), dtype="float32"), 480, None, None)
        return self

    def __exit__(self, *a):
        self.closed = True
        return False


def mic_factory(plan):
    """plan: one dict of FakeMic kwargs per open; the last one repeats."""
    made = []

    def factory(cb):
        kw = plan[min(len(made), len(plan) - 1)]
        made.append(FakeMic(cb, **kw))
        return made[-1]

    return factory, made


def fake_queue_wait(monkeypatch, ft):
    """Queue.get without the real 0.2 s wait: an empty queue costs its timeout in simulated time instead."""
    real = audio.queue.Queue.get

    def get(self, block=True, timeout=None):
        try:
            return real(self, block=False)
        except audio.queue.Empty:
            ft.t += timeout or 0
            raise

    monkeypatch.setattr(audio.queue.Queue, "get", get)


def test_a_silent_microphone_is_reopened_and_the_listener_is_told_why_and_when_it_is_back(monkeypatch):
    ft = FakeTime()
    fake_queue_wait(monkeypatch, ft)
    factory, made = mic_factory([{"blocks": 2}, {"blocks": 3}])
    told = []
    bs = BlockStream(stream_factory=factory, on_problem=told.append, clock=ft.clock, stall_s=3.0)
    got = []
    for b in bs.blocks(ft):
        got.append(b)
        if len(made) == 2 and sum(x is not None for x in got) == 5:
            ft.set()
    assert told == ["I lost the microphone, reconnecting.", "The microphone is back."]
    assert len(made) == 2 and made[0].closed and made[1].closed and bs.reconnects == 1
    assert "heard" not in " ".join(told)  # fixed lines: never what was said


def test_an_inactive_stream_counts_as_lost_without_waiting_for_the_stall_time(monkeypatch):
    ft = FakeTime()
    fake_queue_wait(monkeypatch, ft)
    factory, made = mic_factory([{"blocks": 0, "active": False}, {"blocks": 1}])
    told = []
    bs = BlockStream(stream_factory=factory, on_problem=told.append, clock=ft.clock, stall_s=1000.0)
    for b in bs.blocks(ft):
        if b is not None:
            ft.set()
    assert told[0] == "I lost the microphone, reconnecting." and len(made) == 2
    assert ft.t < 5  # noticed at once, not after the stall time


def test_a_device_that_opens_but_never_delivers_is_retried_slowly_and_announced_once(monkeypatch):
    ft = FakeTime()
    fake_queue_wait(monkeypatch, ft)
    factory, made = mic_factory([{"blocks": 1}, {"blocks": 0}])
    told = []
    bs = BlockStream(stream_factory=factory, on_problem=told.append, clock=ft.clock, stall_s=3.0)
    for _ in bs.blocks(ft):
        if ft.t > 300:
            ft.set()
    assert told == ["I lost the microphone, reconnecting."]  # once per outage, and never "back" without audio
    assert 5 <= len(made) < 15  # the pause still grows: opening works, but no audio came, so it is no recovery


def test_reconnect_attempts_back_off_and_never_busy_loop(monkeypatch):
    ft = FakeTime()
    fake_queue_wait(monkeypatch, ft)
    factory, made = mic_factory([{"blocks": 1}, {"fail": True}])
    opened_at = []

    def tracking(cb):
        opened_at.append(ft.t)
        return factory(cb)

    told = []
    bs = BlockStream(stream_factory=tracking, on_problem=told.append, clock=ft.clock, stall_s=3.0)
    yields = 0
    for _ in bs.blocks(ft):
        yields += 1
        if ft.t > 200:
            ft.set()
    gaps = [b - a for a, b in zip(opened_at[1:], opened_at[2:], strict=False)]
    want = [2.0, 4.0, 8.0, 16.0, 30.0] + [30.0] * (len(gaps) - 5)  # doubles, then capped
    assert len(gaps) >= 6 and all(w <= g <= w + 0.5 for g, w in zip(gaps, want, strict=True)), gaps
    assert len(opened_at) < 15  # about 200 s of a dead device: a handful of attempts, not thousands
    assert yields / ft.t < 10  # every pass waits: at most a few ticks per simulated second
    assert told.count("I lost the microphone, reconnecting.") == 1
    assert sum("still unavailable" in m for m in told) == 1  # said once per outage, not every 30 s


def test_a_microphone_missing_at_startup_is_a_clear_error_not_a_traceback():
    factory, _ = mic_factory([{"fail": True}])
    with pytest.raises(MicError, match="cannot open the microphone .*Microphone access"):
        next(BlockStream(stream_factory=factory).blocks(threading.Event()))


class ScriptedSTT:
    def transcribe_samples(self, _):
        return ""

    def transcribe_file(self, _):
        raise AssertionError


def listen_args(**kw):
    base = dict(dry_run=True, quiet=True, speak=False, no_wake=False, wake="mac", show_heard=False, session_minutes=10.0)
    return SimpleNamespace(**{**base, **kw})


class EmptyStream:
    def __init__(self):
        self.on_problem = None

    def blocks(self, stop):
        if self.on_problem:
            self.on_problem("I lost the microphone, reconnecting.")
        return iter(())

    def flush(self):
        pass


def test_cli_listen_reports_a_missing_microphone_and_exits_cleanly(capsys, runner):
    factory, _ = mic_factory([{"fail": True}])
    rc = cli._listen(Agent(None, Toolbox(runner)), ScriptedSTT(), listen_args(), BlockStream(stream_factory=factory))
    out = capsys.readouterr().out
    assert rc == 1 and "Cannot listen: I cannot open the microphone" in out and "Traceback" not in out


def test_cli_listen_prints_microphone_problems_and_sets_voice_limits(capsys, cfg, runner):
    agent = Agent(LLMClient(cfg), Toolbox(runner))
    stream = EmptyStream()
    assert cli._listen(agent, ScriptedSTT(), listen_args(), stream) == 0
    assert "[note] I lost the microphone, reconnecting." in capsys.readouterr().out
    assert agent.llm._http.timeout.read == VOICE_TIMEOUT_S and agent.budget_s == VOICE_BUDGET_S


# --- the commands file ------------------------------------------------------------------------------------------
def write(p, data, mtime):
    p.write_text(data if isinstance(data, str) else json.dumps(data), encoding="utf-8")
    os.utime(p, (mtime, mtime))


def test_a_broken_edit_keeps_the_last_good_commands_and_is_reported_once_per_version():
    p = custom.COMMANDS_FILE
    told = []
    custom.on_problem = told.append
    write(p, {"claude help": {"run": "claude"}}, 1000)
    assert set(custom.load()) == {"claude help"} and told == []
    write(p, '{"claude help": {"run": "claude"},}', 2000)  # the trailing comma of a hand edit
    assert set(custom.load()) == {"claude help"}  # still there: not silently gone, not sent to the model
    custom._cache.clear()
    assert set(custom.load()) == {"claude help"}
    assert len(told) == 1 and told[0][0].startswith("the file is not valid JSON (line 1")
    write(p, "[1, 2]", 3000)  # another bad version: reported again
    assert set(custom.load()) == {"claude help"} and len(told) == 2
    write(p, {"standup": {"open": "Notes"}}, 4000)
    assert set(custom.load()) == {"standup"} and len(told) == 2
    p.unlink()  # deleting the file on purpose means no commands
    assert custom.load() == {}


def test_a_file_with_some_bad_entries_is_reported_too():
    told = []
    custom.on_problem = told.append
    write(custom.COMMANDS_FILE, {"ok one": {"keys": "cmd+k"}, "bad": {"run": "x", "ambient": True}}, 1000)
    assert set(custom.load()) == {"ok one"} and len(told) == 1 and "wake word" in told[0][0]


def test_the_listener_checks_the_commands_file_at_startup_and_speaks_no_phrase(capsys, runner):
    write(custom.COMMANDS_FILE, '{"secret phrase": {"run": "x"},}', 1000)
    assert cli._listen(Agent(None, Toolbox(runner)), ScriptedSTT(), listen_args(), EmptyStream()) == 0
    out = capsys.readouterr().out
    assert "[note] your commands file" in out and "not valid JSON" in out
    assert "[note] Your commands file has a problem, so I kept the commands that worked." in out
    assert "secret phrase" not in out
    assert custom.on_problem is None and desktops.on_progress is None  # the hooks are put back


# --- tools that raise ------------------------------------------------------------------------------------------
def test_a_tool_that_raises_is_a_failed_step_with_its_class_name_never_its_message(runner):
    tb = Toolbox(runner)

    def boom(**_):
        raise RuntimeError("page text: hunter2")

    tb.tools["list_desktops"].fn = boom
    res = Agent(None, tb).handle("list desktops")
    assert not res.ok and "list_desktops failed: RuntimeError" in res.text and "hunter2" not in res.text
    assert res.spoken == "That did not work."


def test_keyboard_interrupt_still_ends_the_program(runner):
    tb = Toolbox(runner)

    def stop(**_):
        raise KeyboardInterrupt

    tb.tools["list_desktops"].fn = stop
    with pytest.raises(KeyboardInterrupt):
        Agent(None, tb).handle("list desktops")


# --- a slow model ----------------------------------------------------------------------------------------------
def test_voice_limits_are_much_shorter_than_the_typed_ones(cfg):
    primary, secondary = LLMClient(cfg), LLMClient(Config(model="test-model", base_url=cfg.base_url, api_key="k", timeout_s=120.0))
    assert primary._http.timeout.read == 60.0 and secondary._http.timeout.read == 120.0
    FallbackLLM(primary, secondary).for_voice()
    assert primary._http.timeout.read == VOICE_TIMEOUT_S and secondary._http.timeout.read == VOICE_FALLBACK_TIMEOUT_S
    assert VOICE_TIMEOUT_S + VOICE_FALLBACK_TIMEOUT_S <= 70 and VOICE_BUDGET_S <= 60


def test_a_model_that_does_not_answer_gives_up_at_the_voice_timeout():
    class Slow(BaseHTTPRequestHandler):
        def log_message(self, *a):
            pass

        def do_POST(self):
            time.sleep(3)

    srv = HTTPServer(("127.0.0.1", 0), Slow)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    try:
        llm = LLMClient(Config(model="test-model", base_url=f"http://127.0.0.1:{srv.server_port}/v1", api_key="test-secret-key"))
        llm.for_voice(0.3)
        t = time.monotonic()
        with pytest.raises(LLMError) as e:
            llm.chat([{"role": "user", "content": "x"}])
        assert time.monotonic() - t < 2.0 and "test-secret-key" not in str(e.value)
    finally:
        srv.shutdown()


def test_no_new_model_step_starts_after_the_voice_budget(runner):
    now = [0.0]

    class SlowLLM:
        calls = 0

        def chat(self, messages, tools=None, max_tokens=None):
            SlowLLM.calls += 1
            now[0] += 30.0
            return {"role": "assistant", "tool_calls": [{"id": "c", "function": {"name": "no_such_tool", "arguments": "{}"}}]}

    agent = Agent(SlowLLM(), Toolbox(runner), clock=lambda: now[0])
    agent.budget_s = 45.0
    res = agent.handle("do something only a model would understand please")
    assert SlowLLM.calls == 2 and not res.ok and "took longer than 45 s" in res.text
    assert res.spoken == "The model took too long, so I stopped."


# --- desktops ----------------------------------------------------------------------------------------------------
def ctl_for(m):
    return Desktops(m, sleep=lambda s: None)


def test_when_nothing_was_clicked_add_does_not_poll_for_a_new_desktop():
    m = Machine(n=2)
    m.add_space = lambda: False
    reads = []
    real = m.layout
    m.layout = lambda: reads.append(1) or real()
    r = ctl_for(m).add()
    assert not r.ok and "nothing was clicked" in r.text and len(reads) == 1


def test_a_failing_mouse_up_is_reported_and_does_not_replace_the_result_with_an_exception():
    m = Machine(n=3, active=1)
    w = m.make(1, 1)

    def bad_end():
        raise RuntimeError("CGEventPost failed")

    m.drag_end = bad_end
    r = ctl_for(m).move_window(w, 2)
    assert not r.ok and "release the mouse button" in r.text and r.spoken == "Click once to release the mouse."


def test_a_failing_mouse_up_after_a_failed_grab_is_still_reported():
    m = Machine(n=3, active=1)
    w = m.make(1, 1)

    def bad_begin(_):
        raise RuntimeError("down failed")

    def bad_end():
        raise RuntimeError("up failed")

    m.drag_begin, m.drag_end = bad_begin, bad_end
    r = ctl_for(m).move_window(w, 2)
    assert not r.ok and "release the mouse button" in r.text


def test_a_failing_window_space_read_is_an_honest_failure_not_a_crash():
    m = Machine(n=3, active=1)
    w = m.make(1, 1)

    def bad_space(_):
        raise OSError("SkyLight changed")

    m.window_space = bad_space
    r = ctl_for(m).move_window(w, 2)
    assert not r.ok and "does not show the window" in r.text and m.ups == 1


def test_spread_says_what_it_is_doing_and_never_says_a_window_title(monkeypatch):
    said = []
    monkeypatch.setattr(desktops, "on_progress", said.append)
    m = Machine(n=1, active=1)
    wins = [m.make(i, 1, title=f"secret-title-{i}") for i in range(3)]
    r = ctl_for(m).spread(wins)
    assert r.ok
    assert said[0].startswith("Spreading 3 windows over 2 new desktops") and "hands off the mouse" in said[0]
    assert said[1] == "Added 2 desktops. Moving the windows now."
    assert not any("secret" in s for s in said)


def test_a_failing_progress_message_does_not_stop_the_spread(monkeypatch):
    def broken(_):
        raise OSError("say is missing")

    monkeypatch.setattr(desktops, "on_progress", broken)
    m = Machine(n=1, active=1)
    assert ctl_for(m).spread([m.make(i, 1) for i in range(2)]).ok


# --- the real backend's error paths, with Quartz faked ----------------------------------------------------------
@pytest.fixture
def fake_quartz(monkeypatch):
    q = types.ModuleType("Quartz")
    q.warps = []
    q.kCGEventMouseMoved, q.kCGEventLeftMouseDown, q.kCGEventLeftMouseUp = 5, 1, 2
    q.CGMainDisplayID = lambda: 1
    q.CGDisplayBounds = lambda _: SimpleNamespace(size=SimpleNamespace(width=1440.0, height=900.0))
    q.CGWarpMouseCursorPosition = q.warps.append
    monkeypatch.setitem(sys.modules, "Quartz", q)
    monkeypatch.setattr("subprocess.run", lambda *a, **k: None)
    return q


def mac(owner, keys, mice=None):
    m = MacDesktops(sleep=lambda s: None)
    m._pointer = lambda: (5.0, 5.0)
    m._owner_bundle_at = owner
    m._key = lambda code, flags: keys.append(code)
    m._mouse = lambda kind, pt: (mice if mice is not None else []).append(kind)
    return m


def test_mission_control_that_comes_up_late_still_gets_its_escape(fake_quartz):
    keys, calls = [], []

    def owner(pt):
        calls.append(pt)
        return "com.apple.dock" if pt == (720.0, 450.0) and len(calls) > 12 else ""  # middle shows up only late

    m = mac(owner, keys)
    assert m.add_space() is False
    assert keys == [53]  # one Escape, because Mission Control was really up
    assert fake_quartz.warps == [(5.0, 5.0)]


def test_no_escape_into_the_front_app_when_mission_control_never_came_up(fake_quartz):
    keys = []
    m = mac(lambda pt: "com.apple.Terminal", keys)
    assert m.add_space() is False and keys == []


def test_a_hit_test_that_raises_is_not_a_crash_and_mission_control_is_closed(fake_quartz):
    keys = []

    def owner(pt):
        if pt != (720.0, 450.0):
            raise RuntimeError("AX error")
        return "com.apple.dock"

    m = mac(owner, keys)
    assert m.add_space() is False and keys == [53]


def test_a_mouse_post_that_fails_after_mission_control_is_up_still_sends_escape(fake_quartz):
    keys, mice = [], []
    m = mac(lambda pt: "com.apple.dock", keys, mice)

    def mouse(kind, pt):
        mice.append(kind)
        if kind == fake_quartz.kCGEventLeftMouseDown:
            raise RuntimeError("post failed")

    m._mouse = mouse
    with pytest.raises(RuntimeError):
        m.add_space()
    assert keys == [53] and fake_quartz.warps == [(5.0, 5.0)]


def test_drag_end_puts_the_pointer_back_even_when_the_mouse_up_fails_and_retries_later(fake_quartz):
    m = MacDesktops(sleep=lambda s: None)
    m._grab, m._home_pointer = (100.0, 20.0), (5.0, 5.0)
    ups = []

    def mouse(kind, pt):
        ups.append(pt)
        raise RuntimeError("post failed")

    m._mouse = mouse
    with pytest.raises(RuntimeError):
        m.drag_end()
    assert fake_quartz.warps == [(5.0, 5.0)] and m._home_pointer is None
    assert m._grab == (100.0, 20.0)  # kept, so the next drag_end tries the release again
    m._mouse = lambda kind, pt: ups.append(pt)
    m.drag_end()
    assert m._grab is None and len(ups) == 2 and fake_quartz.warps == [(5.0, 5.0)]


# --- doctor -----------------------------------------------------------------------------------------------------
def no_config():
    from jarvis.config import ConfigError

    raise ConfigError("nothing set")


def test_doctor_runs_the_local_checks_even_when_the_endpoint_is_not_configured(monkeypatch, capsys):
    monkeypatch.setattr(cli, "load_config", no_config)
    monkeypatch.setattr(cli, "_desktop_layout", lambda: Layout((1, 2, 3), 2, 1))
    monkeypatch.setattr("jarvis.desktops.mission_control_shortcuts_on", lambda: True)
    assert cli.doctor() == 1
    out = capsys.readouterr().out
    for line in ("typing:", "microphone: ok (1 input device)", "shortcuts 'Move left/right a space' on",
                 "desktops: ok, 3 desktops, on desktop 2, one display", "terminals:", "commands: ok, 0 custom commands",
                 "config: FAIL"):
        assert line in out, line
    assert out.index("microphone:") < out.index("config: FAIL")


def test_doctor_reports_each_local_problem(monkeypatch, capsys):
    monkeypatch.setattr(cli, "load_config", no_config)
    monkeypatch.setattr(cli, "_mic_inputs", lambda: [])
    monkeypatch.setattr(cli, "_desktop_layout", lambda: Layout((1, 2), 1, 2))
    monkeypatch.setattr("jarvis.desktops.mission_control_shortcuts_on", lambda: False)
    monkeypatch.setattr("jarvis.apps.installed_apps", lambda *a, **k: {"terminal": "Terminal"})
    write(custom.COMMANDS_FILE, {"help": {"run": "claude", "in": "new", "app": "ghostty"}, "bad": {"keys": "nope+nope"}}, 1000)
    assert cli.doctor() == 1
    out = capsys.readouterr().out
    assert "microphone: NOT FOUND" in out and "are OFF" in out and "2 displays" in out
    assert "terminals: Terminal" in out and "commands: 1 problem" in out and "'bad'" in out
    assert "not installed: ghostty" in out


def test_doctor_survives_broken_device_reads(monkeypatch, capsys):
    def boom():
        raise RuntimeError("PortAudio not found")

    monkeypatch.setattr(cli, "load_config", no_config)
    monkeypatch.setattr(cli, "_mic_inputs", boom)
    monkeypatch.setattr(cli, "_desktop_layout", boom)
    assert cli.doctor() == 1
    out = capsys.readouterr().out
    assert "cannot list input devices (RuntimeError)" in out and "cannot read the desktop layout" in out


def test_doctor_is_ok_only_when_the_local_checks_pass_too(monkeypatch, capsys, fake_llm):
    monkeypatch.setenv("JARVIS_LLM_BASE_URL", fake_llm.url)
    monkeypatch.setenv("JARVIS_LLM_API_KEY", "test-secret-key")
    monkeypatch.setenv("JARVIS_MODEL", "test-model")
    monkeypatch.setattr("jarvis.desktops.mission_control_shortcuts_on", lambda: True)
    assert cli.doctor() == 0
    monkeypatch.setattr(cli, "_mic_inputs", lambda: [])
    assert cli.doctor() == 1
    assert "test-secret-key" not in capsys.readouterr().out



def test_a_failure_before_the_plus_was_found_still_closes_mission_control_if_it_is_up(fake_quartz):
    keys = []
    m = mac(lambda pt: "com.apple.dock", keys)

    def mouse(kind, pt):
        raise RuntimeError("post failed")  # the very first pointer move fails; Mission Control was already opened

    m._mouse = mouse
    with pytest.raises(RuntimeError):
        m.add_space()
    assert keys == [53] and fake_quartz.warps == [(5.0, 5.0)]


def test_doctor_still_reports_the_fallback_when_the_primary_is_unreachable(monkeypatch, capsys):
    monkeypatch.setenv("JARVIS_LLM_BASE_URL", "http://127.0.0.1:9/v1")
    monkeypatch.setenv("JARVIS_MODEL", "m")
    monkeypatch.setenv("JARVIS_FALLBACK_BASE_URL", "http://127.0.0.1:10/v1")
    monkeypatch.delenv("JARVIS_FALLBACK_MODEL", raising=False)
    monkeypatch.setattr("jarvis.config.DEFAULT_ENV_FILES", ())
    assert cli.doctor() == 1
    out = capsys.readouterr().out
    assert "endpoint: FAIL" in out
    assert "fallback: FAIL" in out and "JARVIS_FALLBACK_MODEL" in out


def test_doctor_not_configured_fallback_mentions_an_ignored_symlinked_env(monkeypatch, capsys, tmp_path):
    real = tmp_path / "real.env"
    real.write_text("JARVIS_FALLBACK_MODEL=x\n")
    link = tmp_path / "model.env"
    link.symlink_to(real)
    monkeypatch.setattr("jarvis.config.DEFAULT_ENV_FILES", (link,))
    monkeypatch.setenv("JARVIS_LLM_BASE_URL", "http://127.0.0.1:9/v1")
    monkeypatch.setenv("JARVIS_MODEL", "m")
    for name in ("JARVIS_FALLBACK_BASE_URL", "JARVIS_FALLBACK_MODEL", "JARVIS_FALLBACK_API_KEY"):
        monkeypatch.delenv(name, raising=False)
    cli.doctor()
    out = capsys.readouterr().out
    assert "fallback: not configured" in out and "ignored symlinked config file: model.env" in out
