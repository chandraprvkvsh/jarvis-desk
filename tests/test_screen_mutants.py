"""Tests written from the mutation check of the screen feature (scripts/mutation_check.py, ids starting "scr-").

Each test pins one safety guard that no other test depended on: when the guard is removed (the mutant), the matching
test here fails. The mutant id is named in the docstring or comment of the test."""

import pytest

from jarvis.screen import policy
from jarvis.screen.controller import PENDING_S, ScreenController
from jarvis.screen.elements import Element, Snapshot
from jarvis.screen.resolve import find, parse_request

WIN = (0, 0, 1000, 800)
_SECOND_SAME = object()  # "the second read gives the same screen as the first"


def el(role, label, x, y, aliases=(), actions=("Press",), subrole="", w=80, h=30, full_text="", handle=...):
    h_ = object() if handle is ... else handle
    return Element(role, label, tuple(aliases), (x, y, w, h), tuple(actions), True, subrole, full_text, handle=h_)


class Screen:
    """A fake Accessibility backend. `second` is what the second read returns (a Snapshot, None, or the same screen)."""

    def __init__(self, elements, app="Mail", bundle="com.apple.mail", window="New Message", second=_SECOND_SAME,
                 under=..., pid=42):  # fmt: skip
        self.now = Snapshot(app, bundle, window, WIN, list(elements), pid=pid)
        self.second, self.under, self.reads = second, under, 0
        self.pressed, self.clicked, self.focused = [], [], []

    def snapshot(self):
        self.reads += 1
        return self.now if (self.reads == 1 or self.second is _SECOND_SAME) else self.second

    def element_at(self, x, y, pid):
        if self.under is not ...:
            return self.under
        hits = [e for e in self.now.elements if e.frame[0] <= x <= e.frame[0] + e.frame[2]
                and e.frame[1] <= y <= e.frame[1] + e.frame[3]]  # fmt: skip
        return min(hits, key=lambda e: e.frame[2] * e.frame[3]) if hits else None

    def press(self, e):
        self.pressed.append(e.frame)
        return True

    def focus(self, e):
        self.focused.append(e.frame)
        return True

    def click_at(self, x, y):
        self.clicked.append((x, y))
        return True

    @property
    def acted(self):
        return self.pressed + self.clicked + self.focused


def snap_of(*elements, window="New Message", pid=42):
    return Snapshot("Mail", "com.apple.mail", window, WIN, list(elements), pid=pid)


def ctl(screen, clock=lambda: 0.0, **kw):
    return ScreenController(screen, clock=clock, **kw)


def confirm(c):
    return c.answer(f"confirm {c.pending.code}")


# --- policy: which apps ----------------------------------------------------------------------------------------
def test_every_router_sensitive_app_is_refused_by_name_alone():  # scr-deny-sensitive-apps
    from jarvis.router import SENSITIVE_APPS

    for name in SENSITIVE_APPS:
        assert policy.app_refusal(name, "com.example.unrelated"), name


def test_password_managers_and_localised_system_apps_are_refused_by_bundle_alone():
    # scr-deny-bundle-parts, scr-deny-bundle-ids
    assert policy.app_refusal("Vault", "com.bitwarden.desktop")
    assert policy.app_refusal("Systemeinstellungen", "com.apple.systempreferences")
    assert policy.app_refusal("Terminal-localised", "com.apple.Terminal")  # compared case-insensitively
    assert policy.app_refusal("Mail", "com.apple.mail") is None


def test_an_app_that_cannot_be_identified_is_refused():  # scr-unknown-app-open
    assert policy.app_refusal("", "") and policy.app_refusal("  ", " ")


def test_user_deny_list_applies_to_app_name_and_bundle(monkeypatch):  # scr-deny-env, scr-deny-env-bundle
    monkeypatch.setenv("JARVIS_SCREEN_DENY", "Notes, com.example.secret")
    assert policy.app_refusal("Notes", "com.apple.notes")
    assert policy.app_refusal("Whatever", "com.example.secret")
    assert policy.app_refusal("Mail", "com.apple.mail") is None


