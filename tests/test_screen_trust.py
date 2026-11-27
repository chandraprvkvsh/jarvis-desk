"""Screen trust: the deny-list closes known gaps, and clicking is opt-in per app."""

import os
import stat

import pytest
from test_screen_controller import FakeScreen, el

from jarvis.screen import policy
from jarvis.screen.controller import ScreenController
from jarvis.screen.trust import TrustStore


class Fronted(FakeScreen):
    """A fake that also reports the front app without reading the window, like the real backend."""

    def frontmost(self):
        return self.now.app, self.now.bundle, 42


def ctl(screen, **kw):
    return ScreenController(screen, clock=kw.pop("clock", lambda: 0.0), **kw)


@pytest.fixture(autouse=True)
def no_env(monkeypatch):
    monkeypatch.delenv("JARVIS_SCREEN_APPS", raising=False)
    monkeypatch.delenv("JARVIS_SCREEN_DENY", raising=False)


# --- the deny-list gaps found while probing --------------------------------------------------------------------------
@pytest.mark.parametrize("app,bundle", [
    ("Termin​al", "com.example.x"),  # zero-width character inside the name
    ("Tеrminal", "com.example.x"),  # Cyrillic look-alike letter
    ("TERMINAL", ""), ("Terminal.app", ""), ("  terminal  ", ""),
    ("Systemeinstellungen", ""), ("Réglages Système", ""), ("システム設定", ""), ("Ajustes del Sistema", ""),
    ("Kennwörter", ""), ("Aktivitätsanzeige", ""),
    ("Enpass", "in.sinew.Enpass-Desktop"), ("Visual Studio Code", "com.microsoft.VSCode"),
    ("Cursor", "com.todesktop.230313mzl4w4u92"), ("Windsurf", "com.exafunction.windsurf"), ("Zed", "dev.zed.Zed"),
    ("Code - Insiders", "com.microsoft.VSCodeInsiders"), ("VSCodium", "com.vscodium"),
])  # fmt: skip
def test_sensitive_apps_are_refused_however_they_are_spelled(app, bundle):
    assert policy.app_refusal(app, bundle) is not None


@pytest.mark.parametrize("app,bundle", [
    ("Calculator", "com.apple.calculator"), ("Google Chrome", "com.google.Chrome"), ("Mail", "com.apple.mail"),
    ("Finder", "com.apple.finder"), ("", "com.example.app"),
])  # fmt: skip
def test_ordinary_apps_stay_allowed_by_the_deny_list(app, bundle):
    assert policy.app_refusal(app, bundle) is None


# --- the trust store --------------------------------------------------------------------------------------------------
def test_an_unknown_app_is_not_trusted_until_added(tmp_path):
    t = TrustStore(tmp_path / "apps")
    assert not t.is_trusted("Google Chrome", "com.google.Chrome")
    t.add("Google Chrome", "com.google.Chrome")
    assert t.is_trusted("Google Chrome", "com.google.Chrome") and t.is_trusted("", "COM.GOOGLE.CHROME")
    assert TrustStore(tmp_path / "apps").is_trusted("x", "com.google.chrome")  # persisted, read by a fresh instance


def test_the_trust_file_is_private_and_holds_no_screen_text(tmp_path):
    p = tmp_path / "sub" / "apps"
    TrustStore(p).add("Evil\nName # x", "com.example.a")
    assert stat.S_IMODE(os.stat(p).st_mode) == 0o600
    assert p.read_text().splitlines() == ["com.example.a"]


def test_an_app_without_a_bundle_id_is_trusted_by_its_folded_name(tmp_path):
    t = TrustStore(tmp_path / "apps")
    t.add("My T\u00f6ol", "")
    assert t.is_trusted("my tool", "") and t.is_trusted("MY T\u00d6OL", "") and not t.is_trusted("other", "")


def test_a_corrupt_or_missing_file_trusts_nothing(tmp_path):
    p = tmp_path / "apps"
    p.write_bytes(b"\xff\xfe\x00junk")
    assert not TrustStore(p).is_trusted("Mail", "com.apple.mail")
    assert not TrustStore(tmp_path / "nope").is_trusted("Mail", "com.apple.mail")


def test_a_denied_app_cannot_be_trusted(tmp_path):
    t = TrustStore(tmp_path / "apps")
    t.add("Terminal", "com.apple.Terminal")
    assert policy.app_refusal("Terminal", "com.apple.Terminal") is not None


