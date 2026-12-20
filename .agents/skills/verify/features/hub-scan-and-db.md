# Hub File Scan & SQLite Intelligence Roundtrip

## Sub-features

- Scanning exported chat text files (`scan <chat.txt> --out <dir> --db <sqlite>`) into structured `signals.json`, CSV, and Markdown reports.
- Persisting messages and opportunities into a local SQLite intelligence DB (`--db`) and proving write-then-readback via `db-status` (exact count) and `db-search` (body and sender beyond echoed query term).
- Recording operator feedback (`feedback-add`) and reading it back (`feedback-list`) from the same SQLite DB.
- Rejecting missing scan inputs with a non-zero exit code.

## How to get to it (user POV)

Users invoke `skills/wechat-intelligence-hub/scripts/hub.sh` (`scan`, `db-status`, `db-search`, `feedback-add`, `feedback-list`) with a chat export and target output/DB paths.

## Driving it with verify.sh

```sh
/bin/bash .agents/skills/verify/scripts/verify.sh --case hub_scan_and_db_roundtrip --case hub_negative_paths
```

Observable end state:
- `scan` exits `0`, creates a non-empty SQLite DB and >= 2 non-empty export files including `signals.json` (`messages == 3`, non-empty `signals` containing `想本周五前确认报价和排期`).
- `db-status` matches the exact unindented full line `消息：3 条` in `stdout.splitlines()` (not the indented `runs.messages_count` line) and matches `SELECT COUNT(*) FROM messages == 3` in SQLite; a synthetic partial-write copy (1 row in `messages`, `runs.messages_count == 3`) proves `消息：1 条` matches while `消息：3 条` does not.
- `db-search "900 USD"` returns both sender (`SynthPartner`) and independent message body (`想本周五前确认报价和排期`) beyond the echoed query string.
- `feedback-add` followed by `feedback-list` reads back the exact target (`SynthPartner`) and note (`synthetic-roundtrip-ok`).
- `scan` on a nonexistent file exits non-zero (`1`).

## Gotchas

- `hub.sh` checks `$CODEX_HOME/config/wechat-hub-home` and `$HOME/Documents` if `WECHAT_HUB_HOME` is unset; `run_synthetic_suite.py` always sets `WECHAT_HUB_HOME`, `WECHAT_HUB_PROFILE`, `PYTHON_BIN`, `HOME`, and `CODEX_HOME` to isolated paths.
- To test a real failure path through `verify.sh` without accepting arbitrary external paths, pass `--case hub_scan_and_db_roundtrip --simulate-missing-chat`; `verify.sh` points `scan` at a missing sandbox-local file and exits `1`.
