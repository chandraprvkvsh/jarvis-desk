import os

import pytest

from jarvis import cli
from jarvis.config import ConfigError, load_config
from jarvis.endpoint import normalize_base_url, set_endpoint, update_env_file


@pytest.mark.parametrize(
    "raw,expected",
    [
        ("https://api.example.com", "https://api.example.com/v1"),
        ("api.example.com", "https://api.example.com/v1"),
        ("https://api.example.com/", "https://api.example.com/v1"),
        ("'https://api.example.com/v1/'", "https://api.example.com/v1"),
        ("http://127.0.0.1:8080", "http://127.0.0.1:8080/v1"),
    ],
)
def test_normalize(raw, expected):
    assert normalize_base_url(raw) == expected


@pytest.mark.parametrize("bad", ["http://evil.example", "http://localhost.evil.com", "https://u:p@x.example", "ftp://x"])
def test_normalize_refuses_hosts_the_key_must_not_go_to(bad):
    with pytest.raises(ConfigError):
        normalize_base_url(bad)


def test_update_env_file_keeps_other_lines_and_is_owner_only(tmp_path):
    f = tmp_path / "d" / "model.env"
    f.parent.mkdir()
    f.write_text("# my notes\nJARVIS_LLM_API_KEY=abc\nJARVIS_LLM_BASE_URL='https://old/v1'\nJARVIS_FALLBACK_MODEL=x\n")
    update_env_file(f, {"JARVIS_LLM_BASE_URL": "'https://new/v1'"})
    text = f.read_text()
    assert "# my notes" in text and "JARVIS_LLM_API_KEY=abc" in text and "JARVIS_FALLBACK_MODEL=x" in text
    assert "https://new/v1" in text and "https://old/v1" not in text
    assert (f.stat().st_mode & 0o777) == 0o600
    assert [p.name for p in f.parent.iterdir()] == ["model.env"]  # no temp file left behind


def test_update_env_file_creates_and_appends(tmp_path):
    f = tmp_path / "new" / "model.env"
    update_env_file(f, {"JARVIS_LLM_BASE_URL": "'https://a/v1'"})
    assert f.read_text() == "JARVIS_LLM_BASE_URL='https://a/v1'\n" and (f.parent.stat().st_mode & 0o077) == 0
    update_env_file(f, {"OTHER": "1"})
    assert f.read_text().splitlines() == ["JARVIS_LLM_BASE_URL='https://a/v1'", "OTHER=1"]


def test_symlink_target_is_not_followed(tmp_path):
    victim = tmp_path / "victim.txt"
    victim.write_text("keep")
    link = tmp_path / "model.env"
    link.symlink_to(victim)
    with pytest.raises(ConfigError, match="symlink"):
        update_env_file(link, {"A": "1"})
    assert victim.read_text() == "keep" and link.is_symlink()  # refused: nothing replaced, nothing dropped


def test_set_endpoint_checks_with_the_existing_key_then_saves(fake_llm, tmp_path):
    target = tmp_path / "model.env"
    msg = set_endpoint(fake_llm.url, path=target, 
        env={"JARVIS_MODEL": "test-model", "JARVIS_LLM_API_KEY": "the-secret-key"},
    )
    assert "test-model" in msg and "the-secret-key" not in msg
    assert fake_llm.headers[0]["Authorization"] == "Bearer the-secret-key"  # tested with the key the user already has
    assert f"JARVIS_LLM_BASE_URL='{fake_llm.url}'" in target.read_text()
    assert "the-secret-key" not in target.read_text()  # the key is not copied around


def test_set_endpoint_does_not_save_an_endpoint_that_fails_the_check(fake_llm, tmp_path):
    fake_llm.status = 401
    target = tmp_path / "model.env"
    with pytest.raises(ConfigError, match="not saved"):
        set_endpoint(fake_llm.url, path=target, env={"JARVIS_MODEL": "test-model", "JARVIS_LLM_API_KEY": "k"})
    assert not target.exists()
    set_endpoint(fake_llm.url, path=target, check=False, 
        env={"JARVIS_MODEL": "test-model", "JARVIS_LLM_API_KEY": "k"},
    )
    assert target.exists()


def test_set_endpoint_without_any_key_explains_itself(tmp_path, monkeypatch):
    monkeypatch.setattr("jarvis.config.DEFAULT_ENV_FILES", (tmp_path / "none1", tmp_path / "none2"))
    with pytest.raises(ConfigError, match="JARVIS_LLM_BASE_URL"):
        set_endpoint("https://a.example", path=tmp_path / "m.env", env={})


def test_cli_set_endpoint_and_doctor_hint(fake_llm, tmp_path, monkeypatch, capsys):
    monkeypatch.setattr("jarvis.endpoint.TARGET", tmp_path / "model.env")
    monkeypatch.setenv("JARVIS_LLM_API_KEY", "k")
    monkeypatch.setenv("JARVIS_MODEL", "test-model")
    assert cli.main(["set-endpoint", fake_llm.url, "--yes"]) == 0
    assert "endpoint set to 127.0.0.1" in capsys.readouterr().out
    assert cli.main(["set-endpoint"]) == 2
    monkeypatch.setenv("JARVIS_LLM_BASE_URL", "http://127.0.0.1:9/v1")
    assert cli.doctor() == 1
    assert "jarvis set-endpoint" in capsys.readouterr().out
    _ = (os, load_config)


def test_parent_symlink_is_refused(tmp_path):
    real = tmp_path / "real"
    real.mkdir()
    link = tmp_path / "linked"
    link.symlink_to(real, target_is_directory=True)
    with pytest.raises(ConfigError, match="symlink"):
        update_env_file(link / "model.env", {"JARVIS_MODEL": "chosen-model"})
    assert list(real.iterdir()) == []


@pytest.mark.parametrize("updates", [{"JARVIS_MODEL": "one\nOTHER=two"}, {"BAD\nKEY": "value"}])
def test_settings_writer_refuses_injected_lines(tmp_path, updates):
    path = tmp_path / "model.env"
    with pytest.raises(ConfigError, match="single-line"):
        update_env_file(path, updates)
    assert not path.exists()
