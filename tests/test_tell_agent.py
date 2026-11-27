# ruff: noqa: E501
"""Telling an agent: "jarvis, tell claude <text>" / "ask codex <text>" types the text ONCE into that agent's session and
never presses a key. Fakes only (the terminal model from test_sessions): nothing reaches the real Mac."""

from __future__ import annotations

import json

import pytest
from test_sessions import CLAUDE, CODEX, G1, ITERM, SHELL, TERMINAL, Mac, box

from jarvis.agent import Agent
from jarvis.alerts import Alert, AlertBoard
from jarvis.feedback import ActivityLog
from jarvis.handsfree import HandsFree, split_wake
from jarvis.llm import LLMClient
from jarvis.router import route_all
from jarvis.sessions import MAX_TELL_CHARS, parse_tell_command
from jarvis.tools import Toolbox

np = pytest.importorskip("numpy")


# --- grammar ------------------------------------------------------------------------------------------------------
@pytest.mark.parametrize("said,kind,text", [
    ("tell claude fix the failing test", "claude", "fix the failing test"),
    ("Tell Claude, fix the failing test.", "claude", "fix the failing test."),
    ("tell claude: Run the Linter please", "claude", "Run the Linter please"),
    ("Tell Claude. Fix the build.", "claude", "Fix the build."),
    ("ask codex why is the build slow?", "codex", "why is the build slow?"),
    ("Ask Codex, what does main.py do", "codex", "what does main.py do"),
    ("tell claude code review the diff", "claude", "review the diff"),
    ("tell claude, code is broken again", "claude", "code is broken again"),
    ("ASK CLAUDE what's next", "claude", "what's next"),
    ("tell claude fix a, new line. b", "claude", "fix a, new line. b"),
])  # fmt: skip
def test_tell_grammar(said, kind, text):
    r = parse_tell_command(said, "mac")
    assert r is not None and (r.kind, r.text, r.problem) == (kind, text, "")


@pytest.mark.parametrize("said", [
    "tell me about claude", "tell cloud fix it now", "tell claudia hello there", "tell claude's team hello",
    "tellclaude fix it now", "tell the claude terminal fix it", "please tell claude fix it", "claude fix the test",
    "tell claude", "ask codex", "tell codecs fix it now", "ask chatgpt what is up", "switch to the claude terminal",
    "tell codex", "I will tell claude later today", "",
])  # fmt: skip
def test_tell_near_misses_are_not_the_shape(said):
    assert parse_tell_command(said, "mac") is None


@pytest.mark.parametrize("said,problem", [
    ("tell claude hello", "short"), ("ask codex why?", "short"), ("tell claude ...", "short"),
    ("tell claude mac open gmail", "wake"), ("tell claude, then Mac, close the tab", "wake"),
])  # fmt: skip
def test_tell_refusals_by_shape(said, problem):
    r = parse_tell_command(said, "mac")
    assert r is not None and r.problem == problem


def test_the_wake_word_inside_is_matched_as_a_word_only():
    assert parse_tell_command("tell claude update the macros file", "mac").problem == ""
    assert parse_tell_command("tell claude update the mac file", "mac").problem == "wake"
    assert parse_tell_command("tell claude update the mac file", "").problem == ""  # --no-wake: nothing to find


def test_the_router_does_not_know_it_so_it_never_routes_anywhere_else():
    assert route_all("tell claude fix the failing test") is None


def test_no_pause_after_the_wake_word_still_counts_for_ask():
    assert split_wake("Mac ask codex why is it slow", "mac") == (True, "ask codex why is it slow")
    assert split_wake("Mac tell claude fix it now", "mac") == (True, "tell claude fix it now")
    assert split_wake("Max ask me later", "mac")[0] is False


# --- the toolbox step ---------------------------------------------------------------------------------------------
class RecTyper:
    def __init__(self, role=None, problem=None):
        self.events, self.role, self.problem = [], role, problem

    def ready(self):
        return self.problem

    def type_text(self, t):
        self.events.append(("type", t))

    def press(self, k):
        self.events.append(("key", k))

    def backspace(self, n):
        self.events.append(("backspace", n))

    def focused_element_role(self):
        return self.role


