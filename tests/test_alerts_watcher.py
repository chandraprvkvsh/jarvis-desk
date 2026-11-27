# ruff: noqa: E501
"""The alerts watcher in the listener, the spoken lines, and "mac, go to the waiting one".

Fakes only: the terminals are test_sessions.Mac (osascript + ps answered from a model), the clock is a number, the file
lives in tmp_path. Threat model: lines in the file may be forged or garbage (same user), the file may be swapped for a
symlink or belong to someone else, it may be flooded; what is spoken must only ever come from fixed templates; nothing
in this feature presses a key or approves anything."""

import json
import os
import queue
import re
import types

import pytest
from test_sessions import CLAUDE, CODEX, G1, SHELL, Mac, box

from jarvis import alerts as A
from jarvis import custom
from jarvis.feedback import Feedback
from jarvis.handsfree import WINDOW_TOOLS
from jarvis.router import route, route_all
from jarvis.sessions import TERMINAL, SessionProbe, parse_session_command

T0 = 1_763_650_000.0
TEMPLATE = re.compile(r"(?:Terminal \d{1,2}(?:, [a-z0-9 ._-]{1,40},)?|A (?:Claude|Codex) session(?: in [a-z0-9 ._-]{1,40})?) (?:needs your permission|is done|is waiting)\.")


class Clock:
    def __init__(self, t=T0):
        self.t = t

    def __call__(self):
        return self.t


def two_terminals(front="com.google.Chrome"):
    # Terminal window 506: tab 1 a shell, tab 2 claude; iTerm2 window 207: codex. Numbering: 1 = ttys003, 2 = ttys004, 3 = ttys005
    return Mac(terminal={506: ["ttys003", "ttys004"]}, iterm={207: [(G1, "ttys005")]},
               fg={"ttys003": SHELL, "ttys004": CLAUDE, "ttys005": CODEX}, front=front)


def make(tmp_path, mac=None, clock=None, projects=None, write_first=None, **kw):
    mac = mac or two_terminals()
    path = tmp_path / "state" / "alerts.jsonl"
    path.parent.mkdir(mode=0o700, exist_ok=True)
    path.write_bytes(write_first or b"")  # as the hook makes it: 0600
    os.chmod(path, 0o600)
    clock = clock or Clock()
    probe = SessionProbe(mac, installed=lambda b: True, clock=lambda: 0.0)
    board = A.AlertBoard(clock=clock)
    w = A.AlertWatcher(path, probe=probe, frontmost=lambda: mac.front, clock=clock,
                       projects=(lambda: projects or {}), board=board, **kw)
    return w, path, mac, clock, board


def add(path, **kw):
    row = {"v": 1, "src": "claude", "kind": "permission", "tty": "ttys004", "proj": None, "ts": T0}
    row.update(kw)
    line = A.event_line(row["src"], row["kind"], row["tty"], row["proj"], row["ts"]) if set(row) == {"v", "src", "kind", "tty", "proj", "ts"} and row["v"] == 1 else (json.dumps(row) + "\n").encode()
    assert A.append_line(path, line) if line else True


def spoken(notices):
    return [n.line for n in notices if n.line]


def test_old_events_are_ignored_and_new_ones_spoken(tmp_path):
    w, path, mac, clock, _ = make(tmp_path, write_first=b'{"v":1,"src":"claude","kind":"done","tty":"ttys004","proj":null,"ts":1763650000.0}\n')
    assert w.poll() == []  # starts at the end of the file
    add(path)
    got = w.poll()
    assert spoken(got) == ["Terminal 2 needs your permission."]
    assert got[0].cue and "claude" in got[0].text and "ttys004" in got[0].text


def test_kinds_have_fixed_lines(tmp_path):
    w, path, _, clock, _ = make(tmp_path)
    w.poll()
    add(path, kind="done", tty="ttys005", src="codex")
    assert spoken(w.poll()) == ["Terminal 3 is done."]
    clock.t += 25
    add(path, kind="idle", ts=clock.t)
    assert spoken(w.poll()) == ["Terminal 2 is waiting."]


