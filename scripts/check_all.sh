#!/bin/bash
# One command for "is everything still fine?": lint, secret scan, mutation patterns, the full suite, the matcher numbers.
# GUI checks are opt-in (the Mac must be unlocked; nothing is clicked outside the test harness window):
#
#   scripts/check_all.sh            # about two minutes
#   scripts/check_all.sh --gui      # + real-window tests (needs Accessibility, an unlocked screen)
#
# Exit status 0 only if every step passed.
set -u
cd "$(dirname "$0")/.." || exit 1
fail=0
step() {
  local name="$1"; shift
  printf '%-34s' "$name"
  if out=$("$@" 2>&1); then echo "ok"; else echo "FAILED"; echo "$out" | tail -15; fail=1; fi
}
step "ruff (what CI runs)"           uv run ruff check src tests scripts
step "privacy check"                 uv run python scripts/privacy_check.py
step "secret scan"                   uv run python scripts/secret_scan.py
step "mutation patterns still match" uv run python scripts/mutation_check.py --check
step "full test suite"               uv run pytest -q -p no:cacheprovider
printf '%-34s' "matcher numbers"
m=$(uv run python scripts/eval_matcher.py 2>&1)
echo "$m" | grep -E "^TOTAL|precision when|missing=unsafe" | sed 's/^/\n    /' | tr -s ' ' | tr -d '\n'; echo
echo "$m" | grep -q "missing=unsafe 0" || { echo "    a risky control was clicked without a confirm in the golden set"; fail=1; }
if [ "${1:-}" = "--gui" ]; then
  step "real-window tests" env JARVIS_MACOS_TESTS=1 uv run pytest -q -p no:cacheprovider tests/test_screen_ax_integration.py
fi
[ $fail = 0 ] && echo "ALL OK" || echo "SOMETHING FAILED"
exit $fail
