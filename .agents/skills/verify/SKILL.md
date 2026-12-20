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

1. **Never touch real host data.** Never read host WeChat/WhatsApp databases, macOS Notification Center DB, Keychain, real `HOME` configs (`~/.config/rion-wechat-reader`, `~/Library/Containers/...`), credentials, or user accounts. The runner accepts no external arbitrary file paths as fixture inputs.
2. **Always run inside an isolated temporary sandbox.** Every run creates a fresh `0700` symlink-resolved `mktemp -d` directory with:
   - Isolated `HOME`, `TMPDIR`, `XDG_CONFIG_HOME`, `XDG_DATA_HOME`, `XDG_STATE_HOME`, `XDG_CACHE_HOME`, `CODEX_HOME`, `WECHAT_HUB_HOME`, `WECHAT_HUB_PROFILE`, `RION_WECHAT_READER_CONFIG`, and `RION_WECHAT_READER_KEYS`.
   - A sandbox-local `bin/python3` symlink pointing to the resolved active `sys.executable`, with `PATH="<sandbox>/bin:/usr/bin:/bin:/usr/sbin:/sbin"` and `PYTHON_BIN="<sandbox>/bin/python3"` (no Homebrew/venv bin directories on `PATH`, so host-installed CLIs cannot hijack wrappers and `python3` never silently falls back to Apple Python 3.9).
   - An explicit repo-pinned `RION_WECHAT_READER_BIN` shim so `reader.sh` always executes this repository's `rion_wechat_reader.py` under the active Python.
   - `PYTHONDONTWRITEBYTECODE=1` and `python3 -B` so no `.pyc` files are written inside the repository.
3. **Never invoke live desktop UI, network, sending, billing, or deployment.** `reply-draft` verification uses `--visual-observation` so `macos_reply_draft.swift` / Accessibility APIs are never called; `stage` and `probe` are excluded.
4. **Never check real-looking identifiers into the repo.** Keep synthetic usernames short (`synth_a`, `synth_me`, `demo@chatroom`) so they never resemble real WeChat IDs or trip `scripts/validate.sh` privacy scans.

## Launch and Doctor

Both tools are short-lived local CLIs with no background daemon or server to start.

- **Environment prerequisite:** `python3` (verified on Python 3.13.18 via `<sandbox>/bin/python3` across runner and wrappers) and `/bin/bash` (compatible with macOS `/bin/bash` 3.2.57).
- **Doctor check (read-only against freshly generated synthetic SQLite fixtures):**
  ```sh
  /bin/bash .agents/skills/verify/scripts/verify.sh --case reader_doctor_and_selftest
  ```
  This verifies sandbox `python3` resolution, `hub.sh --runtime-info` repo targeting, `reader.sh version`, `reader.sh self-test`, `reader.sh --config <synthetic> doctor` (`readiness == "ready"` and `live_read_ok == true`), and `access.sh status` in isolated `HOME`/`XDG`/`PATH`.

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

Prove real negative-case failure returns `exit 1` (sandbox-only missing input, no external path):

```sh
/bin/bash .agents/skills/verify/scripts/verify.sh --case hub_scan_and_db_roundtrip --simulate-missing-chat
```

See [`features/README.md`](features/README.md) for the full feature map covering all 4 user-facing areas and their 7 automated cases.

## Exit Code Contract

| Exit Code | Meaning |
| --- | --- |
| `0` | `executed > 0`, `failed == 0`, `env_errors == 0` (at least one case executed and passed). |
| `1` | One or more verification cases failed (product regression, assertion mismatch, or unexpected CLI exit). |
| `2` | Zero cases executed (`--filter` matched 0 cases, unknown `--case` name, or all selected cases skipped via `--skip-all`). Never fake-green. |
| `3` | Environment or harness anomaly (missing `python3`, missing repo entry point, unwritable `--evidence-dir`, timeout, or unexpected harness exception). |