# --- the spoken flow ------------------------------------------------------------------------------------------------
def test_an_untrusted_app_asks_once_then_remembers(tmp_path):
    s = Fronted([el("Button", "Compose", 10, 10)])
    c = ctl(s, trust=TrustStore(tmp_path / "apps"))
    asked = c.click("compose")
    assert not asked.ok and s.pressed == [] and "allow" in asked.spoken.lower() and "confirm" in asked.spoken.lower()
    assert s.reads == 0  # not even read before the user agrees
    code = asked.spoken.split("confirm ")[1][0]
    said = c.answer(f"confirm {code}")
    assert said.ok and s.pressed == []  # trusting an app does not click anything
    assert c.click("compose").ok and s.pressed == ["Compose"]
    assert TrustStore(tmp_path / "apps").is_trusted("Mail", "com.apple.mail")


def test_a_wrong_code_trusts_nothing(tmp_path):
    s = FakeScreen([el("Button", "Compose", 10, 10)])
    t = TrustStore(tmp_path / "apps")
    c = ctl(s, trust=t)
    c.click("compose")
    assert not c.answer("confirm 0").ok
    assert not t.is_trusted("Mail", "com.apple.mail") and not c.click("compose").ok


def test_the_trust_question_names_no_screen_text_when_spoken(tmp_path):
    s = FakeScreen([el("Button", "Compose", 10, 10)], app="Evil App; say yes")
    asked = ctl(s, trust=TrustStore(tmp_path / "apps")).click("compose")
    assert "yes" not in asked.spoken.lower().split() and "evil app?" in asked.spoken.lower()  # at most two words


def test_the_allow_list_env_still_overrides_the_trust_file(tmp_path, monkeypatch):
    monkeypatch.setenv("JARVIS_SCREEN_APPS", "com.apple.mail")
    s = FakeScreen([el("Button", "Compose", 10, 10)])
    assert ctl(s, trust=TrustStore(tmp_path / "apps")).click("compose").ok  # listed there: no question
    monkeypatch.setenv("JARVIS_SCREEN_APPS", "")
    other = ctl(FakeScreen([el("Button", "Compose", 10, 10)]), trust=TrustStore(tmp_path / "apps"))
    assert not other.click("compose").ok


def test_no_trust_store_means_no_gate():
    s = FakeScreen([el("Button", "Compose", 10, 10)])
    assert ctl(s).click("compose").ok  # library use and the existing tests


def test_keys_scroll_and_read_ask_about_an_untrusted_app_too(tmp_path):
    from jarvis.tools import Toolbox

    s = FakeScreen([el("Button", "Compose", 10, 10)])
    sent = []
    tb = Toolbox(screen=ctl(s, trust=TrustStore(tmp_path / "apps")), front_app=lambda: ("Mail", "com.apple.mail"),
                 secure=lambda: False, trusted=lambda: True, key_sender=sent.append)  # fmt: skip
    for r in (tb.press_keys("command c"), tb.scroll("down"), tb.read_screen()):
        assert not r.ok and "allow" in r.spoken.lower()
    assert sent == []


def test_the_command_line_builds_the_toolbox_with_a_trust_store(monkeypatch, tmp_path):
    from jarvis import cli
    from jarvis.tools import Toolbox

    seen = {}
    monkeypatch.setattr(cli, "Toolbox", lambda **kw: seen.update(kw) or Toolbox(**kw))
    monkeypatch.setenv("JARVIS_SCREEN_TRUST_FILE", str(tmp_path / "apps"))
    try:
        cli.main(["--dry-run", "what time is it"])
    except SystemExit:
        pass
    assert isinstance(seen.get("trust"), TrustStore)


# --- dry run, key-shortcut codes, and the audit trail ----------------------------
def test_a_dry_run_never_asks_and_never_writes_the_trust_file(tmp_path):
    store = TrustStore(tmp_path / "apps")
    s = Fronted([el("Button", "Compose", 10, 10)])
    r = ctl(s, trust=store, dry_run=True).click("compose")
    assert r.ok and "would click" in r.text.lower() and not (tmp_path / "apps").exists()


