#!/bin/bash
# Build once (network): docker build -f scripts/Dockerfile.linux-e2e -t jarvis-linux-e2e scripts
# Then:  scripts/linux_e2e.sh [pytest args...]   (default: the whole Linux suite incl. real X tests)
# The tree is copied into a container (no host mounts); the container has no network and never touches your desktop.
set -u
cd "$(dirname "$0")/.." || exit 1
img=${JARVIS_E2E_IMAGE:-jarvis-linux-e2e}
args=("$@"); [ ${#args[@]} -eq 0 ] && args=(tests/linux -v)
c=$(docker create --network none --cpus "${JARVIS_E2E_CPUS:-2}" "$img" bash /work/scripts/linux_e2e_session.sh \
    env PYTHONPATH=/work/src CI=1 python -m pytest -p no:cacheprovider "${args[@]}") || exit 1
tar --exclude=.git --exclude=__pycache__ --exclude=.pytest_cache --exclude=.ruff_cache --exclude=.venv -cf - . \
  | docker cp - "$c":/work
docker start -a "$c"; rc=$?
docker rm -f "$c" >/dev/null
exit $rc