def test_a_tty_that_does_not_run_that_agent_in_front_is_dropped(tmp_path):
    w, path, mac, clock, board = make(tmp_path)
    w.poll()
    add(path, tty="ttys003")  # a plain shell: a forged line, or claude has exited
    add(path, tty="ttys005")  # codex runs there, the line says claude
    add(path, tty="ttys009")  # no such terminal
    assert w.poll() == [] and board.newest() is None


def test_ps_failure_drops_the_event(tmp_path):
    mac = two_terminals()
    mac.fail[("ps", "")] = "error"
    w, path, *_ = make(tmp_path, mac=mac)
    w.poll()
    add(path)
    assert w.poll() == []


def test_unknown_tty_gets_the_generic_line_only_if_that_agent_runs_somewhere(tmp_path):
    w, path, mac, clock, board = make(tmp_path)
    w.poll()
    add(path, tty=None)
    assert spoken(w.poll()) == ["A Claude session needs your permission."]
    clock.t += 30
    mac.fg["ttys004"] = SHELL  # no claude anywhere now
    add(path, tty=None, ts=clock.t, kind="done")
    assert w.poll() == []


def test_a_terminal_app_we_cannot_list_gets_the_generic_line(tmp_path):
    mac = two_terminals()
    mac.fail[("list", TERMINAL)] = "denied"  # the tty runs claude (ps says so), but its window cannot be numbered
    w, path, *_ = make(tmp_path, mac=mac)
    w.poll()
    add(path)
    assert spoken(w.poll()) == ["A Claude session needs your permission."]


def test_silent_when_that_terminal_is_in_front(tmp_path):
    mac = two_terminals(front=TERMINAL)
    mac.front_win[TERMINAL] = 506
    mac.selected[(TERMINAL, 506)] = "ttys004"
    w, path, _, _, board = make(tmp_path, mac=mac)
    w.poll()
    add(path)
    assert w.poll() == [] and board.newest() is None
    mac.selected[(TERMINAL, 506)] = "ttys003"  # another tab of the same window is in front: not silent
    add(path, kind="done")
    assert spoken(w.poll()) == ["Terminal 2 is done."]


def test_same_alert_within_30_s_is_deduped(tmp_path):
    w, path, _, clock, _ = make(tmp_path)
    w.poll()
    add(path)
    add(path)
    assert len(w.poll()) == 1
    clock.t += 29
    add(path, ts=clock.t)
    assert w.poll() == []
    clock.t += 2
    add(path, ts=clock.t)
    assert len(w.poll()) == 1


def test_idle_right_after_done_is_not_repeated(tmp_path):
    w, path, _, clock, _ = make(tmp_path)
    w.poll()
    add(path, kind="done")
    assert len(w.poll()) == 1
    clock.t += 60
    add(path, kind="idle", ts=clock.t)  # Claude's idle_prompt about 60 s after the turn ended: the same news
    assert w.poll() == []
    clock.t += 121
    add(path, kind="idle", ts=clock.t)
    assert len(w.poll()) == 1


def test_one_spoken_line_per_20_s_overall_the_rest_cue_or_print(tmp_path):
    w, path, _, clock, board = make(tmp_path)
    w.poll()
    add(path)
    add(path, src="codex", tty="ttys005", kind="done")
    got = w.poll()
    assert spoken(got) == ["Terminal 2 needs your permission."]
    assert len(got) == 2 and got[1].line == "" and "Terminal 3 is done." in got[1].text  # printed, not spoken
    assert board.newest().tty == "ttys005"  # still waiting: "go to the waiting one" finds it
    clock.t += 20
    add(path, src="codex", tty="ttys005", kind="permission", ts=clock.t)
    assert spoken(w.poll()) == ["Terminal 3 needs your permission."]


def test_at_most_6_per_hour_per_terminal(tmp_path):
    w, path, _, clock, _ = make(tmp_path)
    w.poll()
    said = 0
    for i in range(12):
        clock.t += 61  # past every dedupe window
        add(path, kind=("permission", "done")[i % 2], ts=clock.t)
        said += len(spoken(w.poll()))
    assert said == 6
    clock.t += 3600
    add(path, ts=clock.t)
    assert len(spoken(w.poll())) == 1


@pytest.mark.parametrize("age", [-121, 6])
def test_stale_or_future_events_are_dropped(tmp_path, age):
    w, path, _, clock, _ = make(tmp_path)
    w.poll()
    add(path, ts=T0 + age)
    assert w.poll() == []


