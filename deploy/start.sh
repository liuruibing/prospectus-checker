#!/usr/bin/env bash
set -euo pipefail

APP_ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
cd "$APP_ROOT"

ENV_FILE="${PROSPECTUS_ENV_FILE:-$APP_ROOT/.env}"
if [[ -f "$ENV_FILE" ]]; then
  set -a
  # shellcheck disable=SC1090
  source "$ENV_FILE"
  set +a
fi

VENV_DIR="${VENV_DIR:-$APP_ROOT/.venv}"
if [[ -x "$VENV_DIR/bin/python" ]]; then
  PY_BIN="$VENV_DIR/bin/python"
else
  PY_BIN="${PYTHON_BIN:-python3}"
fi

if ! command -v "$PY_BIN" >/dev/null 2>&1; then
  echo "[ERROR] Python interpreter not found: $PY_BIN" >&2
  exit 1
fi

"$PY_BIN" -c '
import sys
if sys.version_info < (3, 10):
    raise SystemExit(f"[ERROR] Python >= 3.10 required, got {sys.version}")
'

if [[ ! -d "$APP_ROOT/var/compiled_rules" ]]; then
  echo "[ERROR] Missing var/compiled_rules directory; please include compiled rules in release." >&2
  exit 1
fi

HOST="${HOST:-0.0.0.0}"
PORT="${PORT:-8833}"

# Must keep --workers 1 because upload preview batches and job queue live in process memory.
exec "$PY_BIN" -m uvicorn app.main:app --host "$HOST" --port "$PORT" --workers 1