def test_allow_list_by_name_or_bundle_and_blank_means_nothing(monkeypatch):
    # scr-allowlist-off, scr-allowlist-bundle, scr-allowlist-blank-means-all
    monkeypatch.setenv("JARVIS_SCREEN_APPS", "com.apple.mail")
    assert policy.app_refusal("Mail", "com.apple.mail") is None  # allowed by its bundle id alone
    assert "allowed list" in policy.app_refusal("Notes", "com.apple.notes")
    monkeypatch.setenv("JARVIS_SCREEN_APPS", "mail")
    assert policy.app_refusal("Mail", "com.apple.mail") is None  # allowed by name alone
    monkeypatch.setenv("JARVIS_SCREEN_APPS", "  ")
    assert policy.app_refusal("Mail", "com.apple.mail")  # set but blank: nothing is allowed, never everything


def test_a_denied_app_is_refused_before_its_window_is_even_read():  # scr-frontmost-prefilter-skipped
    class Front(Screen):
        def frontmost(self):
            return "Terminal", "com.apple.Terminal"

    s = Front([el("Button", "OK", 10, 10)])
    r = ctl(s).click("ok")
    assert not r.ok and s.reads == 0 and s.acted == []


def test_the_app_is_checked_again_on_the_window_that_was_read():  # scr-post-read-app-check-skipped
    s = Screen([el("Button", "OK", 10, 10)], app="Terminal", bundle="com.apple.Terminal")
    assert not ctl(s).click("ok").ok and s.acted == []  # no frontmost() on this backend: only the read can tell


# --- policy: what needs a confirmation -------------------------------------------------------------------------
@pytest.mark.parametrize("label", ["Log in", "Log out", "Buy now"])
def test_phrase_only_labels_need_confirmation(label):  # scr-confirm-phrases-off ("log in" has no listed word)
    assert policy.confirm_reason(Element("Button", label)) == "it looks irreversible"


def test_a_camel_case_alias_hides_no_short_word():  # scr-confirm-camel-split ("PayNow" is two words)
    assert policy.confirm_reason(Element("Button", "", aliases=("PayNow",))) == "it looks irreversible"


@pytest.mark.parametrize("label", ["S end", "d-e-l-e-t-e", "Resend", "Unsubscribe-now"])
def test_spacing_and_embedding_tricks_do_not_hide_a_word(label):  # scr-confirm-squash-off
    assert policy.confirm_reason(Element("Button", label)) == "it looks irreversible"


def test_the_short_words_are_whole_words_only_so_pay_is_caught_but_payload_is_not():  # scr-confirm-words-off/-pay-word
    assert policy.confirm_reason(Element("Button", "Pay")) == "it looks irreversible"
    assert policy.confirm_reason(Element("Button", "Payload")) is None  # "pay" is too short to look for inside a word


def test_a_risky_word_past_the_visible_label_still_counts():  # scr-full-text-ignored
    e = Element("Button", "Continue", full_text="Continue and delete my whole account")
    assert policy.confirm_reason(e) == "it looks irreversible"


def test_look_alike_letters_from_other_alphabets_read_as_the_latin_word():  # scr-confusables-off
    assert policy.confirm_reason(Element("Button", "ѕеոԁ")) == "it looks irreversible"  # all four letters non-Latin


def test_a_label_mixing_alphabets_is_always_confirmed():  # scr-mixed-alphabets-off ("Cоntinue ж": no listed word)
    assert policy.confirm_reason(Element("Button", "Cоntinue ж")) == "its name mixes alphabets"
    assert policy.confirm_reason(Element("Button", "Continue")) is None
    # a plain foreign-language label is no longer ignored: a script the word lists cannot read is held
    assert policy.confirm_reason(Element("Button", "Продолжить")) == "its name is in a script I can't check"


