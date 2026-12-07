# Current checkpoint

- Updated: 2026-12-07T14:15:54Z
- Task/branch: isolate local voice settings in offline tests / fix/isolate-linux-voice-test-config.
- Inspected base HEAD: 9d9e0f54831a02e72e4dfca3e9b7ce63e63873a9.
- Goal: ensure local voice configuration cannot influence tests through an imported copy of the default-file tuple.
- Changed: tests/conftest.py isolates both config.DEFAULT_ENV_FILES and linux_voice.DEFAULT_ENV_FILES; checkpoint/startup guidance initialized. No production source change.
- Verification: 126 focused config/voice tests and changed-file Ruff passed. Full offline suite: 4,964 passed, 61 skipped, 23 deselected, 17 xfailed, 1 GLib deprecation warning, 2 failed (124.40s). Both failures are CPU-time budgets in screen fuzz tests; safety assertions completed. Targeted rerun reproduced 5.60s/4.69s against 4.5s limits. The same two tests passed under the repository's existing CI=1 slower-machine budget (10.70s); this does not erase the default-budget failures.
- Live: doctor exits 0, real LAN-model function-call/result protocol, accessibility bindings/password guard and synthetic speech checks passed. Real microphone/wake-word accuracy remains unverified; native Wayland windows/desktops and Linux highlight overlay remain limited. No listener/desktop action was started.
- Publication: user requested a PR; open as draft with timing failures visible. Private runtime configuration is excluded. Checkpoint files still need staging/commit.
- Next: review staged diff/secret scan, commit and open draft PR. Investigate default-budget performance before claiming a clean full suite; do not automatically relax thresholds or merge.
