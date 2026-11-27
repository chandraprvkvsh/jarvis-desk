"""Safety gates: default-confirm in dialogs (also in other languages), unnamed and window buttons, and a name too
long to read in full. Each test failed before the change it covers."""

import pytest
from test_screen_ax_walk import Node, by_role, rig, snap  # noqa: F401  (rig is a fixture)
from test_screen_controller import FakeScreen, el

from jarvis.screen import policy
from jarvis.screen.controller import ScreenController
from jarvis.screen.elements import Element


def ctl(screen, **kw):
    return ScreenController(screen, clock=kw.pop("clock", lambda: 0.0), **kw)


def btn(label, **kw):
    return Element("Button", label, full_text=label, frame=(0, 0, 80, 30), **kw)


# --- anything in a dialog is held, whatever it says ---
@pytest.mark.parametrize("label", [
    "Yes", "OK", "Continue", "Run", "Open Anyway", "Allow", "Trust", "Install", "Replace", "Overwrite", "Erase",
    "Remove", "Open", "Save", "Done", "Proceed", "Got it", "Turn on", "Enable", "Next",
])  # fmt: skip
def test_every_control_inside_a_dialog_is_confirmed(label):
    assert policy.confirm_reason(btn(label, in_dialog=True)) is not None


@pytest.mark.parametrize("label", ["Yes", "OK", "Run", "Open Anyway"])
def test_every_control_in_a_dialog_window_is_confirmed(label):
    assert policy.confirm_reason(btn(label), "Untitled", dialog_window=True) is not None


@pytest.mark.parametrize("label", ["Cancel", "Close", "Not Now", "No Thanks", "Learn More", "Help", "Dismiss"])
def test_cancelling_out_of_a_dialog_needs_no_code(label):
    assert policy.confirm_reason(btn(label, in_dialog=True)) is None


def test_a_text_field_or_row_in_a_dialog_only_takes_focus_or_selection():
    f = Element("TextField", "Name", full_text="Name", in_dialog=True)
    r = Element("Row", "", full_text="", in_dialog=True)
    assert policy.confirm_reason(f) is None and policy.confirm_reason(r) is None


def test_the_same_label_outside_a_dialog_is_unchanged():
    assert policy.confirm_reason(btn("OK")) is None and policy.confirm_reason(btn("Continue")) is None


@pytest.mark.parametrize("label", [
    "Supprimer", "Eliminar", "Enviar", "Löschen", "Senden", "Bezahlen", "Удалить", "削除", "Envoyer", "Borrar",
    "Entfernen", "Kaufen", "Comprar", "Elimina", "Invia", "Verwijderen", "Excluir", "Pagar", "Payer", "Acheter",
    "Отправить", "送信", "삭제", "删除", "Löschen bestätigen",
])  # fmt: skip
def test_destructive_words_in_other_languages_are_confirmed(label):
    assert policy.confirm_reason(btn(label), "New Message") is not None


@pytest.mark.parametrize("label", ["Compose", "Archive", "Reply", "Neu", "Nuevo", "Responder"])
def test_ordinary_labels_in_latin_scripts_are_not_held(label):
    assert policy.confirm_reason(btn(label), "Mail") is None


def test_a_label_in_a_script_the_policy_cannot_read_is_held():
    assert policy.confirm_reason(btn("Создать"), "Mail") is not None  # "Create": unreadable, so held


# --- a control with no name is a guess, and a window's close button is named ---
def test_an_unnamed_control_needs_a_confirmation():
    assert policy.confirm_reason(Element("Button", "", frame=(0, 0, 20, 20))) is not None


def test_a_close_button_needs_a_confirmation_because_it_can_lose_unsaved_work():
    assert policy.confirm_reason(btn("Close window", subrole="CloseButton")) is not None


def test_the_first_button_never_presses_an_unnamed_control_without_a_code():
    s = FakeScreen([el("Button", "", 10, 10, subrole="")])
    r = ctl(s).click("the first button")
    assert not r.ok and s.pressed == [] and "confirm" in r.spoken.lower()


