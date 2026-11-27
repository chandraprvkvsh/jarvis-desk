"""Linux honesty round: the cause named for a missing window tool, the microphone check that follows
JARVIS_AUDIO_BACKEND, no macOS wording on Linux, an accurate window/desktop refusal, and no tab commands that cannot
run. The matching macOS text is pinned by tests/test_macos_wording_snapshot.py."""

from __future__ import annotations

import re
from pathlib import Path

import pytest
from linux_helpers import FakeRun

from jarvis import cli
from jarvis import platform as plat
from jarvis.agent import Agent, system_prompt
from jarvis.linux.desktops import LinuxDesktopBackend, LinuxDesktops
from jarvis.linux.windows import LinuxWindows
from jarvis.screen import keys
from jarvis.tools import _HELP, Toolbox, _help_text

BANNED = ("Mac", "macOS", "Finder", "Siri", "Spotlight", "Accessibility access")


def banned_in(text: str) -> list[str]:
    return [w for w in BANNED if re.search(rf"(?<![A-Za-z]){re.escape(w)}", text)]


class P:
    def __init__(self, x=True):
        self._x = x

    def atspi(self):
        return (True, "")

    def ydotool_ready(self):
        return (True, "")

    def x_reachable(self):
        return self._x


def caps(kind, display, tools, x=True):
    s = plat.Session(kind, display, "wayland-0" if kind == "wayland" else "", kind)
    got = plat.capabilities(s, which=lambda n: "/usr/bin/" + n if n in tools else None, probes=P(x))
    return {c.feature: c for c in got}


# --- bug 1: the true cause of "windows unavailable" -----------------------------------------------------------------
def test_display_set_but_tools_missing_blames_the_tools_not_the_display():
    for feature in ("windows", "desktops"):
        c = caps("x11", ":0", {"gio", "xdg-open"}, x=False)[feature]
        assert c.status == "unavailable"
        assert "no X display" not in c.detail and "not installed" in c.detail and "wmctrl" in c.detail
        assert "sudo apt install wmctrl" in c.hint


def test_no_display_is_reported_as_no_display():
    c = caps("x11", "", {"wmctrl", "xdotool"}, x=False)["windows"]
    assert "DISPLAY is not set" in c.detail and "not installed" not in c.detail


def test_wayland_without_xwayland_says_native_windows_are_invisible():
    c = caps("wayland", "", {"wmctrl", "xdotool"}, x=False)["windows"]
    assert "native Wayland windows" in c.detail and "not installed" not in c.detail


def test_wayland_with_display_but_tools_missing_blames_the_tools():
    c = caps("wayland", ":0", set(), x=False)["windows"]
    assert "not installed" in c.detail and "no X display" not in c.detail and "apt install wmctrl" in c.hint


def test_tools_present_but_display_does_not_answer():
    c = caps("x11", ":0", {"wmctrl", "xdotool"}, x=False)["windows"]
    assert "did not answer" in c.detail and ":0" in c.detail


# --- bug 2: the microphone check follows JARVIS_AUDIO_BACKEND --------------------------------------------------------
ARECORD_L = ("**** List of CAPTURE Hardware Devices ****\n"
             "card 0: PCH [HDA Intel PCH], device 0: ALC269 Analog [ALC269 Analog]\n"
             "  Subdevices: 1/1\n"
             "card 1: Mic [USB Mic], device 0: USB Audio [USB Audio]\n")


def mic(env, run=None, sd=None, monkeypatch=None):
    if sd is not None:
        monkeypatch.setattr(cli, "_mic_inputs", sd)
    return cli._mic_status(env=env, files=(), run=run or FakeRun())


def test_arecord_backend_probes_arecord_not_sounddevice(monkeypatch):
    def boom():
        raise AssertionError("sounddevice must not be imported for arecord")

    run = FakeRun({("arecord", "-l"): (0, ARECORD_L, "")})
    ok, line = mic({"JARVIS_AUDIO_BACKEND": "arecord"}, run, boom, monkeypatch)
    assert run.argvs == [["arecord", "-l"]]
    assert ok and "2 input devices" in line and "arecord" in line and "voice extras" not in line


def test_arecord_with_no_cards_says_not_found(monkeypatch):
    ok, line = mic({"JARVIS_AUDIO_BACKEND": "arecord"}, FakeRun({("arecord", "-l"): (0, "no soundcards found...", "")}))
    assert not ok and "NOT FOUND" in line


def test_arecord_missing_gives_apt_hint():
    run = FakeRun({("arecord", "-l"): (127, "", "arecord: not installed")})
    ok, line = mic({"JARVIS_AUDIO_BACKEND": "arecord"}, run)
    assert not ok and "arecord is not installed" in line and "alsa-utils" in line and "voice extras" not in line