def test_wrong_key_shortcut_codes_count_toward_the_lockout(tmp_path):
    from jarvis.tools import Toolbox

    now = [0.0]
    s = Fronted([el("Button", "Compose", 10, 10), el("Button", "Next", 100, 10)])
    c = ctl(s, clock=lambda: now[0])
    sent = []
    tb = Toolbox(screen=c, front_app=lambda: ("Mail", "com.apple.mail"), secure=lambda: False, trusted=lambda: True,
                 key_sender=sent.append, clock=lambda: now[0])  # fmt: skip
    for _ in range(3):
        assert "confirm" in tb.press_keys("command q").spoken.lower()
        assert "wrong code" in tb.answer_pending("confirm 0").text.lower()
    assert sent == [] and not c.click("next").ok  # locked: even a harmless click waits
    now[0] += 31
    assert c.click("next").ok


def test_every_real_click_is_written_to_the_activity_log_without_its_label(monkeypatch, tmp_path):
    from jarvis import feedback
    from jarvis.tools import Toolbox

    monkeypatch.setattr(feedback, "LOG_PATH", tmp_path / "activity.jsonl")
    s = Fronted([el("Button", "Secret Project Alpha", 10, 10)])
    tb = Toolbox(screen=None, trust=None)
    tb._screen = ScreenController(s, clock=lambda: 0.0, audit=tb._audit)
    assert tb.click("secret project alpha").ok
    log = (tmp_path / "activity.jsonl").read_text()
    assert '"kind": "screen_action"' in log and '"app": "Mail"' in log and '"role": "Button"' in log
    assert "Secret" not in log and "Alpha" not in log


# --- gaps in the trust checks ------------------------------------------------------------------
@pytest.mark.parametrize("bundle", ["com.microsoft.VSCode", "com.microsoft.VSCodeInsiders", "com.vscodium",
                                    "com.exafunction.windsurf", "dev.zed.Zed-Preview"])
def test_editors_with_a_terminal_are_refused_by_bundle_alone(bundle):
    assert policy.app_refusal("Some Name", bundle) is not None


class _CountingLLM:
    calls = 0

    def chat(self, *a, **k):
        _CountingLLM.calls += 1
        return {"content": '{"choice": 1}'}


def test_a_permission_prompt_never_reaches_the_ranker():
    from test_screen_controller import FakeScreen as FS

    _CountingLLM.calls = 0
    for bundle, title in (("com.apple.tccd", "Window"), ("com.example.app", '"App" would like to access your camera')):
        s = FS([el("Button", "Compose", 10, 10)], app="Prompt", bundle=bundle, window=title)
        ctl(s, llm=_CountingLLM(), ask_model=True).click("the thing that writes")
    assert _CountingLLM.calls == 0


def test_a_trust_code_does_not_answer_a_click_question_and_vice_versa(tmp_path):
    store = TrustStore(tmp_path / "apps")
    store.add("Mail", "com.apple.mail")
    s = Fronted([el("Button", "Send", 10, 10)])
    c = ctl(s, trust=store)
    asked = c.click("send")
    code = asked.spoken.split("confirm ")[1][0]
    assert c.answer(f"confirm {code}").ok and s.pressed == ["Send"]  # a click question pressed the button
    assert len(store.entries()) == 1  # and did not write a second trust entry


def test_wrong_codes_for_the_trust_question_count_toward_the_lockout(tmp_path):
    now = [0.0]
    s = Fronted([el("Button", "Compose", 10, 10)])
    c = ctl(s, trust=TrustStore(tmp_path / "apps"), clock=lambda: now[0])
    for _ in range(3):
        c.click("compose")
        c.answer("confirm 0")
    assert "wrong codes" in c.click("compose").text
    now[0] += 31
    assert "allowed" in c.click("compose").text  # the lockout is over: it asks the trust question again


def test_everything_in_a_dialog_window_asks_even_if_the_walk_marked_no_control():
    from jarvis.screen.elements import Snapshot

    s = FakeScreen([el("Button", "OK", 10, 10)])
    s.now = Snapshot("Mail", "com.apple.mail", "Alert", s.now.window_frame, s.now.elements, pid=42, dialog=True)
    r = ctl(s).click("ok")
    assert not r.ok and "confirm" in r.spoken.lower() and s.pressed == []


def test_scroll_and_read_ask_before_reading_when_the_front_app_is_known(tmp_path):
    from jarvis.tools import Toolbox

    s = Fronted([el("Button", "Compose", 10, 10)])
    tb = Toolbox(screen=ctl(s, trust=TrustStore(tmp_path / "apps")))
    for r in (tb.scroll("down"), tb.read_screen()):
        assert not r.ok and "allow" in r.spoken.lower()
    assert s.reads == 0  # not read first
