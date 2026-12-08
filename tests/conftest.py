import json
import os
import signal
import subprocess
import threading
from http.server import BaseHTTPRequestHandler, HTTPServer

import pytest

from jarvis.config import Config


class FakeLLM:
    """Scripted OpenAI-compatible server on loopback. `replies` is consumed one per chat request."""

    def __init__(self):
        self.replies: list[dict] = []
        self.requests: list[dict] = []
        self.headers: list[dict] = []
        self.models = ["test-model"]
        self.status = 200
        outer = self

        class H(BaseHTTPRequestHandler):
            def log_message(self, *a):
                pass

            def _send(self, code, obj):
                data = json.dumps(obj).encode()
                self.send_response(code)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(data)))
                self.end_headers()
                self.wfile.write(data)

            def do_GET(self):
                outer.headers.append(dict(self.headers))
                self._send(outer.status, {"data": [{"id": m} for m in outer.models]})

            def do_POST(self):
                body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
                outer.requests.append(body)
                outer.headers.append(dict(self.headers))
                if outer.status != 200:
                    return self._send(outer.status, {"error": "boom"})
                msg = outer.replies.pop(0) if outer.replies else {"role": "assistant", "content": "ok"}
                self._send(200, {"choices": [{"message": msg}]})

        self.server = HTTPServer(("127.0.0.1", 0), H)
        self.url = f"http://127.0.0.1:{self.server.server_port}/v1"
        threading.Thread(target=self.server.serve_forever, daemon=True).start()

    def tool_call(self, name, args, call_id="c1"):
        return {"role": "assistant", "content": None, "tool_calls": [
            {"id": call_id, "type": "function", "function": {"name": name, "arguments": json.dumps(args)}}]}


@pytest.fixture
def fake_llm():
    f = FakeLLM()
    yield f
    f.server.shutdown()


@pytest.fixture
def cfg(fake_llm):
    return Config(model="test-model", base_url=fake_llm.url, api_key="test-secret-key")


class RecordingRunner:
    def __init__(self, stdout="", returncode=0, stderr=""):
        self.calls: list[list[str]] = []
        self.stdout, self.returncode, self.stderr = stdout, returncode, stderr

    def __call__(self, argv):
        self.calls.append(argv)
        return subprocess.CompletedProcess(argv, self.returncode, self.stdout, self.stderr)


@pytest.fixture
def runner():
    return RecordingRunner()


REAL = [
    __import__("pathlib").Path.home() / ".local/state/jarvis/activity.jsonl",
    __import__("pathlib").Path.home() / ".config/jarvis/model.env",
    __import__("pathlib").Path.home() / ".config/jarvis/sites.json",
    __import__("pathlib").Path.home() / ".config/jarvis/screen_apps",
    __import__("pathlib").Path.home() / ".config/jarvis/terminal_keys.json",
    __import__("pathlib").Path.home() / ".local/state/jarvis/alerts.jsonl",
    __import__("pathlib").Path.home() / ".claude/settings.json",
    __import__("pathlib").Path.home() / ".codex/config.toml",
]


@pytest.fixture(scope="session", autouse=True)
def tests_never_touch_the_users_real_files():
    """Fail the run if any test wrote to the real activity log or config."""
    # A live `jarvis --listen` (the user's own session) legitimately appends to the real activity log, so the log is
    # only compared when no listener is running. The config files are always compared.
    listening = subprocess.run(["pgrep", "-f", "jarvis --listen"], capture_output=True).returncode == 0
    # alerts.jsonl is written by the user's own Claude Code / codex hooks (if installed) at any time, and
    # settings.json by Claude Code itself: compared only when nothing else is expected to write them.
    agents = subprocess.run(["pgrep", "-x", "claude|codex"], capture_output=True).returncode == 0
    watched = [p for p in REAL if not (listening and p.name == "activity.jsonl")
               and not (agents and p.name in ("alerts.jsonl", "settings.json"))]

    def snap():
        return {str(p): (p.stat().st_mtime_ns, p.stat().st_size) if p.exists() else None for p in watched}

    before = snap()
    yield
    assert snap() == before, "a test modified a real user file under ~/.config/jarvis or ~/.local/state/jarvis"


@pytest.fixture(autouse=True)
def isolate_user_files(tmp_path_factory, monkeypatch):
    """Point every default path at a temp dir and hide the machine's real installed apps, so results do not depend on
    (or change) the user's own setup. Individual tests can still override any of these."""
    base = tmp_path_factory.mktemp("home")
    monkeypatch.setattr("jarvis.tools.SITES_FILE", base / "sites.json")
    monkeypatch.setattr("jarvis.feedback.LOG_PATH", base / "state" / "activity.jsonl")
    monkeypatch.setattr("jarvis.alerts.ALERTS_PATH", base / "state" / "alerts.jsonl")
    monkeypatch.setattr("jarvis.hooks.CLAUDE_SETTINGS", base / "claude" / "settings.json")
    monkeypatch.setattr("jarvis.hooks.CODEX_CONFIG", base / "codex" / "config.toml")
    monkeypatch.setattr("jarvis.config.DEFAULT_ENV_FILES", (base / "a.env", base / "b.env"))
    # The voice module imports the tuple; isolate its copy as well.
    monkeypatch.setattr("jarvis.linux_voice.DEFAULT_ENV_FILES", (base / "a.env", base / "b.env"))
    monkeypatch.setattr("jarvis.endpoint.TARGET", base / "model.env")
    monkeypatch.setattr("jarvis.router.installed_apps", lambda *a, **k: {})
    monkeypatch.setenv("JARVIS_SCREEN_TRUST_FILE", str(base / "screen_apps"))
    monkeypatch.setattr("jarvis.screen.keys.TERMINAL_KEYS_FILE", base / "terminal_keys.json")
    monkeypatch.delenv("JARVIS_SCREEN_APPS", raising=False)
    monkeypatch.delenv("JARVIS_RETURN_APPS", raising=False)
    for name in ("JARVIS_LLM_BASE_URL", "JARVIS_LLM_API_KEY", "JARVIS_MODEL", "JARVIS_FALLBACK_BASE_URL",
                 "JARVIS_FALLBACK_MODEL", "JARVIS_FALLBACK_API_KEY", "JARVIS_REASONING_EFFORT"):
        monkeypatch.delenv(name, raising=False)


