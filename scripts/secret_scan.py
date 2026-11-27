#!/usr/bin/env python3
"""Location-only credential signature scan. Reads this tree only, never user config.

Optional --history scans local Git history. Static signatures cannot prove the
absence of every possible credential. Do not print matched values.
"""

from __future__ import annotations

import re
import subprocess
import sys
from pathlib import Path

SHAPES = tuple(re.compile(p) for p in (
    r"(?<![A-Za-z0-9])sk-[A-Za-z0-9._-]{20,}", r"gh[pousr]_[A-Za-z0-9]{30,}",
    r"hf_[A-Za-z0-9]{30,}", r"AKIA[0-9A-Z]{16}",
    r"-----BEGIN [A-Z ]*PRIVATE KEY-----",
))


def scan_text(label: str, text: str) -> list[str]:
    return [f"{label}:{i}: credential signature" for i, line in enumerate(text.splitlines(), 1)
            if any(rx.search(line) for rx in SHAPES)]


def scan_tree(root: Path) -> list[str]:
    problems = []
    for p in sorted(root.rglob("*")):
        rel = p.relative_to(root)
        if any(part in {".git", ".venv", "node_modules", "__pycache__", ".pytest_cache", ".ruff_cache"}
               for part in rel.parts):
            continue
        if p.is_symlink():
            problems.append(f"{rel}: symlink requires manual review")
        elif p.is_file():
            try:
                problems.extend(scan_text(str(rel), p.read_text(encoding="utf-8")))
            except UnicodeError:
                problems.append(f"{rel}: binary requires manual review")
    return problems


def main() -> int:
    root = Path(__file__).resolve().parents[1]
    problems = scan_tree(root)
    if "--history" in sys.argv:
        commits = subprocess.run(["git", "rev-list", "--all"], cwd=root, capture_output=True, text=True, check=False)
        if commits.returncode:
            problems.append("Git history could not be inspected")
        for sha in commits.stdout.split():
            patch = subprocess.run(["git", "show", "--format=", "--patch", sha], cwd=root,
                                   capture_output=True, text=True, check=False)
            if patch.returncode:
                problems.append(f"commit {sha[:8]}: could not inspect")
            else:
                problems.extend(scan_text(f"commit {sha[:8]}", patch.stdout))
    for problem in sorted(set(problems)):
        print(problem)
    print("secret signature scan: " + ("FAILED" if problems else "clean (tree only unless --history)"))
    return int(bool(problems))


if __name__ == "__main__":
    sys.exit(main())
