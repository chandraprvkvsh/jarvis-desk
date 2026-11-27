# ruff: noqa: E501
"""Terminal sessions: which Terminal/iTerm2 tab runs claude or codex, "switch to the claude terminal", "next claude".

Everything here runs against fakes: the runner answers osascript and ps from a small model of two terminal apps, and
the window and desktop backends are fakes. Nothing reaches the real Mac (conftest also blocks the real runner).
Fixture lines are shaped like real output read on a Mac (recent macOS, Terminal, current iTerm2)."""

import subprocess

import pytest

from jarvis import sessions as S
from jarvis.desktops import Desktops, Layout
from jarvis.router import route
from jarvis.sessions import (
    FRONT_TTY_SCRIPTS,
    ITERM,
    LIST_SCRIPTS,
    SELECT_SCRIPTS,
    TERMINAL,
    SessionMemory,
    SessionProbe,
    kind_of,
    parse_list,
    parse_new_window,
    parse_ps_all,
    parse_ps_comm,
    parse_session_command,
)
from jarvis.tools import Toolbox
from jarvis.windows import Rect, Win

G1 = "0E4A1F0B-1111-4C59-9D7E-6A1B2C3D4E5F"
G2 = "0E4A1F0B-2222-4C59-9D7E-6A1B2C3D4E5F"
G3 = "0E4A1F0B-3333-4C59-9D7E-6A1B2C3D4E5F"

SHELL = [(500, 500, 500, "zsh", "-zsh")]
CLAUDE = [(600, 600, 600, "2.1.321", "claude"), (601, 600, 600, "node", "node"), (602, 600, 600, "caffeinate", "caffeinate")]
CODEX = [(700, 700, 700, "codex", "codex")]
PYTHON = [(800, 800, 800, "python3.12", "python3")]


def ps_rows(fg):
    """`ps -A -o tty=,pid=,ppid=,pgid=,tpgid=,ucomm=` as macOS prints it: each tab's shell is started by `login` (seen
    for Terminal and iTerm2 on a recent macOS). A row may carry a 6th field: its parent pid (None: a parent not in ps)."""
    rows = ["?? 1 0 1 0 launchd"]
    for n, (tty, procs) in enumerate(fg.items()):
        login = 300 + n
        tpgid = procs[0][2] if procs else 0
        rows.append(f"{tty} {login} 1 {login} {tpgid} login")
        lead = next((p[0] for p in procs if p[0] == p[2]), procs[0][0] if procs else 0)
        for p in procs:
            pid, pgid, tpgid, ucomm = p[0], p[1], p[2], p[3]
            ppid = p[5] if len(p) > 5 else (login if pid == lead else lead)
            rows.append(f"{tty} {pid} {99999 if ppid is None else ppid} {pgid} {tpgid} {ucomm}")
    return "\n".join(rows) + "\n"


class Mac:
    """Two terminal apps, their tabs and what runs in them, answering osascript and ps like macOS does."""

    def __init__(self, terminal=None, iterm=None, fg=None, front=TERMINAL):
        # terminal: {wid: [tty, ...]} (tabs in order); iterm: {wid: [(guid, tty), ...]}
        self.terminal = {506: ["ttys003"]} if terminal is None else terminal
        self.iterm = {} if iterm is None else iterm
        self.fg = {"ttys003": SHELL} if fg is None else fg  # tty -> foreground rows (pid, pgid, tpgid, ucomm, comm)
        self.front = front  # the front app's bundle
        self.front_win = {TERMINAL: next(iter(self.terminal), None), ITERM: next(iter(self.iterm), None)}
        self.selected = {}  # (bundle, wid) -> tty
        self.calls: list = []
        self.fail: dict = {}  # ("list"|"front"|"select"|"ps"|"comm", bundle or "") -> "denied"|"timeout"|"closed"|"closed-once"|"error"
        self.not_running: set = set()
        self.extra_ps = ""

    def _fail(self, what, bundle, argv):
        how = self.fail.get((what, bundle))
        if how == "closed-once":
            del self.fail[(what, bundle)]
            how = "closed"
        if how == "timeout":
            raise subprocess.TimeoutExpired(argv, 3)
        if how == "denied":
            return subprocess.CompletedProcess(argv, 1, "", "execution error: Not authorized to send Apple events to iTerm. (-1743)")
        if how == "closed":
            return subprocess.CompletedProcess(argv, 1, "", "execution error: Can't get window 2. Invalid index. (-1719)")
        if how == "missing":  # what compiling a script for an app that is not installed gives
            return subprocess.CompletedProcess(argv, 1, "", "syntax error: Expected end of line but found identifier. (-1728)")
        if how == "error":
            return subprocess.CompletedProcess(argv, 1, "", "execution error: secret words here (-1708)")
        return None

    def tty_of_front(self, bundle):
        wid = self.front_win.get(bundle)
        if wid is None:
            return None
        if (bundle, wid) in self.selected:
            return self.selected[(bundle, wid)]
        tabs = self.terminal.get(wid) if bundle == TERMINAL else [t for _, t in self.iterm.get(wid, [])]
        return tabs[0] if tabs else None

    def __call__(self, argv):
        self.calls.append(list(argv))
        ok = lambda out: subprocess.CompletedProcess(argv, 0, out, "")  # noqa: E731
        if argv[0] == "osascript":
            script, args = argv[2], argv[4:] if "--" in argv else []
            for bundle in (TERMINAL, ITERM):
                if script == LIST_SCRIPTS[bundle]:
                    bad = self._fail("list", bundle, argv)
                    if bad is not None:
                        return bad
                    if bundle in self.not_running:
                        return ok("")
                    if bundle == TERMINAL:
                        return ok("".join(f"T\t{w}\t{i}\t/dev/{t}\n" for w, tabs in self.terminal.items() for i, t in enumerate(tabs, 1)))
                    return ok("".join(f"I\t{w}\t{i}\t{g}\t/dev/{t}\n" for w, ss in self.iterm.items() for i, (g, t) in enumerate(ss, 1)))
                if script == FRONT_TTY_SCRIPTS[bundle]:
                    bad = self._fail("front", bundle, argv)
                    if bad is not None:
                        return bad
                    t = self.tty_of_front(bundle)
                    return ok(f"/dev/{t}\n" if t else "")
                if script == SELECT_SCRIPTS[bundle]:
                    bad = self._fail("select", bundle, argv)
                    if bad is not None:
                        return bad
                    if bundle == TERMINAL:
                        wid, dev = int(args[0]), args[1]
                        if dev.removeprefix("/dev/") in self.terminal.get(wid, []):
                            self.selected[(bundle, wid)] = dev.removeprefix("/dev/")
                            return ok("ok\n")
                        return ok("gone\n")
                    for wid, ss in self.iterm.items():
                        for g, t in ss:
                            if g == args[0]:
                                self.selected[(bundle, wid)] = t
                                return ok("ok\n")
                    return ok("gone\n")
            raise AssertionError(f"unexpected script: {script[:60]}")
        if argv[0] == "ps":
            if argv[1] == "-A":
                bad = self._fail("ps", "", argv)
                if bad is not None:
                    return bad
                return ok(ps_rows(self.fg) + self.extra_ps)
            bad = self._fail("comm", "", argv)
            if bad is not None:
                return bad
            want = {int(x) for x in argv[-1].split(",")}
            return ok("\n".join(f"{p[0]} {p[4]}" for procs in self.fg.values() for p in procs if p[0] in want) + "\n")
        raise AssertionError(f"unexpected command: {argv[0]}")

    def scripts(self):
        return [c[2] for c in self.calls if c[0] == "osascript"]


