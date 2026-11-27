"""Update the model endpoint without hand-editing a secrets file. Only Jarvis configuration is changed."""

from __future__ import annotations

import os
import re
import tempfile
from collections.abc import Callable
from pathlib import Path
from urllib.parse import urlparse

import httpx

from .config import DEFAULT_ENV_FILES, Config, ConfigError, check_base_url, load_config
from .llm import LLMClient, LLMError

TARGET = DEFAULT_ENV_FILES[0]
_LINE = re.compile(r"^\s*(?:export\s+)?([A-Z][A-Z0-9_]*)\s*=")


def normalize_base_url(url: str) -> str:
    """"api.example.com" -> "https://api.example.com/v1". Validated like any base URL: the key is sent to it."""
    url = url.strip().strip("'\"")
    if re.search(r"[\s\x00-\x1f\x7f'\"\\]", url):  # a newline here would add a second setting to the env file
        raise ConfigError("The URL contains spaces, quotes or control characters.")
    if "://" not in url:
        url = "https://" + url
    try:
        u = urlparse(url)
    except ValueError as e:
        raise ConfigError("That is not a valid URL.") from e
    if u.path in ("", "/"):
        url = url.rstrip("/") + "/v1"
    url = url.rstrip("/")
    check_base_url(url)
    host = urlparse(url).hostname or ""
    if not host.isascii() or "xn--" in host:  # look-alike (IDN / punycode) hosts: the key would go to the wrong place
        raise ConfigError("Internationalised host names are refused: they can imitate another site.")
    return url


def update_env_file(path: Path, updates: dict[str, str]) -> None:
    """Replace or append KEY=value lines, keeping every other line. Atomic, owner-only (0600), never follows a link."""
    if any(parent.is_symlink() for parent in (path, *path.parents)):
        raise ConfigError(f"{path} is a symlink; refusing to replace it (it would drop your key and settings).")
    if any(not re.fullmatch(r"[A-Z][A-Z0-9_]*", k) or re.search(r"[\r\n\x00]", v)
           for k, v in updates.items()):
        raise ConfigError("Settings must be literal single-line KEY=value assignments.")
    lines = path.read_text(encoding="utf-8").splitlines() if path.exists() else []
    done: set[str] = set()
    out = []
    for line in lines:
        m = _LINE.match(line)
        if m and m.group(1) in updates:
            out.append(f"{m.group(1)}={updates[m.group(1)]}")
            done.add(m.group(1))
        else:
            out.append(line)
    out += [f"{k}={v}" for k, v in updates.items() if k not in done]
    path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    fd, tmp = tempfile.mkstemp(dir=path.parent, prefix=".model.env.")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            f.write("\n".join(out) + "\n")
        os.chmod(tmp, 0o600)
        os.replace(tmp, path)
    finally:
        if os.path.exists(tmp):
            os.unlink(tmp)


def set_endpoint(
    url: str,
    path: Path | None = None,
    check: bool = True,
    env: dict[str, str] | None = None,
    confirm: Callable[[str], bool] | None = None,
) -> str:
    """Save a new base URL, keeping the existing API key wherever it lives. Tests it with that key first. Returns a
    one-line summary; the key is never returned or printed."""
    base = normalize_base_url(url)
    current = load_config(env={**(env if env is not None else os.environ), "JARVIS_LLM_BASE_URL": base})
    models: list[str] = []
    host = urlparse(base).hostname
    if check and confirm is not None:
        try:
            known = urlparse(load_config(env=env if env is not None else os.environ).base_url).hostname
        except ConfigError:
            known = None
        if host != known and not confirm(f"Send your API key to {host} to test it?"):  # a phished URL gets the key
            raise ConfigError("not saved: cancelled before the key was sent.")
    if check:
        try:
            models = LLMClient(Config(base_url=base, api_key=current.api_key, model=current.model)).list_models()
        except (LLMError, httpx.InvalidURL) as e:
            raise ConfigError(f"not saved: {e}. Use --force to save anyway.") from e
    update_env_file(path or TARGET, {"JARVIS_LLM_BASE_URL": f"'{base}'"})
    return f"endpoint set to {host} (key unchanged)" + (f"; models: {', '.join(models)}" if models else "")
