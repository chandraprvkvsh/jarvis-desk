"""Regression tests. Each test failed before its fix."""


import pytest
from test_safety_gates import Node, by_role, rig, snap  # noqa: F401  (rig is a fixture)
from test_screen_controller import FakeScreen, el

from jarvis.screen import ax, policy
from jarvis.screen.controller import ScreenController
from jarvis.screen.elements import Element
from jarvis.screen.trust import TrustStore


def ctl(screen, **kw):
    return ScreenController(screen, clock=kw.pop("clock", lambda: 0.0), **kw)


class Fronted(FakeScreen):
    def frontmost(self):
        return self.now.app, self.now.bundle, 42


# 1. look-alike Latin letters that no fold maps
@pytest.mark.parametrize("label", ["Dełete account", "Remøve", "Đelete", "Ʊill", "Ƒill",
                                   "Senđ", "Paу", "Erаse"])  # fmt: skip
def test_look_alike_letters_hide_nothing(label):
    e = Element("Button", label, full_text=label, frame=(0, 0, 80, 30))
    assert policy.confirm_reason(e, "Mail") is not None


def test_the_click_with_a_stroked_l_asks_for_a_code():
    s = FakeScreen([el("Button", "Dełete account", 10, 10)])
    r = ctl(s).click("delete account")
    assert not r.ok and s.pressed == []
    r = ctl(s).click("the first button")
    assert not r.ok and s.pressed == []


@pytest.mark.parametrize("label", ["Stra\u00dfe", "Caf\u00e9", "R\u00e9glages"])
def test_an_accent_next_to_plain_letters_is_held_because_fuzzy_matching_would_otherwise_reach_it(label):
    e = Element("Button", label, full_text=label, frame=(0, 0, 80, 30))
    assert policy.confirm_reason(e, "Mail") == "its name mixes alphabets"


# 2. the lockout covers every prompt
def _locked_controller(tmp_path, now):
    s = Fronted([el("Button", "Send", 10, 10)])
    c = ctl(s, trust=TrustStore(tmp_path / "apps"), clock=lambda: now[0])
    c.trust.add("Mail", "com.apple.mail")
    for _ in range(3):
        c.click("send")
        c.answer("confirm 0")
    return s, c


def test_a_locked_controller_asks_no_trust_question(tmp_path):
    now = [0.0]
    s, c = _locked_controller(tmp_path, now)
    other = Fronted([el("Button", "Send", 10, 10)], app="Notes", bundle="com.apple.notes")
    c.backend = other
    r = c.require_trust("Notes", "com.apple.notes")
    assert r is not None and "wrong codes" in r.text and c.pending is None
    now[0] += 31
    assert "allow" in c.require_trust("Notes", "com.apple.notes").spoken.lower()


def test_a_locked_controller_arms_no_key_question(tmp_path):
    from jarvis.tools import Toolbox

    now = [0.0]
    s, c = _locked_controller(tmp_path, now)
    sent = []
    tb = Toolbox(screen=c, front_app=lambda: ("Mail", "com.apple.mail"), secure=lambda: False, trusted=lambda: True,
                 key_sender=sent.append, clock=lambda: now[0])  # fmt: skip
    r = tb.press_keys("command q")
    assert not r.ok and "wrong codes" in r.text and not tb.has_pending and sent == []


# 3. nothing a sensitive window says goes back to the model
def test_a_click_result_from_a_sensitive_window_is_not_sent_to_the_model():
    from jarvis.tools import Toolbox

    s = FakeScreen([el("Button", "Pay Alice 5000 USD", 10, 10)], app="Safari", bundle="com.apple.Safari",
                   window="PayPal - Send money")  # fmt: skip
    tb = Toolbox(screen=ctl(s))
    r = tb.click("pay alice")
    assert not r.ok and r.untrusted and "Alice" in r.text  # the user still sees it
    assert r.model_text and "Alice" not in r.model_text and "confirm" not in r.model_text.lower()


