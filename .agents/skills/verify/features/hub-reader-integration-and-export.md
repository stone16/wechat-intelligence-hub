# Hub <-> Reader Integration, Vault Scan & Export

## Sub-features

- End-to-end `wechat-scan` driving `rion_wechat_reader.py` via `--wechat-cli` against synthetic SQLite databases, writing `signals.json` and SQLite DB, then verifying exact full-line `db-status` (`消息：2 条`), SQLite `messages` row count (`2`), and `db-search` body readback.
- `render-bundle` fail-closed boundary check (refuses unsafe HTML fallback when `nh3` is absent; does not write partial HTML when `nh3` is present without a semantic report / `pandoc`).
- `vault-status` and `vault-scan` against the bundled fictional `projects/wechat-intelligence-hub/samples/fake_vault_cli.py`, parsing `signals.json` content.

## How to get to it (user POV)

Users run `skills/wechat-intelligence-hub/scripts/hub.sh wechat-scan`, `render-bundle`, `vault-status`, and `vault-scan`.

## Driving it with verify.sh

```sh
/bin/bash .agents/skills/verify/scripts/verify.sh --case hub_reader_integration_and_export
```

Observable end state:
- `wechat-scan` exits `0`, produces `signals.json` (`messages >= 2`, non-empty `signals` containing `周五前给合作报价可以吗`), and persists into SQLite DB verified by exact full-line `db-status` (`消息：2 条` in `stdout.splitlines()`), SQLite `SELECT COUNT(*) FROM messages == 2`, and `db-search "800 USD"` (`周五前给合作报价可以吗`).
- `render-bundle` fails closed without writing HTML: when `nh3` is absent, asserts exit non-zero and `"nh3"` + `"unsafe HTML fallback is disabled"` in stderr; when `nh3` is installed in the active Python, asserts clean non-zero rejection (`没有可发布的语义报告` or `pandoc`) without writing HTML, and does not claim HTML rendering was verified.
- `vault-status` and `vault-scan` exit `0`, and `vault_scan_out/signals.json` parses with `messages >= 3`, non-empty `signals`, and fictional sender `NovaAI`.

## Gotchas

- Full sanitized HTML rendering (`render-bundle` positive path) requires optional `nh3`, `pandoc`, and a full semantic report directory; it is intentionally out of scope for this synthetic suite, which verifies only the fail-closed / no-partial-HTML boundary.
- Never point `--wechat-cli` at a global `rion-wechat-cli` bound to real host WeChat configs; `run_synthetic_suite.py` generates a temporary shim binding `--config` to the synthetic sandbox config and `<sandbox>/bin/python3 -B`.
- `wechat-scan` inspects `/Applications/WeChat.app/Contents/Info.plist` for version metadata only (no chat data or credentials); under a macOS sandbox profile that denies reading `/Applications/WeChat.app`, `wechat-scan` will fail.
