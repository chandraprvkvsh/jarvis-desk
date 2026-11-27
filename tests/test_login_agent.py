"""Login agent: the login agent script renders a valid plist and installs nothing unless asked."""

import os
import plistlib
import shutil
import subprocess
from pathlib import Path

import pytest

SCRIPT = Path(__file__).resolve().parent.parent / "scripts" / "login_agent.sh"
pytestmark = pytest.mark.skipif(shutil.which("bash") is None, reason="needs bash")


def run(*args, home, **env):
    full = {**os.environ, "HOME": str(home), "LAUNCH_AGENTS_DIR": str(home / "agents"),
            "JARVIS_LOGIN_AGENT_NO_LAUNCHCTL": "1", **env}  # fmt: skip
    return subprocess.run(["bash", str(SCRIPT), *args], capture_output=True, text=True, env=full, timeout=30)


def test_print_renders_a_valid_plist_and_writes_nothing(tmp_path):
    r = run("print", home=tmp_path)
    assert r.returncode == 0
    d = plistlib.loads(r.stdout.encode())
    assert d["Label"] == "com.jarvis.listen" and d["RunAtLoad"] is True
    assert d["ProgramArguments"][-1] == "--listen" and d["ProgramArguments"][0].endswith(".venv/bin/python")
    assert not (tmp_path / "agents").exists()


def test_print_holds_no_secret_or_endpoint(tmp_path_factory):
    out = run("print", home=tmp_path_factory.mktemp("h")).stdout.lower()  # a plain path: the test name is not in it
    assert not any(w in out for w in ("api_key", "token", "secret", "password", "https://", "trycloudflare"))


def test_install_without_a_venv_refuses_and_writes_nothing(tmp_path, monkeypatch):
    if (SCRIPT.parent.parent / ".venv" / "bin" / "python").exists():
        pytest.skip("this checkout has a venv, so install would proceed")
    r = run("install", home=tmp_path)
    assert r.returncode != 0 and not (tmp_path / "agents").exists()


def test_install_and_uninstall_round_trip(tmp_path):
    if not (SCRIPT.parent.parent / ".venv" / "bin" / "python").exists():
        pytest.skip("needs the project venv")
    assert run("install", home=tmp_path).returncode == 0
    plist = tmp_path / "agents" / "com.jarvis.listen.plist"
    assert plistlib.loads(plist.read_bytes())["Label"] == "com.jarvis.listen"
    assert (tmp_path / ".local" / "state" / "jarvis").is_dir()
    assert run("uninstall", home=tmp_path).returncode == 0 and not plist.exists()


def _copy_into(tmp_path, dirname):
    root = tmp_path / dirname
    (root / "scripts").mkdir(parents=True)
    script = root / "scripts" / "login_agent.sh"
    shutil.copy(SCRIPT, script)
    return root, script


def test_a_path_with_xml_specials_is_escaped_in_the_plist(tmp_path):
    root, script = _copy_into(tmp_path, "a&b<c>\"d'e")
    env = {**os.environ, "HOME": str(tmp_path), "LAUNCH_AGENTS_DIR": str(tmp_path / "agents"),
           "JARVIS_LOGIN_AGENT_NO_LAUNCHCTL": "1"}  # fmt: skip
    r = subprocess.run(["bash", str(script), "print"], capture_output=True, text=True, env=env, timeout=30)
    assert r.returncode == 0, r.stderr
    d = plistlib.loads(r.stdout.encode())
    assert d["WorkingDirectory"] == str(root)
    assert d["ProgramArguments"][0] == str(root / ".venv" / "bin" / "python")
    assert d["Label"] == "com.jarvis.listen"


def test_a_path_with_a_line_break_is_refused(tmp_path):
    _, script = _copy_into(tmp_path, "a\nb")
    env = {**os.environ, "HOME": str(tmp_path), "LAUNCH_AGENTS_DIR": str(tmp_path / "agents"),
           "JARVIS_LOGIN_AGENT_NO_LAUNCHCTL": "1"}  # fmt: skip
    r = subprocess.run(["bash", str(script), "print"], capture_output=True, text=True, env=env, timeout=30)
    assert r.returncode != 0 and r.stdout == "" and "line break" in r.stderr