@pytest.mark.parametrize("title", ["PayPal - Checkout", "Your bank", "Sign in to Mail", "Invoice 12"])
def test_a_money_or_sign_in_window_confirms_even_a_harmless_label(title):  # scr-confirm-title-off
    assert policy.confirm_reason(Element("Button", "Continue"), title) == "this window looks like money or sign-in"
    assert policy.confirm_reason(Element("Button", "Continue"), "Notes") is None


def test_the_controller_passes_the_window_title_to_the_policy():  # scr-title-not-passed
    s = Screen([el("Button", "Continue", 10, 10)], window="PayPal - Checkout")
    c = ctl(s)
    r = c.click("continue")
    assert not r.ok and c.pending is not None and s.acted == []


def test_a_guess_is_confirmed_even_for_a_harmless_label():  # scr-confirm-inferred-off
    assert policy.confirm_reason(Element("Button", "Continue"), "", True) == "I am guessing which control you mean"


# --- secure fields -----------------------------------------------------------------------------------------------
def test_secure_field_refusal_also_holds_in_dry_run():  # scr-act-secure-skipped (the later check is after dry-run)
    s = Screen([el("TextField", "Password", 10, 10, actions=(), subrole="SecureTextField")])
    r = ctl(s, dry_run=True).click("password field")
    assert not r.ok and "Would click" not in r.text


def test_a_field_that_turns_into_a_secure_field_between_the_reads_is_not_focused():  # scr-exec-secure-skipped
    plain = el("TextField", "Code", 10, 10, actions=())
    secure = el("TextField", "Code", 10, 10, actions=(), subrole="SecureTextField")
    s = Screen([plain], second=snap_of(secure), under=plain)
    r = ctl(s).click("code field")
    assert not r.ok and s.acted == []


# --- the spoken follow-up ----------------------------------------------------------------------------------------
def send_screen():
    return Screen([el("Button", "Send", 10, 10)])


def test_a_bare_or_wrong_confirm_never_clicks_and_closes_the_question():  # scr-confirm-code-unchecked
    for said in ("confirm", "confirm {wrong}"):
        s = send_screen()
        c = ctl(s)
        c.click("send")
        code = c.pending.code
        r = c.answer(said.format(wrong=str(int(code) % 9 + 1)))
        assert r is not None and not r.ok and s.acted == [] and c.pending is None
        assert code not in r.spoken + r.text  # the right digit is never repeated to whoever is guessing
        assert c.answer(f"confirm {code}") is None and s.acted == []  # and it cannot be used afterwards
    s = send_screen()
    c = ctl(s)
    c.click("send")
    assert c.answer(f"confirm {c.pending.code}").ok and len(s.pressed) == 1


@pytest.mark.parametrize("tail", ["please", "now", "7 times", "and delete everything"])
def test_confirm_with_extra_words_is_not_a_confirmation(tail):  # scr-confirm-regex-unanchored
    s = send_screen()
    c = ctl(s)
    c.click("send")
    assert c.answer(f"confirm {c.pending.code} {tail}") is None and s.acted == []


def test_confirm_does_nothing_while_the_question_is_a_choice_not_a_confirmation():  # scr-confirm-kind-unchecked
    s = Screen([el("Button", "Open", 10, 10), el("Button", "Open", 10, 100)])
    c = ctl(s)
    c.click("open")
    assert c.pending.kind == "choose"
    assert c.answer("confirm 1") is None and s.acted == [] and c.pending is None


def test_the_question_stays_open_for_the_whole_window_and_closes_after_it():
    # scr-pending-window-zero, scr-pending-expiry-boundary, scr-pending-no-expiry
    for at, ok in [(PENDING_S - 1, True), (PENDING_S, True), (PENDING_S + 0.5, False)]:
        t = [0.0]
        s = send_screen()
        c = ctl(s, clock=lambda t=t: t[0])
        c.click("send")
        t[0] = at
        r = confirm(c)
        assert (r is not None and r.ok) == ok, at
        assert bool(s.pressed) == ok


