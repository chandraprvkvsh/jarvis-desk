"""'What did you do': a read-only answer from the activity log, and `jarvis history`.

Rules under test: the phrases are exact whole utterances and need the wake word (also inside the open window); the tool
is hidden from the model; it presses no key, moves no window and runs nothing; what it says is built only from FIXED
words mapped from tool names plus ok/failed and a time, never from arguments, typed text or the logged command copy;
an empty or unreadable log is said plainly. Nothing here touches the real Mac or the real log."""

from __future__ import annotations

import json

import pytest

from jarvis import cli, history
from jarvis.agent import MAX_REPLY_LINE, Agent
from jarvis.feedback import ActivityLog
from jarvis.handsfree import WINDOW_TOOLS, split_wake
from jarvis.router import Route, route, route_all
from jarvis.tools import Toolbox

NOW = 10_000.0
SECRET = "SECRET-PROJECT-ALPHA"


def entry(calls, ok=True, acted=True, ago=30.0, heard="[model command]", **extra):
    return {"ts": NOW - ago, "kind": "command", "heard": heard, "ok": ok, "acted": acted, "calls": list(calls), **extra}


def write(path, entries):
    path.write_text("".join(json.dumps(e) + "\n" for e in entries))


@pytest.fixture
def log(tmp_path):
    return ActivityLog(tmp_path / "act.jsonl", clock=lambda: NOW)


@pytest.fixture
def tb(log):
    return Toolbox(activity_log=log, clock=lambda: NOW, wall_clock=lambda: NOW)


# --- the router ------------------------------
@pytest.mark.parametrize("said", ["what did you do", "What did you do?", "what did you just do",
                                  "What did you just do.", "what was that", "What was that?"])
def test_the_phrases_route_to_the_tool(said):
    assert route(said, sites={}, apps={}, custom={}) == Route("what_did_you_do", {})
    assert [x.tool for x in route_all(said)] == ["what_did_you_do"]


@pytest.mark.parametrize("said,tool", [("what do you do", "show_help"), ("what can you do", "show_help"),
                                       ("help", "show_help"), ("list my commands", "list_my_commands")])
def test_existing_routes_are_not_shadowed(said, tool):
    assert route_all(said)[0].tool == tool


@pytest.mark.parametrize("said", ["what did you do yesterday", "what was that noise", "what did you do with my file",
                                  "i wonder what did you do", "what was that about", "what did i do", "what did you",
                                  "what was", "what did you do and open gmail", "open gmail what did you do",
                                  "what did you do then what was that"])
def test_only_the_whole_phrase_matches(said):
    got = route_all(said)
    assert got is None or all(x.tool != "what_did_you_do" for x in got)


def test_the_model_gets_no_new_tool_and_cannot_call_it(tb):
    assert tb.tools["what_did_you_do"].llm_visible is False
    assert "what_did_you_do" not in {s["function"]["name"] for s in tb.schemas()}
    res = Agent(None, tb)._call("what_did_you_do", {}, [], from_llm=True)
    assert not res.ok and "unknown tool" in res.text


# --- the wake word ------------------------------
def test_it_is_not_one_of_the_wake_less_window_tools():
    assert "what_did_you_do" not in WINDOW_TOOLS


@pytest.mark.parametrize("said", ["what did you do", "what did you just do", "what was that"])
def test_wake_word_needed_even_in_the_open_window(tmp_path, said):
    np = pytest.importorskip("numpy")
    from jarvis.feedback import Feedback
    from jarvis.handsfree import HandsFree
    from jarvis.typers import DryTyper

    class STT:
        def __init__(self, t):
            self.t = list(t)

        def transcribe_samples(self, _):
            return self.t.pop(0)

    ctl = HandsFree(STT([f"Mac, {said}", said]),
                    Agent(None, Toolbox(activity_log=ActivityLog(tmp_path / "a.jsonl"), runner=lambda *a, **k: None)),
                    DryTyper(out=lambda s: None), Feedback(enabled=False), ActivityLog(tmp_path / "l.jsonl"),
                    wake="mac", session_s=600.0, clock=lambda: 100.0,
                    frontmost=lambda: "com.apple.TextEdit")  # fmt: skip
    outs = [ctl.on_utterance(np.zeros(4, dtype="float32")) for _ in range(2)]
    assert outs[0].kind == "command"  # with the wake word it answers (and opens the window)
    assert outs[1].kind == "ignored" and "needs the wake word" in outs[1].detail  # window open, no wake word: refused
    assert not ctl._window_accepts(said)