class Spaces:
    """A desktop backend: two desktops (ids 10 and 20), Control+Arrow moves between them."""

    def __init__(self, where=None, active=10, step_ok=True):
        self.spaces, self.active, self.where, self.step_ok = (10, 20), active, where or {}, step_ok
        self.log: list = []

    def layout(self):
        return Layout(self.spaces, self.active)

    def step(self, direction):
        self.log.append(("step", direction))
        if not self.step_ok:
            return False
        i = self.spaces.index(self.active) + direction
        self.active = self.spaces[max(0, min(i, len(self.spaces) - 1))]
        return True

    def _spaces_of_wid(self, wid):
        return [self.where.get(wid, 10)]

    def elsewhere(self, bundles, name):
        return []


class Wins:
    """Accessibility windows: only the windows on the shown desktop are visible (as macOS does)."""

    def __init__(self, mac, spaces, trusted=True, focus_ok=True):
        self.mac, self.spaces, self._trusted, self.focus_ok = mac, spaces, trusted, focus_ok
        self.focused: list = []

    def trusted(self):
        return self._trusted

    def screens(self):
        return [Rect(0, 0, 1000, 800)]

    def windows(self, bundles, name):
        out = []
        for bundle, table, app in ((TERMINAL, self.mac.terminal, "Terminal"), (ITERM, self.mac.iterm, "iTerm2")):
            for wid in table:
                if (bundles is None or bundle in bundles) and self.spaces.where.get(wid, 10) == self.spaces.active:
                    out.append(Win(app, bundle, "claude codex", Rect(0, 0, 400, 300), handle=wid))  # titles say anything
        return out

    def focus(self, w):
        self.focused.append(w.handle)
        self.spaces.log.append(("focus", w.handle))
        if self.focus_ok:
            self.mac.front, self.mac.front_win[w.bundle] = w.bundle, w.handle
        return True

    def front_bundle(self):
        return self.mac.front


def box(mac, spaces=None, wins=None, trusted=True, installed=(TERMINAL, ITERM), clock=None, runner=None, **kw):
    spaces = spaces or Spaces()
    wins = wins or Wins(mac, spaces)
    clock = clock or (lambda: 0.0)
    probe = SessionProbe(runner or mac, installed=lambda b: b in installed, clock=clock)
    tb = Toolbox(runner or mac, windows=wins, desktops=Desktops(spaces, sleep=lambda s: None), sleep=lambda s: None,
                 trusted=lambda: trusted, frontmost=lambda: mac.front, clock=clock, sessions=probe, **kw)
    return tb, wins, spaces


# --- parsing ------------------------------------------------------------------------------------------------------
def test_terminal_and_iterm_lists_parse_into_sessions():
    t = parse_list(TERMINAL, "T\t506\t1\t/dev/ttys003\nT\t506\t2\t/dev/ttys004\n")
    assert [(s.app, s.window_id, s.tab_index, s.tty, s.key) for s in t] == [
        ("Terminal", 506, 1, "ttys003", "506:ttys003"), ("Terminal", 506, 2, "ttys004", "506:ttys004")]
    i = parse_list(ITERM, f"I\t207\t1\t{G1}\t/dev/ttys005\n")
    assert [(s.app, s.window_id, s.key, s.tty) for s in i] == [("iTerm2", 207, G1, "ttys005")]


@pytest.mark.parametrize("line", [
    "T\t506\t1\t/dev/ttys003\textra",  # wrong field count
    "T\t506\t/dev/ttys003",
    "I\t506\t1\t/dev/ttys003",  # another app's prefix
    "T\t506\t1\t/dev/ttys003x",  # tty not anchored at the end
    "T\t506\t1\tx/dev/ttys003",  # ... nor at the start
    "T\t506\t1\t/dev/ttys03",
    "T\t5o6\t1\t/dev/ttys003",
    "T\t12345678901\t1\t/dev/ttys003",
    "T\t506\t\t/dev/ttys003",
])
def test_a_malformed_terminal_line_is_dropped(line):
    assert parse_list(TERMINAL, line + "\nT\t507\t1\t/dev/ttys009\n") == parse_list(TERMINAL, "T\t507\t1\t/dev/ttys009\n")


