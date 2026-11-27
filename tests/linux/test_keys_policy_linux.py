"""Key-chord policy on Linux: the Linux typer sends `cmd` as Ctrl, so the macOS refuse/confirm tables must judge the
chord that is actually sent. Plus the Linux-only dangerous chords (VT switch, X kill, lock, SysRq)."""

import itertools

import pytest

from jarvis.screen import keys
from jarvis.screen.keys import Chord, assess, parse_chord

FIREFOX = ("Firefox", "firefox")


def verdict(spoken, app=FIREFOX):
    c = parse_chord(spoken)
    assert c is not None, spoken
    return assess(c, *app)


# --- exact verdicts ---------------------------------------------------------------------------
@pytest.mark.parametrize("spoken,kind", [
    ("control q", "confirm"),
    ("control w", "confirm"),
    ("control shift q", "refuse"),
    ("control shift w", "confirm"),
    ("control option w", "confirm"),
    ("control delete", "confirm"),
    ("control option shift delete", "refuse"),
    ("control option escape", "confirm"),
    ("command control q", "refuse"),
    ("command q", "confirm"),
    ("control option delete", "refuse"),
    ("control option forward delete", "refuse"),
    ("control option l", "refuse"),
    ("control c", "allow"),
    ("control s", "allow"),
    ("control option t", "allow"),
])
def test_exact_verdicts(spoken, kind):
    assert verdict(spoken).kind == kind, spoken


@pytest.mark.parametrize("n", range(1, 13))
@pytest.mark.parametrize("extra", ["", "shift "])
def test_ctrl_alt_function_keys_are_refused(n, extra):
    assert verdict(f"control option {extra}f{n}").kind == "refuse"
    assert verdict(f"command option {extra}f{n}").kind == "refuse"  # sent as Ctrl+Alt+Fn too


def test_ctrl_alt_f_keys_have_a_reason():
    assert "console" in verdict("control option f3").reason


# --- verdict equals the macOS verdict of the `cmd` twin ---
MAC_EQUIV = ["q", "w", "shift q", "shift w", "option w", "delete", "shift delete", "option escape",
             "option shift q", "option shift delete", "c", "a"]


@pytest.mark.parametrize("tail", MAC_EQUIV)
def test_ctrl_gets_the_verdict_of_cmd(tail, monkeypatch):
    on_linux = verdict(f"control {tail}")
    monkeypatch.setenv("JARVIS_PLATFORM", "macos")
    mac = verdict(f"command {tail}")
    assert (on_linux.kind, on_linux.reason) == (mac.kind, mac.reason)
    monkeypatch.setenv("JARVIS_PLATFORM", "x11")
    assert verdict(f"command {tail}").kind == mac.kind


def _perms(words):
    return [" ".join(p) for p in itertools.permutations(words)]


@pytest.mark.parametrize("mods,key,kind", [
    (["control", "shift"], "q", "refuse"),
    (["ctrl", "shift"], "q", "refuse"),
    (["cmd", "shift"], "q", "refuse"),
    (["command", "control", "shift"], "q", "refuse"),
    (["control", "alt"], "delete", "refuse"),
    (["control", "option"], "forward delete", "refuse"),
    (["ctrl", "alt"], "f5", "refuse"),
    (["alt", "control"], "l", "refuse"),
    (["control", "option", "shift"], "delete", "refuse"),
])
def test_modifier_order_and_synonyms_never_weaken(mods, key, kind):
    for order in _perms(mods):
        for spelling in (order, order.upper(), order.replace(" ", "+"), order.replace(" ", "-")):
            assert verdict(f"{spelling} {key}".replace("+ ", "+")).kind == kind, spelling


@pytest.mark.parametrize("spoken", ["Control Q", "CONTROL+Q", "ctrl+q", "cmd+q", "command q", "COMMAND Q"])
def test_q_synonyms_all_confirm(spoken):
    assert verdict(spoken).kind == "confirm"


def test_unparsed_super_phrasings_never_reach_the_backend():
    for s in ("super l", "windows l", "meta l", "super q", "windows q"):
        assert parse_chord(s) is None


# --- chords built directly (defensive: assess normalises what it is given) ---
@pytest.mark.parametrize("mods,key,kind", [
    (("super",), "l", "refuse"),
    (("meta",), "l", "refuse"),
    (("windows",), "l", "refuse"),
    (("SUPER",), "L", "refuse"),
    (("super", "shift"), "l", "refuse"),
    (("opt",), "sysrq", "refuse"),
    (("alt",), "sysrq", "refuse"),
    (("ctrl", "opt"), "sysrq", "refuse"),
    (("super",), "q", "confirm"),
    (("super",), "w", "confirm"),
    (("super", "shift"), "q", "confirm"),
    (("super", "shift"), "e", "confirm"),
    (("super",), "t", "allow"),
    (("CONTROL",), "Q", "confirm"),
    (("Control", "Shift"), "Q", "refuse"),
])
def test_direct_chords(mods, key, kind):
    assert assess(Chord(mods, key), *FIREFOX).kind == kind


# --- terminal and non-terminal --------------------------------------------------------------------------------------
def test_ctrl_w_in_a_terminal_says_what_it_closes():
    for bundle, reason in keys.CLOSE_IN_TERMINAL.items():
        v = assess(parse_chord("control w"), "Terminal", bundle)
        assert (v.kind, v.reason) == ("confirm", reason)
        assert assess(parse_chord("command w"), "Terminal", bundle).reason == reason


def test_ctrl_w_in_a_linux_terminal_still_confirms():
    assert assess(parse_chord("control w"), "GNOME Terminal", "gnome-terminal-server").kind == "confirm"


def test_ctrl_alt_f1_refused_in_every_app():
    for app in (FIREFOX, ("XTerm", "xterm"), ("", ""), ("Terminal", "com.apple.terminal")):
        assert assess(parse_chord("control option f1"), *app).kind == "refuse"


def test_return_rules_still_apply_after_normalisation():
    assert assess(parse_chord("return"), *FIREFOX).kind == "confirm"
    assert assess(parse_chord("control return"), *FIREFOX).kind == "confirm"


# --- macOS parity ---------------------------------------------------------------------------------------------------
@pytest.mark.parametrize("spoken,kind,reason", [
    ("command q", "confirm", "it quits the app"),
    ("command shift q", "refuse", "that logs you out"),
    ("command control q", "refuse", "that locks the screen"),
    ("command option shift q", "refuse", "that logs you out at once"),
    ("command w", "confirm", "it closes the window"),
    ("command delete", "confirm", "it deletes"),
    ("command option escape", "confirm", "it opens Force Quit"),
    ("command control a", "confirm", "command with control is used for system shortcuts"),
])
def test_macos_verdicts_unchanged(spoken, kind, reason, monkeypatch):
    monkeypatch.setenv("JARVIS_PLATFORM", "macos")
    v = verdict(spoken)
    assert (v.kind, v.reason) == (kind, reason)


@pytest.mark.parametrize("spoken", ["control q", "control w", "control shift q", "control option delete",
                                    "control option f1", "control option l", "control c", "control option t"])
def test_macos_treats_control_as_before(spoken, monkeypatch):
    monkeypatch.setenv("JARVIS_PLATFORM", "macos")
    assert verdict(spoken).kind == "allow"


def test_macos_ignores_linux_only_chords(monkeypatch):
    monkeypatch.setenv("JARVIS_PLATFORM", "macos")
    for s in ("control option f1", "control option delete", "control option l"):
        assert verdict(s).kind == "allow"
    assert assess(Chord(("super",), "l"), *FIREFOX).kind == "allow"
