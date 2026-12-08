# Work history

## 2026-12-08T01:34:04Z — portable matching optimization fixes default timing failures
- Branch/base: fix/isolate-linux-voice-test-config / 06bfc85a3d99804a71ac9a531588cd6e463cf720. Changed shared screen resolver, cost regressions, mutation-pattern anchors and CI OS matrix; Mac voice/AX/desktop implementations unchanged.
- Verification: regressions failed before fix; full Linux 4,970 passed, 61 skipped, 23 deselected, 17 xfailed, 1 GLib warning (106.31s), original CPU budgets, no CI flag. Ruff and 675-pattern consistency passed. Diagnostic profile interrupted after 122.74s; partial data identified matching cost, not counted as a test pass. Native Mac CI pending.
- Next: publish tested existing-PR update, collect native Mac result before draft promotion; no merge.

## 2026-12-07T14:25:58Z — requested PR opened
- Branch/base: fix/isolate-linux-voice-test-config / bd1fea475823077cf409c2a371df765aa38a3c93. Tested source commit pushed; PR https://github.com/chandraprvkvsh/jarvis-desk/pull/1 is draft due unresolved default CPU budgets.
- Changed: checkpoint publication metadata only; source/test results unchanged. No tests repeated for documentation-only handoff. Private configuration excluded; no automatic merge.
- Next: Investigate default screen-fuzz CPU budgets before promoting the draft; real mic/native Wayland limitations remain. Start with a thermal-limited profile of the two failing screen-fuzz tests.

## 2026-12-07T14:15:54Z — configuration isolation verified; timing failures remain
- Branch/base: fix/isolate-linux-voice-test-config / 9d9e0f54831a02e72e4dfca3e9b7ce63e63873a9.
- Changed: tests/conftest.py isolates the voice module's imported default paths too; context/startup guidance.
- Verification: focused 126 and Ruff passed; full 4,964 passed, 61 skipped, 23 deselected, 17 xfailed, 1 warning, 2 CPU-budget failures. Reproduced both timing failures in isolation; both pass with existing CI=1 budget. No safety invariant failure observed. Default performance budgets remain unresolved.
- Next: requested draft PR with original failures disclosed; no private configuration published, no merge. Live model/tool/accessibility checks passed; real microphone and native Wayland limitations remain.

## 2026-12-07T03:02:18Z — local model integration and focused verification
- Branch/base: main / 9d9e0f54831a02e72e4dfca3e9b7ce63e63873a9. Changed: tests/conftest.py (isolate voice module default-file tuple too); checkpoint/startup guidance maintained.
- Why: connect through the explicit LAN model without relaxing app URL safety checks or changing private data.
- Verification: 126 focused config/voice tests passed; changed fixture Ruff passed; doctor exits 0; real model tool/result round trip passed; matching system AT-SPI bindings available; synthetic speech recognized the calculator command word.
- Handoff: Full offline suite pending approval. Native Wayland window/desktops limited, highlight overlay absent, real microphone and wake-word accuracy unverified. No recorder/listener/hooks started; optional features remain explicit. No staging/commit/push. Checkpoint files remain untracked until a later authorized commit.

## 2026-12-07T02:02:10Z — initialized local functionality checkpoint
- Branch/base: main / 9d9e0f54831a02e72e4dfca3e9b7ce63e63873a9. Repository was clean at task start.
- Changed: .context/STATUS.md, .context/HISTORY.md, AGENTS.md, CLAUDE.md; added durable checkpoints as required by the working agreement.
- Verification: Git status/diffs/recent commits and package metadata inspected. No application tests run yet.
- Next: inspect configuration and service state; verify local app behavior with the LAN model. No stage/commit/push authorization.
