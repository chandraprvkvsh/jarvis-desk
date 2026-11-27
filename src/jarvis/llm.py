"""Minimal OpenAI-compatible chat client with tool calling."""

from __future__ import annotations

import time
from typing import Any

import httpx

from .config import VOICE_FALLBACK_TIMEOUT_S, VOICE_TIMEOUT_S, Config


class LLMError(RuntimeError):
    pass


class LLMClient:
    def __init__(self, cfg: Config, client: httpx.Client | None = None):
        self.cfg = cfg
        self._http = client or httpx.Client(timeout=httpx.Timeout(cfg.timeout_s, connect=5.0))

    def _headers(self) -> dict[str, str]:
        headers = {"Content-Type": "application/json"}
        if self.cfg.api_key:
            headers["Authorization"] = f"Bearer {self.cfg.api_key}"
        return headers

    def chat(
        self, messages: list[dict[str, Any]], tools: list[dict[str, Any]] | None = None, max_tokens: int | None = None
    ) -> dict[str, Any]:
        """Return the assistant message dict (may contain `tool_calls`)."""
        body: dict[str, Any] = {
            "model": self.cfg.model,
            "messages": messages,
            "temperature": 0.2,
            "max_tokens": max_tokens or self.cfg.max_tokens,
        }
        if tools:
            body["tools"] = tools
            body["tool_choice"] = "auto"
        if self.cfg.reasoning_effort:
            body["reasoning_effort"] = self.cfg.reasoning_effort
        try:
            r = self._http.post(f"{self.cfg.base_url}/chat/completions", json=body, headers=self._headers())
        except httpx.HTTPError as e:
            raise LLMError(f"endpoint unreachable: {type(e).__name__}") from e  # message omits URL/key
        if r.status_code != 200:
            raise LLMError(f"endpoint returned HTTP {r.status_code}")
        try:
            msg = r.json()["choices"][0]["message"]
        except (KeyError, IndexError, ValueError, TypeError, AttributeError) as e:
            raise LLMError("malformed completion response") from e
        if not isinstance(msg, dict):
            raise LLMError("malformed completion response")
        return msg

    def warm_up(self, system: str | None = None, tools: list[dict[str, Any]] | None = None) -> bool:
        """Prime the server (model load AND prompt cache) with the same system prompt and tools real requests use,
        so the first real command hits a warm prefix cache. Returns whether the endpoint answered."""
        msgs: list[dict[str, Any]] = ([{"role": "system", "content": system}] if system else []) + [
            {"role": "user", "content": "ok"}
        ]
        try:
            self.chat(msgs, tools, max_tokens=1)
        except LLMError:
            return False
        return True

    def for_voice(self, timeout_s: float = VOICE_TIMEOUT_S) -> None:
        """Hands-free: wait at most `timeout_s` for an answer, because the listener is deaf while it waits."""
        try:
            self._http.timeout = httpx.Timeout(timeout_s, connect=5.0)
        except AttributeError:  # a stand-in client without timeouts
            pass

    def list_models(self) -> list[str]:
        try:
            r = self._http.get(f"{self.cfg.base_url}/models", headers=self._headers())
            r.raise_for_status()
            return [m["id"] for m in r.json().get("data", [])]
        except (httpx.HTTPError, KeyError, ValueError, TypeError, AttributeError) as e:
            raise LLMError(f"cannot list models: {type(e).__name__}") from e


class FallbackLLM:
    """Try the primary endpoint; on failure use the secondary, and skip the primary for `cooldown_s`."""

    def __init__(self, primary: LLMClient, secondary: LLMClient, cooldown_s: float = 60.0, clock=time.monotonic):
        self.primary, self.secondary = primary, secondary
        self.cooldown_s = cooldown_s
        self._clock = clock
        self._down_until = 0.0
        self.last_used = "primary"
        self.last_error = ""

    def chat(
        self, messages: list[dict[str, Any]], tools: list[dict[str, Any]] | None = None, max_tokens: int | None = None
    ) -> dict[str, Any]:
        if self._clock() >= self._down_until:
            try:
                msg = self.primary.chat(messages, tools, max_tokens)
                self.last_used = "primary"
                return msg
            except LLMError as e:
                self._down_until = self._clock() + self.cooldown_s
                self.last_error = str(e)  # shown to the user: a wrong key must not hide behind the fallback model
        self.last_used = "fallback"
        return self.secondary.chat(messages, tools, max_tokens)

    def warm_up(self, system: str | None = None, tools: list[dict[str, Any]] | None = None) -> bool:
        """Warm the primary. If it is unreachable, preload the fallback instead, so the first command does not pay
        a cold model load."""
        if self._clock() >= self._down_until:
            if self.primary.warm_up(system, tools):
                return True
            self._down_until = self._clock() + self.cooldown_s
        return self.secondary.warm_up(system, tools)

    def for_voice(self) -> None:
        """Hands-free limits for both: the fallback model may need longer for its first load, but not minutes."""
        self.primary.for_voice(VOICE_TIMEOUT_S)
        self.secondary.for_voice(VOICE_FALLBACK_TIMEOUT_S)

    def list_models(self) -> list[str]:
        return self.primary.list_models()
