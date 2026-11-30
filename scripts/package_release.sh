#!/usr/bin/env bash
set -euo pipefail

APP_ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
cd "$APP_ROOT"

OUTPUT_PATH=""
WITH_WHEELS=0
PY_VER="3.11"
PLAT="manylinux2014_x86_64"

while [[ $# -gt 0 ]]; do
  case "$1" in
    --output)
      OUTPUT_PATH="$2"
      shift 2
      ;;
    --with-linux-wheels)
      WITH_WHEELS=1
      shift
      ;;
    --python-version)
      PY_VER="$2"
      shift 2
      ;;
    --platform)
      PLAT="$2"
      shift 2
      ;;
    *)
      echo "Unknown option: $1" >&2
      exit 2
      ;;
  esac
done

TS="$(date +%Y%m%d-%H%M%S)"
if [[ -z "$OUTPUT_PATH" ]]; then
  mkdir -p "$APP_ROOT/dist"
  OUTPUT_PATH="$APP_ROOT/dist/prospectus-checker-$TS.tar.gz"
else
  mkdir -p "$(dirname "$OUTPUT_PATH")"
fi

STAGE_PARENT="$(mktemp -d)"
trap 'rm -rf "$STAGE_PARENT"' EXIT
STAGE_DIR="$STAGE_PARENT/prospectus-checker"
mkdir -p "$STAGE_DIR/var" "$STAGE_DIR/docs"

for item in app rules static deploy pyproject.toml requirements.txt .env.example; do
  if [[ -e "$APP_ROOT/$item" ]]; then
    cp -R "$APP_ROOT/$item" "$STAGE_DIR/"
  fi
done

if [[ -f "$APP_ROOT/docs/DEPLOY_LINUX_INTRANET.md" ]]; then
  cp "$APP_ROOT/docs/DEPLOY_LINUX_INTRANET.md" "$STAGE_DIR/docs/"
fi

if [[ -d "$APP_ROOT/var/compiled_rules" ]]; then
  cp -R "$APP_ROOT/var/compiled_rules" "$STAGE_DIR/var/"
else
  echo "[WARN] var/compiled_rules not found; target server must compile rules before running." >&2
fi

if [[ "$WITH_WHEELS" -eq 1 ]]; then
  mkdir -p "$STAGE_DIR/wheels"
  if command -v pip >/dev/null 2>&1 || "$APP_ROOT/.venv/bin/python" -m pip --version >/dev/null 2>&1; then
    PIP_CMD=("$APP_ROOT/.venv/bin/python" -m pip)
    "${PIP_CMD[@]}" download -r "$APP_ROOT/requirements.txt" \
      --dest "$STAGE_DIR/wheels" \
      --platform "$PLAT" \
      --python-version "$PY_VER" \
      --only-binary=:all:
  else
    echo "[ERROR] pip is required for --with-linux-wheels (or download wheels on a Linux machine with: pip download -r requirements.txt -d wheels)" >&2
    exit 1
  fi
fi

# Strip bytecode caches and OS metadata files
find "$STAGE_DIR" -name "__pycache__" -type d -prune -exec rm -rf {} +
find "$STAGE_DIR" \( -name "*.pyc" -o -name "*.pyo" -o -name ".DS_Store" \) -delete
chmod +x "$STAGE_DIR/deploy/start.sh"

tar -C "$STAGE_PARENT" -czf "$OUTPUT_PATH" prospectus-checker
SIZE_HUMAN="$(du -h "$OUTPUT_PATH" | awk '{print $1}')"
echo "Created release archive: $OUTPUT_PATH ($SIZE_HUMAN)"