@pytest.mark.parametrize("said,rest", [("mac what did you do", "what did you do"),
                                       ("mac, what was that", "what was that"),
                                       ("mac what did you just do", "what did you just do")])
def test_the_wake_word_runs_it_with_or_without_a_pause(said, rest):
    assert split_wake(said, "mac") == (True, rest)


# --- what is said ------------------------------
def test_one_command(tb, log):
    write(log.path, [entry(["scroll"], ago=20)])
    res = tb.what_did_you_do()
    assert res.ok and res.text == res.spoken
    assert res.text == "Most recently I scrolled. That was less than a minute ago."


def test_last_three_in_order_and_the_time_of_the_newest(tb, log):
    write(log.path, [entry(["open_app"], ago=900), entry(["open_url"], ago=700), entry(["scroll"], ago=400),
                     entry(["volume_step"], ago=130)])
    text = tb.what_did_you_do().text
    assert "opened a website" in text and "scrolled" in text and "changed the volume" in text
    assert "opened an app" not in text  # four back: not told
    assert text.index("opened a website") < text.index("scrolled") < text.index("changed the volume")
    assert text.endswith("2 minutes ago.") and "\n" not in text and text.count("; then ") == 2


def test_failures_and_no_ops_are_said_honestly(tb, log):
    write(log.path, [entry(["open_app"], ok=False, acted=False)])
    assert "I tried to open an app, but it failed." in tb.what_did_you_do().text
    write(log.path, [entry(["scroll"], ok=True, acted=False)])
    assert "I tried to scroll, but nothing changed." in tb.what_did_you_do().text
    write(log.path, [entry(["scroll"], ok=False), entry(["mute"], ok=True, acted=False)])
    both = tb.what_did_you_do().text
    assert "mute or unmute, but nothing changed" in both and len(both) <= MAX_REPLY_LINE


def test_a_multi_step_command_is_collapsed(tb, log):
    write(log.path, [entry(["open_url", "open_url", "open_url", "open_app"])])
    text = tb.what_did_you_do().text
    assert "opened a website 3 times and opened an app" in text


def test_a_long_line_stays_short(tb, log):
    names = ["open_app", "open_url", "scroll", "press_keys", "tab_nav", "mute", "focus_window"]
    write(log.path, [entry(names), entry(names), entry(names)])
    text = tb.what_did_you_do().text
    assert len(text) <= MAX_REPLY_LINE and text.endswith("ago.")  # printing cuts at 120: the time must survive


def test_it_does_not_report_itself_or_non_commands(tb, log):
    write(log.path, [entry(["scroll"], ago=100), entry(["what_did_you_do"], ago=50),
                     {"ts": NOW - 10, "kind": "awake"}, {"ts": NOW - 5, "kind": "dictation_stopped", "chars": 40}])
    text = tb.what_did_you_do().text
    assert "scrolled" in text and "what" not in text and "dictat" not in text and "2 minutes" not in text


@pytest.mark.parametrize("ago,said", [
    (5, "less than a minute ago"), (59, "less than a minute ago"), (60, "1 minute ago"), (3000, "50 minutes ago"),
    (3600, "1 hour ago"), (7300, "2 hours ago"), (86400 * 3, "3 days ago"),
])  # fmt: skip
def test_time_ago(ago, said):
    assert history.ago(ago) == said


def test_a_bad_timestamp_is_left_out_not_guessed(tb, log):
    write(log.path, [{"ts": "yesterday", "kind": "command", "ok": True, "acted": True, "calls": ["scroll"]}])
    assert tb.what_did_you_do().text == "Most recently I scrolled."
    write(log.path, [{"ts": NOW + 99999, "kind": "command", "ok": True, "acted": True, "calls": ["scroll"]}])
    assert tb.what_did_you_do().text == "Most recently I scrolled."  # a clock in the future: no time said


# --- the log is empty or unreadable ------------------------------
def test_no_log_yet(tb):
    res = tb.what_did_you_do()
    assert res.ok and res.text == res.spoken == "I have not done anything yet that I can remember."


def test_a_log_with_no_commands_in_it(tb, log):
    write(log.path, [{"ts": NOW, "kind": "awake"}])
    assert tb.what_did_you_do().text == "I have not done anything yet that I can remember."


def test_an_unreadable_log_says_so(tb, log, tmp_path):
    log.path.mkdir()  # a directory where the file should be
    res = tb.what_did_you_do()
    assert not res.ok and res.text == res.spoken == "I can't read my activity log."