def test_picking_an_option_that_is_risky_still_asks_for_a_confirmation():  # scr-choice-confirmed-bypass
    s = Screen([el("Button", "Send", 10, 10), el("Button", "Send", 10, 100)])
    c = ctl(s)
    c.click("send")
    r = c.answer("two")
    assert not r.ok and s.acted == [] and c.pending is not None and c.pending.kind == "confirm"
    assert confirm(c).ok and s.pressed == [(10, 100, 80, 30)]  # and it is the second one that gets pressed


@pytest.mark.parametrize("said,frame", [("one", (10, 10, 80, 30)), ("two", (10, 100, 80, 30)),
                                        ("number two", (10, 100, 80, 30)), ("the second one", (10, 100, 80, 30))])
def test_a_number_picks_that_exact_option(said, frame):  # scr-choice-off-by-one
    s = Screen([el("Button", "Open", 10, 10), el("Button", "Open", 10, 100)])
    c = ctl(s)
    c.click("open")
    assert c.answer(said).ok and s.pressed == [frame]


@pytest.mark.parametrize("said", ["two minutes", "five bucks later", "one two", "two and then delete it"])
def test_a_number_inside_a_longer_sentence_is_a_new_command_not_an_answer(said):  # scr-choice-number-loose
    s = Screen([el("Button", "Open", 10, 10), el("Button", "Open", 10, 100)])
    c = ctl(s)
    c.click("open")
    assert c.answer(said) is None and s.acted == [] and c.pending is None


def test_at_most_five_options_are_offered():  # scr-ask-which-uncapped
    s = Screen([el("Button", "Open", 10, 40 * i + 10) for i in range(7)])
    c = ctl(s)
    r = c.click("open")
    assert len(c.pending.items) == 5 and "6" not in r.spoken and c.answer("five").ok


# --- the second read ---------------------------------------------------------------------------------------------
def test_the_screen_is_read_a_second_time_and_the_second_read_decides():  # scr-second-read-skipped
    btn = el("Button", "Compose", 10, 10)
    s = Screen([btn], second=snap_of(el("Button", "Compose", 400, 400)))
    r = ctl(s).click("compose")
    assert not r.ok and s.acted == [] and s.reads == 2


def test_the_second_read_failing_or_naming_another_window_clicks_nothing():
    # scr-fresh-none-ok, scr-pid-unchecked, scr-window-unchecked
    btn = el("Button", "Compose", 10, 10)
    for second in (None, snap_of(el("Button", "Compose", 10, 10), pid=99),
                   snap_of(el("Button", "Compose", 10, 10), window="Other")):
        s = Screen([btn], second=second)
        r = ctl(s).click("compose")
        assert not r.ok and "window changed" in r.text and s.acted == []


def test_a_different_control_in_the_same_place_is_not_clicked():  # scr-reverify-key-unchecked (also the rename check)
    s = Screen([el("Button", "Compose", 10, 10)], second=snap_of(el("Button", "Delete account", 10, 10)))
    assert not ctl(s).click("compose").ok and s.acted == []


@pytest.mark.parametrize("dx,ok", [(0, True), (3, True), (6, True), (7, False), (50, False)])
def test_how_far_a_control_may_drift_between_the_reads(dx, ok):
    # scr-frame-slack-zero, scr-frame-slack-huge, scr-near-strict, scr-reverify-frame-unchecked
    s = Screen([el("Button", "Compose", 10, 10)], second=snap_of(el("Button", "Compose", 10 + dx, 10)))
    assert ctl(s).click("compose").ok == ok
    assert bool(s.acted) == ok


def test_a_control_whose_risk_changed_between_the_reads_is_not_clicked():  # scr-risk-recheck-skipped
    s = Screen([el("Button", "Continue", 10, 10)],
               second=snap_of(el("Button", "Continue", 10, 10, full_text="Continue and delete my whole account")))
    r = ctl(s).click("continue")
    assert not r.ok and "changed" in r.text and s.acted == []


