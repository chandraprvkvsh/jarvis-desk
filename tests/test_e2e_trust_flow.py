"""The spoken flow end to end through Agent -> router -> Toolbox -> controller (fake screen, no model): an app the
user has not allowed asks once, the code is said, the app is remembered, the same command then works, and risky
ones still ask."""

import re

from test_screen_controller import Brain, FakeScreen, el

from jarvis.agent import Agent
from jarvis.screen.controller import ScreenController
from jarvis.screen.trust import TrustStore
from jarvis.tools import Toolbox


class Fronted(FakeScreen):
    def frontmost(self):
        return self.now.app, self.now.bundle, 42


def build(tmp_path, elements, **kw):
    s = Fronted(elements, **kw)
    store = TrustStore(tmp_path / "apps")
    tb = Toolbox(screen=ScreenController(s, clock=lambda: 0.0, trust=store), trust=store)
    brain = Brain('{"choice": null}')
    return s, store, Agent(brain, tb), brain


def code_in(text):
    return re.search(r"confirm (\d)", text).group(1)


def test_ask_once_remember_then_click(tmp_path):
    s, store, agent, brain = build(tmp_path, [el("Button", "Compose", 10, 10), el("Button", "Send", 100, 10)])
    first = agent.handle("click compose")
    assert not first.ok and "allow" in first.spoken.lower() and s.pressed == [] and s.reads == 0
    ok = agent.handle(f"confirm {code_in(first.text)}")
    assert ok.ok and s.pressed == [] and store.is_trusted("Mail", "com.apple.mail")
    again = agent.handle("click compose")
    assert again.ok and s.pressed == ["Compose"]
    assert brain.seen == []  # no word of it went to the model


def test_a_risky_button_in_a_trusted_app_still_asks_and_the_code_works_once(tmp_path):
    s, store, agent, brain = build(tmp_path, [el("Button", "Send", 10, 10)])
    store.add("Mail", "com.apple.mail")
    asked = agent.handle("click send")
    assert not asked.ok and s.pressed == []
    assert agent.handle("confirm 0").ok is False and s.pressed == []  # wrong code cancels
    asked = agent.handle("click send")
    assert agent.handle(f"confirm {code_in(asked.text)}").ok and s.pressed == ["Send"]
    assert agent.handle(f"confirm {code_in(asked.text)}").ok is False  # replaying the code does nothing
    assert s.pressed == ["Send"] and brain.seen == []


def test_a_denied_app_is_never_asked_about(tmp_path):
    s, store, agent, _ = build(tmp_path, [el("Button", "Next", 10, 10)], app="1Password",
                               bundle="com.1password.1password")  # fmt: skip
    r = agent.handle("click next")
    assert not r.ok and "allow" not in r.spoken.lower() and s.reads == 0 and not store.entries()


def test_keys_in_an_untrusted_app_ask_and_send_nothing(tmp_path):
    sent = []
    s = Fronted([el("Button", "Next", 10, 10)])
    store = TrustStore(tmp_path / "apps")
    tb = Toolbox(screen=ScreenController(s, clock=lambda: 0.0, trust=store), trust=store,
                 front_app=lambda: ("Mail", "com.apple.mail"), secure=lambda: False, trusted=lambda: True,
                 key_sender=sent.append)  # fmt: skip
    agent = Agent(Brain('{"choice": null}'), tb)
    r = agent.handle("press command c")
    assert not r.ok and "allow" in r.spoken.lower() and sent == []
