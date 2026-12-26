#!/usr/bin/env bash
# Set up the 100% offline, zero-AGPL/GPL/LGPL Python .venv and 8 Apache-2.0 ONNX models for x99-doc-router.
# Run as the regular service user (WITHOUT sudo), then install the systemd unit with:
#   sudo bash ./install-fresh-ubuntu.sh --doc-router
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
SVC_HOME="${SVC_HOME:-$HOME}"
DATA_DIR="${DATA_DIR:-$SVC_HOME/strata-data}"
SVC_DIR="${SVC_DIR:-$SVC_HOME/services/x99-doc-router}"
MODEL_DIR="${MODEL_DIR:-$DATA_DIR/models/doc-router}"
PIP_INDEX_URL="${PIP_INDEX_URL:-}"
OFFLINE_MODELS="${OFFLINE_MODELS:-0}"
ALLOW_ROOT="${ALLOW_ROOT:-0}"
DRY_RUN=0

for arg in "$@"; do
  case "$arg" in
    --dry-run) DRY_RUN=1 ;;
    -h|--help)
      echo "Usage: [PIP_INDEX_URL=...] [OFFLINE_MODELS=1] [DATA_DIR=...] bash $0 [--dry-run]" >&2
      exit 0
      ;;
    *) echo "Unknown argument: $arg" >&2; exit 2 ;;
  esac
done

if [ "$(id -u)" -eq 0 ] && [ "$ALLOW_ROOT" != "1" ] && [ "$DRY_RUN" != "1" ]; then
  echo "ERROR: run setup-doc-router.sh as the regular service user (without sudo) so .venv and models are not owned by root (pass ALLOW_ROOT=1 to override)." >&2
  exit 1
fi

run_cmd() {
  if [ "$DRY_RUN" = "1" ]; then
    echo "[dry-run] $*"
  else
    "$@"
  fi
}

echo "=== [x99-doc-router] Setting up isolated zero-AGPL/GPL/LGPL .venv & offline ONNX models ==="
echo "  SVC_DIR   : $SVC_DIR"
echo "  MODEL_DIR : $MODEL_DIR"

run_cmd mkdir -p "$SVC_DIR/tests" "$MODEL_DIR"

for f in app.py config.py engines.py image_preprocess.py native_parsers.py openai_proxy.py router.py requirements.txt MANIFEST.json config.json.tmpl; do
  if [ "$SCRIPT_DIR/$f" != "$SVC_DIR/$f" ]; then
    run_cmd install -m 644 "$SCRIPT_DIR/$f" "$SVC_DIR/$f"
  fi
done
for fx in download_models.py setup-doc-router.sh; do
  if [ "$SCRIPT_DIR/$fx" != "$SVC_DIR/$fx" ]; then
    run_cmd install -m 755 "$SCRIPT_DIR/$fx" "$SVC_DIR/$fx"
  fi
done
if [ "$SCRIPT_DIR/tests/test_doc_router.py" != "$SVC_DIR/tests/test_doc_router.py" ]; then
  run_cmd install -m 644 "$SCRIPT_DIR/tests/test_doc_router.py" "$SVC_DIR/tests/test_doc_router.py"
fi

if [ ! -f "$SVC_DIR/config.json" ]; then
  if [ "$DRY_RUN" = "1" ]; then
    echo "[dry-run] render $SCRIPT_DIR/config.json.tmpl -> $SVC_DIR/config.json (DATA_DIR=$DATA_DIR)"
  else
    sed -e "s|__DATA_DIR__|$DATA_DIR|g" "$SCRIPT_DIR/config.json.tmpl" > "$SVC_DIR/config.json"
  fi
fi

if [ ! -x "$SVC_DIR/.venv/bin/python" ]; then
  HOST_PY="/usr/bin/python3"
  [ -x "$HOST_PY" ] || HOST_PY="python3"
  run_cmd nice -n 10 "$HOST_PY" -m venv "$SVC_DIR/.venv"
fi

PIP="$SVC_DIR/.venv/bin/pip"
PY="$SVC_DIR/.venv/bin/python"
PIP_ARGS=(--timeout 60 --retries 3)
if [ -n "$PIP_INDEX_URL" ]; then
  PIP_ARGS+=(-i "$PIP_INDEX_URL")
fi

run_cmd nice -n 10 "$PIP" install --upgrade pip wheel "${PIP_ARGS[@]}"
run_cmd nice -n 10 "$PIP" install -r "$SVC_DIR/requirements.txt" "${PIP_ARGS[@]}"

# Strip transitive non-headless opencv-python (Qt5 LGPL) pulled by rapidocr and enforce pure opencv-python-headless
if [ "$DRY_RUN" = "1" ]; then
  echo "[dry-run] $PIP uninstall -y opencv-python && $PIP install --force-reinstall --no-deps opencv-python-headless==5.1.0.95"
else
  "$PIP" uninstall -y opencv-python >/dev/null 2>&1 || true
  nice -n 10 "$PIP" install --force-reinstall --no-deps "opencv-python-headless==5.1.0.95" "${PIP_ARGS[@]}"
fi

if [ "$DRY_RUN" = "0" ]; then
  echo "=== Verifying zero AGPL/GPL/LGPL / zero Qt5 / zero PyTorch in .venv ==="
  "$PY" -B - << 'PYEOF'
import importlib.metadata as md, importlib.util
from pathlib import Path
import cv2

assert importlib.util.find_spec("torch") is None, "Unexpected torch installed!"
assert importlib.util.find_spec("pymupdf") is None and importlib.util.find_spec("fitz") is None, "Unexpected PyMuPDF installed!"
assert importlib.util.find_spec("pypdfium2") is not None, "pypdfium2 missing!"
qt = list(Path(cv2.__file__).resolve().parent.parent.rglob("*Qt5*"))
assert not qt, f"Unexpected Qt5 shared libs found: {qt}"

bad = []
for d in md.distributions():
    name = d.metadata.get("Name") or "?"
    author = d.metadata.get("Author") or d.metadata.get("Author-email") or ""
    lic = (d.metadata.get("License-Expression") or "") + " " + (d.metadata.get("License") or "")[:250]
    cls = " ".join(c for c in d.metadata.get_all("Classifier", []) if "License ::" in c)
    blob = f"{name} {author} {lic} {cls}".upper()
    if any(k in blob for k in ("AGPL", "GPL", "LGPL", "ARTIFEX", "MUPDF")):
        bad.append((name, d.version))
assert not bad, f"AGPL/GPL/LGPL/Artifex packages detected: {bad}"
print(f"OK: {len(list(md.distributions()))} packages, 0 AGPL/GPL/LGPL, 0 Qt5, 0 PyTorch, cv2={cv2.__version__}")
PYEOF
fi

if [ "$OFFLINE_MODELS" = "1" ]; then
  run_cmd "$PY" -B "$SVC_DIR/download_models.py" --manifest "$SVC_DIR/MANIFEST.json" --dest "$MODEL_DIR" --verify-only
else
  run_cmd "$PY" -B "$SVC_DIR/download_models.py" --manifest "$SVC_DIR/MANIFEST.json" --dest "$MODEL_DIR"
fi

echo ""
echo "=== x99-doc-router user-space setup complete ==="
echo "Next steps:"
echo "  1) Run air-gapped 14/14 self-test:  $PY -B $SVC_DIR/tests/test_doc_router.py"
echo "  2) Install & start systemd service: sudo bash ./install-fresh-ubuntu.sh --doc-router"
echo "  3) Register New API Channel 2:      model=qwen4-35b-a3b-doc -> http://127.0.0.1:8095 (ModelPrice=0)"