def test_a_control_that_changed_its_name_between_the_reads_is_not_clicked():  # scr-rename-recheck-skipped
    s = Screen([el("Button", "Compose", 10, 10)], second=snap_of(el("Button", "Compose", 10, 10, aliases=("Wipe",))))
    r = ctl(s).click("compose")
    assert not r.ok and s.acted == []


# --- what is on top of the control ---------------------------------------------------------------------------------
def test_a_control_that_cannot_be_pressed_and_has_nothing_reported_on_it_is_not_clicked_blind():
    # scr-unpressable-uncovered
    s = Screen([el("Button", "Compose", 10, 10, actions=())], under=None)
    r = ctl(s).click("compose")
    assert not r.ok and s.acted == []


def test_two_unknown_handles_are_not_the_same_control():  # scr-same-none-handles
    target = el("Button", "Compose", 10, 10, handle=None)
    s = Screen([target], under=Element("Button", "Delete everything", (), (10, 10, 80, 30), ("Press",), handle=None))
    assert not ctl(s).click("compose").ok and s.acted == []


def test_a_different_control_with_the_same_frame_is_not_the_same_control():  # scr-same-key-unchecked
    s = Screen([el("Button", "Compose", 10, 10)], under=el("Button", "Archive", 10, 10))
    assert not ctl(s).click("compose").ok and s.acted == []


def test_only_a_label_or_icon_inside_the_button_is_a_harmless_part_of_it():  # scr-same-nonlabel-contained
    inside = (20, 15, 30, 10)
    s = Screen([el("Button", "Compose", 10, 10)], under=Element("StaticText", "Compose", (), inside))
    assert ctl(s).click("compose").ok
    for role in ("Group", "ScrollArea", "WebArea"):
        s = Screen([el("Button", "Compose", 10, 10)], under=Element(role, "", (), inside))
        assert not ctl(s).click("compose").ok and s.acted == [], role


@pytest.mark.parametrize("frame", [(110, 105, 300, 20), (110, 105, 20, 300), (10, 105, 100, 20), (110, 20, 20, 100)])
def test_a_label_sticking_out_of_the_button_on_any_side_is_something_on_top(frame):  # scr-same-right-edge-open
    s = Screen([el("Button", "Compose", 100, 100)], under=Element("StaticText", "x", (), frame))
    assert not ctl(s).click("compose").ok and s.acted == []


# --- the screenshot fallback ----------------------------------------------------------------------------------------
class Eyes:
    def __init__(self, nx, ny):
        self.reply = f'{{"x": {nx}, "y": {ny}, "label": "Compose"}}'

    def chat(self, messages, tools=None, max_tokens=None):
        return {"content": self.reply}


def shot(pid):
    return b"png", (1000, 800)


def test_the_element_the_vision_point_lands_on_must_be_the_one_the_tree_reports_there():
    # scr-vision-hit-unchecked: the point is inside the icon button, but the system reports another control there
    icon = el("Button", "", 100, 100, w=100, h=40)
    s = Screen([icon, el("Button", "Archive", 400, 100)], under=el("Button", "Archive", 400, 100))
    r = ctl(s, llm=Eyes(150, 150), vision=True, capture=shot, ask_model=False).click("write a new message")
    assert not r.ok and s.acted == [] and "can't find" in r.text


def test_the_vision_point_must_lie_inside_the_element_chosen():  # scr-vision-point-unchecked
    archive = el("Button", "Archive", 400, 100)
    s = Screen([archive, el("Button", "Compose", 100, 100)], under=archive)
    r = ctl(s, llm=Eyes(900, 700), vision=True, capture=shot, ask_model=False).click("write a new message")
    assert not r.ok and s.acted == [] and "can't find" in r.text


def test_a_vision_guess_is_confirmed_before_it_is_clicked():  # scr-vision-not-inferred
    icon = el("Button", "", 100, 100, w=100, h=40)
    s = Screen([icon, el("Button", "Archive", 400, 100)])
    c = ctl(s, llm=Eyes(150, 150), vision=True, capture=shot, ask_model=False)
    r = c.click("write a new message")
    assert not r.ok and "guessing" in r.text and s.acted == []
    assert confirm(c).ok and len(s.pressed) == 1


