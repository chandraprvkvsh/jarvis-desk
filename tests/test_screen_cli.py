"""The screen feature at the command line: --vision, --no-screen, `click ...` in text mode, and the doctor section."""

import os

import pytest
from test_screen_controller import FakeScreen, el

from jarvis import cli
from jarvis.screen import ax, vision
from jarvis.screen.controller import ScreenController
from jarvis.tools import Toolbox


def _use_fake(monkeypatch, screen):
    """Make cli.main build its Toolbox around a fake backend (what Toolbox(screen=...) is for)."""
    real = cli.Toolbox
    monkeypatch.setattr(cli, "Toolbox", lambda **kw: real(**{**kw, "screen": kw.get("screen") or screen}))


def test_click_dry_run_says_what_it_would_click(monkeypatch, capsys):
    fake = FakeScreen([el("Button", "Compose", 10, 10), el("Button", "Archive", 100, 10)])
    _use_fake(monkeypatch, ScreenController(fake, dry_run=True, clock=lambda: 0.0))
    assert cli.main(["click", "compose", "--dry-run", "--offline"]) == 0
    out = capsys.readouterr().out
    assert "Would click" in out and "Compose" in out and "Mail" in out
    assert fake.pressed == [] and fake.clicked == []


def test_click_send_dry_run_still_asks_first(monkeypatch, capsys):
    """A risky label is confirmed before anything, even in --dry-run: the one-shot command prints the question."""
    fake = FakeScreen([el("Button", "Send", 10, 10)])
    _use_fake(monkeypatch, ScreenController(fake, dry_run=True, clock=lambda: 0.0))
    assert cli.main(["click send", "--dry-run", "--offline"]) == 1
    assert "confirm" in capsys.readouterr().out.lower() and fake.pressed == []


def test_no_screen_refuses_without_reading_the_screen(monkeypatch, capsys):
    fake = FakeScreen([el("Button", "Compose", 10, 10)])
    _use_fake(monkeypatch, ScreenController(fake, clock=lambda: 0.0))  # would work if --no-screen did not win
    assert cli.main(["click compose", "--no-screen", "--offline"]) == 1
    assert "switched off" in capsys.readouterr().out and fake.reads == 0 and fake.pressed == []


def test_no_screen_leaves_other_commands_alone(monkeypatch, capsys):
    seen = {}
    real = cli.Toolbox

    def spy(**kw):
        seen.update(kw)
        return real(**kw)

    monkeypatch.setattr(cli, "Toolbox", spy)
    cli.main(["help", "--offline", "--dry-run", "--no-screen"])
    assert seen["screen"] is not None and isinstance(seen["screen"], cli._ScreenOff)
    assert capsys.readouterr().out.strip()


def test_vision_flag_sets_the_env_for_this_run(monkeypatch):
    monkeypatch.delenv("JARVIS_SCREEN_VISION", raising=False)
    cli.main(["help", "--offline", "--dry-run", "--vision"])
    assert os.environ["JARVIS_SCREEN_VISION"] == "1"
    assert Toolbox().screen.vision is True  # what Toolbox.screen builds from the env (no pyobjc needed to build it)


def test_without_vision_flag_the_env_is_untouched(monkeypatch):
    monkeypatch.delenv("JARVIS_SCREEN_VISION", raising=False)
    cli.main(["help", "--offline", "--dry-run"])
    assert "JARVIS_SCREEN_VISION" not in os.environ


def test_help_text_mentions_screen_recording(capsys):
    with pytest.raises(SystemExit):
        cli.main(["--help"])
    out = " ".join(capsys.readouterr().out.split())
    assert "--vision" in out and "Screen Recording" in out and "--no-screen" in out


# --- doctor -------------------------------------------------------------------------------------------------
def _doctor_screen(monkeypatch, capsys, trusted, recording, front):
    monkeypatch.setattr(ax, "trusted", lambda: trusted)
    monkeypatch.setattr(vision, "screen_capture_allowed", lambda: recording)
    monkeypatch.setattr(ax, "frontmost_app", lambda: front)
    cli._doctor_screen()
    return capsys.readouterr().out


def test_doctor_all_granted_and_app_allowed(monkeypatch, capsys):
    for k in ("JARVIS_SCREEN_APPS", "JARVIS_SCREEN_DENY"):
        monkeypatch.delenv(k, raising=False)
    from jarvis.screen.trust import TrustStore

    TrustStore().add("Mail", "com.apple.mail")
    out = _doctor_screen(monkeypatch, capsys, True, True, ("Mail", "com.apple.mail", 1))
    assert "Accessibility granted" in out and "Screen Recording granted" in out
    assert "Mail, a click would be allowed" in out and "NOT READY" not in out
    assert "screen allowed apps: 1" in out and "kill -9" in out


