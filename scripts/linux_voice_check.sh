#!/usr/bin/env bash
# Run the Linux voice checks in a network-less container with no host mounts (source is copied in with `docker cp`).
# Usage: scripts/linux_voice_check.sh [pytest|ruff|eval|full] [extra env as KEY=VALUE ...]
# Needs the image from scripts/Dockerfile.linux-voice (build: docker build -f scripts/Dockerfile.linux-voice -t jarvis-linux-voice scripts).
set -euo pipefail
cd "$(dirname "$0")/.."
mode="${1:-full}"; shift || true
envs=(-e CI=1 -e PYTHONPATH=/work/src); for kv in "$@"; do envs+=(-e "$kv"); done
cid=$(docker create --network none "${envs[@]}" "${JARVIS_VOICE_IMAGE:-jarvis-linux-voice}" sleep 3600)
trap 'docker rm -f "$cid" >/dev/null' EXIT
docker start "$cid" >/dev/null
tar --exclude=.git --exclude=__pycache__ -cf - . | docker cp - "$cid:/work"
run() { docker exec -w /work "${envs[@]}" "$cid" "$@"; }
case "$mode" in
  pytest) run python -m pytest -q -p no:cacheprovider ${PYTEST_ARGS:-} ;;
  ruff) run ruff check src tests scripts ;;
  shell) run bash -c "$SCRIPT" ;;
  eval) run python scripts/linux_voice_eval.py /tmp/eval ;;
  full)
    run ruff check src tests scripts
    run python -m pytest -q -p no:cacheprovider ${PYTEST_ARGS:-}
    run python scripts/privacy_check.py
    run python scripts/secret_scan.py ;;
esac