def test_the_text_model_is_not_asked_when_asking_the_model_is_off():  # scr-ask-model-ignored
    class Counting:
        calls = 0

        def chat(self, *a, **k):
            Counting.calls += 1
            return {"content": '{"choice": 1}'}

    s = Screen([el("Button", "Archive", 400, 100)])
    r = ctl(s, llm=Counting(), ask_model=False).click("write a new message")
    assert not r.ok and Counting.calls == 0 and s.acted == []


def test_the_model_is_shown_at_most_forty_candidates():  # scr-rank-uncapped
    seen = []

    class Brain:
        def chat(self, messages, tools=None, max_tokens=None):
            seen.append(messages[1]["content"])
            return {"content": '{"choice": null}'}

    s = Screen([el("Button", f"Item{i}", 10 + (i % 10) * 90, 10 + (i // 10) * 40) for i in range(60)])
    ctl(s, llm=Brain()).click("write a new message")
    assert seen and sum(1 for ln in seen[0].splitlines() if ln[:1].isdigit()) == 40


# --- finding the control: resolve.py ----------------------------------------------------------------------------------
def pick(*elements, said):
    m = find(snap_of(*elements), parse_request(said))
    return m.kind, [e.label for e in m.best]


def test_two_near_equal_matches_are_ambiguous_not_a_silent_pick():  # scr-margin-zero
    # "Send later" scores 0.88 and "Send to all" 0.86: close enough that guessing between them is wrong
    kind, labels = pick(el("Button", "Send later", 10, 10), el("Button", "Send to all", 10, 100), said="send")
    assert kind == "ambiguous" and set(labels) == {"Send later", "Send to all"}


def test_a_clearly_better_match_wins_over_a_longer_label():  # scr-margin-huge
    assert pick(el("Button", "Send", 10, 10), el("Button", "Send later", 10, 100), said="send")[0] == "unique"


def test_a_short_label_is_not_found_inside_a_longer_request():  # scr-short-label-contained
    assert pick(el("Button", "Go", 10, 10), said="go home")[0] == "none"
    assert pick(el("Button", "Send", 10, 10), said="send message")[0] == "unique"


def test_a_long_rambling_request_does_not_match_a_short_label():  # scr-label-contained-spread
    assert pick(el("Button", "Send", 10, 10), said="send the message to bob now")[0] == "none"
    assert pick(el("Button", "Send", 10, 10), said="send message to bob")[0] == "unique"


def test_a_misheard_word_needs_the_same_first_letter_and_a_real_word():
    # scr-fuzzy-same-start-off, scr-fuzzy-minlen-off
    assert pick(el("Button", "Cancel", 10, 10), said="cancle")[0] == "unique"
    assert pick(el("Button", "Cancel", 10, 10), said="bancel")[0] == "none"  # ratio 0.83 but another first letter
    assert pick(el("Button", "Add", 10, 10), said="adds")[0] == "unique"  # a plural is the same word (stemming)


def test_the_menu_bar_is_reachable_although_it_sits_above_the_window():  # scr-menubar-above-window
    assert pick(el("MenuBarItem", "File", 10, -20), said="file") == ("unique", ["File"])
    assert pick(el("Button", "File", 10, -20), said="file")[0] == "none"  # an ordinary control above it is not


def test_a_match_through_an_alias_is_weaker_than_one_through_the_label():  # scr-match-min-low, scr-alias-no-discount
    named = el("Button", "Mail", 10, 10, aliases=("Send",))  # "Send" is only its identifier, not what it says
    assert pick(named, said="send") == ("unique", ["Mail"])  # an exact alias hit still counts
    assert pick(named, said="send message")[0] == "none"  # "said more than it does" via an alias is not enough
    assert pick(el("Button", "Send", 10, 10), said="send message")[0] == "unique"  # but via the label it is