def test_pw_record_backend_probes_pw_record(monkeypatch):
    run = FakeRun({("pw-record", "--help"): (0, "pw-record [options] [<file>|-]", "")})
    ok, line = mic({"JARVIS_AUDIO_BACKEND": "pw-record"}, run, lambda: pytest.fail("no sounddevice"), monkeypatch)
    assert run.argvs == [["pw-record", "--help"]]
    assert ok and "pw-record" in line and "voice extras" not in line


def test_pw_record_missing_gives_apt_hint():
    ok, line = mic({"JARVIS_AUDIO_BACKEND": "pw-record"}, FakeRun({("pw-record", "--help"): (127, "", "")}))
    assert not ok and "pw-record is not installed" in line and "pipewire" in line


def test_sounddevice_backend_lists_devices(monkeypatch):
    run = FakeRun()
    ok, line = mic({}, run, lambda: ["Mic A"], monkeypatch)
    assert ok and "1 input device" in line and run.calls == []


def test_sounddevice_module_missing_is_said_precisely(monkeypatch):
    def gone():
        raise ModuleNotFoundError("No module named 'sounddevice'")

    ok, line = mic({"JARVIS_AUDIO_BACKEND": "sounddevice"}, None, gone, monkeypatch)
    assert not ok and "sounddevice" in line and "pip install" in line and "voice extras" not in line


def test_portaudio_library_missing_is_said_precisely(monkeypatch):
    def nolib():
        raise OSError("PortAudio library not found")

    ok, line = mic({}, None, nolib, monkeypatch)
    assert not ok and "libportaudio2" in line


def test_auto_falls_back_to_arecord_when_sounddevice_fails(monkeypatch):
    def gone():
        raise ModuleNotFoundError("sounddevice")

    run = FakeRun({("arecord", "-l"): (0, ARECORD_L, "")})
    ok, line = mic({"JARVIS_AUDIO_BACKEND": "auto"}, run, gone, monkeypatch)
    assert ok and "arecord" in line and run.argvs == [["arecord", "-l"]]


def test_auto_uses_sounddevice_first(monkeypatch):
    run = FakeRun()
    ok, line = mic({"JARVIS_AUDIO_BACKEND": "auto"}, run, lambda: ["m"], monkeypatch)
    assert ok and run.calls == [] and "1 input device" in line


def test_auto_with_nothing_working_names_every_tool(monkeypatch):
    def gone():
        raise ModuleNotFoundError("sounddevice")

    run = FakeRun({("arecord", "-l"): (127, "", ""), ("pw-record", "--help"): (127, "", "")})
    ok, line = mic({"JARVIS_AUDIO_BACKEND": "auto"}, run, gone, monkeypatch)
    assert not ok and "sounddevice" in line and "arecord" in line and "pw-record" in line


def test_bad_backend_value_is_reported():
    ok, line = mic({"JARVIS_AUDIO_BACKEND": "alsa; rm"}, FakeRun())
    assert not ok and "JARVIS_AUDIO_BACKEND" in line


def test_doctor_other_uses_the_backend_probe(monkeypatch, capsys):
    monkeypatch.setenv("JARVIS_AUDIO_BACKEND", "arecord")
    monkeypatch.setattr(cli, "_mic_files", ())
    monkeypatch.setattr(cli, "_mic_run", FakeRun({("arecord", "-l"): (0, ARECORD_L, "")}))
    monkeypatch.setattr(cli, "_mic_inputs", lambda: pytest.fail("sounddevice must not be used"))
    cli._doctor_other()
    out = capsys.readouterr().out
    assert "microphone: ok" in out and "arecord" in out and "voice extras" not in out


def _doctor_other_out(monkeypatch, capsys, apps):
    monkeypatch.setattr(cli, "_mic_inputs", lambda: [])
    monkeypatch.setattr("jarvis.apps.installed_apps", lambda *a, **k: apps)
    cli._doctor_other()
    return capsys.readouterr().out


def test_doctor_other_lists_the_linux_terminals_it_finds(monkeypatch, capsys):
    out = _doctor_other_out(monkeypatch, capsys, {"xterm": "XTerm", "gnome-terminal": "Terminal", "firefox": "Firefox"})
    assert "terminals: " in out and "XTerm" in out and "none of the known terminal apps" not in out
    assert "Firefox" not in out.split("terminals:")[1].splitlines()[0]


