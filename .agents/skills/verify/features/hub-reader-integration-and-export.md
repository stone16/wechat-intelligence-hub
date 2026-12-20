# Hub <-> Reader Integration, Vault Scan & Export

## Sub-features

- End-to-end `wechat-scan` driving `rion_wechat_reader.py` via `--wechat-cli` against synthetic SQLite databases, writing `signals.json` and SQLite DB.
- `render-bundle` HTML report generation (when `nh3` is installed) or fail-closed refusal without unsafe HTML fallback (when `nh3` is absent).
- `vault-status` and `vault-scan` against the bundled fictional `projects/wechat-intelligence-hub/samples/fake_vault_cli.py`.

## How to get to it (user POV)

Users run `skills/wechat-intelligence-hub/scripts/hub.sh wechat-scan`, `render-bundle`, `vault-status`, and `vault-scan`.

## Driving it with verify.sh

```sh
/bin/bash .agents/skills/verify/scripts/verify.sh --case hub_reader_integration_and_export
```

Observable end state:
- `wechat-scan` exits `0`, produces non-empty `signals.json` containing the synthetic `800 USD` message, and creates a non-empty SQLite DB.
- `render-bundle` either writes a valid non-empty HTML bundle containing `Synthetic Verify Bundle` (when `nh3` is installed) or fails closed with exit `1`, `"nh3"` + `"unsafe HTML fallback is disabled"` in stderr, and no partial HTML file written.
- `vault-status` and `vault-scan` exit `0` and emit `signals.json`.

## Gotchas

- `render-bundle` intentionally refuses to emit unsanitized HTML when the optional `nh3` package is not installed; never weaken this check to skip `render-bundle` silently.
- Never point `--wechat-cli` at a global `rion-wechat-cli` bound to real host WeChat configs; `run_synthetic_suite.py` generates a temporary shim binding `--config` to the synthetic sandbox config.