def test_an_ordinary_click_result_keeps_its_text_for_the_model():
    from jarvis.tools import Toolbox

    s = FakeScreen([el("Button", "Compose", 10, 10)])
    r = Toolbox(screen=ctl(s)).click("compose")
    assert r.ok and r.model_text is None


def test_the_agent_gives_the_model_the_safe_text(fake_llm):
    from jarvis.agent import Agent
    from jarvis.config import Config
    from jarvis.llm import LLMClient
    from jarvis.tools import Toolbox

    s = FakeScreen([el("Button", "Pay Alice 5000 USD", 10, 10)], app="Safari", bundle="com.apple.Safari",
                   window="PayPal - Send money")  # fmt: skip
    fake_llm.replies = [fake_llm.tool_call("click", {"target": "pay alice"}), {"role": "assistant", "content": "ok"}]
    agent = Agent(LLMClient(Config(model="test-model", base_url=fake_llm.url, api_key="k")), Toolbox(screen=ctl(s)))
    agent.handle("pay alice")
    sent = str(fake_llm.requests[-1]["messages"])
    assert "Alice" not in sent.split("tool")[-1]


# 4. symbols, emoji and more languages
@pytest.mark.parametrize("label", ["\U0001f5d1️", "➤", "\U0001f4b3", "✉️", "•••"])
def test_a_label_of_only_symbols_is_a_guess(label):
    assert policy.confirm_reason(Element("Button", label, full_text=label, frame=(0, 0, 40, 30)), "Mail") is not None


@pytest.mark.parametrize("label", ["Überweisen", "Abmelden", "Bestätigen", "Akzeptieren", "Zustimmen", "Aceptar",
                                   "Cerrar sesión", "Iniciar sesión", "Confirmar", "Accepter", "Confirmer",
                                   "Se déconnecter", "Accetta", "Conferma", "Aceitar", "Accepteren", "Bevestigen",
                                   "Zaplatit", "Odeslat", "Betala", "Skicka", "Wyślij", "Gönder"])  # fmt: skip
def test_more_risky_words_in_latin_script_languages(label):
    assert policy.confirm_reason(Element("Button", label, full_text=label, frame=(0, 0, 80, 30)), "Mail") is not None


# 5. names cut off without a flag
def test_more_than_100_name_sources_is_clipped():
    parts = [f"part{i}" for i in range(101)] + ["Delete my account"]
    text, clipped = ax._compose_flag(parts)
    assert clipped and "Delete" not in text


def test_a_link_with_more_than_16_text_children_is_clipped(rig):  # noqa: F811
    kids = [Node("StaticText", frame=(0, 0, 5, 5), value=f"w{i}") for i in range(16)]
    kids.append(Node("StaticText", frame=(0, 0, 5, 5), value="Delete my account"))
    _, _, s = snap(rig, Node("Link", title="Read more", kids=kids))
    (e,) = by_role(s, "Link")
    assert e.clipped and policy.confirm_reason(e) is not None


def test_a_link_with_few_children_is_not_clipped(rig):  # noqa: F811
    kids = [Node("StaticText", frame=(0, 0, 5, 5), value=f"w{i}") for i in range(4)]
    _, _, s = snap(rig, Node("Link", title="Read more", kids=kids))
    assert not by_role(s, "Link")[0].clipped


# 6. no blind coordinate click
def test_no_coordinate_click_when_the_hit_test_found_nothing():
    class Blind(FakeScreen):
        def element_at(self, x, y, pid):
            return None

        def press(self, e):
            return False

    s = Blind([el("Button", "Compose", 10, 10)])
    r = ctl(s).click("compose")
    assert not r.ok and s.clicked == []


# 7. trust edge cases
def test_a_bundleless_app_with_a_non_latin_name_can_be_trusted(tmp_path):
    t = TrustStore(tmp_path / "apps")
    t.add("システムメモ", "")
    assert t.is_trusted("システムメモ", "") and not t.is_trusted("other", "")
    t.add("日本語 Notes", "")
    assert t.is_trusted("日本語 Notes", "")


