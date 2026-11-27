import shutil
import subprocess
import sys

import pytest

from jarvis import tools
from jarvis.agent import Agent
from jarvis.router import route_all
from jarvis.tools import Toolbox


def routed(said):
    r = route_all(said)
    return None if r is None else [(x.tool, next(iter(x.args.values()), None)) for x in r]


@pytest.mark.parametrize(
    "said,expected",
    [
        ("Volume up.", [("volume_step", "10")]),
        ("turn the volume down", [("volume_step", "-10")]),
        ("turn it up", [("volume_step", "10")]),
        ("Louder", [("volume_step", "10")]),
        ("quieter", [("volume_step", "-10")]),
        ("Set volume to 35%.", [("set_volume", "35")]),
        ("volume 50", [("set_volume", "50")]),
        ("set volume to fifty", [("set_volume", "fifty")]),
        ("Mute.", [("mute", "on")]),
        ("unmute", [("mute", "off")]),
        ("mute the sound", [("mute", "on")]),
        ("Open a new tab", [("tab_nav", "new_tab")]),  # tab_nav reads the front app: Chrome keeps its AppleScript
        ("new tab", [("tab_nav", "new_tab")]),
        ("close this tab", [("tab_nav", "close_tab")]),
        ("Close tab.", [("tab_nav", "close_tab")]),
        ("Refresh the page", [("chrome_tab", "reload")]),
        ("reload", [("chrome_tab", "reload")]),
        ("go back", [("chrome_tab", "back")]),
        ("open gmail and volume up", [("open_url", "https://mail.google.com/"), ("volume_step", "10")]),
    ],
)
def test_quick_command_routing(said, expected):
    assert routed(said) == expected


@pytest.mark.parametrize(
    "said",
    ["back", "turn the page", "mute my microphone please now and forever", "close this tab and that window",
     "I want volume to go up", "refresh my memory about the plan"],
)
def test_quick_patterns_do_not_swallow_other_speech(said):
    r = route_all(said)
    assert r is None or all(x.tool not in {"chrome_tab", "close_tab", "volume_step", "set_volume", "mute"} for x in r)


class Scripted:
    """Runner that answers osascript calls from a queue and records every call."""

    def __init__(self, *outs, rc=0):
        self.outs, self.calls, self.rc = list(outs), [], rc

    def __call__(self, argv):
        self.calls.append(argv)
        out = self.outs.pop(0) if self.outs else ""
        return subprocess.CompletedProcess(argv, self.rc, out, "boom" if self.rc else "")


def scripts(r):
    return [c[2] for c in r.calls if c[0] == "osascript"]


def test_set_volume_sets_and_unmutes():
    r = Scripted()
    res = Toolbox(r).set_volume("35")
    assert res.ok and res.text == "volume 35%"
    assert scripts(r) == ["set volume output volume 35\nset volume without output muted"]


@pytest.mark.parametrize("bad", ["101", "-5", "loud", "", "5; do shell script", "fifty five"])
def test_set_volume_rejects_bad_values_without_running_anything(bad):
    r = Scripted()
    assert not Toolbox(r).set_volume(bad).ok and r.calls == []


def test_set_volume_accepts_number_words_and_percent_sign():
    r = Scripted()
    assert Toolbox(r).set_volume("seventy").text == "volume 70%"
    assert Toolbox(r).set_volume("20%").text == "volume 20%"


@pytest.mark.parametrize(
    "now,delta,final", [(40, "10", 50), (95, "10", 100), (5, "-10", 0), (0, "-10", 0), (50, "+7", 57)]
)
def test_volume_step_clamps(now, delta, final):
    r = Scripted(str(now))
    res = Toolbox(r).volume_step(delta)
    assert res.ok and f"set volume output volume {final}" in scripts(r)[-1]


@pytest.mark.parametrize("bad", ["ten", "1.5", "", "10 20", "--5"])
def test_volume_step_rejects_bad_deltas(bad):
    r = Scripted()
    assert not Toolbox(r).volume_step(bad).ok and r.calls == []


def test_volume_step_fails_cleanly_when_volume_cannot_be_read():
    r = Scripted("missing value")
    res = Toolbox(r).volume_step("10")
    assert not res.ok and len(r.calls) == 1  # never guessed a level