def test_doctor_says_an_app_the_user_has_not_allowed_would_ask_first(monkeypatch, capsys):
    out = _doctor_screen(monkeypatch, capsys, True, True, ("Mail", "com.apple.mail", 1))
    assert "a click would ask first" in out and "screen allowed apps: 0" in out


def test_doctor_explains_how_to_fix_missing_permissions(monkeypatch, capsys):
    out = _doctor_screen(monkeypatch, capsys, False, False, ("Mail", "com.apple.mail", 1))
    assert "NOT READY" in out and "Privacy & Security > Accessibility" in out and "Privacy_Accessibility" in out
    assert "Screen & System Audio Recording" in out and "Privacy_ScreenCapture" in out


def test_doctor_reports_a_refused_front_app(monkeypatch, capsys):
    out = _doctor_screen(monkeypatch, capsys, True, False, ("1Password", "com.1password.1password", 1))
    assert "a click would be refused" in out and "I don't click in 1Password" in out


def test_doctor_unknown_front_app(monkeypatch, capsys):
    assert "unknown, so a click would be refused" in _doctor_screen(monkeypatch, capsys, True, True, None)


def test_doctor_screen_never_crashes_without_pyobjc(monkeypatch, capsys):
    """The real functions swallow a missing framework (trusted() -> False); a surprise anywhere is also caught."""
    monkeypatch.setitem(__import__("sys").modules, "ApplicationServices", None)  # import raises ImportError
    monkeypatch.setitem(__import__("sys").modules, "Quartz", None)
    monkeypatch.setitem(__import__("sys").modules, "AppKit", None)
    cli._doctor_screen()
    out = capsys.readouterr().out
    assert "NOT READY" in out and "not granted" in out and "unknown, so a click would be refused" in out

    def boom():
        raise RuntimeError("x")

    monkeypatch.setattr(ax, "trusted", boom)
    cli._doctor_screen()
    assert "screen: unavailable" in capsys.readouterr().out


def test_doctor_prints_the_screen_section_even_when_config_is_missing(monkeypatch, capsys):
    from jarvis.config import ConfigError

    def no_config():
        raise ConfigError("nothing set")

    monkeypatch.setattr(cli, "load_config", no_config)
    monkeypatch.setattr(ax, "trusted", lambda: True)
    assert cli.doctor() == 1
    assert "screen click:" in capsys.readouterr().out


def test_doctor_takes_no_screenshot_and_clicks_nothing(monkeypatch, capsys):
    def forbidden(*a, **k):
        raise AssertionError("doctor must stay read-only")

    monkeypatch.setattr(vision, "capture_window_png", forbidden)
    monkeypatch.setattr(ax.AXScreen, "click_at", forbidden)
    monkeypatch.setattr(ax.AXScreen, "press", forbidden)
    _doctor_screen(monkeypatch, capsys, True, True, ("Mail", "com.apple.mail", 1))


# --- jarvis trust list / add / remove ----------------------------------------------------------------
def test_trust_commands_list_add_remove(capsys):
    from jarvis import cli
    from jarvis.screen.trust import TrustStore

    assert cli.main(["trust", "list"]) == 0
    assert "no apps" in capsys.readouterr().out.lower()
    assert cli.main(["trust", "add", "com.apple.Notes"]) == 0
    assert TrustStore().is_trusted("Notes", "com.apple.notes")
    assert cli.main(["trust", "list"]) == 0
    assert "com.apple.notes" in capsys.readouterr().out
    assert cli.main(["trust", "remove", "com.apple.notes"]) == 0
    assert not TrustStore().is_trusted("Notes", "com.apple.notes")
    assert cli.main(["trust", "remove", "com.apple.notes"]) == 1  # nothing to remove


def test_trust_add_refuses_a_denied_app_and_a_bad_id(capsys):
    from jarvis import cli
    from jarvis.screen.trust import TrustStore

    assert cli.main(["trust", "add", "com.apple.Terminal"]) == 1
    assert cli.main(["trust", "add", "com.apple.mail​"]) == 1
    assert cli.main(["trust"]) == 2 and cli.main(["trust", "bogus"]) == 2
    assert not TrustStore().entries()


def test_one_shot_prompts_name_the_wake_word_given_with_wake(monkeypatch, capsys):
    fake = FakeScreen([el("Button", "Send", 10, 10)])
    _use_fake(monkeypatch, ScreenController(fake, dry_run=True, clock=lambda: 0.0))
    cli.main(["click send", "--dry-run", "--offline", "--wake", "mac"])
    out = capsys.readouterr().out
    assert "mac, confirm" in out and "jarvis, confirm" not in out
