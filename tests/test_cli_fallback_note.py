"""Typed, --wav and --ptt runs say when the fallback model answered (the hands-free loop already does).

The --ptt loop is covered by test_ptt_run_discloses_the_fallback."""

import contextlib
import types

import httpx

from jarvis import cli
from jarvis.agent import Agent
from jarvis.config import Config
from jarvis.llm import FallbackLLM, LLMClient
from jarvis.tools import Toolbox

PRIMARY_URL = "https://primary.example.com/v1"
FALLBACK_URL = "https://fallback.example.com/v1"
SECRET = "sk-secret-value-123"
UTTERANCE = "please arrange something unusual"  # no router match: the model answers


def _client(url, status, seen):
    def handler(request):
        seen.append(request.url.host)
        if status != 200:
            return httpx.Response(status, json={"error": "nope"})
        return httpx.Response(200, json={"choices": [{"message": {"role": "assistant", "content": "fallback reply"}}]})

    cfg = Config(model="m", base_url=url, api_key=SECRET)
    return LLMClient(cfg, httpx.Client(transport=httpx.MockTransport(handler)))


def _agent(primary_status, runner):
    seen: list[str] = []
    llm = FallbackLLM(_client(PRIMARY_URL, primary_status, seen), _client(FALLBACK_URL, 200, seen))
    return Agent(llm, Toolbox(runner, dry_run=True)), seen


def test_run_discloses_the_fallback_on_stderr(runner, capsys):
    agent, seen = _agent(503, runner)
    assert cli._run(agent, UTTERANCE)
    out, err = capsys.readouterr()
    assert "fallback reply" in out
    assert "fallback model answered; primary: endpoint returned HTTP 503" in err
    assert seen == ["primary.example.com", "fallback.example.com"]
    assert "local" not in err.lower()  # an HTTPS fallback is not "local"
    assert SECRET not in out + err and "example.com" not in err and "http" not in err.replace("HTTP", "")


def test_run_is_silent_when_the_primary_answers(runner, capsys):
    agent, _ = _agent(200, runner)
    assert cli._run(agent, UTTERANCE)
    assert "fallback" not in capsys.readouterr().err


def test_a_stale_fallback_note_is_not_repeated_for_a_router_only_command(runner, capsys):
    agent, _ = _agent(503, runner)
    cli._run(agent, UTTERANCE)
    capsys.readouterr()
    cli._run(agent, "help")  # answered by the router, the model is not asked
    assert "fallback model answered" not in capsys.readouterr().err


def test_wav_run_discloses_the_fallback(runner, capsys, monkeypatch):
    seen: list[str] = []
    clients = {PRIMARY_URL: _client(PRIMARY_URL, 503, seen), FALLBACK_URL: _client(FALLBACK_URL, 200, seen)}
    monkeypatch.setattr(cli, "load_config", lambda: Config(model="m", base_url=PRIMARY_URL, api_key=SECRET))
    monkeypatch.setattr(cli, "load_fallback", lambda: Config(model="m", base_url=FALLBACK_URL, api_key=SECRET))
    monkeypatch.setattr(cli, "LLMClient", lambda cfg: clients[cfg.base_url])

    class Stt:
        def transcribe_file(self, path):
            return UTTERANCE

    assert cli.main(["--dry-run", "--wav", "x.wav"], stt=Stt()) == 0
    err = capsys.readouterr().err
    assert "fallback model answered; primary: endpoint returned HTTP 503" in err
    assert "local" not in err.lower() and SECRET not in err


def test_ptt_run_discloses_the_fallback(runner, capsys, monkeypatch):
    agent, _ = _agent(503, runner)
    answers = iter(["", "", "q"])  # Enter to talk, Enter to stop, then quit
    monkeypatch.setattr("builtins.input", lambda prompt="": next(answers))
    monkeypatch.setattr(cli, "has_speech", lambda samples: True)

    class Rec:
        def record(self, stop):
            return [0.1]

    class Stt:
        def transcribe_samples(self, samples):
            return UTTERANCE

    assert cli._push_to_talk(agent, Stt(), Rec()) == 0
    out, err = capsys.readouterr()
    assert "fallback reply" in out
    assert "fallback model answered; primary: endpoint returned HTTP 503" in err
    assert SECRET not in out + err


def test_typed_prompts_name_the_configured_wake_word(runner, capsys):
    agent = Agent(None, Toolbox(runner, dry_run=True))
    agent.handle = lambda text: types.SimpleNamespace(
        text="Say 'jarvis, confirm 3' to allow it.", ok=True, calls=[])
    cli._run(agent, "click ok")
    assert "jarvis, confirm 3" in capsys.readouterr().out
    agent.toolbox.wake = "mac"
    cli._run(agent, "click ok")
    assert "'mac, confirm 3'" in capsys.readouterr().out


def test_partial_fallback_config_leaves_the_primary_active(runner, capsys, monkeypatch):
    from jarvis.config import ConfigError

    def broken():
        raise ConfigError("Set JARVIS_FALLBACK_BASE_URL and JARVIS_FALLBACK_MODEL.")

    monkeypatch.setattr(cli, "load_config", lambda: Config(model="m", base_url=PRIMARY_URL, api_key=SECRET))
    monkeypatch.setattr(cli, "load_fallback", broken)
    seen = {}
    monkeypatch.setattr(cli, "Agent", lambda llm, tb, confirm=None: seen.setdefault("llm", llm) and None)
    with contextlib.suppress(Exception):  # the stubbed Agent is not runnable; only the llm choice matters here
        cli.main(["--dry-run", "help"])
    err = capsys.readouterr().err
    assert "fallback disabled" in err and "primary unaffected" in err and "model disabled" not in err
    assert type(seen["llm"]) is LLMClient


def test_library_defaults_use_the_product_wake_word():
    import inspect

    from jarvis.handsfree import HandsFree
    from jarvis.tools import DEFAULT_WAKE
    from jarvis.vocab import command_vocabulary

    assert DEFAULT_WAKE == "jarvis"
    assert inspect.signature(HandsFree).parameters["wake"].default == DEFAULT_WAKE
    assert inspect.signature(command_vocabulary).parameters["wake"].default == DEFAULT_WAKE
