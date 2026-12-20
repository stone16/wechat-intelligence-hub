# Read-only Reader CLI & Access Status

## Sub-features

- Runtime isolation verification (`python3` in sandbox `PATH` resolves to `sys.executable`; `hub.sh --runtime-info` resolves to this repo).
- Version reporting (`version`), built-in self-test (`self-test`), and health check (`doctor`).
- Read-only queries over SQLite chat databases: `sessions`, `contacts`, `history`, `search`, and positive read-only `sql SELECT`.
- Message export (`export --format jsonl --path ...`) to disk with non-empty JSONL validation.
- Negative/security guards: missing config refusal, read-only SQL mutation refusal (`DROP TABLE` -> `unsafe_query`), unknown chat refusal.
- Access helper status check (`access.sh status`) under isolated `HOME`.

## How to get to it (user POV)

Users and agents invoke `skills/wechat-cli/scripts/reader.sh` and `skills/wechat-cli/scripts/access.sh` (which resolve `projects/rion-wechat-reader/rion_wechat_reader.py` and `rion_wechat_access.py`).

## Driving it with verify.sh

```sh
/bin/bash .agents/skills/verify/scripts/verify.sh --filter "reader_*"
```

Observable end state:
- `reader_doctor_and_selftest`: sandbox `python3` matches `sys.executable`, `hub.sh --runtime-info` matches repo `projects/wechat-intelligence-hub`, `version` returns `data.version`, `self-test` returns `ok: true`, `doctor` reports `readiness == "ready"` and `live_read_ok == true`, `access.sh status` exits `0`.
- `reader_read_search_export`: `sessions >= 2`, `contacts >= 2`, `history` returns 3 synthetic messages including `800 USD`, `search 预算` returns >= 2 hits, read-only `sql SELECT` returns 3 contact rows including `Synth Alice`, and exported `.jsonl` file is non-empty and parses back to 3 valid JSON records.
- `reader_negative_paths`: missing config, mutating `sql` (`DROP TABLE contact` with `unsafe_query`), and unknown chat target all exit non-zero (`1, 1, 1`).

## Gotchas

- `reader.sh` checks `RION_WECHAT_READER_BIN` before `PATH`; `run_synthetic_suite.py` pins `RION_WECHAT_READER_BIN` to a sandbox shim calling `<sandbox>/bin/python3 -B <repo>/projects/rion-wechat-reader/rion_wechat_reader.py` and restricts `PATH` to `<sandbox>/bin:/usr/bin:/bin:/usr/sbin:/sbin`, so neither a host `rion-wechat-cli` nor Apple Python 3.9 can be picked up.
- `history` and `export` take the chat name as a positional argument (`history synth_a`), not `--chat`.
- All Reader JSON outputs wrap payloads under `{"ok": true, "tool": ..., "command": ..., "data": {...}}`.
- `access.sh status` inspects `/Applications/WeChat.app/Contents/Info.plist` for version metadata only (no chat data or credentials); if a macOS sandbox profile denies reading `/Applications/WeChat.app`, `access.sh status` will fail.
