"""Structural privacy regressions use constructed synthetic violations, never owner identifiers."""

import importlib.util
import re
import sys
from pathlib import Path

import pytest

SCRIPTS = Path(__file__).resolve().parents[1] / "scripts"


def load_checker():
    sys.path.insert(0, str(SCRIPTS))
    try:
        spec = importlib.util.spec_from_file_location("privacy_check", SCRIPTS / "privacy_check.py")
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
        return module
    finally:
        sys.path.pop(0)


def test_public_tree_privacy_policy():
    assert load_checker().check_tree(SCRIPTS.parent) == []


@pytest.mark.parametrize("violation", [
    "/" + "home/fictional-user/private", "--dangerously-" + "skip-permissions", "old." + "trycloudflare.com",
])
def test_privacy_check_detects_regressions_without_echoing_values(tmp_path, violation):
    (tmp_path / "fixture.txt").write_text(violation)
    problems = load_checker().check_tree(tmp_path)
    assert problems and all(violation not in p for p in problems)


def test_runtime_and_credential_file_names_are_rejected(tmp_path):
    for name in (".env", "activity.jsonl", "activity.jsonl.1", "cache.sqlite3", "cache.sqlite-wal", "clip.wav",
                 "private.key"):
        (tmp_path / name).write_text("synthetic")
    problems = load_checker().check_tree(tmp_path)
    assert len(problems) == 7


def test_no_private_values_needed_to_scan(tmp_path, monkeypatch):
    monkeypatch.setenv("HOME", str(tmp_path / "unreadable-home"))
    (tmp_path / "README.md").write_text("A generic project.")
    assert load_checker().check_tree(tmp_path) == []


def test_project_conventions_have_safe_defaults():
    from jarvis.cli import DEFAULT_SESSION_MIN, DEFAULT_WAKE
    from jarvis.custom import PRESETS

    assert DEFAULT_WAKE == "jarvis" and DEFAULT_SESSION_MIN == 0
    assert all("project" not in entry for _, pack in PRESETS.values() for entry in pack.values())
    assert not any("--dangerously-" in entry.get("run", "") for _, pack in PRESETS.values() for entry in pack.values())


def test_runtime_ignores_cover_staging_but_env_example_remains_visible(tmp_path):
    import subprocess

    (tmp_path / ".gitignore").write_text((SCRIPTS.parent / ".gitignore").read_text())
    subprocess.run(["git", "init", "-q", str(tmp_path)], check=True)
    private_paths = [".env", ".env.production", "private.key", "private.pem", "clip.wav", "events.jsonl",
                     "activity.jsonl.1", "cache.sqlite3", "cache.sqlite-wal",
                     ".runtime/" + "server", "models/weights", "state/cache", "activity.log", ".venv/bin/python"]
    for name in private_paths:
        result = subprocess.run(["git", "check-ignore", "--quiet", name], cwd=tmp_path, check=False)
        assert result.returncode == 0, name
    for name in [".env.example"]:
        result = subprocess.run(["git", "check-ignore", "--quiet", name], cwd=tmp_path, check=False)
        assert result.returncode == 1, name


@pytest.mark.parametrize("default", ['"chosen-model"', 'None', 'field(default="chosen-model")'])
def test_planner_model_must_be_explicit_for_any_family(tmp_path, default):
    config = tmp_path / "src" / "jarvis" / "config.py"
    config.parent.mkdir(parents=True)
    discovery = 'DEFAULT_ENV_FILES = (Path.home() / ".config" / "jarvis" / "model.env",)'
    config.write_text(f"{discovery}\nclass Config:\n    model: str = {default}\n")
    assert any("implicit planner model" in p for p in load_checker().check_tree(tmp_path))


def test_package_metadata_must_match_the_public_entrypoint(tmp_path):
    (tmp_path / "pyproject.toml").write_text('[project]\nname = "sample-app"\n')
    assert load_checker().check_tree(tmp_path) == ["pyproject.toml: inconsistent public package identity"]


def test_preset_help_examples_use_the_product_default_wake_word():
    from jarvis.cli import _PRESET_USAGE, DEFAULT_WAKE

    for usage in _PRESET_USAGE.values():
        examples = re.findall(r"(?<!\w)'([\w-]+(?: [\w-]+)*),", usage)  # quote opens a phrase, not an apostrophe
        assert examples
        assert all(wake == DEFAULT_WAKE for wake in examples)


def test_project_help_example_uses_the_product_default_wake_word(capsys):
    from jarvis.cli import DEFAULT_WAKE, _custom_cli

    assert _custom_cli(["add", "--help"]) == 0
    assert f'"{DEFAULT_WAKE},' in capsys.readouterr().out


def _load_secret_scan():
    spec = importlib.util.spec_from_file_location("secret_scan_under_test", SCRIPTS / "secret_scan.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_secret_scan_still_catches_key_shaped_values_but_not_package_file_names():
    scan = _load_secret_scan()
    body = "A" * 24  # synthetic; assembled at run time so this file is never itself a hit
    for text in (f'key = "sk-{body}"', f"KEY=sk-{body}", f"Authorization: Bearer sk-{body}", f"(sk-{body})"):
        assert scan.scan_text("t", text), text
    # a wheel name such as `<pkg>sk-<version>-py3-none-...` merely contains the letters `sk-`
    wheel = "https://files.example/packages/ab/cd/vosk-0.3.45-py3-none-manylinux_2_12_x86_64.manylinux2010_x86_64.whl"
    assert scan.scan_text("t", wheel) == []
    assert scan.scan_text("t", "ask-me-anything-about-the-quick-brown-fox-jumps") == []