def test_a_garbage_log_says_so_and_a_few_bad_lines_are_skipped(tb, log):
    log.path.write_bytes(b"\x00\xff not json\n{{{{\n")
    assert tb.what_did_you_do().text == "I can't read my activity log."
    log.path.write_text("garbage\n" + json.dumps(entry(["mute"])) + "\n[1,2]\n")
    assert "muted or unmuted" in tb.what_did_you_do().text


def test_a_symlinked_log_is_not_followed(tb, log, tmp_path):
    real = tmp_path / "real.jsonl"
    write(real, [entry(["scroll"])])
    log.path.symlink_to(real)
    assert tb.what_did_you_do().text == "I can't read my activity log."


def test_only_the_tail_of_a_huge_log_is_read(tb, log):
    log.path.write_text("x" * 3_000_000 + "\n" + json.dumps(entry(["scroll"])) + "\n")
    assert "scrolled" in tb.what_did_you_do().text


# --- privacy: only fixed words ------------------------------
def test_arguments_typed_text_and_titles_are_never_in_the_line(tb, log):
    write(log.path, [
        entry([f"open_url(https://{SECRET}.example.com/x)"], heard=f"open_url {SECRET}.example.com", url=SECRET),
        entry([], heard=f"open_app {SECRET}", ok=False),
        entry([SECRET, "../../etc/passwd", "run_custom"], heard=f"[type {SECRET}]", text=SECRET, args={"a": SECRET}),
    ])
    res = tb.what_did_you_do()
    assert SECRET not in res.text and SECRET not in res.spoken and "passwd" not in res.text and "http" not in res.text
    assert "ran one of your own commands" in res.text  # a known name still gets its fixed phrase
    assert "ran a command 2 times" in res.text  # an unknown name is just "a command"
    cli_lines = "\n".join(history.history_lines(history.entries_from(log), NOW))
    assert SECRET not in cli_lines and "passwd" not in cli_lines and "http" not in cli_lines
    assert cli_lines.count("run a command") >= 2


def test_every_tool_has_a_plain_phrase_so_a_new_tool_forces_a_decision(tb):
    assert set(tb.tools) <= set(history.PHRASES)
    for past, base in history.PHRASES.values():
        assert past.isascii() and base.isascii() and not any(c in past + base for c in "()[]{}<>/\\:")


def test_the_phrases_are_fixed_and_short():
    assert all(len(p) + len(b) < 80 for p, b in history.PHRASES.values())


# --- no side effects ------------------------------
def test_no_keys_no_windows_no_commands(log):
    ran, sent, moved = [], [], []

    class Windows:
        def __getattr__(self, name):
            moved.append(name)
            raise AssertionError(f"a window backend call: {name}")

    write(log.path, [entry(["press_keys"]), entry(["snap_window"])])
    box = Toolbox(activity_log=log, runner=lambda *a, **k: ran.append(a), key_sender=sent.append, windows=Windows(),
                  typer=object(), sessions=object(), desktops=object(), wall_clock=lambda: NOW)  # fmt: skip
    before = log.path.read_bytes()
    res = Agent(None, box).handle("what did you do")
    assert res.ok and res.calls == ["what_did_you_do({})"]
    assert ran == [] and sent == [] and moved == []
    assert log.path.read_bytes() == before  # it does not even write the log (the listener logs the command itself)


def test_the_read_is_bounded_to_the_end_of_the_file(log, monkeypatch):
    write(log.path, [entry(["scroll"], ago=100 - i) for i in range(10)])
    one = len(json.dumps(entry(["scroll"]))) + 1
    monkeypatch.setattr("jarvis.feedback.READ_TAIL_BYTES", one * 3 + 5)
    got = log.recent(10)
    assert 2 <= len(got) <= 3 and got[-1]["ts"] == NOW - 100 + 9  # the newest, and nothing from further back


# --- the activity log reader ------------------------------
def test_recent_returns_commands_oldest_first_and_limits(log):
    write(log.path, [entry(["scroll"], ago=100 - i) for i in range(5)] + [{"ts": 1, "kind": "awake"}])
    got = log.recent(3)
    assert [e["ts"] for e in got] == [NOW - 100 + i for i in (2, 3, 4)]


def test_recent_reads_the_rotated_file_when_the_new_one_is_short(log):
    write(log.path.with_suffix(".jsonl.1"), [entry(["mute"], ago=500), entry(["scroll"], ago=400)])
    write(log.path, [entry(["open_app"], ago=10)])
    assert [e["calls"] for e in log.recent(3)] == [["mute"], ["scroll"], ["open_app"]]