def rig(mac=None, alerts=None, **kw):
    mac = mac or Mac(terminal={506: ["ttys003"]}, fg={"ttys003": CLAUDE}, front=TERMINAL)
    sent = []
    tb, wins, _ = box(mac, key_sender=sent.append, secure=lambda: False, alerts=alerts, **kw)
    return tb, mac, wins, sent, RecTyper()


def test_types_once_into_the_claude_tab_in_front_and_presses_nothing():
    tb, mac, wins, sent, typer = rig()
    r = tb.tell_agent("claude", "Fix the failing test, then run it.", typer=typer)
    assert r.ok and r.spoken == "Typed into Claude. Press Return yourself."
    assert typer.events == [("type", "Fix the failing test, then run it.")] and sent == [] and wins.focused == []


def test_the_only_claude_session_is_brought_forward_first():
    mac = Mac(terminal={506: ["ttys003"]}, iterm={207: [(G1, "ttys005")]}, fg={"ttys003": SHELL, "ttys005": CLAUDE},
              front=TERMINAL)
    tb, mac, wins, sent, typer = rig(mac)
    r = tb.tell_agent("claude", "fix it now", typer=typer)
    assert r.ok and wins.focused == [207] and mac.front == ITERM and typer.events == [("type", "fix it now")]


def test_the_codex_one_is_chosen_by_process_not_by_title():
    mac = Mac(terminal={506: ["ttys003", "ttys004"]}, fg={"ttys003": CLAUDE, "ttys004": CODEX}, front=TERMINAL)
    tb, mac, wins, sent, typer = rig(mac)
    r = tb.tell_agent("codex", "why is it slow", typer=typer)
    assert r.ok and mac.tty_of_front(TERMINAL) == "ttys004" and typer.events == [("type", "why is it slow")]


@pytest.mark.parametrize("fg", [{"ttys003": SHELL, "ttys004": SHELL}, {"ttys003": CLAUDE, "ttys004": CLAUDE}])
def test_zero_or_two_sessions_are_refused_and_nothing_is_typed(fg):
    mac = Mac(terminal={506: ["ttys003"], 507: ["ttys004"]}, fg=fg, front="com.google.Chrome")
    tb, mac, wins, sent, typer = rig(mac)
    r = tb.tell_agent("claude", "fix it now", typer=typer)
    assert not r.ok and typer.events == [] and wins.focused == [] and sent == []
    assert len(r.spoken.split()) <= 12
    if fg["ttys003"] is CLAUDE:
        assert r.spoken == "There are 2 Claude terminals. Say next claude first."
    else:
        assert r.spoken == "No Claude terminal found. Say list terminals."


def test_two_sessions_with_one_in_front_types_into_the_front_one():
    mac = Mac(terminal={506: ["ttys003"], 507: ["ttys004"]}, fg={"ttys003": CLAUDE, "ttys004": CLAUDE}, front=TERMINAL)
    mac.front_win[TERMINAL] = 507
    tb, mac, wins, sent, typer = rig(mac)
    assert tb.tell_agent("claude", "fix it now", typer=typer).ok and wins.focused == []


def test_when_the_terminals_cannot_be_read_there_is_no_title_fallback():
    mac = Mac(terminal={506: ["ttys003"]}, fg={"ttys003": CLAUDE}, front=TERMINAL)
    mac.fail[("list", TERMINAL)] = "denied"
    mac.fail[("list", ITERM)] = "denied"
    tb, mac, wins, sent, typer = rig(mac)
    r = tb.tell_agent("claude", "fix it now", typer=typer)
    assert not r.ok and typer.events == [] and wins.focused == [] and "Automation" in r.spoken


def test_front_changes_to_another_terminal_between_focus_and_typing():
    mac = Mac(terminal={506: ["ttys003"]}, iterm={207: [(G1, "ttys005")]}, fg={"ttys003": SHELL, "ttys005": CLAUDE},
              front=TERMINAL)
    tb, mac, wins, sent, typer = rig(mac)
    real_focus = wins.focus

    def focus_then_steal(w):
        ok = real_focus(w)
        mac.fg["ttys005"] = SHELL  # claude exited (or another program took the tab) just after the focus
        return ok

    wins.focus = focus_then_steal
    r = tb.tell_agent("claude", "fix it now", typer=typer)
    assert not r.ok and typer.events == [] and r.spoken == "The front terminal changed, so I typed nothing."


