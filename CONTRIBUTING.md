# Contributing

Thanks for helping. Keep changes small and focused: one logical change per pull request.

## Before you open a pull request

Run these in a clean environment (a fresh virtual environment from the lock file, not your daily one):

```
uv sync --locked --extra dev
uv run ruff check src tests scripts
uv run python scripts/privacy_check.py
uv run python scripts/secret_scan.py
uv run python scripts/mutation_check.py --check
uv run pytest -q
```

`mutation_check.py --check` makes sure each mutation pattern still matches the code exactly once. If you change a
line a pattern points at, update the pattern minimally.

The macOS-only behaviour is tested with fakes, so the suite runs on Linux too. The Linux desktop behaviour has its own
tests under `tests/linux`; run them in the container with an explicit test path, for example:

```
scripts/linux_e2e.sh tests/linux/test_toolbox_linux.py
```

(`scripts/linux_e2e.sh` needs Docker and the image described at the top of that script.)

## Rules

- Write the test first. For a bug, show a test that fails, then the fix that makes it pass.
- No secrets, tokens, keys, `.env` contents or personal data in code, tests, fixtures, logs or commit messages.
- Keep the README honest: document only what the code does and what the tests check, and state limits plainly.
- Match the existing conventions: naming, wording of spoken lines, and the way platform differences go through
  `jarvis.platform`. macOS wording stays as it is unless a change is intended.
- Safety gates (keys, Return, confirmation, typing guards) fail closed. A change that loosens one needs a clear reason
  and a test for each side of the line.
- Do not add a dependency without a strong reason; the lock file must stay in sync with `pyproject.toml`.