@pytest.mark.parametrize("guid", ["not-a-guid", G1 + "0", "", G1[:-1] + "Z"])
def test_a_bad_iterm_session_id_is_dropped(guid):
    assert parse_list(ITERM, f"I\t207\t1\t{guid}\t/dev/ttys005\n") == []


def test_at_most_64_lines_are_read():
    out = "".join(f"T\t{500 + i}\t1\t/dev/ttys{100 + i}\n" for i in range(100))
    assert len(parse_list(TERMINAL, out)) == S.MAX_SESSIONS == 64


def test_foreground_rows_are_those_whose_group_is_the_tty_foreground_group():
    out = ("ttys003 400 1 400 500 login\nttys003 500 400 500 500 zsh\nttys003 900 500 900 500 sleep\n"
           "ttys004 1 0 1 0 x\n?? 2 1 2 0 launchd\n")
    fg = parse_ps_all(out, {"ttys003", "ttys004"})
    assert [p.pid for p in fg["ttys003"]] == [500] and "ttys004" not in fg  # background job, login and tpgid 0 dropped
    assert (fg["ttys003"][0].ppid, fg["ttys003"][0].parent) == (400, "login")


def test_the_parent_is_found_on_any_tty_and_missing_parents_are_empty():
    out = "?? 77 1 77 0 login\nttys003 500 77 500 500 zsh\nttys004 600 4242 600 600 zsh\nttys005 bad row\n"
    fg = parse_ps_all(out, {"ttys003", "ttys004", "ttys005"})
    assert fg["ttys003"][0].parent == "login" and fg["ttys004"][0].parent == "" and "ttys005" not in fg


def test_comm_is_reduced_to_its_basename_without_the_login_dash():
    assert parse_ps_comm("500 -zsh\n600 /usr/local/bin/claude\n700 codex\nbad line\n") == {500: "zsh", 600: "claude", 700: "codex"}


def _procs(rows, tty="ttys003"):
    return parse_ps_all(ps_rows({tty: rows}), {tty})[tty]


def _comms(rows):
    return {r[0]: S._base(r[4]) for r in rows}


@pytest.mark.parametrize("rows, kind", [
    (SHELL, "shell"),
    ([(500, 500, 500, "bash", "bash")], "shell"),
    (CLAUDE, "claude"),  # native claude's executable is a version number; its comm says claude; node + caffeinate too
    (CODEX, "codex"),
    ([(700, 700, 700, "node", "node"), (701, 700, 700, "codex", "codex")], "codex"),  # npm wrapper (UNVERIFIED shape)
    (PYTHON, "other"),
    ([(500, 500, 500, "python3.12", "zsh")], "other"),  # `exec -a zsh python3`: comm says zsh, the executable does not
    ([(500, 500, 500, "zsh", "zsh"), (501, 500, 500, "python3.12", "python3")], "other"),  # every member must be a shell
    ([(500, 500, 500, "zsh", "vim")], "other"),  # the leader's comm counts too
])
def test_kind_of_the_foreground(rows, kind):
    assert kind_of(_procs(rows), _comms(rows)) == kind


@pytest.mark.parametrize("rows", [
    [(900, 900, 900, "bash", "bash", 500)],  # `bash deploy.sh` waiting on `read -p`: started by the login zsh
    [(900, 900, 900, "zsh", "zsh", 500)],  # a nested interactive zsh (or `zsh -c ...`)
    [(900, 900, 900, "sh", "sh", 500)],  # `sh install.sh`
    [(500, 500, 500, "zsh", "-zsh", None)],  # the parent is not in the ps output
])
def test_a_shell_that_is_not_the_tabs_login_shell_is_unknown_so_no_return(rows):
    assert kind_of(_procs(rows), _comms(rows)) == "unknown"


def test_the_review_case_a_bare_bash_leader_is_not_an_idle_shell():
    assert kind_of([S._Proc("ttys003", 900, 900, 900, "bash")], {900: "bash"}) != "shell"


def test_a_foreground_shell_whose_parent_is_called_login_only_by_argv_is_still_checked_by_ucomm():
    out = "ttys003 400 1 400 500 python3.12\nttys003 500 400 500 500 zsh\n"  # parent's EXECUTABLE is python, not login
    procs = parse_ps_all(out, {"ttys003"})["ttys003"]
    assert kind_of(procs, {500: "zsh"}) == "unknown"


def test_kind_is_unknown_without_foreground_rows_or_comm():
    assert kind_of([], {}) == "unknown"
    assert kind_of(_procs(SHELL), None) == "unknown"


def test_a_new_window_return_gives_its_key_and_a_malformed_one_gives_nothing():
    assert parse_new_window(TERMINAL, "506\t/dev/ttys003\n") == "506:ttys003"
    assert parse_new_window(ITERM, f"207\t{G1}\t/dev/ttys005") == G1
    for bad in ("", "506", "506\tttys003", f"207\t{G1}", "x\t/dev/ttys003", "506\t/dev/ttys003\textra"):
        assert parse_new_window(TERMINAL, bad) == "" and parse_new_window(ITERM, bad) == ""


# --- the probe ----------------------------------------------------------------------------------------------------
def test_the_probe_lists_both_apps_with_one_ps_of_every_process():
    mac = Mac(terminal={506: ["ttys003", "ttys004"]}, iterm={207: [(G1, "ttys005")], 242: [(G2, "ttys006")]},
              fg={"ttys003": SHELL, "ttys004": CLAUDE, "ttys005": CODEX, "ttys006": PYTHON})
    got = SessionProbe(mac).sessions()
    assert got.errors == []
    assert [(s.app, s.tty, s.kind) for s in got.sessions] == [
        ("Terminal", "ttys003", "shell"), ("Terminal", "ttys004", "claude"), ("iTerm2", "ttys005", "codex"), ("iTerm2", "ttys006", "other")]
    ps = [c for c in mac.calls if c[0] == "ps"]
    assert ps[0] == ["ps", "-A", "-o", "tty=,pid=,ppid=,pgid=,tpgid=,ucomm="] and len(ps) == 2  # never `ps -t a,b`