def test_front_app_is_not_a_terminal_at_the_last_look():
    tb, mac, wins, sent, typer = rig()
    tb._frontmost = iter([TERMINAL, "com.google.Chrome"]).__next__  # in front at the lookup, gone right before typing
    r = tb.tell_agent("claude", "fix it now", typer=typer)
    assert not r.ok and typer.events == []


def test_a_permission_prompt_waiting_for_that_agent_is_refused():
    board = AlertBoard(clock=lambda: 1000.0)
    board.add(Alert("claude", "permission", "ttys003", None, 999.0), 1)
    tb, mac, wins, sent, typer = rig(alerts=board)
    r = tb.tell_agent("claude", "go ahead now", typer=typer)
    assert not r.ok and typer.events == [] and r.spoken == "It may be at a permission prompt. Answer it first."
    board2 = AlertBoard(clock=lambda: 1000.0)
    board2.add(Alert("claude", "idle", "ttys003", None, 999.0), 1)  # only waiting at its prompt: fine
    board2.add(Alert("codex", "permission", "ttys009", None, 999.0), 2)  # another agent's prompt: fine
    tb, mac, wins, sent, typer = rig(alerts=board2)
    assert tb.tell_agent("claude", "go ahead now", typer=typer).ok


def test_text_is_cleaned_capped_and_never_rewritten_for_a_shell():
    tb, mac, wins, sent, typer = rig()
    raw = "Run\tthis\x1b[31m dash dash pipe now\nand then‮ here​. ok?" + " word" * 400
    assert tb.tell_agent("claude", raw, typer=typer).ok
    [(kind, out)] = typer.events
    assert kind == "type" and len(out) <= MAX_TELL_CHARS and out == out.strip()
    assert "\x1b" not in out and "\n" not in out and "\t" not in out and " " not in out and "‮" not in out
    assert out.startswith("Run this[31m dash dash pipe now and then here. ok?")  # "dash"/"pipe" stay words


def test_new_line_words_are_typed_as_words_never_as_a_key():
    tb, mac, wins, sent, typer = rig()
    assert tb.tell_agent("claude", "fix a, new line. b", typer=typer).ok
    assert typer.events == [("type", "fix a, new line. b")] and sent == []


@pytest.mark.parametrize("why", ["role", "ready", "untrusted"])
def test_typing_problems_refuse_before_anything_moves(why):
    tb, mac, wins, sent, typer = rig()
    if why == "role":
        typer.role = "AXTextField/AXSecureTextField"
    elif why == "ready":
        typer.problem = "no Accessibility"
    else:
        tb._trusted = lambda: False
    assert not tb.tell_agent("claude", "fix it now", typer=typer).ok and typer.events == []


def test_the_tool_is_hidden_from_the_model_and_refuses_bad_kinds():
    tb = Toolbox()
    assert "tell_agent" in tb.tools and not tb.tools["tell_agent"].llm_visible
    assert "tell_agent" not in json.dumps(tb.schemas())
    assert not tb.tell_agent("chatgpt", "fix it now").ok
    assert Toolbox(dry_run=True).tell_agent("claude", "fix it now").text.startswith("[dry-run]")


# --- through the hands-free flow -------------------------------------------------------------------------------------
class STT:
    def __init__(self, *t):
        self.t = list(t)

    def transcribe_samples(self, _):
        return self.t.pop(0)


class FB:
    def __init__(self):
        self.cues, self.said, self.failed = [], [], []

    def cue(self, n):
        self.cues.append(n)

    def say(self, t):
        self.said.append(t)

    def say_failure(self, t):
        self.failed.append(t)


class Clock:
    t = 100.0

    def __call__(self):
        return self.t


@pytest.fixture
def flow(tmp_path, cfg, fake_llm):
    def make(*texts, mac=None, session_s=0.0, wake="mac", **kw):
        tb, mac, wins, sent, typer = rig(mac)
        log = tmp_path / "log.jsonl"
        ctl = HandsFree(STT(*texts), Agent(LLMClient(cfg), tb), typer, FB(), ActivityLog(log), wake=wake,
                        frontmost=lambda: mac.front, clock=Clock(), session_s=session_s, **kw)
        make.typer, make.sent, make.mac, make.log, make.llm = typer, sent, mac, log, fake_llm
        return ctl

    return make