Expected CLI failures (missing config, mutating SQL rejected with `unsafe_query`, unknown chat target, missing scan input, failing vault CLI, unknown draft ID) are explicitly asserted in `reader_negative_paths` and `hub_negative_paths` and distinguished from environment anomalies (`exit 3`).

## Evidence

- Every run emits a machine-readable JSON summary to stdout containing `python_executable`, `python_version`, `selected`, `executed`, `passed`, `failed`, `skipped`, `env_errors`, `exit_code`, `reason`, and per-case `status`, `duration_ms`, `detail`, `commands`, and `exit_codes` (preserved on failure as well as success).
- Pass `--evidence-dir <dir>` to save `summary.json` outside the sandbox so proof survives teardown.
- Proof standard: lint, compilation, or unit tests alone do not satisfy verification. Always run `verify.sh` to prove real CLI/wrapper execution, non-empty positive outputs, export validity, SQLite write-then-readback (exact message counts plus body/sender beyond query echo), and negative-path rejection.

## Cleanup

- `run_synthetic_suite.py` checks required repository entry points before creating a sandbox and deletes its temporary `wih-verify-*` sandbox automatically in a `finally` block on both success and failure (unless `--keep-sandbox` is passed for debugging).
- Persistent evidence written via `--evidence-dir` is never deleted by cleanup.
- No background processes, ports, `.pyc` files, or files inside the repository working tree are created.

## Helpers

- [`.agents/skills/verify/scripts/verify.sh`](scripts/verify.sh): macOS `/bin/bash` 3.2-compatible wrapper; resolves `python3`, sets `PYTHONDONTWRITEBYTECODE=1`, and `exec`s `run_synthetic_suite.py` so exit codes propagate directly (including in non-interactive `bash`/`zsh` and `eval ... && ...` chains).
- [`.agents/skills/verify/scripts/run_synthetic_suite.py`](scripts/run_synthetic_suite.py): stdlib-only Python runner that builds isolated synthetic SQLite + chat fixtures, drives all CLI and skill wrapper paths, asserts positive/export/roundtrip/negative contracts, and enforces the `0/1/2/3` exit-code contract.

## Manual and Non-Covered Boundaries

The synthetic suite intentionally does **not** cover:
- Real WeChat desktop client state, encrypted SQLCipher live decryption against host DBs, or key extraction (`providers/wxkey`).
- **Host bundle metadata read caveat:** `access.sh status` (`projects/rion-wechat-reader/rion_wechat_access.py:371`) and `wechat-scan` (`projects/wechat-intelligence-hub/wechat_intelligence_hub.py:6378`) inspect `/Applications/WeChat.app/Contents/Info.plist` for app version metadata when present (no chat data, credentials, or user home files are read). Under a macOS `sandbox-exec` profile that blocks reading `/Applications/WeChat.app`, those two commands will fail.
- Optional `sqlcipher3` / `zstandard` encrypted fixture tests (covered separately when `RION_WECHAT_SQLCIPHER_WHEEL` is supplied to `scripts/validate.sh` or in Windows CI `.github/workflows/windows-reader.yml`).
- Optional `nh3` / `pandoc` HTML rendering: the synthetic suite verifies only `render-bundle`'s fail-closed guard when `nh3` is absent (`unsafe HTML fallback is disabled`, no partial HTML written) and clean rejection without writing HTML when `nh3` is installed in the base interpreter without a semantic report directory or `pandoc`. Full sanitized HTML bundle generation is **not** exercised by this synthetic suite and requires `nh3` (e.g., via `projects/wechat-intelligence-hub/scripts/setup_html.sh`), `pandoc`, and a full semantic report directory.
- macOS Accessibility / GUI draft staging (`reply_drafts.py probe` and `stage` via `macos_reply_draft.swift`) and any message sending.
- Windows ACL checks (`test_windows_native.py` runs on `windows-latest` CI).