def test_a_tab_whose_tty_is_gone_is_skipped():
    mac = Mac(terminal={506: ["ttys003", "ttys099"]}, fg={"ttys003": SHELL})
    assert [s.tty for s in SessionProbe(mac).sessions().sessions] == ["ttys003"]


def test_when_ps_fails_the_list_comes_back_with_unknown_kinds():
    mac = Mac(terminal={506: ["ttys003"]})
    mac.fail[("ps", "")] = "error"
    assert [(s.tty, s.kind) for s in SessionProbe(mac).sessions().sessions] == [("ttys003", "unknown")]


def test_automation_denied_is_a_probe_error_with_a_spoken_next_step_and_the_other_app_still_lists():
    mac = Mac(iterm={207: [(G1, "ttys005")]}, fg={"ttys003": SHELL, "ttys005": CODEX})
    mac.fail[("list", ITERM)] = "denied"
    got = SessionProbe(mac).sessions()
    assert [s.app for s in got.sessions] == ["Terminal"]
    assert [(e.bundle, e.code) for e in got.errors] == [(ITERM, "denied")]
    assert got.errors[0].spoken == "Allow Automation for iTerm2 in System Settings, then say it again."


def test_a_timeout_says_to_answer_the_permission_question():
    mac = Mac()
    mac.fail[("list", TERMINAL)] = "timeout"
    e = SessionProbe(mac).sessions().errors[0]
    assert e.code == "timeout" and e.spoken == S.TIMEOUT_SPOKEN


def test_an_other_error_never_echoes_the_message():
    mac = Mac()
    mac.fail[("list", TERMINAL)] = "error"
    e = SessionProbe(mac).sessions().errors[0]
    assert e.code == "error" and "secret" not in e.text and "-1708" in e.text


def test_a_window_closed_during_the_list_is_asked_once_more():
    mac = Mac()
    mac.fail[("list", TERMINAL)] = "closed-once"
    got = SessionProbe(mac).sessions()
    assert got.errors == [] and len(got.sessions) == 1
    mac.fail[("list", TERMINAL)] = "closed"
    assert SessionProbe(mac).sessions().errors[0].code == "error"


def test_an_app_that_is_not_running_lists_nothing_and_is_not_an_error():
    mac = Mac()
    mac.not_running = {TERMINAL, ITERM}
    got = SessionProbe(mac).sessions()
    assert got.sessions == [] and got.errors == [] and not any(c[0] == "ps" for c in mac.calls)


@pytest.mark.parametrize("table", ["list", "front", "select"])
def test_every_script_checks_the_app_is_running_before_telling_it_anything(table):
    scripts = {"list": LIST_SCRIPTS, "front": FRONT_TTY_SCRIPTS, "select": SELECT_SCRIPTS}[table]
    for bundle, src in scripts.items():
        guard = f'if application id "{bundle}" is not running then return'
        assert guard in src and src.index(guard) < src.index(f'tell application id "{bundle}"'), (table, bundle)


def test_the_probe_scripts_never_type_run_activate_or_open_anything():
    for src in [*LIST_SCRIPTS.values(), *FRONT_TTY_SCRIPTS.values(), *SELECT_SCRIPTS.values()]:
        for word in ("do script", "write text", "activate", "keystroke", "create window", "custom title", "variable named"):
            assert word not in src, word


def test_memory_labels_by_window_and_tty_and_forgets_what_is_gone():
    mem = SessionMemory()
    mem.remember(TERMINAL, "506:ttys003", "claude help")
    mac = Mac(terminal={506: ["ttys003"]})
    probe = SessionProbe(mac, memory=mem)
    assert probe.sessions().sessions[0].label == "claude help"
    mac.terminal = {999: ["ttys003"]}  # the tty was reused by another window: not the session that was labelled
    assert probe.sessions().sessions[0].label == "" and len(mem) == 0


def test_memory_is_capped():
    mem = SessionMemory()
    for i in range(40):
        mem.remember(ITERM, f"key{i}", "x")
    assert len(mem) == S.MAX_LABELS and mem.label(ITERM, "key0") == "" and mem.label(ITERM, "key39") == "x"


# --- grammar --------------------------------------------------------------------------------------------------------
@pytest.mark.parametrize("said, tool, args", [
    ("switch to the claude terminal", "focus_session", {"kind": "claude"}),
    ("go to the claude code terminal", "focus_session", {"kind": "claude"}),
    ("switch to the codex terminal", "focus_session", {"kind": "codex"}),
    ("the codex terminal", "focus_session", {"kind": "codex"}),
    ("go to the claude one", "focus_session", {"kind": "claude"}),
    ("the other claude", "focus_session", {"kind": "claude", "which": "other"}),
    ("switch to the other codex terminal", "focus_session", {"kind": "codex", "which": "other"}),
    ("next claude", "focus_session", {"kind": "claude", "which": "next"}),
    ("next claude terminal", "focus_session", {"kind": "claude", "which": "next"}),
    ("previous codex", "focus_session", {"kind": "codex", "which": "previous"}),
    ("which terminals are running claude", "terminal_sessions", {"kind": "claude"}),
    ("which terminal is codex in", "terminal_sessions", {"kind": "codex"}),
    ("where is claude running", "terminal_sessions", {"kind": "claude"}),
    ("what's running in my terminals", "terminal_sessions", {}),
])
def test_session_commands_route(said, tool, args):
    r = route(said, sites={}, apps={}, custom={})
    assert (r.tool, r.args) == (tool, args)


