# Read-only Reader CLI & Access Status

## Sub-features

- Version reporting (`version`), built-in self-test (`self-test`), and health check (`doctor`).
- Read-only queries over SQLite chat databases: `sessions`, `contacts`, `history`, `search`.
- Message export (`export --format jsonl --path ...`) to disk with non-empty JSONL validation.
- Negative/security guards: missing config refusal, read-only SQL mutation refusal (`DROP TABLE`), unknown chat refusal.
- Access helper status check (`access.sh status`) under isolated `HOME`.

## How to get to it (user POV)

Users and agents invoke `skills/wechat-cli/scripts/reader.sh` and `skills/wechat-cli/scripts/access.sh` (which resolve `projects/rion-wechat-reader/rion_wechat_reader.py` and `rion_wechat_access.py`).

## Driving it with verify.sh

```sh
/bin/bash .agents/skills/verify/scripts/verify.sh --filter "reader_*"
```

Observable end state:
- `reader_doctor_and_selftest`: `version` returns `data.version`, `self-test` returns `ok: true`, `doctor` reports `readiness == "ready"` and `live_read_ok == true`, `access.sh status` exits `0`.
- `reader_read_search_export`: `sessions >= 2`, `contacts >= 2`, `history` returns 3 synthetic messages including `800 USD`, `search 预算` returns >= 2 hits, and exported `.jsonl` file is non-empty and parses back to 3 valid JSON records.
- `reader_negative_paths`: missing config, mutating `sql` (`DROP TABLE contact`), and unknown chat target all exit non-zero (`1, 1, 1`).

## Gotchas

- `reader.sh` prefers any globally installed `rion-wechat-cli` on `PATH` before falling back to the repo copy; `run_synthetic_suite.py` restricts `PATH` to the active `python3` bin dir + standard system dirs and isolates `CODEX_HOME`/`HOME` so the repo's own code is always exercised.
- `history` and `export` take the chat name as a positional argument (`history synth_a`), not `--chat`.
- All Reader JSON outputs wrap payloads under `{"ok": true, "tool": ..., "command": ..., "data": {...}}`.