def test_doctor_other_says_so_when_no_terminal_is_installed(monkeypatch, capsys):
    out = _doctor_other_out(monkeypatch, capsys, {"firefox": "Firefox"})
    assert "terminals: none of the known terminal apps found" in out


# --- bug 3: wording ----------------------------------------------------------------------------------------------
@pytest.fixture(params=["x11", "wayland"])
def linux_tb(request, monkeypatch, runner):
    monkeypatch.setenv("JARVIS_PLATFORM", request.param)
    return Toolbox(runner=runner, dry_run=True)


def walk_strings(obj):
    if isinstance(obj, str):
        yield obj
    elif isinstance(obj, dict):
        for v in obj.values():
            yield from walk_strings(v)
    elif isinstance(obj, list):
        for v in obj:
            yield from walk_strings(v)


def test_no_mac_wording_in_tool_descriptions_or_schemas_on_linux(linux_tb):
    bad = {t.name: banned_in(s) for t in linux_tb.tools.values() for s in walk_strings(t.schema()) if banned_in(s)}
    assert bad == {}


def test_linux_tool_descriptions_are_accurate(linux_tb):
    d = {n: t.description for n, t in linux_tb.tools.items()}
    assert d["open_app"].startswith("Open or focus an application by name")
    assert d["set_volume"] == "Set the system output volume to a percentage from 0 to 100."
    assert d["mute"] == "Mute ('on') or unmute ('off') the system output."
    assert d["open_folder"].startswith("Open a folder in the file manager")
    assert d["goto_desktop"].startswith("Switch to another virtual desktop (workspace)")
    assert "Chrome" not in d["open_url"]


def test_system_prompt_has_no_mac_wording_on_linux(monkeypatch):
    monkeypatch.setenv("JARVIS_PLATFORM", "x11")
    assert banned_in(system_prompt()) == []


def test_help_has_no_mac_wording_and_fits_on_linux(monkeypatch):
    monkeypatch.setenv("JARVIS_PLATFORM", "x11")
    from jarvis.agent import MAX_REPLY_LINE

    for kind in _HELP:
        text = _help_text(kind).format(wake="hey computer")
        assert banned_in(text) == [] and "iTerm" not in text and "Terminal and" not in text, kind
        assert len(text) <= MAX_REPLY_LINE, (kind, len(text))
        assert not re.search(r"\bcommand\b", text.lower()), kind


def test_help_advertises_no_unavailable_tools_on_linux(monkeypatch):
    monkeypatch.setenv("JARVIS_PLATFORM", "x11")
    root = _help_text("").format(wake="jarvis")
    assert "next tab" not in root and "terminal two" not in root
    assert "tab" not in _help_text("browser").lower()
    assert "not available" in _help_text("tab")
    # every chord the help suggests is one the parser accepts
    for kind in _HELP:
        for item in re.split(r"[;:]", _help_text(kind).rstrip(".")):
            if item.strip().startswith("press "):
                assert keys.parse_chord(item.strip()[6:]) is not None, item


def test_dry_run_shows_the_real_chord_on_linux(linux_tb):
    assert linux_tb.press_keys("cmd+w").text == "[dry-run] press ctrl+w (would ask to confirm)"
    assert linux_tb.press_keys("command c").text == "[dry-run] press ctrl+c"
    assert linux_tb.press_keys("cmd+shift+t").text == "[dry-run] press ctrl+shift+t"
    assert linux_tb.press_keys("option left").text == "[dry-run] press alt+left"
    assert banned_in(linux_tb.press_keys("cmd+z").text) == [] and "command" not in linux_tb.press_keys("cmd+s").text


def test_show_heard_and_vision_help_are_platform_correct_on_linux(monkeypatch, capsys):
    monkeypatch.setenv("JARVIS_PLATFORM", "x11")
    with pytest.raises(SystemExit):
        cli.main(["--help"])
    out = " ".join(capsys.readouterr().out.split())
    assert "Screen Recording" not in out and "launchd" not in out
    assert "journal" in out and "grim" in out and "scrot" in out


def test_finder_opens_the_file_manager_on_linux(runner, monkeypatch):
    tb = Toolbox(runner=runner)
    monkeypatch.setattr(plat, "make_launcher", lambda: type("L", (), {"app_argv": lambda self, n: None})())
    r = tb.open_app("Finder")
    assert r.ok and "Finder" not in r.text
    assert runner.calls == [["xdg-open", str(Path.home())]]


def test_unknown_app_still_fails_on_linux(runner, monkeypatch):
    monkeypatch.setattr(plat, "make_launcher", lambda: type("L", (), {"app_argv": lambda self, n: None})())
    assert not Toolbox(runner=runner).open_app("Frobnicator").ok and runner.calls == []