@pytest.mark.parametrize("said", ["is claude running", "claude terminal two", "the claude terminal is slow",
                                  "which terminal should I use for claude", "run claude in the terminal",
                                  "switch to the cloud terminal", "switch to claude", "claude", "next cloud",
                                  "the other one", "tell claude to go to the codex terminal"])
def test_near_misses_are_not_session_commands(said):
    r = route(said, sites={}, apps={}, custom={})
    assert r is None or r.tool not in ("focus_session", "terminal_sessions"), (said, r)
    assert parse_session_command(said) is None or said.startswith("the ")


def test_switch_to_claude_still_opens_the_app_or_the_tab_as_before():
    assert route("switch to claude", sites={}, apps={"claude": "Claude"}, custom={}).tool == "open_app"
    assert route("switch to claude", sites={"claude": "https://claude.ai/"}, apps={}, custom={}).tool == "switch_tab"
    assert route("claude terminal two", sites={}, apps={}, custom={}) is None  # as before: not a session, not a number
    assert route("switch to the cloud terminal", sites={}, apps={}, custom={}).tool == "focus_window"  # title, as before


def test_both_tools_are_hidden_from_the_model():
    tb = Toolbox(Mac(), dry_run=True)
    names = {s["function"]["name"] for s in tb.schemas()}
    assert not {"terminal_sessions", "focus_session"} & names
    assert not tb.tools["terminal_sessions"].llm_visible and not tb.tools["focus_session"].llm_visible


# --- terminal_sessions --------------------------------------------------------------------------------------------
def test_the_list_is_printed_in_full_and_spoken_from_counts_only():
    mac = Mac(terminal={506: ["ttys003", "ttys004"]}, iterm={207: [(G1, "ttys005")]},
              fg={"ttys003": SHELL, "ttys004": CLAUDE, "ttys005": CODEX})
    tb, _, spaces = box(mac, spaces=Spaces(where={207: 20}))
    tb._sess().memory.remember(TERMINAL, "506:ttys004", "claude help\x1b[31m")
    r = tb.terminal_sessions()
    assert r.ok and r.listing
    assert r.text.splitlines() == ["1: Terminal window 506 tab 1 ttys003: shell [desktop 1]",
                                   "2: Terminal window 506 tab 2 ttys004: Claude, jarvis 'claude help[31m' [desktop 1]",
                                   "3: iTerm2 window 207 tab 1 ttys005: Codex [desktop 2]"]
    assert r.spoken == "3 terminal tabs: 1 Claude, 1 Codex."
    assert "help" not in r.spoken and "\x1b" not in r.text


def test_the_list_by_kind():
    mac = Mac(terminal={506: ["ttys003", "ttys004"]}, fg={"ttys003": CLAUDE, "ttys004": CLAUDE})
    r = box(mac)[0].terminal_sessions("claude")
    assert r.ok and r.spoken == "Claude is in 2 terminals." and len(r.text.splitlines()) == 2
    r = box(mac)[0].terminal_sessions("codex")
    assert not r.ok and r.spoken == "No Codex terminal found. Say list terminals."
    assert not box(mac)[0].terminal_sessions("vim").ok


def test_the_list_speaks_the_automation_step_when_nothing_could_be_read():
    mac = Mac()
    mac.fail[("list", TERMINAL)] = "denied"
    mac.fail[("list", ITERM)] = "denied"
    r = box(mac)[0].terminal_sessions()
    assert not r.ok and r.spoken == "Allow Automation for Terminal in System Settings, then say it again."


def test_a_new_window_run_through_applescript_is_labelled_with_your_phrase(tmp_path, monkeypatch):
    import json

    from jarvis import custom

    f = tmp_path / "commands.json"
    f.write_text(json.dumps({"claude help": {"run": "claude", "in": "new", "enter": True, "app": "terminal"}}))
    monkeypatch.setattr(custom, "COMMANDS_FILE", f)
    custom._cache.clear()
    mac = Mac(terminal={506: ["ttys003"]}, fg={"ttys003": CLAUDE})
    inner = mac.__call__

    def runner(argv):
        if argv[0] == "osascript" and "do script" in argv[2]:
            mac.calls.append(list(argv))
            return subprocess.CompletedProcess(argv, 0, "506\t/dev/ttys003\n", "")
        return inner(argv)

    tb = Toolbox(runner, windows=Wins(mac, Spaces()), desktops=Desktops(Spaces(), sleep=lambda s: None),
                 sleep=lambda s: None, trusted=lambda: True, frontmost=lambda: mac.front)
    assert tb.run_custom("claude help").ok
    assert "jarvis 'claude help'" in tb.terminal_sessions("claude").text


def test_a_malformed_new_window_return_still_counts_as_ran_once():
    mac = Mac()
    seen = []

    def runner(argv):
        seen.append(argv)
        return subprocess.CompletedProcess(argv, 0, "garbage\tnot\tright\n", "")

    from types import SimpleNamespace

    tb = Toolbox(runner, sleep=lambda s: None, windows=Wins(mac, Spaces()))
    c = SimpleNamespace(bundle=TERMINAL, value="claude", phrase="claude help")
    done, note = tb._script_new_window(c, "Terminal")
    assert done.ok and note == "" and len(seen) == 1 and len(tb._sess().memory) == 0


# --- focus_session ------------------------------------------------------------------------------------------------
def test_one_claude_terminal_is_selected_focused_and_checked():
    mac = Mac(terminal={506: ["ttys003", "ttys004"]}, iterm={207: [(G1, "ttys005")]},
              fg={"ttys003": SHELL, "ttys004": CLAUDE, "ttys005": CODEX}, front=ITERM)
    tb, wins, _ = box(mac)
    r = tb.focus_session("claude")
    assert r.ok and r.spoken == "Claude terminal.", r.text
    assert wins.focused == [506] and mac.front == TERMINAL and mac.tty_of_front(TERMINAL) == "ttys004"
    sel = [c for c in mac.calls if c[0] == "osascript" and c[2] == SELECT_SCRIPTS[TERMINAL]]
    assert sel == [["osascript", "-e", SELECT_SCRIPTS[TERMINAL], "--", "506", "/dev/ttys004"]]  # values as argv only