def test_window_buttons_get_names_and_close_asks_for_a_code(rig):  # noqa: F811
    close = Node("Button", subrole="CloseButton", frame=(5, 5, 14, 14))
    mini = Node("Button", subrole="MinimizeButton", frame=(25, 5, 14, 14))
    zoom = Node("Button", subrole="ZoomButton", frame=(45, 5, 14, 14))
    _, _, s = snap(rig, close, mini, zoom)
    names = {e.subrole: e.label for e in by_role(s, "Button")}
    assert names == {"CloseButton": "Close window", "MinimizeButton": "Minimize window", "ZoomButton": "Zoom window"}
    assert policy.confirm_reason(next(e for e in s.elements if e.subrole == "CloseButton")) is not None
    assert policy.confirm_reason(next(e for e in s.elements if e.subrole == "MinimizeButton")) is None


# --- a name too long to be read in full is itself suspicious ---
def test_a_name_longer_than_the_read_cap_is_marked_clipped_and_held(rig):  # noqa: F811
    hidden = "Okay " + "pad " * 150 + "delete"  # the risky word sits past character 600
    _, _, s = snap(rig, Node("Button", title=hidden))
    (e,) = by_role(s, "Button")
    assert e.clipped and "delete" not in e.full_text
    assert policy.confirm_reason(e) is not None


def test_a_short_name_is_not_clipped(rig):  # noqa: F811
    _, _, s = snap(rig, Node("Button", title="Compose"))
    (e,) = by_role(s, "Button")
    assert not e.clipped and policy.confirm_reason(e) is None


def test_a_name_just_inside_the_cap_is_not_clipped(rig):  # noqa: F811
    _, _, s = snap(rig, Node("Button", title="a" * 599))
    assert not by_role(s, "Button")[0].clipped


def test_dialog_context_comes_from_a_sheet_or_a_dialog_window(rig):  # noqa: F811
    inside = Node("Button", title="Run", frame=(20, 20, 60, 20))
    outside = Node("Button", title="Run", frame=(20, 80, 60, 20))
    _, _, s = snap(rig, Node("Sheet", kids=[inside]), outside)
    flags = sorted((e.frame[1], e.in_dialog) for e in by_role(s, "Button"))
    assert flags == [(20, True), (80, False)]


# --- a sensitive window is never described to the model, and never screenshotted for it ---
class CountingLLM:
    def __init__(self):
        self.calls = 0

    def chat(self, messages, tools=None, n=None):
        self.calls += 1
        return {"content": '{"choice": 1}'}


def _sensitive_screens():
    from jarvis.screen.elements import Snapshot

    plain = [el("Button", "Compose", 10, 10), el("Button", "Archive", 100, 10)]
    secure = plain + [Element("TextField", "Password", frame=(10, 60, 100, 30), subrole="SecureTextField")]
    s_title = FakeScreen(plain, window="Sign in to your bank")
    s_secure = FakeScreen(secure, window="Account")
    s_partial = FakeScreen(plain, window="Account")
    s_partial.now = Snapshot("Mail", "com.apple.mail", "Account", s_partial.now.window_frame, plain, pid=42,
                             truncated=True)  # fmt: skip
    return {"title": s_title, "password field": s_secure, "partly read": s_partial}


@pytest.mark.parametrize("why", ["title", "password field", "partly read"])
def test_a_sensitive_window_never_reaches_the_ranker_or_vision(why):
    s = _sensitive_screens()[why]
    llm, shots = CountingLLM(), []
    c = ctl(s, llm=llm, ask_model=True, vision=True, capture=lambda pid: shots.append(pid) or None)
    r = c.click("the thing that sends it")
    assert llm.calls == 0 and shots == []
    assert not r.ok and "model" in r.spoken.lower() and s.pressed == []


def test_an_ordinary_window_still_uses_the_ranker():
    s = FakeScreen([el("Button", "Compose", 10, 10), el("Button", "Archive", 100, 10)])
    llm = CountingLLM()
    ctl(s, llm=llm, ask_model=True).click("the thing that writes a message")
    assert llm.calls == 1


# --- --no-screen refuses every screen tool; none of them may crash ---
def test_every_screen_tool_refuses_under_no_screen_without_crashing():
    from jarvis.cli import _ScreenOff
    from jarvis.tools import Toolbox

    tb = Toolbox(screen=_ScreenOff(), front_app=lambda: ("Mail", "com.apple.mail"), secure=lambda: False,
                 trusted=lambda: True, key_sender=lambda c: pytest.fail("a key was sent"))  # fmt: skip
    results = [tb.click("send"), tb.scroll("down"), tb.read_screen(), tb.repeat_click(), tb.press_keys("command c")]
    for r in results:
        assert r.ok is False and "off" in (r.spoken + r.text).lower()
    assert tb.answer_pending("confirm 1") is None and tb.has_pending is False


