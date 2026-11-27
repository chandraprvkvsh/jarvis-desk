"""Explicit OpenAI-compatible provider configuration, isolated to Jarvis."""

from __future__ import annotations

import ipaddress
import os
import re
from dataclasses import dataclass, field
from pathlib import Path
from urllib.parse import urlparse

DEFAULT_ENV_FILES = (Path.home() / ".config" / "jarvis" / "model.env",)
_LINE = re.compile(r"^\s*(?:export\s+)?([A-Z][A-Z0-9_]*)\s*=\s*(.*?)\s*$")
DEFAULT_WAKE = "jarvis"  # the word our fixed prompts tell you to say (handsfree.with_wake rewrites it for another one)
VOICE_TIMEOUT_S = 25.0
VOICE_FALLBACK_TIMEOUT_S = 40.0
VOICE_BUDGET_S = 45.0


class ConfigError(RuntimeError):
    pass


@dataclass(frozen=True)
class Config:
    base_url: str
    api_key: str = field(repr=False)
    model: str
    reasoning_effort: str | None = None
    timeout_s: float = 60.0
    max_steps: int = 5
    max_tokens: int = 600


def parse_env_file(path: Path) -> dict[str, str]:
    """Read literal KEY=value data; never execute or interpolate shell syntax."""
    values: dict[str, str] = {}
    try:
        if path.is_symlink():
            return values
        text = path.read_text(encoding="utf-8")
    except (OSError, ValueError):
        return values
    for raw in text.splitlines():
        m = _LINE.match(raw)
        if not m or raw.lstrip().startswith("#"):
            continue
        val = m.group(2)
        if len(val) >= 2 and val[0] == val[-1] and val[0] in "'\"":
            val = val[1:-1]
        else:
            val = re.split(r"\s+#", val, maxsplit=1)[0].strip()
        values[m.group(1)] = val
    return values


def is_loopback(host: str) -> bool:
    if host == "localhost":
        return True
    try:
        return ipaddress.ip_address(host).is_loopback
    except ValueError:
        return False


def check_base_url(base: str) -> None:
    """Credentials may travel only over HTTPS, or HTTP to a literal loopback host."""
    if re.search(r"[\s\x00-\x1f\x7f'\"\\]", base):
        raise ConfigError("Base URL contains unsafe characters.")
    try:
        u = urlparse(base)
        _ = u.port
    except ValueError as e:
        raise ConfigError("Base URL is not a valid URL.") from e
    if u.username is not None or u.password is not None or not u.hostname:
        raise ConfigError("Base URL must not contain credentials and must have a host.")
    if u.query or u.fragment:
        raise ConfigError("Base URL must not contain a query or fragment.")
    if not u.hostname.isascii() or "xn--" in u.hostname:
        raise ConfigError("Internationalised host names are refused.")
    if u.scheme == "https":
        return
    if u.scheme == "http" and is_loopback(u.hostname):
        return
    raise ConfigError("Base URL must be https (or http on loopback): the API key is sent to it.")


def ignored_config_symlinks(files: tuple[Path, ...] | None = None) -> list[str]:
    """Names of config files that exist as symlinks: they are never read, so settings in them are silently absent."""
    return [p.name for p in (files if files is not None else DEFAULT_ENV_FILES) if p.is_symlink()]


def _load(env: dict[str, str] | None, files: tuple[Path, ...] | None, *, fallback: bool) -> Config | None:
    env = dict(os.environ) if env is None else env
    layers = [env] + [parse_env_file(f) for f in (files if files is not None else DEFAULT_ENV_FILES)]

    def pick(name: str) -> str:
        return next((layer[name].strip() for layer in layers if layer.get(name, "").strip()), "")

    prefix = "JARVIS_FALLBACK_" if fallback else "JARVIS_LLM_"
    base = pick(prefix + "BASE_URL")
    model = pick("JARVIS_FALLBACK_MODEL" if fallback else "JARVIS_MODEL")
    key = pick(prefix + "API_KEY")
    if fallback and not (base or model or key):
        return None
    if not base or not model:
        ignored = ignored_config_symlinks(files)
        hint = f" (ignored symlinked config file: {', '.join(ignored)}; use a regular file)" if ignored else ""
        raise ConfigError(
            f"Set {prefix}BASE_URL and {'JARVIS_FALLBACK_MODEL' if fallback else 'JARVIS_MODEL'}.{hint}"
        )
    check_base_url(base)
    # Local servers may omit auth. Remote endpoints always require an explicit credential.
    if not key and not is_loopback(urlparse(base).hostname or ""):
        raise ConfigError(f"Set {prefix}API_KEY for a remote endpoint.")
    if re.search(r"[\x00-\x1f\x7f]", key + model):
        raise ConfigError("Model and API key must not contain control characters.")
    effort = pick("JARVIS_REASONING_EFFORT")
    return Config(
        base_url=base.rstrip("/"), api_key=key, model=model,
        reasoning_effort=None if effort in ("", "off") else effort,
        timeout_s=120.0 if fallback else 60.0,
    )


def load_config(env: dict[str, str] | None = None, files: tuple[Path, ...] | None = None) -> Config:
    """Environment takes precedence per value; only Jarvis' own config file is discovered."""
    cfg = _load(env, files, fallback=False)
    if cfg is None:
        raise ConfigError("Primary configuration is required.")
    return cfg


def load_fallback(env: dict[str, str] | None = None, files: tuple[Path, ...] | None = None) -> Config | None:
    """No implicit provider or model: a partial fallback configuration is an error."""
    return _load(env, files, fallback=True)