def test_an_iterm_session_is_selected_by_its_id():
    mac = Mac(terminal={}, iterm={207: [(G1, "ttys005")], 242: [(G2, "ttys006")]},
              fg={"ttys005": SHELL, "ttys006": CODEX})
    tb, wins, _ = box(mac)
    assert tb.focus_session("codex").ok and wins.focused == [242]
    assert ["osascript", "-e", SELECT_SCRIPTS[ITERM], "--", G2] in mac.calls


def test_several_cycle_from_the_one_in_front():
    mac = Mac(terminal={}, iterm={207: [(G1, "ttys005")], 242: [(G2, "ttys006")], 300: [(G3, "ttys007")]},
              fg={"ttys005": CLAUDE, "ttys006": CLAUDE, "ttys007": CLAUDE}, front=ITERM)
    mac.front_win[ITERM] = 242
    tb, wins, _ = box(mac)
    r = tb.focus_session("claude", "next")
    assert r.ok and r.spoken == "Claude terminal 3 of 3." and wins.focused == [300]
    r = tb.focus_session("claude", "next")
    assert r.spoken == "Claude terminal 1 of 3." and wins.focused == [300, 207]
    assert tb.focus_session("claude", "previous").spoken == "Claude terminal 3 of 3."


def test_the_other_claude_is_the_one_not_in_front():
    mac = Mac(terminal={}, iterm={207: [(G1, "ttys005")], 242: [(G2, "ttys006")]},
              fg={"ttys005": CLAUDE, "ttys006": CLAUDE}, front=ITERM)
    mac.front_win[ITERM] = 207
    tb, wins, _ = box(mac)
    r = tb.focus_session("claude", "other")
    assert r.ok and wins.focused == [242]
    assert tb.focus_session("claude", "other").ok and wins.focused == [242, 207]


def test_the_other_needs_exactly_two_and_one_of_them_in_front():
    mac = Mac(terminal={}, iterm={207: [(G1, "ttys005")], 242: [(G2, "ttys006")], 300: [(G3, "ttys007")]},
              fg={"ttys005": CLAUDE, "ttys006": CLAUDE, "ttys007": CLAUDE}, front=ITERM)
    tb, wins, _ = box(mac)
    r = tb.focus_session("claude", "other")
    assert not r.ok and r.spoken == "There are 3 Claude terminals. Say next claude." and wins.focused == []
    mac.iterm.pop(300)
    mac.front = TERMINAL  # neither claude tab is in front
    r = tb.focus_session("claude", "other")
    assert not r.ok and r.spoken == "Neither is in front. Say next claude." and wins.focused == []


def test_no_match_says_so_and_never_falls_back_to_titles():
    mac = Mac(fg={"ttys003": SHELL})
    tb, wins, _ = box(mac)
    r = tb.focus_session("claude")
    assert not r.ok and r.spoken == "No Claude terminal found. Say list terminals." and wins.focused == []


def test_a_title_saying_claude_never_makes_a_tab_a_claude_session():
    mac = Mac(terminal={506: ["ttys003"]}, fg={"ttys003": PYTHON})  # every window's title in Wins says "claude codex"
    tb, wins, _ = box(mac)
    assert not tb.focus_session("claude").ok and wins.focused == []
    assert [s.kind for s in tb._sess().sessions().sessions] == ["other"]


def test_when_the_terminals_cannot_be_read_the_title_match_is_used_and_said():
    mac = Mac(terminal={506: ["ttys003"]})
    mac.fail[("list", TERMINAL)] = "timeout"
    mac.fail[("list", ITERM)] = "timeout"
    tb, wins, _ = box(mac)
    r = tb.focus_session("claude")
    assert r.ok and r.spoken.startswith("I matched by title.") and wins.focused == [506]
    lists = [i for i, c in enumerate(mac.calls) if c[0] == "osascript" and c[2] in LIST_SCRIPTS.values()]
    assert lists and lists[0] == 0  # the terminals were asked first


def test_a_denied_probe_whose_title_match_fails_speaks_the_permission_step():
    mac = Mac(terminal={})
    mac.fail[("list", TERMINAL)] = "denied"
    mac.fail[("list", ITERM)] = "denied"
    r = box(mac)[0].focus_session("codex")
    assert not r.ok and r.spoken == "Allow Automation for Terminal in System Settings, then say it again."


def test_a_window_on_another_desktop_is_reached_by_going_there_first():
    mac = Mac(terminal={506: ["ttys003"], 507: ["ttys004"]}, fg={"ttys003": SHELL, "ttys004": CODEX})
    spaces = Spaces(where={507: 20})
    tb, wins, _ = box(mac, spaces=spaces)
    r = tb.focus_session("codex")
    assert r.ok and "(desktop 2)" in r.text
    assert spaces.log == [("step", 1), ("focus", 507)]  # the desktop first, then the window


def test_when_the_desktop_does_not_change_nothing_is_focused_or_selected():
    mac = Mac(terminal={506: ["ttys003"], 507: ["ttys004"]}, fg={"ttys003": SHELL, "ttys004": CODEX})
    spaces = Spaces(where={507: 20}, step_ok=False)
    tb, wins, _ = box(mac, spaces=spaces)
    r = tb.focus_session("codex")
    assert not r.ok and wins.focused == [] and r.spoken == "The desktop did not change."
    assert not any(c[0] == "osascript" and c[2] in SELECT_SCRIPTS.values() for c in mac.calls)