def test_mute_and_unmute_scripts_and_validation():
    r = Scripted()
    tb = Toolbox(r)
    assert tb.mute("on").text == "muted" and tb.mute("off").text == "unmuted"
    assert scripts(r) == ["set volume with output muted", "set volume without output muted"]
    assert not tb.mute("maybe").ok


CHROME = "com.google.Chrome"


def test_chrome_tab_refuses_when_chrome_is_not_the_front_app():
    r = Scripted("ok")
    res = Toolbox(r, frontmost=lambda: "com.apple.Terminal")._chrome("close")
    assert not res.ok and "front app" in res.text and r.calls == []  # Chrome was never touched


@pytest.mark.parametrize("front", [None, "com.apple.loginwindow"])
def test_chrome_tab_also_refuses_when_the_front_app_is_unknown_or_locked(front):
    r = Scripted("ok")
    assert not Toolbox(r, frontmost=lambda: front).chrome_tab("new").ok and r.calls == []


@pytest.mark.parametrize("action", ["new", "reload", "back"])
def test_chrome_tab_runs_the_matching_script_when_chrome_is_in_front(action):
    r = Scripted("ok")
    res = Toolbox(r, frontmost=lambda: CHROME).chrome_tab(action)
    assert res.ok and res.text == f"{action} tab done"
    assert r.calls[0][:2] == ["osascript", "-e"] and r.calls[0][2] == tools._CHROME_ACTIONS[action]


def test_close_tab_runs_its_script_only_when_chrome_is_in_front():
    r = Scripted("ok")
    res = Toolbox(r, frontmost=lambda: CHROME)._chrome("close")
    assert res.ok and res.text == "close tab done" and r.calls[0][2] == tools._CHROME_ACTIONS["close"]


def test_the_model_can_neither_see_nor_call_close_tab():
    names = {s["function"]["name"] for s in Toolbox().schemas()}
    assert "close_tab" not in names and "chrome_tab" in names
    (schema,) = [s for s in Toolbox().schemas() if s["function"]["name"] == "chrome_tab"]
    assert schema["function"]["parameters"]["properties"]["action"]["enum"] == ["new", "reload", "back"]
    assert not Toolbox(Scripted("ok"), frontmost=lambda: CHROME).chrome_tab("close").ok  # not via the enum either


def test_close_tab_is_refused_when_the_llm_asks_for_it(cfg, fake_llm):
    r = Scripted("ok")
    fake_llm.replies = [fake_llm.tool_call("close_tab", {}), {"role": "assistant", "content": "cannot"}]
    from jarvis.llm import LLMClient

    Agent(LLMClient(cfg), Toolbox(r, frontmost=lambda: CHROME)).handle("please get rid of the tabs I am not using")
    assert r.calls == []  # never reached Chrome


def test_chrome_tab_not_running_and_errors_and_bad_actions():
    assert "not running" in Toolbox(Scripted("none"), frontmost=lambda: CHROME).chrome_tab("new").text
    assert not Toolbox(Scripted(rc=1), frontmost=lambda: CHROME).chrome_tab("new").ok
    r = Scripted()
    assert not Toolbox(r, frontmost=lambda: CHROME).chrome_tab("quit").ok and r.calls == []


def test_dry_run_touches_nothing():
    r = Scripted()
    tb = Toolbox(r, dry_run=True, frontmost=lambda: None)
    assert tb.set_volume("30").ok and tb.volume_step("10").ok and tb.mute("on").ok and tb._chrome("close").ok
    assert r.calls == []


def test_agent_runs_a_volume_command_without_the_model():
    r = Scripted("40")
    res = Agent(None, Toolbox(r)).handle("volume up")
    assert res.ok and res.calls == ['volume_step({"delta": "10"})'] and "volume 50%" in res.text


def test_llm_sees_the_new_tools():
    names = {s["function"]["name"] for s in Toolbox().schemas()}
    assert {"set_volume", "volume_step", "mute", "chrome_tab"} <= names


@pytest.mark.skipif(sys.platform != "darwin" or not shutil.which("osacompile"), reason="needs macOS osacompile")
@pytest.mark.parametrize("action", ["new", "close", "reload", "back"])
def test_chrome_action_scripts_compile(action, tmp_path):
    cp = subprocess.run(["osacompile", "-e", tools._CHROME_ACTIONS[action], "-o", str(tmp_path / "s.scpt")],
                        capture_output=True, text=True, timeout=30)  # fmt: skip
    assert cp.returncode == 0, cp.stderr
