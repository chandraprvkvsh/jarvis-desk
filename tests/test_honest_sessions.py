"""The terminal probe when osascript or ps cannot even start (missing binary, fork limit): a fixed error, unknown
kinds, never a crash. Fakes only (test_sessions.Mac)."""

import pytest
from test_sessions import CLAUDE, SHELL, Mac

from jarvis.sessions import ERROR_SPOKEN, ITERM, TERMINAL, SessionProbe


def cannot_start(mac, *names, exc=FileNotFoundError):
    def run(argv):
        if argv[0] in names:
            raise exc(2, f"No such file or directory: {argv[0]}")
        return mac(argv)

    return run


@pytest.mark.parametrize("exc", [FileNotFoundError, PermissionError, BlockingIOError])
def test_osascript_that_cannot_start_is_a_fixed_error_per_app(exc):
    mac = Mac(terminal={506: ["ttys003"]})
    got = SessionProbe(cannot_start(mac, "osascript", exc=exc), installed=lambda b: True).sessions()
    assert got.sessions == []
    assert [(e.bundle, e.code, e.text, e.spoken) for e in got.errors] == [
        (TERMINAL, "error", "osascript could not start", ERROR_SPOKEN),
        (ITERM, "error", "osascript could not start", ERROR_SPOKEN)]


def test_front_tty_is_none_when_osascript_cannot_start():
    probe = SessionProbe(cannot_start(Mac(), "osascript"))
    assert probe.front_tty(TERMINAL) is None and probe.last_error.text == "osascript could not start"


def test_ps_that_cannot_start_gives_unknown_kinds():
    mac = Mac(terminal={506: ["ttys003", "ttys004"]}, fg={"ttys003": SHELL, "ttys004": CLAUDE})
    probe = SessionProbe(cannot_start(mac, "ps"), installed=lambda b: b == TERMINAL)
    got = probe.sessions()
    assert [(s.tty, s.kind) for s in got.sessions] == [("ttys003", "unknown"), ("ttys004", "unknown")]
    assert probe.foreground_kinds() is None
    assert probe.front_shell(TERMINAL) is None