def say(ctl, n=1):
    return [ctl.on_utterance(np.zeros(4, dtype="float32")) for _ in range(n)]


def test_flow_types_once_logs_no_text_and_never_calls_the_model(flow):
    ctl = flow("Mac, tell Claude, fix the failing test, new line. Then run it.")
    out = say(ctl)[0]
    assert out.kind == "command" and flow.typer.events == [("type", "fix the failing test, new line. Then run it.")]
    assert flow.sent == [] and not ctl.session.active and flow.llm.requests == []
    log = flow.log.read_text()
    assert '"[tell agent]"' in log and "failing" not in log and "Then run" not in log and '"tell_agent"' in log
    assert ctl.fb.cues == ["ok"] and ctl.fb.said == ["Typed into Claude. Press Return yourself."]


def test_flow_without_the_wake_word_does_nothing(flow):
    ctl = flow("tell claude fix the failing test")
    assert say(ctl)[0].kind == "ignored" and flow.typer.events == [] and flow.llm.requests == []


def test_flow_in_the_open_window_needs_the_wake_word(flow):
    ctl = flow("Mac, open notes.", "tell claude fix the failing test", session_s=600.0)
    out = say(ctl, 2)[1]
    assert out.kind == "ignored" and "wake word" in out.detail and flow.typer.events == []
    assert flow.llm.requests == [] and ctl.fb.cues[-1] == "nothing"


def test_flow_the_open_window_step_itself_refuses_a_tell(flow):
    ctl = flow()
    from jarvis.sessions import TellRequest

    out = ctl._tell_agent(TellRequest("claude", "fix it now"), via_window=True)
    assert "wake word" in out.detail and flow.typer.events == []
    assert not ctl._window_accepts("tell claude fix the failing test")


def test_flow_after_a_bare_wake_word_it_works(flow):
    ctl = flow("Mac.", "Tell claude fix the failing test.")
    say(ctl, 2)
    assert flow.typer.events == [("type", "fix the failing test.")]


def test_flow_while_dictating_it_is_typed_as_plain_text(flow):
    ctl = flow("Mac, type.", "tell claude fix the failing test.")
    say(ctl, 2)
    assert flow.typer.events == [("type", "tell claude fix the failing test")]  # shell-clean dictation text
    assert ctl.session.active and flow.sent == []


@pytest.mark.parametrize("said", ["Mac, tell claude hello.", "Mac, tell claude, then mac, close the tab."])
def test_flow_refusals_type_nothing_and_never_reach_the_model(flow, said):
    ctl = flow(said)
    out = say(ctl)[0]
    assert out.kind == "command" and out.detail.startswith("nothing typed") and flow.typer.events == []
    assert flow.llm.requests == [] and ctl.fb.cues == ["error"] and ctl.fb.failed
    assert "hello" not in flow.log.read_text() and "close the tab" not in flow.log.read_text()


def test_flow_counts_toward_the_command_rate_limit(flow):
    ctl = flow(*["Mac, tell claude fix the failing test."] * 3, max_commands_per_min=2)
    outs = say(ctl, 3)
    assert [o.kind for o in outs] == ["command", "command", "rate_limited"] and len(flow.typer.events) == 2
    assert flow.llm.requests == []


# --- the permission guard survives focusing, answer-like starts, --no-wake ----------------------------
def test_go_to_waiting_then_tell_types_into_the_permission_menu():
    """Documented flow: alert -> 'mac, go to the waiting one' -> 'mac, tell claude more tests please'. focus_waiting
    clears the board entry (the alert was dealt with), but the permission guard must still hold for that tty."""
    board = AlertBoard(clock=lambda: 1000.0)
    board.add(Alert("claude", "permission", "ttys003", None, 999.0), 1)
    tb, mac, wins, sent, typer = rig(alerts=board)
    assert tb.focus_waiting().ok and board.entries() == []
    r = tb.tell_agent("claude", "more tests please", typer=typer)
    assert not r.ok, f"typed into a prompt that is still asking: {typer.events}"
    assert typer.events == [] and r.spoken == "It may be at a permission prompt. Answer it first."
    assert len(r.spoken.split()) <= 12