def test_a_tab_that_moved_is_looked_up_once_more_by_its_key():
    mac = Mac(terminal={}, iterm={207: [(G1, "ttys005")]}, fg={"ttys005": CLAUDE})
    tb, wins, _ = box(mac)
    real = mac.__call__
    first = {"done": False}

    def runner(argv):
        if argv[0] == "osascript" and argv[2] == SELECT_SCRIPTS[ITERM] and not first["done"]:
            first["done"] = True
            mac.calls.append(list(argv))
            return subprocess.CompletedProcess(argv, 0, "gone\n", "")
        return real(argv)

    tb._sess().run = runner
    assert tb.focus_session("claude").ok
    assert sum(1 for c in mac.calls if c[0] == "osascript" and c[2] == SELECT_SCRIPTS[ITERM]) == 2


def test_a_tab_that_closed_is_not_focused():
    mac = Mac(terminal={506: ["ttys003"]}, fg={"ttys003": CLAUDE})
    tb, wins, _ = box(mac)
    real = mac.__call__

    def runner(argv):
        if argv[0] == "osascript" and argv[2] == SELECT_SCRIPTS[TERMINAL]:
            mac.terminal = {}
        return real(argv)

    tb._sess().run = runner
    r = tb.focus_session("claude")
    assert not r.ok and r.spoken == "That terminal is gone. Say list terminals." and wins.focused == []


def test_the_front_tab_is_checked_after_focusing():
    mac = Mac(terminal={506: ["ttys003", "ttys004"]}, fg={"ttys003": SHELL, "ttys004": CLAUDE})
    tb, wins, _ = box(mac)
    real = mac.__call__

    def runner(argv):  # the select "works" but the tab never changes
        if argv[0] == "osascript" and argv[2] == SELECT_SCRIPTS[TERMINAL]:
            mac.calls.append(list(argv))
            return subprocess.CompletedProcess(argv, 0, "ok\n", "")
        return real(argv)

    tb._sess().run = runner
    r = tb.focus_session("claude")
    assert not r.ok and r.spoken == "I could not bring it forward."


def test_the_front_app_is_checked_after_focusing():
    mac = Mac(terminal={506: ["ttys003"]}, fg={"ttys003": CLAUDE}, front=ITERM)
    spaces = Spaces()
    tb, wins, _ = box(mac, spaces=spaces, wins=Wins(mac, spaces, focus_ok=False))
    r = tb.focus_session("claude")
    assert not r.ok and r.spoken == "I could not bring it forward."


def test_focus_never_runs_anything_that_types_or_opens():
    mac = Mac(terminal={506: ["ttys003"]}, iterm={207: [(G1, "ttys005")]}, fg={"ttys003": CLAUDE, "ttys005": CODEX})
    tb, _, _ = box(mac)
    tb.focus_session("claude")
    tb.focus_session("codex")
    tb.terminal_sessions()
    for c in mac.calls:
        assert c[0] in ("osascript", "ps")
        if c[0] == "osascript":
            assert not any(w in c[2] for w in ("do script", "write text", "activate", "keystroke"))


def test_a_dry_run_touches_nothing():
    mac = Mac()
    tb = Toolbox(mac, dry_run=True)
    assert tb.focus_session("claude").ok and tb.terminal_sessions().ok and mac.calls == []


def test_bad_arguments_are_refused():
    tb = box(Mac())[0]
    assert not tb.focus_session("vim").ok and not tb.focus_session("claude", "third").ok


def test_the_spoken_lines_are_short_fixed_and_say_what_to_do():
    import re

    lines = [*S.AUTOMATION_SPOKEN.values(), S.TIMEOUT_SPOKEN, S.ERROR_SPOKEN,
             "No Claude terminal found. Say list terminals.", "That terminal is gone. Say list terminals.",
             "There are 3 Claude terminals. Say next claude.", "Neither is in front. Say next claude.",
             "Typed it. Press Return yourself, or allow Automation for Terminal.",
             "Typed it. Press Return yourself; check for a permission question."]
    for line in lines:
        assert len(line.split()) <= 12 and re.search(r"\b(?:Say|Allow|allow|click|Press|check)\b", line), line


def test_a_session_label_is_never_spoken():
    mac = Mac(terminal={506: ["ttys003"]}, fg={"ttys003": CLAUDE})
    tb, _, _ = box(mac)
    tb._sess().memory.remember(TERMINAL, "506:ttys003", "SECRET-PHRASE")
    for r in (tb.focus_session("claude"), tb.terminal_sessions(), tb.terminal_sessions("claude")):
        assert "SECRET" not in r.spoken


# --- the open window and the activity log -------------------------------------------------------------------------
def test_listing_works_in_the_open_window_but_switching_needs_the_wake_word(tmp_path):
    """An ambient "next claude" (a podcast, someone in the room) must not move your typing onto an agent's prompt, so
    focus_session is not in the open window; the read-only list is."""
    np = pytest.importorskip("numpy")
    from jarvis.agent import Agent
    from jarvis.feedback import ActivityLog, Feedback
    from jarvis.handsfree import WINDOW_TOOLS, HandsFree
    from jarvis.typers import DryTyper

    assert "terminal_sessions" in WINDOW_TOOLS and "focus_session" not in WINDOW_TOOLS

    class STT:
        def __init__(self, *t):
            self.t = list(t)

        def transcribe_samples(self, _):
            return self.t.pop(0)

    t = [100.0]
    clock = lambda: t[0]  # noqa: E731
    mac = Mac(terminal={506: ["ttys003"]}, iterm={207: [(G1, "ttys005")]}, fg={"ttys003": CLAUDE, "ttys005": CODEX},
              front=ITERM)
    tb, wins, _ = box(mac)
    ctl = HandsFree(STT("Mac, where is codex running.", "which terminals are running codex", "next claude",
                        "switch to the claude terminal", "Mac, switch to the claude terminal."),
                    Agent(None, tb), DryTyper(out=lambda s: None), Feedback(enabled=False, clock=clock),
                    ActivityLog(tmp_path / "l.jsonl", clock=clock), wake="mac", session_s=600.0, clock=clock,
                    frontmost=lambda: mac.front)
    outs = [ctl.on_utterance(np.zeros(4, dtype="float32")) for _ in range(5)]
    assert [o.kind for o in outs][:2] == ["command", "command"], outs
    assert outs[2].kind != "command" and outs[3].kind != "command", outs  # no wake word: nothing moved
    assert outs[4].kind == "command" and wins.focused == [506], outs  # with the wake word it switches
    log = (tmp_path / "l.jsonl").read_text()
    assert "focus_session" in log and "terminal_sessions" in log
    assert "claude" not in log and "codex" not in log  # tool names only, never the words or the arguments


