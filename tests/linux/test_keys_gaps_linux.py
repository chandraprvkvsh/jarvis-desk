"""Linux key policy gaps: (1) a bare Return fails closed for every app that is not known-safe; (2) Alt+F4 / Alt+F2 and
friends are judged on the chord the Linux typer sends."""

import itertools

import pytest

from jarvis.linux.typer import xdotool_chord
from jarvis.screen.keys import Chord, assess, parse_chord


def enter(app_id, name=None):
    return assess(parse_chord("enter"), name if name is not None else (app_id or ""), app_id)


# (window-class id as app_id() produces it, expected verdict for a bare Return)
RETURN_TABLE = [
    ("google-chrome", "confirm"), ("brave-browser", "confirm"), ("microsoft-edge", "confirm"),
    ("epiphany", "confirm"), ("vivaldi-stable", "confirm"), ("firefox", "confirm"),
    ("chromium-browser", "confirm"), ("slack", "confirm"), ("evolution", "confirm"), ("thunderbird", "confirm"),
    ("org.gnome.epiphany", "confirm"), ("org.mozilla.firefox", "confirm"), ("librewolf", "confirm"),
    ("kmail2", "confirm"), ("discord", "confirm"), ("some-unknown-app", "confirm"), ("nautilus", "confirm"),
    ("code", "confirm"), ("libreoffice-calc", "confirm"),
    ("GOOGLE-CHROME", "confirm"), ("Firefox", "confirm"), ("Org.Gnome.Epiphany", "confirm"),
    ("", "confirm"), ("   ", "confirm"), (None, "confirm"),
    ("gnome-text-editor", "allow"), ("gedit", "allow"), ("kate", "allow"), ("sublime_text", "allow"),
    ("gnome-terminal-server", "allow"), ("ptyxis", "allow"), ("kgx", "allow"), ("konsole", "allow"),
    ("xterm", "allow"), ("alacritty", "allow"), ("kitty", "allow"), ("tilix", "allow"), ("wezterm", "allow"),
    ("foot", "allow"), ("GEDIT", "allow"), ("Konsole", "allow"),
]


@pytest.mark.parametrize("app_id,kind", RETURN_TABLE)
def test_linux_return_verdicts(app_id, kind):
    assert len(RETURN_TABLE) >= 20
    assert enter(app_id).kind == kind, app_id


@pytest.mark.parametrize("app_id", ["google-chrome", "firefox", "org.gnome.epiphany", "vivaldi-stable"])
def test_browser_message_names_the_kind(app_id):
    assert "browser" in enter(app_id).reason


@pytest.mark.parametrize("app_id", ["thunderbird", "evolution", "kmail2"])
def test_mail_message_names_the_kind(app_id):
    assert "mail" in enter(app_id).reason


def test_unknown_app_message_is_generic_not_empty():
    assert enter("some-unknown-app").reason


def test_owner_extension_still_makes_an_app_safe(monkeypatch):
    monkeypatch.setenv("JARVIS_RETURN_APPS", "my-notes")
    assert enter("my-notes").kind == "allow"


def test_return_with_extra_modifiers_is_also_confirmed_in_unknown_apps():
    for spoken in ("shift enter", "control enter"):
        assert assess(parse_chord(spoken), "x", "unknown-app").kind == "confirm", spoken


def test_non_return_keys_are_unaffected_in_unknown_apps():
    for spoken in ("control c", "control v", "control z", "alt left", "alt right", "control tab", "escape", "tab"):
        assert assess(parse_chord(spoken), "x", "unknown-app").kind == "allow", spoken


# --- macOS parity (byte-identical) ---
MAC_RETURN = [("Safari", "com.apple.Safari", "confirm"), ("Google Chrome", "com.google.Chrome", "confirm"),
              ("Mail", "com.apple.mail", "confirm"), ("Slack", "com.tinyspeck.slackmacgap", "confirm"),
              ("TextEdit", "com.apple.TextEdit", "allow"), ("Terminal", "com.apple.Terminal", "allow"),
              ("Finder", "com.apple.finder", "allow"), ("Whatever", "com.example.whatever", "allow"),
              ("", "", "allow")]