def test_the_guard_also_holds_when_the_prompt_arrived_while_the_tab_was_in_front():
    from jarvis.alerts import AlertWatcher

    board = AlertBoard(clock=lambda: 1000.0)
    w = AlertWatcher.__new__(AlertWatcher)  # only the bookkeeping of _consider is exercised
    w.board, w._last = board, {}
    w._kinds = lambda ctx: {"ttys003": "claude"}
    w._in_front = lambda tty, ctx: True
    assert w._consider(Alert("claude", "permission", "ttys003", None, 999.0), 1000.0, {}) is None
    assert board.entries() == [] and board.permission_pending("claude", "ttys003")
    tb, mac, wins, sent, typer = rig(alerts=board)
    assert not tb.tell_agent("claude", "more tests please", typer=typer).ok and typer.events == []


def test_a_later_event_from_that_tty_or_a_long_wait_clears_the_guard():
    now = {"t": 1000.0}
    board = AlertBoard(clock=lambda: now["t"])
    board.add(Alert("claude", "permission", "ttys003", None, 999.0), 1)
    board.resolve("ttys003")
    assert board.permission_pending("claude", "ttys003") and not board.permission_pending("codex", "ttys003")
    assert not board.permission_pending("claude", "ttys004")
    board.add(Alert("claude", "done", "ttys003", None, 1001.0), 1)  # its turn ended: the prompt was answered
    assert not board.permission_pending("claude", "ttys003")
    board.add(Alert("claude", "permission", "ttys003", None, 1002.0), 1)
    now["t"] += 601  # PERMISSION_TTL_S
    assert not board.permission_pending("claude", "ttys003")
    board.add(Alert("claude", "permission", None, None, now["t"]), None)  # no tty: every claude tab counts
    assert board.permission_pending("claude", "ttys009")


@pytest.mark.parametrize("text,ok", [
    ("fix the failing test", True), ("add a test", True), ("now add a test", True), ("why is it slow?", True),
    ("yes go ahead", False), ("Yes, go ahead", False), ("y es please", False), ("2 more tests", False),
    ("２ more tests", False), ("two more tests", False), ("a test please", False), ("always allow it", False),
    ("ok do it", False), ("Okay, do it", False), ("sure thing now", False), ("no stop that", False),
    ("nope not that", False), ("approve it now", False), ("deny it now", False), ("accept the change", False),
    ("reject the change", False), ("allow the edit", False), ("yeah go on", False), ("yep go on", False),
    ("n then stop", False), ("/clear the context", False), ("! rm -rf build", False), ("# remember this rule", False),
    ("? what now", False), ("​/clear the context", False), ("1. do this", False), ("3rd one please", False),
])  # fmt: skip
def test_answer_like_starts_are_refused(text, ok):
    r = parse_tell_command("tell claude " + text, "mac")
    assert r is not None and (r.problem == "") is ok, (text, r.problem)
    tb, mac, wins, sent, typer = rig()
    res = tb.tell_agent("claude", text, typer=typer)
    assert res.ok is ok and (typer.events != []) is ok
    if not ok:
        assert res.spoken == "That could answer a prompt. Start with another word."


def test_flow_answer_like_start_is_refused_with_its_line(flow):
    ctl = flow("Mac, tell claude yes go ahead.")
    out = say(ctl)[0]
    assert flow.typer.events == [] and ctl.fb.failed == ["That could answer a prompt. Start with another word."]
    assert out.detail.startswith("nothing typed") and flow.llm.requests == []


def test_flow_without_a_wake_word_configured_tell_is_refused(flow):
    ctl = flow("ask claude fix the failing test", wake="")
    out = say(ctl)[0]
    assert flow.typer.events == [] and ctl.fb.failed == ["Tell needs the wake word."]
    assert out.detail.startswith("nothing typed") and flow.llm.requests == []


def test_command_add_warns_that_a_tell_shaped_phrase_never_runs(capsys):
    from jarvis import cli

    assert cli.main(["command", "add", "tell claude hello there", "--keys", "cmd+f"]) == 0
    out = capsys.readouterr().out
    assert "never run" in out and "tell claude" in out
    assert cli.main(["command", "add", "find stuff", "--keys", "cmd+f", "--alias", "ask codex find it"]) == 0
    assert "never run" in capsys.readouterr().out
    assert cli.main(["command", "add", "tell me a joke", "--keys", "cmd+f"]) == 0
    assert "never run" not in capsys.readouterr().out
