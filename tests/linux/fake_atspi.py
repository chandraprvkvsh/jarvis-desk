"""A fake AT-SPI binding: a tree of FakeAcc objects behind the few calls jarvis.linux.atspi makes."""

from __future__ import annotations

from types import SimpleNamespace

Rect = SimpleNamespace


class Role:
    def __init__(self, nick):
        self.value_nick = nick


class States:
    def __init__(self, s):
        self.s = s

    def contains(self, st):
        return st in self.s


class FakeAcc:
    def __init__(self, role, name="", children=(), states=("SHOWING", "ENABLED"), box=(10, 10, 100, 30),
                 actions=(), desc="", pid=4242):
        self.role, self.name, self.kids, self.states = role, name, list(children), set(states)
        self.box, self.actions, self.desc, self.pid = box, list(actions), desc, pid
        self.done: list[int] = []
        self.focused = False

    def get_role(self):
        return Role(self.role)

    def get_name(self):
        return self.name

    def get_description(self):
        return self.desc

    def get_child_count(self):
        return len(self.kids)

    def get_child_at_index(self, i):
        return self.kids[i]

    def get_state_set(self):
        return States(self.states)

    def get_process_id(self):
        return self.pid


class FakeA:
    StateType = SimpleNamespace(**{n: n for n in
                                   "ACTIVE FOCUSED ENABLED SENSITIVE SHOWING EDITABLE MODAL".split()})
    CoordType = SimpleNamespace(SCREEN="screen")

    def __init__(self, apps):
        self.desktop = FakeAcc("desktop frame", children=apps)
        outer = self

        class Component:
            @staticmethod
            def get_extents(acc, _c):
                x, y, w, h = acc.box
                return Rect(x=x, y=y, width=w, height=h)

            @staticmethod
            def grab_focus(acc):
                acc.states.add("FOCUSED")
                return True

        class Action:
            @staticmethod
            def get_n_actions(acc):
                return len(acc.actions)

            @staticmethod
            def get_action_name(acc, i):
                return acc.actions[i]

            @staticmethod
            def do_action(acc, i):
                acc.done.append(i)
                return True

        self.Component, self.Action = Component, Action
        self.outer = outer

    def get_desktop(self, n):
        return self.desktop


def app_with_window(name, children, title="Window", wrole="frame", active=True, pid=4242, wstates=()):
    win = FakeAcc(wrole, title, children, states=("SHOWING", "ENABLED", *(("ACTIVE",) if active else ()), *wstates),
                  box=(0, 0, 800, 600), pid=pid)
    return FakeAcc("application", name, [win], pid=pid), win


def button(name, **kw):
    return FakeAcc("push-button", name, actions=kw.pop("actions", ["click"]), **kw)
