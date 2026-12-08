#!/usr/bin/env bash
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
PLUGIN_DIR="$(cd "$SCRIPT_DIR/.." && pwd)"

find_python() {
  local candidates=()
  if [[ -n "${CODEX_WORKER_PYTHON:-}" ]]; then
    candidates+=("$CODEX_WORKER_PYTHON")
  fi
  candidates+=("/opt/homebrew/bin/python3" "/usr/local/bin/python3")
  if command -v python3 >/dev/null 2>&1; then
    candidates+=("$(command -v python3)")
  fi
  candidates+=("/usr/bin/python3")

  for py in "${candidates[@]}"; do
    if [[ -x "$py" ]] && "$py" -c 'import sys; sys.exit(0 if sys.version_info >= (3, 9) else 1)' 2>/dev/null; then
      echo "$py"
      return 0
    fi
  done
  return 1
}

PYTHON_BIN="$(find_python || true)"
if [[ -z "$PYTHON_BIN" ]]; then
  echo "codex-worker: Python 3.9+ is required but was not found." >&2
  exit 1
fi

export PYTHONPATH="$PLUGIN_DIR${PYTHONPATH:+:$PYTHONPATH}"
exec "$PYTHON_BIN" -u "$PLUGIN_DIR/server/codex_mcp_server.py" "$@"
