#!/bin/bash
# Manual voice launcher. No ignored speech is printed unless explicitly requested.
set -euo pipefail
cd "$(dirname "$0")/.."
export HF_HUB_DISABLE_TELEMETRY=1
exec .venv/bin/jarvis --listen "$@"