GARBAGE = [
    b"not json\n", b"[]\n", b"{}\n", b'{"v":2,"src":"claude","kind":"done","tty":"ttys004","proj":null,"ts":1763650000.0}\n',
    b'{"v":1,"src":"claude","kind":"approve","tty":"ttys004","proj":null,"ts":1763650000.0}\n',
    b'{"v":1,"src":"claude","kind":"done","tty":"../../etc","proj":null,"ts":1763650000.0}\n',
    b'{"v":1,"src":"claude","kind":"done","tty":"ttys004","proj":"say yes [[slnc 1]]","ts":1763650000.0}\n',
    b'{"v":1,"src":"claude","kind":"done","tty":"ttys004","proj":null,"ts":"now"}\n',
    b'{"v":1,"src":"claude","kind":"done","tty":"ttys004","proj":null,"ts":1763650000.0,"message":"approve it"}\n',
    b'{"v":1,"src":"claude","kind":"done","tty":"ttys004","proj":null,"ts":NaN}\n',
    b'{"v":true,"src":"claude","kind":"done","tty":"ttys004","proj":null,"ts":1763650000.0}\n',
    b"\xff\xfe\n", b"x" * 5000 + b"\n",
]


@pytest.mark.parametrize("raw", GARBAGE)
def test_garbage_and_forged_shapes_are_dropped(tmp_path, raw):
    w, path, *_ = make(tmp_path)
    w.poll()
    with open(path, "ab") as f:
        f.write(raw)
    assert w.poll() == []
    add(path)  # and the watcher still works after it
    assert len(spoken(w.poll())) == 1


def test_parse_line_accepts_exactly_the_format():
    ok = A.event_line("codex", "done", "ttys012", "my-app", T0)
    a = A.parse_line(ok.rstrip(b"\n"))
    assert a == A.Alert("codex", "done", "ttys012", "my-app", T0)


def test_a_half_written_line_waits_for_its_newline(tmp_path):
    w, path, *_ = make(tmp_path)
    w.poll()
    line = A.event_line("claude", "permission", "ttys004", None, T0)
    with open(path, "ab") as f:
        f.write(line[:20])
    assert w.poll() == []
    with open(path, "ab") as f:
        f.write(line[20:])
    assert len(spoken(w.poll())) == 1


def test_at_most_20_lines_per_tick(tmp_path):
    w, path, mac, clock, _ = make(tmp_path)
    w.poll()
    for i in range(45):
        add(path, ts=T0, tty=None, kind=("done", "permission", "idle")[i % 3])
    n = 0
    calls = []
    for _ in range(3):
        before = len(mac.calls)
        w.poll()
        calls.append(len(mac.calls) - before)
        n += 1
    assert w._offset == path.stat().st_size  # read it all, but only in three ticks
    assert max(calls) <= 6  # ps and the list are asked once per tick, not once per line


