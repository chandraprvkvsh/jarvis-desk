#!/usr/bin/env python3
"""Maintainable, location-only public-tree privacy regression check.

Policy is structural: it flags path layouts, credential signatures and runtime
data rather than matching specific personal names. Contributors can run it
before committing.
"""

from __future__ import annotations

import ast
import re
import sys
import tomllib
from pathlib import Path

from secret_scan import scan_tree

SKIP = {".git", ".venv", "__pycache__", ".pytest_cache", ".ruff_cache", ".mypy_cache", "node_modules"}
RUNTIME_SUFFIXES = {".wav", ".m4a", ".mp3", ".flac", ".ogg", ".jsonl", ".log", ".pem", ".key", ".db"}
RULES = {
    "user-specific home path": re.compile(r"/(?:Users|home)/[^/\s'\"]+"),
    "tunnel host name": re.compile(r"[a-z0-9-]+\.trycloudflare\.com", re.I),
    "private path layout": re.compile(
        r"(?:Downloads|personal)/[a-zA-Z0-9][^\s'\"]*|\.runtime/[a-zA-Z0-9][^\s'\"]*"
    ),
    "approval bypass preset": re.compile(r"--dangerously-[a-z-]+"),
}


def check_tree(root: Path) -> list[str]:
    problems = scan_tree(root)
    for p in sorted(root.rglob("*")):
        rel = p.relative_to(root)
        if any(part in SKIP for part in rel.parts) or p.is_symlink() or not p.is_file():
            continue
        if (p.suffix in RUNTIME_SUFFIXES or ".jsonl." in p.name or ".sqlite" in p.name
                or p.name == ".env" or p.name.startswith(".env.")
                and p.name != ".env.example" or any(part in {".runtime", "recordings", "models", "state"}
                                                    for part in rel.parts)):
            problems.append(f"{rel}: runtime or secret data file")
        try:
            text = p.read_text(encoding="utf-8")
        except UnicodeError:
            continue  # secret scanner already flags binary files for manual review
        for n, line in enumerate(text.splitlines(), 1):
            for label, rx in RULES.items():
                if rx.search(line):
                    problems.append(f"{rel}:{n}: {label}")
    metadata = root / "pyproject.toml"
    if metadata.exists():
        project = tomllib.loads(metadata.read_text()).get("project", {})
        if project.get("name") != "jarvis-desk" or project.get("scripts", {}).get("jarvis") != "jarvis.cli:main":
            problems.append("pyproject.toml: inconsistent public package identity")
    config = root / "src/jarvis/config.py"
    if config.exists():
        tree = ast.parse(config.read_text())
        for node in ast.walk(tree):
            if isinstance(node, ast.AnnAssign) and isinstance(node.target, ast.Name):
                if node.target.id == "model" and node.value is not None:
                    problems.append(f"src/jarvis/config.py:{node.lineno}: implicit planner model")
        text = config.read_text()
        if 'DEFAULT_ENV_FILES = (Path.home() / ".config" / "jarvis" / "model.env",)' not in text:
            problems.append("src/jarvis/config.py: review config discovery policy")
    return sorted(set(problems))


def main() -> int:
    problems = check_tree(Path(__file__).resolve().parents[1])
    for problem in problems:
        print(problem)
    print(f"privacy regression check: {'FAILED' if problems else 'clean'} ({len(problems)} locations)")
    return int(bool(problems))


if __name__ == "__main__":
    sys.exit(main())