# --- "again" refuses a denied app BEFORE reading its screen, exactly like a click ---
def test_repeat_refuses_a_denied_app_before_reading_anything():
    s = FakeScreen([el("Button", "Next", 10, 10)])
    c = ctl(s)
    assert c.click("next").ok
    s.now = type(s.now)("1Password", "com.1password.1password", "Vault", s.now.window_frame, s.now.elements, pid=42)
    s.frontmost = lambda: ("1Password", "com.1password.1password", 42)
    reads_before = s.reads
    r = c.repeat()
    assert not r.ok and s.reads == reads_before and s.pressed == ["Next"]


# --- no spoken word reaches the model while a click question is open, or after it ---
@pytest.mark.parametrize("said", ["confirm 9", "confirm", "cancel", "four", "number two", "yes confirm 3"])
def test_answers_to_a_click_question_never_reach_the_model(said):
    from test_screen_controller import Brain

    from jarvis.agent import Agent
    from jarvis.tools import Toolbox

    brain = Brain('{"choice": null}')
    ctrl = ctl(FakeScreen([el("Button", "Send", 10, 10), el("Button", "Archive", 100, 10)]))
    a = Agent(brain, Toolbox(screen=ctrl))
    asked = a.handle("click send")
    assert ctrl.pending is not None and "confirm" in asked.text.lower()
    seen_before = len(brain.seen)
    a.handle(said)
    assert len(brain.seen) == seen_before


# --- a look-alike control owned by ANOTHER process does not pass the hit test ---
class OwnedScreen(FakeScreen):
    def __init__(self, *a, owner=42, **kw):
        super().__init__(*a, **kw)
        self.owner = owner

    def owner_pid(self, e):
        return self.owner


def test_a_cover_owned_by_another_process_is_refused_even_if_it_looks_identical():
    s = OwnedScreen([el("Button", "Compose", 10, 10)], owner=999)  # the hit test finds a twin owned by pid 999
    s.under = Element("Button", "Compose", (), s.now.elements[0].frame, ("Press",), True, "", handle=object())
    s.owner_pid = lambda e: 999 if e is s.under else 42
    r = ctl(s).click("compose")
    assert not r.ok and s.pressed == [] and s.clicked == [] and "on top" in r.text.lower()


def test_the_same_owner_passes():
    s = OwnedScreen([el("Button", "Compose", 10, 10)], owner=42)
    assert ctl(s).click("compose").ok and s.pressed == ["Compose"]


def test_an_unknown_owner_does_not_block_a_click():
    s = OwnedScreen([el("Button", "Compose", 10, 10)], owner=None)
    assert ctl(s).click("compose").ok


# --- the web switch is for Chromium/Electron only, undone to its ORIGINAL value, also on SIGTERM ---
import signal  # noqa: E402
from types import SimpleNamespace  # noqa: E402

from test_screen_ax_walk import FakeAS  # noqa: E402

from jarvis.screen import ax  # noqa: E402

_REAL_ENABLE_WEB = ax.AXScreen._enable_web


@pytest.fixture
def flags(monkeypatch, rig):  # noqa: F811
    """A fake Accessibility API that records writes to the two web switches and remembers their values."""
    api, screen = rig(Node("Button", title="Only"))
    state: dict[str, object] = {}
    writes: list[tuple[str, object]] = []
    base_get = FakeAS.AXUIElementCopyAttributeValue

    def get(self, el, name, ctx):
        if el is self.app and name in ("AXEnhancedUserInterface", "AXManualAccessibility"):
            return (0, state[name]) if name in state else (-25205, None)
        return base_get(self, el, name, ctx)

    def put(self, el, name, value):
        writes.append((name, value))
        state[name] = value
        return 0

    monkeypatch.setattr(FakeAS, "AXUIElementCopyAttributeValue", get)
    monkeypatch.setattr(FakeAS, "AXUIElementSetAttributeValue", put, raising=False)
    monkeypatch.setattr(ax.AXScreen, "_enable_web", _REAL_ENABLE_WEB)
    monkeypatch.setattr(ax.signal, "signal", lambda *a: signal.SIG_DFL)  # never install a real handler in the suite
    try:
        yield SimpleNamespace(api=api, screen=screen, state=state, writes=writes)
    finally:
        # Restore while the fake API is installed, then release this fixture's exit callback.
        screen.restore()
        ax.atexit.unregister(screen.restore)