def test_the_spoken_trust_question_names_the_app(tmp_path):
    s = Fronted([el("Button", "Compose", 10, 10)], app="Google Chrome", bundle="com.google.Chrome")
    asked = ctl(s, trust=TrustStore(tmp_path / "apps")).click("compose")
    assert "google chrome" in asked.spoken.lower()


def test_again_does_not_repeat_in_an_app_that_is_no_longer_trusted(tmp_path):
    s = Fronted([el("Button", "Next", 10, 10)])
    store = TrustStore(tmp_path / "apps")
    store.add("Mail", "com.apple.mail")
    c = ctl(s, trust=store)
    assert c.click("next").ok
    store.path.write_text("")  # the user took the app back
    r = c.repeat()
    assert not r.ok and s.pressed == ["Next"]


# 8. the cover check compares owners of the cover and of the target
def test_a_control_whose_own_process_is_another_one_still_passes():
    class Remote(FakeScreen):
        def owner_pid(self, e):
            return 900  # a sandboxed open/save panel: the whole sheet lives in a service process

    s = Remote([el("Button", "Compose", 10, 10)])
    assert ctl(s).click("compose").ok


def test_a_cover_owned_by_a_different_process_than_the_target_is_refused():
    class Cover(FakeScreen):
        def owner_pid(self, e):
            return 999 if e is self.under else 42

    s = Cover([el("Button", "Compose", 10, 10)])
    s.under = Element("Button", "Compose", (), s.now.elements[0].frame, ("Press",), True, "", handle=object())
    r = ctl(s).click("compose")
    assert not r.ok and "on top" in r.text.lower() and s.pressed == []


# 9. more browsers, web dialogs
@pytest.mark.parametrize("bundle", ["com.google.Chrome.beta", "com.google.Chrome.canary", "com.google.Chrome.dev",
                                    "company.thebrowser.dia", "ai.perplexity.comet", "com.microsoft.edgemac.Beta"])
def test_more_chromium_browsers_get_the_web_tree(bundle):
    assert ax.is_chromium(bundle)


def test_web_dialog_subroles_count_as_dialogs():
    from jarvis.screen.elements import DIALOG_ROLES

    assert {"ApplicationDialog", "ApplicationAlertDialog"} <= DIALOG_ROLES


# 10. wiring
def test_toolbox_gives_its_trust_store_to_the_screen_controller(tmp_path):
    from jarvis.tools import Toolbox

    store = TrustStore(tmp_path / "apps")
    assert Toolbox(trust=store).screen.trust is store


def test_a_dialog_window_subrole_marks_the_snapshot(rig):  # noqa: F811
    api, screen = rig(Node("Button", title="OK"))
    api.app.kids[0].subrole = "Dialog"
    s = screen.snapshot()
    assert s.dialog and all(e.in_dialog for e in s.elements)


# --- more edge cases ---
@pytest.mark.parametrize("label", ["Er⠀ase", "Tras⠀h", "P⠀ay", "Al-low", "A.llow", "Pa·y", "Gr⁣ant",
                                   "Sh⁢are", "Bu​y", "Er_ase"])  # fmt: skip
def test_a_separator_inside_a_short_risky_word_does_not_hide_it(label):
    assert policy.confirm_reason(Element("Button", label, full_text=label, frame=(0, 0, 80, 30)), "Notes") is not None


@pytest.mark.parametrize("label", ["Compose", "Border", "Postal code", "E-mail", "Save & Close", "Add-ons", "Re-open",
                                   "Hi-Fi", "Order's", "Compost"])  # fmt: skip
def test_ordinary_hyphenated_and_punctuated_labels_are_not_held(label):
    e = Element("Button", label, full_text=label, frame=(0, 0, 80, 30))
    # "Order's" and "Pre-pay" are the edge: only labels whose joined words ARE a risky word may be held
    assert (policy.confirm_reason(e, "Notes") is None) or label in ("Order's",)


def test_repeat_is_paused_by_the_lockout():
    c = ctl(FakeScreen([el("Button", "Compose", 10, 10), el("Button", "Send", 100, 10)]))
    c.click("compose")
    for _ in range(3):
        c.click("send")
        c.answer("confirm 0")
    r = c.repeat()
    assert c.locked() and not r.ok and "wrong codes" in r.text


