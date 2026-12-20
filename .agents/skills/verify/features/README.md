# Feature Map

This index maps the user-facing local CLI and skill-wrapper surfaces verified by `.agents/skills/verify/scripts/verify.sh`.

| Feature | Entry Point | Automated Cases | Map File |
| --- | --- | --- | --- |
| Read-only Reader CLI & Access Status | `skills/wechat-cli/scripts/reader.sh`, `access.sh` | `reader_doctor_and_selftest`, `reader_read_search_export`, `reader_negative_paths` | [`reader-cli.md`](reader-cli.md) |
| Hub File Scan & SQLite Intelligence Roundtrip | `skills/wechat-intelligence-hub/scripts/hub.sh` | `hub_scan_and_db_roundtrip`, `hub_negative_paths` | [`hub-scan-and-db.md`](hub-scan-and-db.md) |
| Hub <-> Reader Integration, Vault Scan & Export | `skills/wechat-intelligence-hub/scripts/hub.sh` (`wechat-scan`, `render-bundle`, `vault-scan`) | `hub_reader_integration_and_export` | [`hub-reader-integration-and-export.md`](hub-reader-integration-and-export.md) |
| Local Reply Draft Store Roundtrip | `skills/wechat-intelligence-hub/scripts/hub.sh reply-draft` | `reply_draft_store_roundtrip`, `hub_negative_paths` | [`reply-draft-store.md`](reply-draft-store.md) |