def test_recent_distinguishes_empty_from_unreadable(log):
    assert log.recent(3) == []  # no file
    log.path.write_text("")
    assert log.recent(3) == []
    log.path.unlink()
    log.path.mkdir()
    assert log.recent(3) is None


# --- jarvis history ------------------------------
def test_history_cli_prints_the_last_ten_without_text(log, monkeypatch, capsys):
    monkeypatch.setattr("jarvis.feedback.LOG_PATH", log.path)
    monkeypatch.setattr(history, "_now", lambda: NOW)
    write(log.path, [entry(["scroll"], ago=1000 - i, heard=f"open_url {SECRET}.com") for i in range(12)]
          + [entry(["open_app"], ok=False, ago=5, heard=SECRET)])
    assert cli.main(["history"]) == 0
    out = capsys.readouterr().out.splitlines()
    assert len(out) == 10 and SECRET not in "\n".join(out)
    assert "failed" in out[-1] and "open an app" in out[-1] and "less than a minute ago" in out[-1]
    assert "scroll" in out[0] and "ok" in out[0]


def test_history_cli_empty_unreadable_and_bad_arguments(log, monkeypatch, capsys):
    monkeypatch.setattr("jarvis.feedback.LOG_PATH", log.path)
    assert cli.main(["history"]) == 0 and "nothing" in capsys.readouterr().out.lower()
    log.path.mkdir()
    assert cli.main(["history"]) == 1 and "can't read" in capsys.readouterr().out
    assert cli.main(["history", "extra"]) == 2


def test_the_cli_command_is_documented():
    from pathlib import Path

    readme = (Path(__file__).resolve().parent.parent / "README.md").read_text()
    assert "jarvis history" in readme and "what did you do" in readme


# --- FIFOs, odd JSON, the line budget, and guards the first mutants missed -----------------------------
def _guarded(fn, seconds=5.0):
    """Run fn in a thread; a regression that blocks forever fails the test instead of hanging the suite."""
    import threading

    box = {}
    t = threading.Thread(target=lambda: box.setdefault("v", fn()), daemon=True)
    t.start()
    t.join(seconds)
    assert not t.is_alive(), "blocked: a FIFO was opened for reading without O_NONBLOCK"
    return box["v"]


def _fifo(path):
    import os

    os.mkfifo(path)
    return path


def _free_fifo(path):
    import os

    try:  # opening it read-write releases a reader that is stuck waiting for a writer
        os.close(os.open(path, os.O_RDWR | os.O_NONBLOCK))
    except OSError:
        pass


def test_a_fifo_at_the_log_does_not_hang_and_is_unreadable(tb, log):
    _fifo(log.path)
    try:
        assert _guarded(lambda: log.recent(3)) is None
        res = _guarded(tb.what_did_you_do)
        assert not res.ok and res.text == history.UNREADABLE
        assert _guarded(lambda: history.history_cli([], log)) == 1
    finally:
        _free_fifo(log.path)


def test_a_fifo_at_the_rotated_file_only_means_less_history(log):
    write(log.path, [entry(["scroll"])])
    old = _fifo(log.path.with_suffix(".jsonl.1"))
    try:
        got = _guarded(lambda: log.recent(3))
        assert [e["calls"] for e in got] == [["scroll"]]
    finally:
        _free_fifo(old)


@pytest.mark.parametrize("bad", [{"a": 1}, [1, 2], None, 3.5, ["x", {"y": 1}]])
def test_a_call_that_is_not_a_name_does_not_crash(tb, log, bad):
    write(log.path, [entry([bad, "scroll"]), entry([bad])])
    res = tb.what_did_you_do()
    assert res.ok and "Most recently I" in res.text
    assert history.history_lines(history.entries_from(log), NOW)


@pytest.mark.parametrize("ts", ["NaN", "-Infinity", "Infinity", "-1e999", "1e999", "-" + "9" * 400, "9" * 400, "-5"])
def test_odd_timestamps_leave_the_time_out_and_never_raise(tb, log, ts):
    log.path.write_text('{"ts": ' + ts + ', "kind": "command", "ok": true, "acted": true, "calls": ["scroll"]}\n')
    res = tb.what_did_you_do()
    assert res.ok and res.text == "Most recently I scrolled."
    assert "unknown time" in history.history_lines(history.entries_from(log), NOW)[0]
    assert history.history_cli([], log) == 0