def _as(monkeypatch, bundle, electron=False):
    monkeypatch.setattr(ax, "frontmost_app", lambda: ("App", bundle, 4242))
    monkeypatch.setattr(ax, "_is_electron", lambda pid: electron, raising=False)


def test_a_native_app_never_gets_the_web_switches(flags, monkeypatch):
    _as(monkeypatch, "com.apple.mail")
    flags.screen.snapshot()
    assert flags.writes == []


def test_chromium_gets_the_enhanced_switch_only_and_it_is_undone(flags, monkeypatch):
    _as(monkeypatch, "com.google.Chrome")
    flags.screen.snapshot()
    assert ("AXEnhancedUserInterface", True) in flags.writes
    assert all(name != "AXManualAccessibility" for name, _ in flags.writes)
    flags.screen.restore()
    assert flags.state["AXEnhancedUserInterface"] is False


def test_a_switch_the_user_already_had_on_is_left_on(flags, monkeypatch):
    _as(monkeypatch, "com.google.Chrome")
    flags.state["AXEnhancedUserInterface"] = True
    flags.screen.snapshot()
    flags.screen.restore()
    assert flags.state["AXEnhancedUserInterface"] is True


def test_electron_gets_the_manual_switch(flags, monkeypatch):
    _as(monkeypatch, "com.tinyspeck.slackmacgap", electron=True)
    flags.screen.snapshot()
    assert ("AXManualAccessibility", True) in flags.writes
    flags.screen.restore()
    assert flags.state["AXManualAccessibility"] is False


def test_sigterm_restores_the_switches_before_the_process_dies(flags, monkeypatch):
    import os

    installed = {}
    monkeypatch.setattr(ax.signal, "signal", lambda sig, h: installed.setdefault(sig, h) and None or signal.SIG_DFL)
    killed = []
    monkeypatch.setattr(ax.os, "kill", lambda pid, sig: killed.append(sig))
    _as(monkeypatch, "com.google.Chrome")
    flags.screen.snapshot()
    assert signal.SIGTERM in installed
    installed[signal.SIGTERM](signal.SIGTERM, None)
    assert flags.state["AXEnhancedUserInterface"] is False and killed == [signal.SIGTERM] and os.getpid()


# --- repeated wrong codes lock the click feature for a short while ---
class Clock:
    t = 0.0

    def __call__(self):
        return self.t


def test_three_wrong_codes_in_a_minute_lock_clicking_for_a_while():
    clock = Clock()
    s = FakeScreen([el("Button", "Send", 10, 10), el("Button", "Compose", 100, 10)])
    c = ScreenController(s, clock=clock)
    for _ in range(3):
        assert not c.click("send").ok  # asks for a code
        assert "wrong code" in c.answer("confirm 0").text.lower()
    r = c.click("compose")
    assert not r.ok and "wrong code" in r.text.lower() and s.pressed == []
    clock.t += 31
    assert c.click("compose").ok and s.pressed == ["Compose"]


def test_a_right_code_after_two_wrong_ones_still_works_and_resets_nothing_else():
    clock = Clock()
    s = FakeScreen([el("Button", "Send", 10, 10)])
    c = ScreenController(s, clock=clock)
    for _ in range(2):
        c.click("send")
        c.answer("confirm 0")
    asked = c.click("send")
    code = asked.text.split("confirm ")[1][0]
    assert c.answer(f"confirm {code}").ok and s.pressed == ["Send"]