# --- missing apps, the deadline, going back ----------------------------------------------------------
def test_iterm2_not_installed_is_absent_not_an_error_and_never_falls_back_to_titles():
    mac = Mac(terminal={506: ["ttys003"]}, fg={"ttys003": CLAUDE}, front=ITERM)
    mac.fail[("list", ITERM)] = "missing"  # would be the answer if it were asked
    tb, wins, _ = box(mac, installed=(TERMINAL,))
    titles = []
    tb._session_by_title = lambda k, e: titles.append(e)
    r = tb.focus_session("claude")
    assert r.ok and wins.focused == [506] and titles == []
    assert not any(c[0] == "osascript" and c[2] == LIST_SCRIPTS[ITERM] for c in mac.calls)  # never asked
    listed = tb.terminal_sessions()
    assert listed.ok and "not read" not in listed.text


def test_the_review_case_an_iterm_error_without_iterm_installed_uses_no_titles():
    mac = Mac(fg={"ttys003": PYTHON})
    mac.fail[("list", ITERM)] = "closed"
    tb, *_ = box(mac, installed=(TERMINAL,))
    hit = []
    tb._session_by_title = lambda k, e: hit.append(e) or None
    tb.focus_session("claude")
    assert not hit


def test_a_compile_error_is_not_asked_again():
    mac = Mac()
    mac.fail[("list", TERMINAL)] = "missing"
    got = SessionProbe(mac, installed=lambda b: b == TERMINAL).sessions()
    assert [e.code for e in got.errors] == ["error"]
    assert sum(1 for c in mac.calls if c[0] == "osascript") == 1


def test_the_install_check_reads_only_the_usual_places(tmp_path, monkeypatch):
    monkeypatch.setattr(S, "APP_PATHS", {ITERM: (tmp_path / "iTerm.app",), TERMINAL: (tmp_path / "Terminal.app",)})
    real = S.__dict__["_real_default_installed"] if "_real_default_installed" in S.__dict__ else None
    check = real or S.default_installed
    (tmp_path / "Terminal.app").mkdir()
    assert check(TERMINAL) and not check(ITERM) and not check("com.example.other")


class Ticks:
    def __init__(self):
        self.t = 0.0

    def __call__(self):
        return self.t


def _slow(mac, ticks, cost):
    """A runner where each call costs `cost(argv)` seconds on the fake clock."""
    def run(argv):
        ticks.t += cost(argv)
        return mac(argv)
    return run


def test_slow_terminals_stop_the_command_at_the_deadline_with_a_next_step():
    mac = Mac(terminal={506: ["ttys003"]}, iterm={207: [(G1, "ttys005")]}, fg={"ttys003": CLAUDE, "ttys005": CODEX})
    ticks = Ticks()
    run = _slow(mac, ticks, lambda argv: 5.0 if argv[0] == "osascript" else 0.0)
    tb, wins, _ = box(mac, clock=ticks, runner=run)
    r = tb.focus_session("claude")
    assert not r.ok and r.spoken == "The terminals were too slow. Say it again." and wins.focused == []
    assert not any(c[0] == "ps" for c in mac.calls)  # nothing more was asked after the deadline
    assert ticks.t <= 10.0  # the two lists, then it stopped


def test_a_slow_select_stops_and_puts_you_back_on_your_desktop():
    mac = Mac(terminal={506: ["ttys003"], 507: ["ttys004"]}, fg={"ttys003": SHELL, "ttys004": CODEX})
    ticks = Ticks()
    run = _slow(mac, ticks, lambda argv: 9.0 if argv[0] == "osascript" and argv[2] in SELECT_SCRIPTS.values() else 0.0)
    spaces = Spaces(where={507: 20})
    tb, wins, _ = box(mac, spaces=spaces, clock=ticks, runner=run)
    r = tb.focus_session("codex")
    assert not r.ok and r.spoken == "The terminals were too slow. Say it again."
    assert spaces.log == [("step", 1), ("step", -1)] and spaces.active == 10


def test_a_failure_after_switching_desktop_goes_back_to_where_you_were():
    mac = Mac(terminal={506: ["ttys003"], 507: ["ttys004"]}, fg={"ttys003": SHELL, "ttys004": CODEX})
    spaces = Spaces(where={507: 20})
    tb, wins, _ = box(mac, spaces=spaces, wins=Wins(mac, spaces, focus_ok=False))
    r = tb.focus_session("codex")
    assert not r.ok and r.spoken == "I could not bring it forward."
    assert spaces.log == [("step", 1), ("focus", 507), ("step", -1)] and spaces.active == 10


def test_when_going_back_fails_it_says_which_desktop_to_ask_for():
    mac = Mac(terminal={506: ["ttys003"], 507: ["ttys004"]}, fg={"ttys003": SHELL, "ttys004": CODEX})
    spaces = Spaces(where={507: 20})

    class OneWay(Wins):
        def focus(self, w):
            super().focus(w)
            spaces.step_ok = False  # the system shortcut stops working
            return True

    tb, wins, _ = box(mac, spaces=spaces, wins=OneWay(mac, spaces, focus_ok=False))
    r = tb.focus_session("codex")
    assert not r.ok and r.spoken == "I could not bring it forward. Say desktop 1." and len(r.spoken.split()) <= 12
