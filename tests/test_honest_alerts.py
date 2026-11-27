# ruff: noqa: E501
"""Alerts fail visibly and lose nothing: the watcher thread reports a persistent error once (class name only) and keeps
going; a full notice queue keeps the rest of that poll for later; probe failures, a broken commands file and OSErrors
take the documented fallbacks. Fakes only (test_alerts_watcher's terminals model, files in tmp_path)."""

import json
import os
import queue

from test_alerts_watcher import T0, Clock, add, make, spoken

from jarvis import alerts as A
from jarvis import custom


# --- AlertService._run ----------------------------------------------------------------------------------------------
class Ticks:
    """Stands in for the stop Event: wait() is one tick; `on_tick[i]` runs before tick i; stops after `n` ticks."""

    def __init__(self, n, on_tick=None):
        self.n, self.i, self.on_tick = n, 0, on_tick or {}

    def wait(self, _interval):
        self.i += 1
        if self.i in self.on_tick:
            self.on_tick[self.i]()
        return self.i > self.n

    def set(self):
        self.n = 0


class Watcher:
    def __init__(self, results):
        self.results, self.polls = list(results), 0

    def poll(self):
        self.polls += 1
        r = self.results.pop(0) if self.results else []
        if isinstance(r, BaseException):
            raise r
        return r


def notice(i):
    return A.Notice(None, f"n{i}", f"line {i}")


def service(watcher, ticks, maxsize=0):
    printed = []
    sp = A.AlertSpeaker(fb=None, notices=queue.Queue(maxsize=maxsize))
    s = A.AlertService(watcher, sp, stop=ticks, interval_s=0, report=printed.append)
    return s, sp, printed


def drain(q):
    out = []
    while True:
        try:
            out.append(q.get_nowait())
        except queue.Empty:
            return out


def test_a_persistent_watcher_error_is_printed_once_and_the_thread_keeps_going():
    w = Watcher([RuntimeError("SECRET /example/user/file")] * 5 + [KeyError("k")] * 3 + [[notice(1)]])
    s, sp, printed = service(w, Ticks(10))
    s._run()
    assert printed == ["[alerts] watcher error RuntimeError; restart jarvis --listen",
                       "[alerts] watcher error KeyError; restart jarvis --listen"]  # once per class, after 3 in a row
    assert all("SECRET" not in p and "/Users" not in p for p in printed)
    assert [n.text for n in drain(sp.notices)] == ["n1"]  # still running after the errors


def test_a_transient_error_is_not_reported():
    """Two failures, a good poll, two more: never 3 in a row, so no restart advice."""
    w = Watcher([OSError("x"), OSError("x"), [], OSError("x"), OSError("x"), [notice(1)]])
    s, sp, printed = service(w, Ticks(7))
    s._run()
    assert printed == [] and [n.text for n in drain(sp.notices)] == ["n1"]


def test_alternating_classes_are_not_a_streak():
    w = Watcher([OSError("x"), KeyError("k"), OSError("x"), KeyError("k"), []])
    s, sp, printed = service(w, Ticks(6))
    s._run()
    assert printed == []


def test_a_full_queue_keeps_the_rest_of_that_poll_for_later():
    w = Watcher([[notice(1), notice(2), notice(3)], [notice(4)]])
    taken = []
    s, sp, printed = None, None, None

    def take():
        taken.extend(drain(sp.notices))

    s, sp, printed = service(w, Ticks(8, {3: take, 5: take, 7: take}), maxsize=1)
    s._run()
    taken.extend(drain(sp.notices))
    assert [n.text for n in taken] == ["n1", "n2", "n3", "n4"]  # nothing dropped, in order
    assert printed == []


def test_no_new_poll_while_notices_are_still_waiting_for_room():
    """While the backlog is not queued the file offset must not move on: the watcher is not polled."""
    w = Watcher([[notice(1), notice(2)], [notice(3)]])
    s, sp, _ = service(w, Ticks(4), maxsize=1)  # nobody takes from the queue
    s._run()
    assert w.polls == 1 and [n.text for n in drain(sp.notices)] == ["n1"]


def test_the_default_report_goes_to_the_terminal(capsys):
    s = A.AlertService(Watcher([ValueError("x")] * 3), A.AlertSpeaker(fb=None, notices=queue.Queue()), stop=Ticks(3),
                       interval_s=0)
    s._run()
    err = capsys.readouterr().err
    assert err.strip() == "[alerts] watcher error ValueError; restart jarvis --listen"


# --- probe fallbacks ------------------------------------------------------------------------------------------------
def boom(*a, **k):
    raise RuntimeError("probe failed")