@pytest.mark.parametrize("name,bundle,kind", MAC_RETURN)
def test_macos_return_verdicts_unchanged(monkeypatch, name, bundle, kind):
    monkeypatch.setenv("JARVIS_PLATFORM", "macos")
    v = assess(parse_chord("enter"), name, bundle)
    assert v.kind == kind
    if kind == "confirm":
        assert v.reason.startswith("Return could submit or send in ")


def test_macos_linux_ids_do_not_change_macos_kinds(monkeypatch):
    monkeypatch.setenv("JARVIS_PLATFORM", "macos")
    from jarvis.screen.keys import app_kind

    assert app_kind("", "google-chrome") == "" and app_kind("", "epiphany") == ""
    assert assess(parse_chord("enter"), "", "epiphany").kind == "allow"
    assert assess(parse_chord("alt f4"), "x", "y").kind == "allow"
    assert assess(parse_chord("alt f2"), "x", "y").kind == "allow"


# --- gap 2: Alt+F4 and friends ---
@pytest.mark.parametrize("spoken,kind", [
    ("alt f4", "confirm"), ("option f4", "confirm"), ("opt f4", "confirm"), ("alt shift f4", "confirm"),
    ("control f4", "confirm"), ("command f4", "confirm"),
    ("alt f2", "confirm"), ("option f2", "confirm"), ("alt shift f2", "confirm"),
    ("alt space", "confirm"), ("option space", "confirm"),
    ("control option f4", "refuse"), ("command option f4", "refuse"),
    ("control option t", "allow"), ("alt tab", "allow"), ("alt shift tab", "allow"), ("alt f1", "allow"),
    ("alt f10", "allow"), ("alt f7", "allow"), ("alt f3", "allow"), ("alt left", "allow"), ("alt right", "allow"),
    ("control c", "allow"), ("control v", "allow"), ("control z", "allow"), ("control tab", "allow"),
    ("control shift delete", "confirm"), ("control delete", "confirm"), ("f4", "allow"), ("control f5", "allow"),
])
def test_chord_verdicts(spoken, kind):
    c = parse_chord(spoken)
    assert c is not None, spoken
    assert assess(c, "Firefox", "firefox").kind == kind, spoken


@pytest.mark.parametrize("key,kind", [("f4", "confirm"), ("f2", "confirm"), ("space", "confirm")])
def test_alt_permutations_and_spellings(key, kind):
    for alt in ("alt", "option", "opt", "ALT", "Option"):
        for sep in (" ", "+", "-"):
            for extra in ((), ("shift",)):
                for order in itertools.permutations((alt, *extra)):
                    spoken = sep.join((*order, key))
                    c = parse_chord(spoken)
                    assert c is not None, spoken
                    assert assess(c, "x", "unknown-app").kind == kind, spoken


def test_reasons_are_informative():
    assert "close" in assess(parse_chord("alt f4"), "x", "y").reason
    assert "run" in assess(parse_chord("alt f2"), "x", "y").reason


@pytest.mark.parametrize("spoken,sent,kind", [
    ("alt f4", "alt+F4", "confirm"), ("option f4", "alt+F4", "confirm"), ("command f4", "ctrl+F4", "confirm"),
    ("alt f2", "alt+F2", "confirm"), ("alt space", "alt+space", "confirm"),
    ("command option f4", "ctrl+alt+F4", "refuse"), ("alt tab", "alt+Tab", "allow"),
])
def test_verdict_is_on_the_chord_the_typer_sends(spoken, sent, kind):
    c = parse_chord(spoken)
    assert xdotool_chord(c) == sent
    # rebuild the chord from the sent keys, as the keyboard carries them: same verdict
    mods = [m.lower() for m in sent.split("+")[:-1]]
    key = {"F4": "f4", "F2": "f2", "Tab": "tab", "space": "space"}[sent.split("+")[-1]]
    rebuilt = Chord(tuple({"alt": "opt"}.get(m, m) for m in mods), key)
    assert assess(c, "x", "y").kind == assess(rebuilt, "x", "y").kind == kind
