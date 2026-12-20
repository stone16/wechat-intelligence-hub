#!/usr/bin/env bash
set -euo pipefail

# macOS /bin/bash 3.2 compatible verification entry point.
# Delegates to run_synthetic_suite.py in complete HOME/XDG isolation.
# Exit codes:
#   0: executed > 0, all passed
#   1: one or more verification cases failed
#   2: zero cases executed or all selected cases skipped
#   3: environment or harness anomaly

SCRIPT_DIR="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd -P)"
SUITE_SCRIPT="$SCRIPT_DIR/run_synthetic_suite.py"
PYTHON_BIN="${PYTHON_BIN:-python3}"

if ! command -v "$PYTHON_BIN" >/dev/null 2>&1; then
  printf '{"exit_code":3,"reason":"missing_python3","detail":"python3 not found on PATH"}\n' >&2
  exit 3
fi

if [ ! -f "$SUITE_SCRIPT" ]; then
  printf '{"exit_code":3,"reason":"missing_suite_script","detail":"%s"}\n' "$SUITE_SCRIPT" >&2
  exit 3
fi

exec "$PYTHON_BIN" "$SUITE_SCRIPT" "$@"
