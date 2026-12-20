# Local Reply Draft Store Roundtrip

## Sub-features

- Creating an opt-in draft in a private local SQLite store (`prepare --visual-observation ...`).
- Reading back draft text, SHA, and state (`show <id>`).
- Approving a draft with SHA + confirmation flags (`approve <id> --sha ...`).
- Cancelling a draft (`cancel <id>`) and verifying the final `cancelled` state via `show <id>`.
- Rejecting unknown draft IDs (`show nonexistent-draft-id` -> exit `2`, `draft_not_found`).

## How to get to it (user POV)

Users invoke `skills/wechat-intelligence-hub/scripts/hub.sh reply-draft --store <private-dir> <subcommand>` (dispatched to `projects/wechat-intelligence-hub/reply_drafts.py`).

## Driving it with verify.sh

```sh
/bin/bash .agents/skills/verify/scripts/verify.sh --case reply_draft_store_roundtrip --case hub_negative_paths
```

Observable end state:
- `prepare` returns `state: "draft"`, `sent: false`, and a non-empty `id` and `sha`.
- `show` reads back exact synthetic draft text and `state: "draft"`.
- `approve` returns `state: "approved"` with a non-empty `approval` token.
- `cancel` returns `state: "cancelled"`, `sent: false`, confirmed by a second `show`.
- `show nonexistent-draft-id` exits `2`.

## Gotchas

- `DraftStore` rejects any symlink in the `--store` path or its parents (including macOS `/tmp` -> `/private/tmp` or `/var` -> `/private/var`), and requires `0700` directory mode. Always pass a `Path.resolve()`-ed directory with `0700` permissions.
- Always pass `--visual-observation` during automated verification so `prepare` never invokes `macos_reply_draft.swift` / macOS Accessibility. Never run `probe` or `stage` in unattended synthetic verification.
