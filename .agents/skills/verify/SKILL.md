---
name: verify
description: Run isolated synthetic end-to-end verification for wechat-intelligence-hub and rion-wechat-reader CLIs, skill wrappers, SQLite write-then-readback, export checks, and negative paths without touching real host chat data or accounts.
---

# Verify `wechat-intelligence-hub`

This repository ships two local CLI applications and two skill wrapper suites:
- **`rion-wechat-reader`** (`projects/rion-wechat-reader/rion_wechat_reader.py`, wrapped by `skills/wechat-cli/scripts/reader.sh` and `access.sh`): read-only SQLite/SQLCipher chat reader.
- **`wechat-intelligence-hub`** (`projects/wechat-intelligence-hub/wechat_intelligence_hub.py` and `reply_drafts.py`, wrapped by `skills/wechat-intelligence-hub/scripts/hub.sh`): local commercial signal scanner, SQLite intelligence store, report exporter, and opt-in reply draft store.

> Note: This repository has no `AGENTS.md` or "Where things live" table. Entry points live under `projects/rion-wechat-reader/`, `projects/wechat-intelligence-hub/`, and `skills/`.

## Hard Safety and Isolation Rules

1. **Never touch real host data.** Never read host WeChat/WhatsApp databases, macOS Notification Center DB, Keychain, real `HOME` configs (`~/.config/rion-wechat-reader`, `~/Library/Containers/...`), credentials, or user accounts.
2. **Always run inside an isolated temporary sandbox.** Every verification run creates a fresh `mktemp -d` directory (`0700`, symlink-resolved) and overrides `HOME`, `XDG_CONFIG_HOME`, `XDG_DATA_HOME`, `XDG_STATE_HOME`, `XDG_CACHE_HOME`, `CODEX_HOME`, `WECHAT_HUB_HOME`, `WECHAT_HUB_PROFILE`, `RION_WECHAT_READER_CONFIG`, `RION_WECHAT_READER_KEYS`, and `PATH` (restricted to the active `python3` bin dir + `/usr/bin:/bin:/usr/sbin:/sbin`).
3. **Never invoke live desktop UI, network, sending, billing, or deployment.** `reply-draft` verification uses `--visual-observation` so `macos_reply_draft.swift` / Accessibility APIs are never called; `stage` and `probe` are excluded.
4. **Never check real-looking identifiers into the repo.** Keep synthetic usernames short (`synth_a`, `synth_me`, `demo@chatroom`) so they never resemble real WeChat IDs or trip `scripts/validate.sh` privacy scans.

## Launch and Doctor

Both tools are short-lived local CLIs with no background daemon or server to start.

- **Environment prerequisite:** `python3` (tested on Python 3.13) and `/bin/bash` (compatible with macOS `/bin/bash` 3.2.57).
- **Doctor check (read-only against freshly generated synthetic SQLite fixtures):**
  ```sh
  /bin/bash .agents/skills/verify/scripts/verify.sh --case reader_doctor_and_selftest
  ```
  This verifies `reader.sh version`, `reader.sh self-test`, `reader.sh --config <synthetic> doctor` (`readiness == "ready"` and `live_read_ok == true`), and `access.sh status` in complete `HOME`/`XDG` isolation.

## Drive (Full Synthetic Verification)

Run all 7 synthetic verification cases end to end:

```sh
/bin/bash .agents/skills/verify/scripts/verify.sh
```

List available cases:

```sh
/bin/bash .agents/skills/verify/scripts/verify.sh --list
```

Run a targeted subset by exact name or glob:

```sh
/bin/bash .agents/skills/verify/scripts/verify.sh --case hub_scan_and_db_roundtrip
/bin/bash .agents/skills/verify/scripts/verify.sh --filter "reader_*"
```

Persist structured evidence outside the temporary sandbox (survives cleanup):

```sh
/bin/bash .agents/skills/verify/scripts/verify.sh --evidence-dir /tmp/wih-verify-evidence
```

See [`features/README.md`](features/README.md) for the full feature map covering all 4 user-facing areas and their 7 automated cases.

## Exit Code Contract

| Exit Code | Meaning |
| --- | --- |
| `0` | `executed > 0`, `failed == 0`, `env_errors == 0` (at least one case executed and passed). |
| `1` | One or more verification cases failed (product regression, assertion mismatch, or unexpected CLI exit). |
| `2` | Zero cases executed (`--filter`/`--case` matched 0 cases, or all selected cases were skipped via `--skip-all`). Never fake-green. |
| `3` | Environment or harness anomaly (missing `python3`, missing repo entry point, timeout, or unexpected harness exception). |

Expected CLI failures (missing config, mutating SQL rejected by read-only guard, unknown chat target, missing scan input, failing vault CLI, unknown draft ID) are explicitly asserted in `reader_negative_paths` and `hub_negative_paths` and distinguished from environment anomalies (`exit 3`).

## Evidence

- Every run emits a machine-readable JSON summary to stdout containing `selected`, `executed`, `passed`, `failed`, `skipped`, `env_errors`, `exit_code`, `reason`, and per-case `status`, `duration_ms`, `detail`, `commands`, and `exit_codes`.
- Pass `--evidence-dir <dir>` to save `summary.json` outside the sandbox so proof survives teardown.
- Proof standard: lint, compilation, or unit tests alone do not satisfy verification. Always run `verify.sh` to prove real CLI/wrapper execution, non-empty positive outputs, export validity, SQLite write-then-readback, and negative-path rejection.

## Cleanup

- `run_synthetic_suite.py` deletes its temporary `wih-verify-*` sandbox automatically in a `finally` block on both success and failure (unless `--keep-sandbox` is passed for debugging).
- Persistent evidence written via `--evidence-dir` is never deleted by cleanup.
- No background processes, ports, or files inside the repository working tree are created.

## Helpers

- [`.agents/skills/verify/scripts/verify.sh`](scripts/verify.sh): macOS `/bin/bash` 3.2-compatible wrapper; checks `python3` availability and `exec`s `run_synthetic_suite.py` so exit codes propagate directly (including in non-interactive shells and `eval ... && ...` chains).
- [`.agents/skills/verify/scripts/run_synthetic_suite.py`](scripts/run_synthetic_suite.py): stdlib-only Python runner that builds isolated synthetic SQLite + chat fixtures, drives all CLI and skill wrapper paths, asserts positive/export/roundtrip/negative contracts, and enforces the `0/1/2/3` exit-code contract.

## Manual and Non-Covered Boundaries

The synthetic suite intentionally does **not** cover:
- Real WeChat desktop client state, encrypted SQLCipher live decryption against host DBs, or key extraction (`providers/wxkey`).
- Optional `sqlcipher3` / `zstandard` encrypted fixture tests (covered separately when `RION_WECHAT_SQLCIPHER_WHEEL` is supplied to `scripts/validate.sh` or in Windows CI `.github/workflows/windows-reader.yml`).
- Optional `nh3` / `pandoc` HTML rendering: when `nh3` is absent, `render-bundle` is verified to fail closed (`unsafe HTML fallback is disabled`); full HTML sanitization output is verified only in environments where `projects/wechat-intelligence-hub/scripts/setup_html.sh` has installed `nh3`.
- macOS Accessibility / GUI draft staging (`reply_drafts.py probe` and `stage` via `macos_reply_draft.swift`) and any message sending.
- Windows ACL checks (`test_windows_native.py` runs on `windows-latest` CI).