# --- bug 4: an accurate refusal for windows and desktops -----------------------------------------------------------
def refusal(tb, tool, **kw):
    r = tb.tools[tool].fn(**kw)
    assert not r.ok
    return r


@pytest.mark.session("wayland")
def test_wayland_list_windows_without_tools_names_the_tools_and_the_session(runner):
    dead = LinuxWindows(FakeRun({("wmctrl",): (127, "", "")}))
    r = refusal(Toolbox(runner=runner, windows=dead), "list_windows", app="terminals")
    assert "wmctrl" in r.text and "not installed" in r.text and "Wayland" in r.text
    assert banned_in(r.text + r.spoken) == [] and "ydotool" not in r.text and "Typing" not in r.text


@pytest.mark.session("wayland")
def test_wayland_without_xwayland_explains_native_windows(runner, monkeypatch):
    monkeypatch.delenv("DISPLAY", raising=False)
    dead = LinuxWindows(FakeRun({("wmctrl",): (1, "", "Cannot open display")}))
    r = refusal(Toolbox(runner=runner, windows=dead), "list_windows", app="")
    assert "native Wayland windows cannot be listed" in r.text and "ydotool" not in r.text


def test_x11_tools_present_but_display_dead(runner):
    dead = LinuxWindows(FakeRun({("wmctrl",): (1, "", "Cannot open display")}))
    r = refusal(Toolbox(runner=runner, windows=dead), "list_windows", app="")
    assert "did not answer" in r.text and "not installed" not in r.text and "Accessibility" not in r.text


@pytest.mark.session("wayland")
def test_wayland_list_desktops_does_not_blame_input_control(runner):
    run = FakeRun({("wmctrl",): (127, "", "")})
    tb = Toolbox(runner=runner, desktops=LinuxDesktops(LinuxDesktopBackend(run)), trusted=lambda: False)
    r = refusal(tb, "list_desktops")
    assert "wmctrl" in r.text and "not installed" in r.text
    assert "ydotool" not in r.text and "Accessibility" not in r.text and "Input control" not in r.spoken


def test_desktops_work_on_linux_without_input_control(runner):
    run = FakeRun({("wmctrl", "-d"): (0, "0  * DG: 1920x1080  VP: 0,0  WA: 0,0 1920x1080  one\n"
                                          "1  - DG: 1920x1080  VP: N/A  WA: 0,0 1920x1080  two\n", "")})
    tb = Toolbox(runner=runner, desktops=LinuxDesktops(LinuxDesktopBackend(run)), trusted=lambda: False)
    r = tb.list_desktops()
    assert r.ok and "2" in r.text


# --- bug 5: tab commands are not claimed on Linux -------------------------------------------------------------------
@pytest.mark.parametrize("said", ["next tab", "close tab", "new tab", "tab three", "next pane", "split"])
def test_tab_commands_say_not_available_on_linux(said, runner, monkeypatch):
    monkeypatch.setenv("JARVIS_PLATFORM", "x11")
    pressed = []
    tb = Toolbox(runner=runner, key_sender=pressed.append, trusted=lambda: True,
                 front_app=lambda: ("Firefox", "firefox"))
    res = Agent(None, tb).handle(said)
    assert not res.ok and "not available on Linux (X11) yet" in res.text
    assert "tab nav" not in res.text and pressed == [] and runner.calls == []


def test_tab_commands_dry_run_does_not_claim_success_on_linux(runner):
    r = Toolbox(runner=runner, dry_run=True).tab_nav("next_tab")
    assert not r.ok and "not available on Linux (X11) yet" in r.text


class _EmptyX:
    """An X window backend that works but sees no windows (the usual case for native apps on Wayland)."""

    def trusted(self):
        return True

    def screens(self):
        from jarvis.windows import Rect

        return [Rect(0, 0, 1920, 1080)]

    def windows(self, bundles, name):
        return []


@pytest.mark.session("wayland")
def test_wayland_empty_window_list_does_not_claim_nothing_is_open(runner):
    r = Toolbox(runner=runner, windows=_EmptyX()).tools["list_windows"].fn(app="terminals")
    assert not r.ok
    assert "wayland" in r.text.lower() and "native" in r.text.lower(), r.text
    assert "no terminals are open" not in r.text.lower()


@pytest.mark.session("x11")
def test_x11_empty_window_list_keeps_the_plain_message(runner):
    r = Toolbox(runner=runner, windows=_EmptyX()).tools["list_windows"].fn(app="terminals")
    assert not r.ok and "open on this desktop" in r.text and "wayland" not in r.text.lower()
