# Current checkpoint

- Updated: 2026-12-07T14:25:58Z
- Task/branch: isolate local voice settings in offline tests / fix/isolate-linux-voice-test-config.
- Inspected base HEAD: bd1fea475823077cf409c2a371df765aa38a3c93 (tested source commit inspected for this publication checkpoint).
- Goal: ensure local voice configuration cannot influence tests through an imported copy of the default-file tuple.
- Changed: tests/conftest.py isolates both config.DEFAULT_ENV_FILES and linux_voice.DEFAULT_ENV_FILES; checkpoint/startup guidance initialized. No production source change.
- Verification: 126 focused config/voice tests and changed-file Ruff passed. Full offline suite: 4,964 passed, 61 skipped, 23 deselected, 17 xfailed, 1 GLib deprecation warning, 2 failed (124.40s). Both failures are CPU-time budgets in screen fuzz tests; safety assertions completed. Targeted rerun reproduced 5.60s/4.69s against 4.5s limits. The same two tests passed under the repository's existing CI=1 slower-machine budget (10.70s); this does not erase the default-budget failures.
- Live: doctor exits 0, real LAN-model function-call/result protocol, accessibility bindings/password guard and synthetic speech checks passed. Real microphone/wake-word accuracy remains unverified; native Wayland windows/desktops and Linux highlight overlay remain limited. No listener/desktop action was started.
- Publication: tested source commit bd1fea475823077cf409c2a371df765aa38a3c93 pushed on fix/isolate-linux-voice-test-config; PR open: https://github.com/chandraprvkvsh/jarvis-desk/pull/1 (draft; default CPU budgets unresolved).
- Next: Investigate default screen-fuzz CPU budgets before promoting the draft; real mic/native Wayland limitations remain. Start with a thermal-limited profile of the two failing screen-fuzz tests.

- Final handoff: requested source PR is open; no automatic merge. Checkpoint publication is recorded by the following documentation commit. Private runtime/configuration remains outside Git.