@pytest.fixture(autouse=True)
def a_hung_test_fails_fast():
    """A test that hangs fails after JARVIS_TEST_TIMEOUT seconds (default 120) instead of stalling the whole run, which
    also lets the mutation tool kill a mutant in seconds rather than at its own timeout."""
    seconds = int(os.environ.get("JARVIS_TEST_TIMEOUT", "120") or 0)
    if not seconds or not hasattr(signal, "SIGALRM") or threading.current_thread() is not threading.main_thread():
        yield
        return

    def boom(signum, frame):
        raise TimeoutError(f"the test ran longer than {seconds} s (JARVIS_TEST_TIMEOUT)")

    old = signal.signal(signal.SIGALRM, boom)
    signal.alarm(seconds)
    try:
        yield
    finally:
        signal.alarm(0)
        signal.signal(signal.SIGALRM, old)


@pytest.fixture(autouse=True)
def _no_real_custom_commands(tmp_path_factory, monkeypatch):
    """The suite must never read the developer's own ~/.config/jarvis/commands.json: a phrase of theirs could change
    what a test says to the router. Every test sees an empty file unless it writes one and points
    COMMANDS_FILE at it."""
    from jarvis import custom

    monkeypatch.setattr(custom, "COMMANDS_FILE", tmp_path_factory.mktemp("commands") / "commands.json")
    custom._cache.clear()
    custom._good.clear()
    custom._reported.clear()
    monkeypatch.setattr(custom, "on_problem", None)


@pytest.fixture(autouse=True)
def _doctor_reads_no_real_devices(monkeypatch):
    """`jarvis doctor` asks PortAudio for input devices and SkyLight for the desktops. Tests see fixed answers, so
    results do not depend on the Mac running them; tests of those checks replace these again."""
    monkeypatch.setattr("jarvis.cli._mic_inputs", lambda: ["Test Microphone"])
    monkeypatch.setattr("jarvis.cli._desktop_layout", lambda: None)
    monkeypatch.setattr("jarvis.desktops.on_progress", None)


@pytest.fixture(autouse=True)
def _doctor_sends_no_real_apple_events(monkeypatch):
    """`jarvis doctor` asks a running Terminal/iTerm2 one `count windows`. Tests never send it: they see "not running"
    unless they pass their own runner."""
    import subprocess as sp

    monkeypatch.setattr("jarvis.cli._automation_runner",
                        lambda argv: sp.CompletedProcess(argv, 0, "not running\n", ""))


@pytest.fixture(autouse=True)
def _sessions_never_run_real_commands(monkeypatch):
    """The terminal-session probe (osascript, ps) must only ever meet a fake runner in tests. A test that reaches the
    real one fails here (the probe also sees an OSError, so nothing runs)."""
    reached: list[list[str]] = []

    def blocked(argv):
        reached.append(list(argv[:1]))
        raise OSError("tests must not run real osascript/ps (pass a fake runner)")

    monkeypatch.setattr("jarvis.sessions.default_runner", blocked)
    import jarvis.sessions as sessions_module

    monkeypatch.setattr(sessions_module, "_real_default_installed", sessions_module.default_installed, raising=False)
    monkeypatch.setattr(sessions_module, "default_installed", lambda bundle: True)  # same answer on every machine
    yield
    assert not reached, f"a test reached the real session runner: {reached}"


@pytest.fixture(autouse=True)
def _front_app_is_unknown_unless_a_test_says_otherwise(monkeypatch):
    """HandsFree asks macOS which app is in front when a test does not give it one. On the developer's Mac that is the
    terminal running pytest, which (rightly) switches dictation to shell-style text and changes what tests see. Make
    every machine behave like CI: the front app is unknown unless the test passes `frontmost=`."""
    monkeypatch.setattr("jarvis.handsfree.frontmost_bundle", lambda: None)


@pytest.fixture(autouse=True)
def _suite_platform(monkeypatch, request):
    """The macOS suite must give the same answers on any machine that runs it (CI is Linux). jarvis.platform reads
    JARVIS_PLATFORM first, so every test sees the macOS backends and wording. Tests under tests/linux run as Linux X11
    (a test can ask for another with @pytest.mark.session("wayland")); the real X tests clear the override."""
    if "linux" in request.node.path.parts[-2:-1]:
        marker = request.node.get_closest_marker("session")
        kind = marker.args[0] if marker else "x11"
        monkeypatch.setenv("JARVIS_PLATFORM", kind)
        monkeypatch.setenv("DISPLAY", ":99")
        if kind == "wayland":
            monkeypatch.setenv("WAYLAND_DISPLAY", "wayland-0")
        else:
            monkeypatch.delenv("WAYLAND_DISPLAY", raising=False)
    else:
        monkeypatch.setenv("JARVIS_PLATFORM", "macos")


@pytest.fixture
def fake_run():
    """tests/linux: the recording fake runner class (see tests/linux/linux_helpers.py)."""
    from linux_helpers import FakeRun

    return FakeRun
