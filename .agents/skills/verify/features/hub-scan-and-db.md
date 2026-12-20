# Hub File Scan & SQLite Intelligence Roundtrip

## Sub-features

- Scanning exported chat text files (`scan <chat.txt> --out <dir> --db <sqlite>`) into structured `signals.json`, CSV, and Markdown reports.
- Persisting messages and opportunities into a local SQLite intelligence DB (`--db`) and reading them back via `db-status` and `db-search`.
- Recording operator feedback (`feedback-add`) and reading it back (`feedback-list`) from the same SQLite DB.
- Rejecting missing scan inputs with a non-zero exit code.

## How to get to it (user POV)

Users invoke `skills/wechat-intelligence-hub/scripts/hub.sh` (`scan`, `db-status`, `db-search`, `feedback-add`, `feedback-list`) with a chat export and target output/DB paths.

## Driving it with verify.sh

```sh
/bin/bash .agents/skills/verify/scripts/verify.sh --case hub_scan_and_db_roundtrip --case hub_negative_paths
```

Observable end state:
- `scan` exits `0`, creates a non-empty SQLite DB and >= 2 non-empty export files including valid non-empty `signals.json`.
- `db-status` and `db-search "900 USD"` read back the written synthetic message from `--db`.
- `feedback-add` followed by `feedback-list` reads back the exact target (`SynthPartner`) and note (`synthetic-roundtrip-ok`).
- `scan` on a nonexistent file exits non-zero (`1`).

## Gotchas

- `hub.sh` checks `$CODEX_HOME/config/wechat-hub-home` and `$HOME/Documents` if `WECHAT_HUB_HOME` is unset; `run_synthetic_suite.py` always sets `WECHAT_HUB_HOME`, `WECHAT_HUB_PROFILE`, `HOME`, and `CODEX_HOME` to isolated paths.
- To test a real failure path through `verify.sh`, pass `--case hub_scan_and_db_roundtrip --fixture-chat /nonexistent/chat.txt`; `verify.sh` will exit `1`.
