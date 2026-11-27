"""One way to run an external program: a fixed argv list, no shell, bounded time, text out."""

from __future__ import annotations

import os
import subprocess
from collections.abc import Callable

TIMEOUT_S = 5.0

# run(argv, input=None) -> CompletedProcess; tests pass a fake with the same call shape.
Run = Callable[..., "subprocess.CompletedProcess[str]"]


def child_env(argv: list[str], environ: dict[str, str] | None = None) -> dict[str, str] | None:
    """xdotool converts text with the process locale: in a non-UTF-8 locale (C, POSIX, unset) it silently drops
    characters like 'e-acute'. Give it a UTF-8 locale then; None keeps the environment as it is."""
    env = dict(os.environ if environ is None else environ)
    if os.path.basename(argv[0]) != "xdotool":
        return None
    current = env.get("LC_ALL") or env.get("LC_CTYPE") or env.get("LANG") or ""
    if "utf-8" in current.lower() or "utf8" in current.lower():
        return None
    return {**env, "LC_ALL": "C.UTF-8"}


def default_run(argv: list[str], input: str | None = None,  # noqa: A002
                timeout: float = TIMEOUT_S) -> subprocess.CompletedProcess[str]:
    """Never raises for a missing program or a timeout: those become a non-zero result (failure for callers)."""
    try:
        return subprocess.run(argv, capture_output=True, text=True, input=input, timeout=timeout, check=False,
                              env=child_env(argv),
                              stdin=None if input is not None else subprocess.DEVNULL)
    except FileNotFoundError:
        return subprocess.CompletedProcess(argv, 127, "", f"{argv[0]}: not installed")
    except (OSError, subprocess.TimeoutExpired) as e:
        return subprocess.CompletedProcess(argv, 124, "", f"{argv[0]}: {type(e).__name__}")


def wid_hex(wid: int) -> str:
    """An X window id as wmctrl wants it. Built from an int, so no text from outside can reach the argv."""
    return f"0x{int(wid):08x}"