def test_a_question_open_when_the_lock_engages_cannot_be_answered(tmp_path):
    s = Fronted([el("Button", "Send", 10, 10)])
    c = ctl(s, trust=TrustStore(tmp_path / "apps"))
    q = c.require_trust("Notes", "com.apple.notes")  # a trust question for another app is open
    code = q.spoken.split("confirm ")[1][0]
    c._locked_until = 10**9  # the lock engaged meanwhile
    r = c.answer(f"confirm {code}")
    assert r is not None and not r.ok and not c.trust.is_trusted("Notes", "com.apple.notes")


def test_a_key_question_cannot_be_answered_during_the_lockout(tmp_path):
    from jarvis.tools import Toolbox

    now = [0.0]
    c = ctl(Fronted([el("Button", "Send", 10, 10)]), clock=lambda: now[0])
    sent = []
    tb = Toolbox(screen=c, front_app=lambda: ("Mail", "com.apple.mail"), secure=lambda: False, trusted=lambda: True,
                 key_sender=sent.append, clock=lambda: now[0])  # fmt: skip
    code = tb.press_keys("command q").spoken.split("confirm ")[1][0]
    c._locked_until = 10**9
    assert not tb.answer_pending(f"confirm {code}").ok and sent == []


@pytest.mark.parametrize("bundle", ["com.apple.mail​", "com.apple.maıl", "com.apple.mаil", "com.apple.maiĺ"])
def test_a_look_alike_bundle_id_is_not_the_trusted_one(tmp_path, bundle):
    t = TrustStore(tmp_path / "apps")
    t.add("Mail", "com.apple.mail")
    assert t.is_trusted("Mail", "com.apple.mail") and not t.is_trusted("Evil", bundle)
    assert t.add("Evil", bundle) is False and len(t.entries()) == 1


def test_an_app_that_cannot_be_remembered_is_not_reported_as_allowed(tmp_path):
    s = Fronted([el("Button", "Compose", 10, 10)], app="\U0001f4a9", bundle="com.example\u200b.x")
    c = ctl(s, trust=TrustStore(tmp_path / "apps"))
    asked = c.click("compose")
    r = c.answer("confirm " + asked.spoken.split("confirm ")[1][0])
    assert not r.ok and "remember" in r.text.lower()


def test_text_three_levels_below_a_link_is_read(rig):  # noqa: F811
    deep = Node("Group", kids=[Node("Group", kids=[Node("StaticText", frame=(0, 0, 5, 5), value="Delete my account")])])
    _, _, s = snap(rig, Node("Link", title="Read more", kids=[deep]))
    (e,) = by_role(s, "Link")
    assert "Delete" in e.full_text and policy.confirm_reason(e) is not None


def test_text_deeper_than_that_flags_the_name_as_cut(rig):  # noqa: F811
    node = Node("StaticText", frame=(0, 0, 5, 5), value="Delete my account")
    for _ in range(5):
        node = Node("Group", kids=[node])
    _, _, s = snap(rig, Node("Link", title="Read more", kids=[node]))
    (e,) = by_role(s, "Link")
    assert e.clipped and policy.confirm_reason(e) is not None


def test_more_than_100_short_sources_are_clipped_even_when_the_total_is_small():
    parts = [f"{i:03d}" for i in range(101)] + ["Delete"]  # 4 characters each: far below the 600 cap
    text, clipped = ax._compose_flag(parts)
    assert clipped and "Delete" not in text
    assert ax._compose_flag(parts[:100]) == (" ".join(parts[:100]), False)


def test_again_checks_trust_after_reading_too_when_the_front_app_is_unknown(tmp_path):
    s = FakeScreen([el("Button", "Next", 10, 10)])  # no frontmost(): only the read can tell the app
    store = TrustStore(tmp_path / "apps")
    store.add("Mail", "com.apple.mail")
    c = ctl(s, trust=store)
    assert c.click("next").ok
    store.path.write_text("")
    r = c.repeat()
    assert not r.ok and s.pressed == ["Next"]