def test_kinds_probe_failure_says_nothing(tmp_path):
    w, path, *_ = make(tmp_path)
    w.poll()
    w.probe.foreground_kinds = boom
    add(path)
    assert w.poll() == []


def test_number_probe_failure_gives_the_generic_line(tmp_path):
    w, path, *_ = make(tmp_path)
    w.poll()
    w.probe.sessions = boom
    add(path)
    assert spoken(w.poll()) == ["A Claude session needs your permission."]


def test_front_probe_failure_counts_as_not_in_front(tmp_path):
    w, path, mac, *_ = make(tmp_path)
    w.poll()
    w.frontmost = boom
    add(path)
    assert spoken(w.poll()) == ["Terminal 2 needs your permission."]


def test_front_tty_failure_counts_as_not_in_front(tmp_path):
    from jarvis.sessions import TERMINAL

    w, path, mac, *_ = make(tmp_path)
    w.poll()
    w.frontmost = lambda: TERMINAL
    w.probe.front_tty = boom
    add(path)
    assert spoken(w.poll()) == ["Terminal 2 needs your permission."]


# --- a broken commands file -----------------------------------------------------------------------------------------
def test_a_broken_commands_file_gives_no_projects(tmp_path, monkeypatch):
    p = tmp_path / "commands.json"
    p.write_text('{"web app": {"project": "/x"},')  # a trailing comma while you edit it
    monkeypatch.setattr(custom, "COMMANDS_FILE", p)
    custom._cache.clear()
    custom._good.clear()
    assert A.project_names() == {}


def test_a_commands_loader_that_raises_gives_no_projects(monkeypatch):
    monkeypatch.setattr(custom, "load", boom)
    assert A.project_names() == {}


# --- OSError paths --------------------------------------------------------------------------------------------------
def test_lstat_error_reads_nothing_and_keeps_the_offset(tmp_path, monkeypatch):
    w, path, *_ = make(tmp_path)
    w.poll()
    add(path)
    before = w._offset
    real = A.os.lstat

    def lstat(p, *a, **k):
        if str(p) == str(path):
            raise PermissionError(13, "denied")
        return real(p, *a, **k)

    monkeypatch.setattr(A.os, "lstat", lstat)
    assert w.poll() == [] and w._offset == before
    monkeypatch.setattr(A.os, "lstat", real)
    assert spoken(w.poll()) == ["Terminal 2 needs your permission."]  # read once it works again


def test_open_error_reads_nothing_and_keeps_the_offset(tmp_path, monkeypatch):
    w, path, *_ = make(tmp_path)
    w.poll()
    add(path)
    before = w._offset
    real = A.os.open

    def denied(*a, **k):
        raise PermissionError(13, "denied")

    monkeypatch.setattr(A.os, "open", denied)
    assert w.poll() == [] and w._offset == before
    monkeypatch.setattr(A.os, "open", real)
    assert len(spoken(w.poll())) == 1


def test_rotation_that_fails_keeps_reading_from_the_offset(tmp_path, monkeypatch):
    w, path, *_ = make(tmp_path, write_first=b"x\n" * (A.MAX_FILE // 2))

    def no_replace(*a, **k):
        raise OSError(1, "not permitted")

    monkeypatch.setattr(A.os, "replace", no_replace)
    w.poll()
    assert not path.with_name("alerts.jsonl.1").exists() and w._offset == path.stat().st_size


def test_append_line_refuses_when_the_folder_cannot_be_made(tmp_path):
    blocker = tmp_path / "file"
    blocker.write_text("")
    assert A.append_line(blocker / "sub" / "alerts.jsonl", A.event_line("claude", "done", None, None, T0)) is False


def test_hook_never_fails_when_the_file_cannot_be_written(tmp_path):
    blocker = tmp_path / "file"
    blocker.write_text("")
    payload = json.dumps({"hook_event_name": "Stop", "cwd": "/x/proj"})
    import io

    rc = A.hook_main("claude", [], io.StringIO(payload), ps=lambda pid: None, clock=Clock(),
                     path=blocker / "alerts.jsonl", ppid=os.getpid())
    assert rc == 0


def test_a_report_that_fails_does_not_end_the_thread():
    def broken(_line):
        raise OSError(5, "terminal closed")

    w = Watcher([RuntimeError("x")] * 3 + [[notice(1)]])
    sp = A.AlertSpeaker(fb=None, notices=queue.Queue())
    A.AlertService(w, sp, stop=Ticks(5), interval_s=0, report=broken)._run()
    assert [n.text for n in drain(sp.notices)] == ["n1"]
