# Hub <-> Reader Integration, Vault Scan & Export

## Sub-features

- End-to-end `wechat-scan` driving `rion_wechat_reader.py` via `--wechat-cli` against synthetic SQLite databases, writing `signals.json` and SQLite DB, then verifying SQLite write-then-readback (`db-status` + `db-search`).
- `render-bundle` HTML report generation (when `nh3` is installed) or fail-closed refusal without unsafe HTML fallback (when `nh3` is absent).
- `vault-status` and `vault-scan` against the bundled fictional `projects/wechat-intelligence-hub/samples/fake_vault_cli.py`, parsing `signals.json` content.

## How to get to it (user POV)

Users run `skills/wechat-intelligence-hub/scripts/hub.sh wechat-scan`, `render-bundle`, `vault-status`, and `vault-scan`.

## Driving it with verify.sh

```sh
/bin/bash .agents/skills/verify/scripts/verify.sh --case hub_reader_integration_and_export
```

Observable end state:
- `wechat-scan` exits `0`, produces `signals.json` (`messages >= 2`, non-empty `signals` containing `周五前给合作报价可以吗`), and persists into SQLite DB verified by `db-status` (`消息：2 条`) and `db-search "800 USD"` (`周五前给合作报价可以吗`).
- `render-bundle` either writes a valid non-empty HTML bundle containing `Synthetic Verify Bundle` (when `nh3` is installed) or fails closed with exit `1`, `"nh3"` + `"unsafe HTML fallback is disabled"` in stderr, and no partial HTML file written.
- `vault-status` and `vault-scan` exit `0`, and `vault_scan_out/signals.json` parses with `messages >= 3`, non-empty `signals`, and fictional sender `NovaAI`.

## Gotchas

- `render-bundle` intentionally refuses to emit unsanitized HTML when the optional `nh3` package is not installed; never weaken this check to skip `render-bundle` silently.
- Never point `--wechat-cli` at a global `rion-wechat-cli` bound to real host WeChat configs; `run_synthetic_suite.py` generates a temporary shim binding `--config` to the synthetic sandbox config and `<sandbox>/bin/python3 -B`.
- `wechat-scan` inspects `/Applications/WeChat.app/Contents/Info.plist` for version metadata only (no chat data or credentials); under a macOS sandbox profile that denies reading `/Applications/WeChat.app`, `wechat-scan` will fail.