def test_a_true_timestamp_is_not_a_time(tb, log):
    log.path.write_text('{"ts": true, "kind": "command", "ok": true, "acted": true, "calls": ["scroll"]}\n')
    assert tb.what_did_you_do().text == "Most recently I scrolled."


def test_a_deeply_nested_line_is_skipped_not_a_crash(tb, log):
    log.path.write_text("[" * 60_000 + "\n" + json.dumps(entry(["mute"])) + "\n")
    assert "muted or unmuted" in tb.what_did_you_do().text
    assert history.history_cli([], log) == 0


def test_a_log_that_is_only_a_deep_line_is_unreadable_not_a_crash(tb, log):
    log.path.write_text("[" * 60_000 + "\n")
    assert tb.what_did_you_do().text == history.UNREADABLE


def test_nothing_raises_whatever_the_log_holds(log, capsys):
    class Broken(ActivityLog):
        def recent(self, *a, **k):
            raise RuntimeError("boom")

    box = Toolbox(activity_log=Broken(log.path))
    res = box.what_did_you_do()
    assert not res.ok and res.text == history.UNREADABLE
    assert history.history_cli([], Broken(log.path)) == 1 and history.UNREADABLE in capsys.readouterr().out


def _fifteen_days_later(log):
    return Toolbox(activity_log=log, wall_clock=lambda: NOW + 86400 * 15)  # the entries below were written at NOW


@pytest.mark.parametrize("name", sorted(history.PHRASES))
@pytest.mark.parametrize("flags", [dict(ok=True, acted=False), dict(ok=False, acted=False)])
def test_the_line_never_exceeds_the_printed_cut_and_always_ends_with_the_time(log, name, flags):
    write(log.path, [entry([name] * 3 + ["open_app"], ago=0, **flags)] * 3)
    text = _fifteen_days_later(log).what_did_you_do().text
    assert len(text) <= MAX_REPLY_LINE and text.endswith("15 days ago.")


def test_the_worst_case_from_review(log):
    write(log.path, [entry(["move_to_desktop"] * 3 + ["open_app"], ok=True, acted=False, ago=0)])
    text = _fifteen_days_later(log).what_did_you_do().text
    assert len(text) <= history.LINE_BUDGET and text.endswith("15 days ago.")
    assert "and more" not in text and "times" not in text  # the last resort drops both


def test_an_unreadable_rotated_file_gives_the_shorter_history(tb, log):
    write(log.path, [entry(["scroll"])])
    log.path.with_suffix(".jsonl.1").mkdir()
    res = tb.what_did_you_do()
    assert res.ok and "scrolled" in res.text and res.text != history.UNREADABLE


def test_the_cut_first_line_of_a_tail_is_dropped(log, monkeypatch):
    phantom = json.dumps(entry(["mute"], ago=500))  # valid JSON only when the tail starts exactly at its "{"
    real = json.dumps(entry(["scroll"], ago=10))
    log.path.write_text("not json " + phantom + "\n" + real + "\n")
    monkeypatch.setattr("jarvis.feedback.READ_TAIL_BYTES", len(phantom) + 1 + len(real) + 1)
    assert [e["calls"] for e in log.recent(5)] == [["scroll"]]


@pytest.mark.parametrize("flags,said", [
    (dict(ok=1), "failed"), (dict(ok="yes"), "failed"), (dict(ok=True, acted=1), "no change"),
    (dict(ok=True, acted="yes"), "no change"), (dict(ok=True, acted=True), "ok"),
])
def test_only_a_real_true_counts_as_ok_and_acted(flags, said):
    e = {"ts": NOW, "kind": "command", "calls": ["scroll"], **flags}
    assert history._status(e) == said


def test_a_call_list_of_only_skipped_names_is_dropped_but_a_mixed_one_is_kept(log):
    write(log.path, [entry(["what_did_you_do"]), entry(["what_did_you_do", "scroll"])])
    assert len(log.recent(5, skip_tools=history.SELF)) == 1


def test_a_file_that_is_not_a_plain_file_is_refused_even_when_it_reads_empty(log, monkeypatch):
    """The S_ISREG check is its own layer (a pipe fails on seek, a directory on read, but a character device reads as
    empty). Make the check say "not a plain file" for a real file; nothing else is touched."""
    from types import SimpleNamespace

    write(log.path, [entry(["scroll"])])
    assert [e["calls"] for e in log.recent(3)] == [["scroll"]]
    monkeypatch.setattr("jarvis.feedback.stat", SimpleNamespace(S_ISREG=lambda mode: False))
    assert log.recent(3) is None
