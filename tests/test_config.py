from pathlib import Path

import httpx
import pytest

from jarvis.config import ConfigError, check_base_url, load_config, load_fallback, parse_env_file
from jarvis.llm import LLMClient


def primary(**overrides):
    return {"JARVIS_LLM_BASE_URL": "https://api.example.com/v1", "JARVIS_LLM_API_KEY": "test-key",
            "JARVIS_MODEL": "chosen-model", **overrides}


def test_parse_env_file_is_literal(tmp_path):
    p = tmp_path / "model.env"
    p.write_text(
        "# comment\nexport JARVIS_MODEL='chosen-model'\nJARVIS_LLM_API_KEY=example # comment\nBAD=$(touch x)\n"
    )
    assert parse_env_file(p) == {"JARVIS_MODEL": "chosen-model", "JARVIS_LLM_API_KEY": "example", "BAD": "$(touch x)"}
    assert not (tmp_path / "x").exists()
    assert parse_env_file(tmp_path / "missing") == {}


def test_environment_beats_files_per_value(tmp_path):
    p = tmp_path / "model.env"
    p.write_text("JARVIS_MODEL=file-model\nJARVIS_LLM_API_KEY=file-key\nJARVIS_LLM_BASE_URL=https://file.example/v1\n")
    cfg = load_config({"JARVIS_MODEL": "env-model"}, (p,))
    assert cfg.model == "env-model" and cfg.api_key == "file-key"
    assert cfg.reasoning_effort is None


@pytest.mark.parametrize("missing", ["JARVIS_MODEL", "JARVIS_LLM_BASE_URL", "JARVIS_LLM_API_KEY"])
def test_remote_configuration_is_explicit(missing):
    env = primary()
    env.pop(missing)
    with pytest.raises(ConfigError):
        load_config(env, ())


@pytest.mark.parametrize("url", ["http://127.0.0.1:11434/v1", "http://localhost:8080/v1", "http://[::1]:8080/v1"])
def test_local_provider_without_auth(url):
    cfg = load_config({"JARVIS_LLM_BASE_URL": url, "JARVIS_MODEL": "local-choice"}, ())
    seen = []

    def reply(request):
        seen.append(request)
        return httpx.Response(200, json={"choices": [{"message": {"role": "assistant", "content": "ok"}}]})

    LLMClient(cfg, httpx.Client(transport=httpx.MockTransport(reply))).chat([])
    assert "authorization" not in seen[0].headers
    assert cfg.reasoning_effort is None


def test_actual_loopback_request_omits_authorization(fake_llm):
    cfg = load_config({"JARVIS_LLM_BASE_URL": fake_llm.url, "JARVIS_MODEL": "local-choice"}, ())
    LLMClient(cfg).chat([])
    assert "Authorization" not in fake_llm.headers[0]
    assert fake_llm.requests[0]["model"] == "local-choice"
    assert "reasoning_effort" not in fake_llm.requests[0]


@pytest.mark.parametrize("url", ["http://remote.example/v1", "http://localhost.evil.example/v1",
                                 "https://user:pass@api.example/v1", "https://api.example/v1?key=value",
                                 "https://api.example/v1#fragment", "https://api.example/\npath", "https://[bad"])
def test_unsafe_base_urls_rejected(url):
    with pytest.raises(ConfigError):
        check_base_url(url)


def test_key_is_not_in_repr():
    assert "test-key" not in repr(load_config(primary(), ()))


def test_reasoning_effort_opt_in():
    assert load_config(primary(JARVIS_REASONING_EFFORT="low"), ()).reasoning_effort == "low"
    assert load_config(primary(JARVIS_REASONING_EFFORT="off"), ()).reasoning_effort is None


def test_fallback_requires_explicit_model_and_provider():
    assert load_fallback({}, ()) is None
    with pytest.raises(ConfigError):
        load_fallback({"JARVIS_FALLBACK_BASE_URL": "http://localhost:11434/v1"}, ())
    with pytest.raises(ConfigError):
        load_fallback({"JARVIS_FALLBACK_MODEL": "chosen-fallback"}, ())
    cfg = load_fallback({"JARVIS_FALLBACK_BASE_URL": "http://localhost:11434/v1",
                         "JARVIS_FALLBACK_MODEL": "chosen-fallback"}, ())
    assert cfg.model == "chosen-fallback" and cfg.api_key == "" and cfg.timeout_s == 120


def test_symlink_config_not_read(tmp_path):
    target = tmp_path / "other-config"
    target.write_text("JARVIS_MODEL=not-yours\n")
    link = tmp_path / "model.env"
    link.symlink_to(target)
    assert parse_env_file(link) == {}


def test_only_jarvis_file_is_discovered():
    # Inspect the declared path, not the test fixture's patched path.
    text = (Path(__file__).parents[1] / "src/jarvis/config.py").read_text()
    assert 'Path.home() / ".config" / "jarvis" / "model.env"' in text
    assert len([line for line in text.splitlines() if line.startswith("DEFAULT_ENV_FILES =")]) == 1


def test_symlinked_model_env_is_ignored_and_the_error_says_so(tmp_path):
    real = tmp_path / "real.env"
    real.write_text("JARVIS_MODEL=m\nJARVIS_LLM_API_KEY=k\nJARVIS_LLM_BASE_URL=https://api.example.com/v1\n")
    link = tmp_path / "model.env"
    link.symlink_to(real)
    with pytest.raises(ConfigError, match=r"ignored symlinked config file: model\.env"):
        load_config({}, (link,))
    with pytest.raises(ConfigError) as plain:  # a missing regular file gets no symlink hint
        load_config({}, (tmp_path / "absent.env",))
    assert "symlink" not in str(plain.value)
