# ruff: noqa: E501
"""Failure injection: a model server that misbehaves in every way a real one can. Nothing may crash or hang."""

import json
import random
import socket
import threading
import time
from http.server import BaseHTTPRequestHandler, HTTPServer

import pytest

from jarvis.agent import Agent
from jarvis.config import Config
from jarvis.llm import FallbackLLM, LLMClient
from jarvis.tools import Toolbox

GOOD_TEXT = {"choices": [{"message": {"role": "assistant", "content": "ok"}}]}
GOOD_CALL = {"choices": [{"message": {"role": "assistant", "content": None, "tool_calls": [
    {"id": "c1", "type": "function", "function": {"name": "open_app", "arguments": '{"name": "Notes"}'}}]}}]}  # fmt: skip
BEHAVIOURS = [
    "text", "call", "call", "http500", "http429", "http401", "garbage", "empty_choices", "list_body", "null_message",
    "huge_reply", "escape_reply", "drop", "slow", "bad_tool_args", "wrong_tool", "many_calls",
]  # fmt: skip


class Chaos(BaseHTTPRequestHandler):
    rng = random.Random(99)

    def log_message(self, *a):
        pass

    def _send(self, code, body, raw=False):
        data = body if raw else json.dumps(body).encode()
        self.send_response(code)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def do_GET(self):
        self._send(200, {"data": [{"id": "m"}]})

    def do_POST(self):
        self.rfile.read(int(self.headers.get("Content-Length", 0)))
        b = self.rng.choice(BEHAVIOURS)
        if b == "text":
            self._send(200, GOOD_TEXT)
        elif b == "call":
            self._send(200, GOOD_CALL)
        elif b.startswith("http"):
            self._send(int(b[4:]), {"error": "chaos"})
        elif b == "garbage":
            self._send(200, b"<html>not json</html>", raw=True)
        elif b == "empty_choices":
            self._send(200, {"choices": []})
        elif b == "list_body":
            self._send(200, ["a", "b"])
        elif b == "null_message":
            self._send(200, {"choices": [{"message": None}]})
        elif b == "huge_reply":
            self._send(200, {"choices": [{"message": {"role": "assistant", "content": "x" * 200_000}}]})
        elif b == "escape_reply":
            self._send(200, {"choices": [{"message": {"role": "assistant", "content": "\x1b]52;c;ZXZpbA==\x07 hi"}}]})
        elif b == "drop":
            self.connection.shutdown(socket.SHUT_RDWR)
        elif b == "slow":
            time.sleep(0.6)
            self._send(200, GOOD_TEXT)
        elif b == "bad_tool_args":
            m = json.loads(json.dumps(GOOD_CALL))
            m["choices"][0]["message"]["tool_calls"][0]["function"]["arguments"] = "{not json"
            self._send(200, m)
        elif b == "wrong_tool":
            m = json.loads(json.dumps(GOOD_CALL))
            m["choices"][0]["message"]["tool_calls"][0]["function"]["name"] = "rm_rf"
            self._send(200, m)
        else:  # many_calls
            m = json.loads(json.dumps(GOOD_CALL))
            m["choices"][0]["message"]["tool_calls"] *= 50
            self._send(200, m)


@pytest.fixture
def chaos_server():
    srv = HTTPServer(("127.0.0.1", 0), Chaos)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    yield f"http://127.0.0.1:{srv.server_port}/v1"
    srv.shutdown()


def test_a_misbehaving_model_never_crashes_the_agent(chaos_server, fake_llm, runner):
    primary = LLMClient(Config(model="test-model", base_url=chaos_server, api_key="k", timeout_s=0.3))
    secondary = LLMClient(Config(model="test-model", base_url=fake_llm.url, api_key="k"))
    fake_llm.replies = [{"role": "assistant", "content": "local answer"}] * 400
    clock = [0.0]
    llm = FallbackLLM(primary, secondary, cooldown_s=0.0, clock=lambda: clock[0])  # retry the primary every time
    agent = Agent(llm, Toolbox(runner, dry_run=False, frontmost=lambda: "com.apple.TextEdit"))
    utterances = [f"please arrange something unusual number {i}" for i in range(120)]  # none matches the router
    start = time.time()
    for u in utterances:
        clock[0] += 1
        res = agent.handle(u)  # must never raise
        assert isinstance(res.text, str) and len(res.text) <= 300 and "\x1b" not in res.text
    assert time.time() - start < 90, "the agent hung on a slow or dropped connection"
    assert all(c[0] == "open" for c in runner.calls)  # the only thing ever run is the allowed tool, never "rm_rf"
    assert len(runner.calls) <= len(utterances) * 8  # tool calls per step are capped even when the model asks for 50


def test_a_dead_primary_with_no_fallback_reports_instead_of_raising(chaos_server, runner):
    only = LLMClient(Config(model="test-model", base_url=chaos_server, api_key="k", timeout_s=0.3))
    agent = Agent(only, Toolbox(runner))
    outcomes = [agent.handle(f"arrange something unusual {i}") for i in range(60)]
    assert all(isinstance(o.text, str) for o in outcomes)
    assert any(not o.ok for o in outcomes)  # failures were reported as failures, not hidden


def test_the_unreachable_endpoint_is_a_clean_failure(runner):
    dead = LLMClient(Config(model="test-model", base_url="http://127.0.0.1:9/v1", api_key="k", timeout_s=0.5))
    res = Agent(dead, Toolbox(runner)).handle("arrange something unusual")
    assert not res.ok and "127.0.0.1" not in res.text  # and the URL is not echoed back