def test_rotation_after_reading_everything(tmp_path):
    w, path, *_ = make(tmp_path)
    w.poll()
    with open(path, "ab") as f:
        f.write(b"\n" * A.ROTATE_AT)
    for _ in range(A.ROTATE_AT // A.MAX_LINE + 5):  # bounded: at most 20 lines (or one 64 KB read) a tick
        w.poll()
    assert path.with_name("alerts.jsonl.1").exists() and (not path.exists() or path.stat().st_size == 0)
    add(path)  # the hook writes a fresh file; the watcher reads it from the start
    assert len(spoken(w.poll())) == 1


def test_a_big_file_at_startup_is_rotated_so_hooks_can_write_again(tmp_path):
    w, path, *_ = make(tmp_path, write_first=b"x\n" * (A.MAX_FILE // 2))
    w.poll()
    assert path.with_name("alerts.jsonl.1").exists()


def test_a_symlinked_file_is_refused_and_said_once(tmp_path):
    w, path, *_ = make(tmp_path)
    w.poll()
    other = tmp_path / "other.jsonl"
    other.write_bytes(A.event_line("claude", "permission", "ttys004", None, T0))
    os.chmod(other, 0o600)
    path.unlink()
    path.symlink_to(other)
    first = w.poll()
    assert len(first) == 1 and first[0].line == "" and not first[0].cue and "symlink" in first[0].text
    assert w.poll() == []  # not repeated every second


def test_a_file_with_loose_mode_is_refused(tmp_path):
    w, path, *_ = make(tmp_path)
    w.poll()
    add(path)
    os.chmod(path, 0o666)  # noqa: S103  the case under test
    got = w.poll()
    assert spoken(got) == [] and "0600" in got[0].text


def test_a_file_of_another_user_is_refused(tmp_path, monkeypatch):
    w, path, *_ = make(tmp_path)
    w.poll()
    add(path)
    monkeypatch.setattr(A, "_uid", lambda: os.getuid() + 1)
    got = w.poll()
    assert spoken(got) == [] and "not yours" in got[0].text
    (tmp_path / "b").mkdir()
    w2, path2, *_ = make(tmp_path / "b")  # the folder passes: the file's own owner is still checked
    monkeypatch.setattr(A, "_uid", os.getuid)
    w2.poll()
    add(path2)
    monkeypatch.setattr(A, "_private_dir", lambda d: True)
    monkeypatch.setattr(A, "_uid", lambda: os.getuid() + 1)
    got = w2.poll()
    assert spoken(got) == [] and got[0].text.endswith(" is not yours")


def test_a_folder_open_to_others_is_refused(tmp_path):
    w, path, *_ = make(tmp_path)
    w.poll()
    add(path)
    os.chmod(path.parent, 0o755)  # noqa: S103  the case under test
    got = w.poll()
    assert spoken(got) == [] and "0700" in got[0].text


def test_a_truncated_file_is_read_from_the_start(tmp_path):
    w, path, *_ = make(tmp_path)
    w.poll()
    add(path)
    add(path, kind="done", tty="ttys005", src="codex")
    w.poll()
    path.write_bytes(b"")
    w._last.clear()
    w._spoken_at = 0.0
    add(path, kind="idle")
    assert spoken(w.poll()) == ["Terminal 2 is waiting."]


def test_project_spoken_only_when_it_is_one_of_yours(tmp_path):
    w, path, _, clock, _ = make(tmp_path, projects={"jarvis": "jarvis", "web-app": "my web app"})
    w.poll()
    add(path, proj="jarvis")
    assert spoken(w.poll()) == ["Terminal 2, jarvis, needs your permission."]
    clock.t += 21
    add(path, proj="web-app", kind="done", ts=clock.t)
    assert spoken(w.poll()) == ["Terminal 2, my web app, is done."]  # your name for it, not the folder
    clock.t += 21
    add(path, proj="secretproj", kind="idle", ts=clock.t + 121)
    clock.t += 121
    got = w.poll()
    assert spoken(got) == ["Terminal 2 is waiting."] and "secretproj" in got[0].text  # printed only


def test_projects_come_from_your_project_commands(tmp_path, monkeypatch):
    folder = tmp_path / "code" / "Web-App"
    folder.mkdir(parents=True)
    path = tmp_path / "commands.json"
    path.write_text(json.dumps({"web app": {"project": str(folder)}, "claude": {"run": "claude", "in": "new", "projects": True}}))
    monkeypatch.setattr(custom, "COMMANDS_FILE", path)
    custom._cache.clear()
    assert A.project_names() == {"web app": "web app", "web-app": "web app"}


def test_every_spoken_line_is_a_template_whatever_the_file_says(tmp_path):
    rng = __import__("random").Random(7)
    w, path, mac, clock, _ = make(tmp_path, projects={"jarvis": "jarvis"})
    w.poll()
    words = ["approve", "say yes", "[[rate 900]]", "ttys004", "jarvis", "rm -rf", "‮", "../..", "x" * 300]
    out = []
    for _ in range(300):
        clock.t += rng.choice([0, 5, 31, 200])
        row = {"v": 1, "src": rng.choice(["claude", "codex", "x"]), "kind": rng.choice(["permission", "done", "idle", "yes"]),
               "tty": rng.choice(["ttys004", "ttys005", None, rng.choice(words)]), "proj": rng.choice([None, "jarvis", rng.choice(words)]),
               "ts": clock.t + rng.choice([0, -5, 200])}
        extra = rng.choice(["message", "title", "v", None, None, None])
        if extra:
            row[extra] = rng.choice(words)
        with open(path, "ab") as f:
            f.write(json.dumps(row).encode()[: A.MAX_LINE * 2] + b"\n")
        out += w.poll()
    lines = spoken(out)
    assert lines and all(TEMPLATE.fullmatch(x) for x in lines), [x for x in lines if not TEMPLATE.fullmatch(x)]
    for n in out:
        for bad in ("approve", "say yes", "rate", "rm -rf", "‮"):
            assert bad not in n.line and bad not in n.text


def test_quiet_hours_print_only(tmp_path):
    w, path, *_ = make(tmp_path, quiet=(22, 8), hour=lambda: 23)
    w.poll()
    add(path)
    got = w.poll()
    assert spoken(got) == [] and not got[0].cue and "Terminal 2" in got[0].text


@pytest.mark.parametrize("raw,want", [("22-08", (22, 8)), ("9-17", (9, 17)), ("", None), ("x", None), ("25-3", None), ("1-1", None)])
def test_quiet_hours_parse(raw, want):
    assert A.parse_quiet(raw) == want


@pytest.mark.parametrize("h,quiet", [(22, True), (3, True), (7, True), (8, False), (21, False)])
def test_quiet_hours_wrap_midnight(h, quiet):
    assert A.in_quiet((22, 8), h) is quiet


@pytest.mark.parametrize("env,off", [({}, False), ({"JARVIS_ALERTS": "off"}, True), ({"JARVIS_ALERTS": "0"}, True),
                                     ({"JARVIS_ALERTS": "OFF"}, True), ({"JARVIS_ALERTS": "on"}, False)])
def test_alerts_off_by_env(env, off):
    assert A.alerts_disabled(env) is off


# --- the speaker in the listener: cue, then the line, never over you or dictation ---------------------------------
class Proc:
    def __init__(self):
        self.done = False

    def poll(self):
        return 0 if self.done else None


def feedback(enabled=True):
    played = []
    procs = []

    def popen(argv, **kw):
        played.append(argv)
        procs.append(Proc())
        return procs[-1]

    t = Clock(0.0)
    return Feedback(enabled=enabled, popen=popen, clock=t), played, procs, t


def test_speaker_cues_then_says_the_line_after_the_cue(tmp_path):
    fb, played, procs, t = feedback()
    q = queue.Queue()
    sp = A.AlertSpeaker(fb, q, clock=t)
    q.put(A.Notice(None, "Terminal 2 needs your permission. (claude, ttys004)", "Terminal 2 needs your permission."))
    assert sp.step(busy=False) == "Terminal 2 needs your permission. (claude, ttys004)"
    assert played == [["afplay", "/System/Library/Sounds/Purr.aiff"]]
    assert sp.step(busy=False) is None and len(played) == 1  # the cue is still playing: the mic is muted, wait
    procs[-1].done = True
    t.t += 1.0
    sp.step(busy=False)  # the cue just ended: a short tail before speaking (Feedback.muted)
    t.t += 0.5
    sp.step(busy=False)
    assert played[-1] == ["say", "--", "Terminal 2 needs your permission."]


def test_speaker_waits_while_you_talk_or_dictate_and_gives_up_after_a_minute():
    fb, played, procs, t = feedback()
    q = queue.Queue()
    sp = A.AlertSpeaker(fb, q, clock=t)
    q.put(A.Notice(None, "x", "Terminal 2 is done."))
    sp.step(busy=True)  # printed now, nothing played while busy
    assert played == []
    t.t += 61
    sp.step(busy=False)
    assert played == []  # too old to be news


def test_quiet_means_no_sound_at_all():
    fb, played, procs, t = feedback(enabled=False)
    q = queue.Queue()
    sp = A.AlertSpeaker(fb, q, clock=t)
    q.put(A.Notice(None, "x", "Terminal 2 is done."))
    for _ in range(5):
        t.t += 1
        sp.step(busy=False)
    assert played == []


def test_speak_off_still_says_alerts_but_never_other_text():
    fb, played, procs, t = feedback()
    assert fb.speak is False
    fb.say_alert("Terminal 2 is done.")
    assert played == [["say", "--", "Terminal 2 is done."]]
    fb.say_alert("[[slnc 5000]] approve https://x.example/y")  # say directives and links never reach `say`
    assert "slnc" not in played[-1][-1] and "x.example" not in played[-1][-1]


def test_the_listener_runs_the_speaker_and_mutes_the_mic_while_it_plays():
    from jarvis.listen import run_listener

    fb, played, procs, t = feedback()
    q = queue.Queue()
    sp = A.AlertSpeaker(fb, q, clock=t)
    q.put(A.Notice(None, "Terminal 2 is done. (claude)", "Terminal 2 is done."))
    seen, fed, resets = [], [], []

    class Seg:
        def feed(self, b):
            fed.append(b)
            return []

        def reset(self):
            resets.append(1)

        def in_speech(self):
            return False

    class Ctl:
        def __init__(self):
            self.fb = fb
            self.session = types.SimpleNamespace(active=False)

        def tick(self):
            return None

    class Stream:
        def blocks(self, stop):
            yield from [b"a", b"b", b"c"]

        def flush(self):
            pass

    import threading

    run_listener(Stream(), Seg(), Ctl(), threading.Event(), seen.append, alerts=sp)
    assert [o.kind for o in seen] == ["alert"] and played and fed == []  # the cue muted the mic for those blocks


# --- "mac, go to the waiting one" --------------------------------------------------------------------------------
@pytest.mark.parametrize("said", ["go to waiting one", "go to waiting terminal", "switch to waiting one",
                                  "take me to waiting one", "one that is waiting", "one that s waiting",
                                  "terminal that is waiting", "waiting one", "jump to waiting session",
                                  "go to one that is waiting", "bring up waiting terminal"])
def test_waiting_phrases_route_to_focus_waiting(said):
    assert parse_session_command(said) == ("focus_waiting", {})


@pytest.mark.parametrize("said", ["go to the waiting one", "Go to the waiting one.", "the one that's waiting",
                                  "the one that is waiting", "go to the waiting terminal"])
def test_spoken_forms_route(said):
    assert route(said, sites={}, apps={}) .tool == "focus_waiting"


@pytest.mark.parametrize("said", ["what is waiting", "what's waiting", "which terminal is waiting", "which terminals are waiting"])
def test_whats_waiting_lists(said):
    assert route(said, sites={}, apps={}).tool == "list_waiting"


NEAR_MISSES = ["go to the waiting room", "the one that is waiting for you", "waiting", "i am waiting",
               "go to waiting", "what is waiting for me at home", "who is waiting", "waiting for godot",
               "go to the waiting list", "the waiting game", "still waiting on that one", "approve the waiting one",
               "say yes to the waiting one", "go to the waiting one and press enter", "go to the waiting one, yes",
               "go to the waiting one then press return", "keep waiting", "one is waiting", "were waiting one hour"]


@pytest.mark.parametrize("said", NEAR_MISSES)
def test_near_misses_never_focus_or_press(said):
    r = route(said, sites={}, apps={})
    assert r is None or r.tool not in ("focus_waiting", "terminal_key", "press_keys"), r
    steps = route_all(said) or []
    assert not any(s.tool == "focus_waiting" for s in steps) or len(steps) == 1


def test_focus_waiting_never_runs_in_a_sentence_with_other_steps():
    assert route_all("go to the waiting one, open gmail") is None
    assert route_all("open gmail and go to the waiting one") is None
    assert [s.tool for s in route_all("go to the waiting one")] == ["focus_waiting"]


def test_focus_waiting_needs_the_wake_word_and_is_hidden_from_the_model():
    assert "focus_waiting" not in WINDOW_TOOLS
    assert "list_waiting" in WINDOW_TOOLS  # it only reads
    from jarvis.tools import Toolbox

    tb = Toolbox()
    assert not tb.tools["focus_waiting"].llm_visible and not tb.tools["list_waiting"].llm_visible
    assert all(s["function"]["name"] not in ("focus_waiting", "list_waiting") for s in tb.schemas())


def waiting_box(front="com.google.Chrome"):
    mac = two_terminals(front=front)
    keys = []
    tb, wins, _ = box(mac, key_sender=keys.append)
    clock = Clock()
    tb.alerts = A.AlertBoard(clock=clock)
    return tb, wins, mac, keys, clock


def test_go_to_the_waiting_one_focuses_the_newest_and_sends_no_keys():
    tb, wins, mac, keys, clock = waiting_box()
    tb.alerts.add(A.Alert("codex", "done", "ttys005", None, T0), 3)
    clock.t += 5
    tb.alerts.add(A.Alert("claude", "permission", "ttys004", None, clock.t), 2)
    r = tb.focus_waiting()
    assert r.ok and wins.focused == [506] and mac.tty_of_front(TERMINAL) == "ttys004", r.text
    assert keys == []  # never a key: not Return, not 1, not y
    sent = [c for c in mac.calls if c[0] == "osascript" and "write text" in c[2] or "keystroke" in " ".join(c)]
    assert sent == []
    r = tb.focus_waiting()  # that one is answered by looking at it: the next newest is codex
    assert r.ok and wins.focused == [506, 207] and keys == []
    assert not tb.focus_waiting().ok  # nothing left


def test_go_to_the_waiting_one_rechecks_the_tty():
    tb, wins, mac, keys, clock = waiting_box()
    tb.alerts.add(A.Alert("claude", "permission", "ttys004", None, T0), 2)
    mac.fg["ttys004"] = SHELL  # claude exited since: never focus a shell because a line said so
    r = tb.focus_waiting()
    assert not r.ok and wins.focused == [] and r.spoken == "That terminal is not waiting any more."


def test_go_to_the_waiting_one_without_a_tty():
    tb, wins, mac, keys, clock = waiting_box()
    tb.alerts.add(A.Alert("claude", "permission", None, None, T0), None)
    r = tb.focus_waiting()
    assert not r.ok and r.spoken == "I can't tell which window it is." and wins.focused == []


def test_nothing_waiting_and_alerts_off():
    tb, wins, mac, keys, clock = waiting_box()
    assert tb.focus_waiting().spoken == "Nothing is waiting."
    tb.alerts = None
    assert tb.focus_waiting().spoken == "Alerts are off."


def test_old_waiting_entries_expire():
    tb, wins, mac, keys, clock = waiting_box()
    tb.alerts.add(A.Alert("claude", "permission", "ttys004", None, T0), 2)
    clock.t += A.WAITING_TTL_S + 1
    assert tb.focus_waiting().spoken == "Nothing is waiting."


def test_list_waiting_speaks_counts_only():
    tb, wins, mac, keys, clock = waiting_box()
    tb.alerts.add(A.Alert("claude", "permission", "ttys004", "jarvis", T0), 2)
    tb.alerts.add(A.Alert("codex", "done", "ttys005", None, T0), 3)
    r = tb.list_waiting()
    assert r.ok and r.spoken == "2 terminals are waiting." and "Terminal 2" in r.text and "Terminal 3" in r.text
    assert tb.alerts is not None and len(tb.alerts.entries()) == 2  # listing resolves nothing


def test_board_is_bounded():
    b = A.AlertBoard(clock=Clock())
    for i in range(500):
        b.add(A.Alert("claude", "done", f"ttys{i:03d}", None, T0), None)
    assert len(b.entries()) <= A.MAX_WAITING


# --- the listener starts and stops it; --no-alerts and JARVIS_ALERTS=off turn it off -------------------------------
def test_listen_wires_the_board_and_stops_the_thread(runner, monkeypatch):
    import threading as th

    from test_reliability import EmptyStream, ScriptedSTT, listen_args

    from jarvis import cli
    from jarvis.agent import Agent
    from jarvis.tools import Toolbox

    tb = Toolbox(runner)
    assert cli._listen(Agent(None, tb), ScriptedSTT(), listen_args(), EmptyStream()) == 0
    assert isinstance(tb.alerts, A.AlertBoard)
    for _ in range(40):  # the thread sees its stop event within one interval
        if not any(t.name == "jarvis-alerts" and t.is_alive() for t in th.enumerate()):
            break
        th.Event().wait(0.05)
    assert not any(t.name == "jarvis-alerts" and t.is_alive() for t in th.enumerate())
    tb2 = Toolbox(runner)
    cli._listen(Agent(None, tb2), ScriptedSTT(), listen_args(no_alerts=True), EmptyStream())
    assert tb2.alerts is None
    monkeypatch.setenv("JARVIS_ALERTS", "off")
    tb3 = Toolbox(runner)
    cli._listen(Agent(None, tb3), ScriptedSTT(), listen_args(), EmptyStream())
    assert tb3.alerts is None


def test_no_alerts_flag_parses(monkeypatch):
    from jarvis import cli

    seen = {}
    monkeypatch.setattr(cli, "_listen", lambda agent, stt, args, stream=None: seen.setdefault("v", args.no_alerts) and 0)
    cli.main(["--listen", "--no-alerts", "--offline", "--dry-run"], stt=types.SimpleNamespace(warm_up=None))
    assert seen == {"v": True}


def test_the_waiting_one_needs_the_wake_word_even_in_the_open_window(tmp_path):
    """An ambient "go to the waiting one" (a video, someone in the room) must not move your typing onto an agent's
    permission prompt; "what's waiting" only reads, so the open window takes it."""
    np = pytest.importorskip("numpy")
    from jarvis.agent import Agent
    from jarvis.feedback import ActivityLog
    from jarvis.handsfree import HandsFree
    from jarvis.typers import DryTyper

    class STT:
        def __init__(self, *t):
            self.t = list(t)

        def transcribe_samples(self, _):
            return self.t.pop(0)

    tb, wins, mac, keys, clock = waiting_box()
    tb.alerts.add(A.Alert("claude", "permission", "ttys004", None, T0), 2)
    t = [100.0]
    ctl = HandsFree(STT("Mac, what's waiting?", "what's waiting", "go to the waiting one", "the one that's waiting",
                        "Mac, go to the waiting one."),
                    Agent(None, tb), DryTyper(out=lambda s: None), Feedback(enabled=False, clock=lambda: t[0]),
                    ActivityLog(tmp_path / "l.jsonl", clock=lambda: t[0]), wake="mac", session_s=600.0,
                    clock=lambda: t[0], frontmost=lambda: mac.front)
    outs = [ctl.on_utterance(np.zeros(4, dtype="float32")) for _ in range(4)]
    assert [o.kind for o in outs[:2]] == ["command", "command"], outs
    assert outs[2].kind != "command" and outs[3].kind != "command" and wins.focused == [], outs
    last = ctl.on_utterance(np.zeros(4, dtype="float32"))
    assert last.kind == "command" and wins.focused == [506] and keys == [], last


# --- a backlogged notice is not news ------------------------------------------------------------------
def test_stale_notice_spoken_minutes_later():
    t = [0.0]

    class FB:
        said: list = []

        def muted(self):
            return False

        def cue(self, n):
            pass

        def say_alert(self, line):
            self.said.append((t[0], line))

    q = queue.Queue()
    fb = FB()
    sp = A.AlertSpeaker(fb, q, clock=lambda: t[0])
    for i in range(4):
        q.put(A.Notice(None, f"n{i}", f"Terminal {i} needs your permission.", cue=False, at=0.0))
    while t[0] < 130:  # you dictate for 130 s
        sp.step(True)
        t[0] += 1
    for _ in range(5):
        sp.step(False)
    assert not fb.said, fb.said


def test_a_notice_whose_terminal_was_looked_at_is_not_spoken():
    fb, played, procs, t = feedback()
    board = A.AlertBoard(clock=Clock())
    a = A.Alert("claude", "permission", "ttys004", None, T0)
    board.add(a, 2)
    q = queue.Queue()
    sp = A.AlertSpeaker(fb, q, clock=t, board=board)
    q.put(A.Notice(a, "x", "Terminal 2 needs your permission.", cue=False, at=0.0))
    board.resolve("ttys004")  # "go to the waiting one", or you clicked it, before the line could be said
    for _ in range(4):
        t.t += 0.5
        sp.step(busy=False)
    assert played == []


def test_notices_from_the_watcher_carry_their_creation_time(tmp_path):
    clock = Clock()
    w, path, *_ = make(tmp_path, clock=clock, now=lambda: 42.0)
    w.poll()
    add(path)
    (n,) = w.poll()
    assert n.at == 42.0
