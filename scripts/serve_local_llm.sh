#!/usr/bin/env bash
# Optional loopback-only Ollama helper. Install and verify Ollama separately.
# No model, binary path, memory tuning, or fallback is selected for the user.
set -euo pipefail
BIN="${OLLAMA_BIN:-ollama}"
case "${1:-serve}" in
  serve)
    export OLLAMA_HOST=127.0.0.1:11434
    export OLLAMA_NO_CLOUD=1
    exec "$BIN" serve
    ;;
  pull)
    : "${JARVIS_MODEL:?Set JARVIS_MODEL to the exact model you chose before downloading}"
    export OLLAMA_HOST=127.0.0.1:11434
    exec "$BIN" pull "$JARVIS_MODEL"
    ;;
  *) echo 'usage: serve_local_llm.sh [serve|pull]' >&2; exit 2 ;;
esac