# --- the front app comes from the Accessibility focus, not from the cached workspace value ---
def test_frontmost_app_prefers_the_accessibility_focus_over_the_workspace_cache(monkeypatch):
    import sys
    from types import ModuleType

    class FakeApp:
        def __init__(self, pid, name, bundle):
            self.pid, self.name, self.bundle = pid, name, bundle

        def localizedName(self):  # noqa: N802
            return self.name

        def bundleIdentifier(self):  # noqa: N802
            return self.bundle

        def processIdentifier(self):  # noqa: N802
            return self.pid

    new, stale = FakeApp(7, "Notes", "com.apple.Notes"), FakeApp(1, "Old", "com.example.old")
    appkit = ModuleType("AppKit")
    appkit.NSRunningApplication = SimpleNamespace(runningApplicationWithProcessIdentifier_=lambda pid: new)
    appkit.NSWorkspace = SimpleNamespace(sharedWorkspace=lambda: SimpleNamespace(frontmostApplication=lambda: stale))
    monkeypatch.setitem(sys.modules, "AppKit", appkit)
    api = SimpleNamespace(
        AXUIElementCreateSystemWide=lambda: "sys",
        AXUIElementSetMessagingTimeout=lambda e, t: 0,
        AXUIElementCopyAttributeValue=lambda e, n, c: (0, "focused-app"),
        AXUIElementGetPid=lambda e, c: (0, 7),
    )
    monkeypatch.setattr(ax, "_api", lambda: api)
    assert ax.frontmost_app() == ("Notes", "com.apple.Notes", 7)
    api.AXUIElementCopyAttributeValue = lambda e, n, c: (-25204, None)  # Accessibility will not say: fall back
    assert ax.frontmost_app() == ("Old", "com.example.old", 1)


# --- generic containers do not use up the depth budget; a hostile chain is still bounded -------------
def _chain(n, leaf):
    node = leaf
    for _ in range(n):
        node = Node("Group", kids=[node])
    return node


def test_a_control_forty_groups_deep_is_found(rig):  # noqa: F811
    _, _, s = snap(rig, _chain(40, Node("Button", title="Deep")))
    assert [e.label for e in by_role(s, "Button")] == ["Deep"]


def test_a_control_sixty_groups_deep_is_found(rig):  # noqa: F811
    _, _, s = snap(rig, _chain(60, Node("Button", title="Deeper")))
    assert [e.label for e in by_role(s, "Button")] == ["Deeper"]


def test_meaningful_levels_still_count_against_the_budget(rig):  # noqa: F811
    node = Node("Button", title="Buried")
    for _ in range(45):
        node = Node("ScrollArea", kids=[node])
    _, _, s = snap(rig, node)
    assert by_role(s, "Button") == [] and s.truncated  # 45 real levels is past max_depth: stop, and say it was partial


def test_an_endless_chain_of_groups_is_cut_off_and_reported(rig):  # noqa: F811
    _, _, s = snap(rig, _chain(400, Node("Button", title="Never")))
    assert by_role(s, "Button") == [] and s.truncated


# --- R2 (lite): a misheard digit word still matches the code, never a wrong one -------------------------------
@pytest.mark.parametrize("code,said", [
    ("4", "confirm for"), ("2", "confirm to"), ("2", "confirm too"), ("1", "confirm won"), ("8", "confirm ate"),
    ("4", "yes confirm fore"), ("4", "confirm four"),
])  # fmt: skip
def test_homophones_of_the_code_digit_are_accepted(code, said):
    s = FakeScreen([el("Button", "Send", 10, 10)])
    c = ctl(s)
    assert not c.click("send").ok
    c.pending.code = code  # the code is random; pin it so the spoken form can be tested
    assert c.answer(said).ok and s.pressed == ["Send"]


@pytest.mark.parametrize("said,code", [("confirm to", "7"), ("confirm for", "7"), ("confirm five", "4"),
                                       ("confirm", "4"), ("confirm six", "4")])  # fmt: skip
def test_a_homophone_of_another_digit_is_a_wrong_code(said, code):
    s = FakeScreen([el("Button", "Send", 10, 10)])
    c = ctl(s)
    c.click("send")
    c.pending.code = code
    r = c.answer(said)
    assert not r.ok and "wrong code" in r.text.lower() and s.pressed == []


def test_a_homophone_code_is_an_answer_shape_so_it_never_reaches_the_model():
    from jarvis.agent import is_stray_confirm
    from jarvis.screen.controller import is_answer_shape

    assert is_answer_shape("confirm for") and is_stray_confirm("confirm for")


def test_labelled_wrapper_groups_do_not_use_the_depth_budget_either(rig):  # noqa: F811
    node = Node("Button", title="Landmarked")
    for i in range(45):
        node = Node("Group", title=f"g{i}", kids=[node])
    _, _, s = snap(rig, node)
    assert [e.label for e in by_role(s, "Button")] == ["Landmarked"]
