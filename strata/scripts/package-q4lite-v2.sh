#!/usr/bin/env bash
# Assemble versioned release directory $DATA_DIR/releases/x99-p18-q4lite-v2.2.4/ without touching QFN $DATA_DIR/current.
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
BUNDLE_STRATA="$(cd "$SCRIPT_DIR/.." && pwd)"
REPO_DIR="${REPO_DIR:-$HOME/strata-0218-q4lite}"
OUT_DIR="${OUT_DIR:-$REPO_DIR/.x99-q4lite-out}"
DATA_DIR="${DATA_DIR:-$HOME/strata-data}"
VERSION="${VERSION:-x99-p18-q4lite-v2.2.4}"
BUILD_VISION="${BUILD_VISION:-1}"
REL_DIR="$DATA_DIR/releases/$VERSION"

if [ ! -x "$OUT_DIR/bin/strata-x99-q4lite" ]; then
  echo "ERROR: missing built binary $OUT_DIR/bin/strata-x99-q4lite (run build-q4lite-v2.sh first)" >&2
  exit 1
fi
VISION_SRC=""
if [ -x "$OUT_DIR/bin/strata-vision-x99-hip" ]; then
  VISION_SRC="$OUT_DIR/bin/strata-vision-x99-hip"
elif [ "$BUILD_VISION" = "1" ]; then
  echo "ERROR: missing built binary $OUT_DIR/bin/strata-vision-x99-hip (run build-q4lite-v2.sh first)" >&2
  exit 1
elif [ -x "$DATA_DIR/releases/x99-p18-v1.0/bin/strata-vision-x99-hip" ]; then
  VISION_SRC="$DATA_DIR/releases/x99-p18-v1.0/bin/strata-vision-x99-hip"
  echo "Notice: BUILD_VISION=0; reusing existing $VISION_SRC"
elif [ -x "$DATA_DIR/current/bin/strata-vision-x99-hip" ]; then
  VISION_SRC="$DATA_DIR/current/bin/strata-vision-x99-hip"
  echo "Notice: BUILD_VISION=0; reusing existing $VISION_SRC"
elif [ "${ALLOW_NO_VISION:-0}" != "1" ] && grep -Eq '^[[:space:]]*VISION_ENABLE=1([[:space:]]|#|$)' "$BUNDLE_STRATA/profiles/q4lite-par4-512k.env"; then
  echo "ERROR: BUILD_VISION=0 and no reusable strata-vision-x99-hip binary was found, while default profile enables VISION_ENABLE=1." >&2
  echo "       Rebuild with BUILD_VISION=1, place an existing strata-vision-x99-hip in $OUT_DIR/bin/, or pass ALLOW_NO_VISION=1 (and set VISION_ENABLE=0)." >&2
  exit 1
fi

TMP_REL="$DATA_DIR/releases/.${VERSION}.staging.$$"
rm -rf "$TMP_REL"
mkdir -p "$TMP_REL/bin" "$TMP_REL/serve" "$TMP_REL/profiles" "$TMP_REL/scripts" "$DATA_DIR/tuning"

cp -p "$OUT_DIR/bin/strata-x99-q4lite" "$TMP_REL/bin/"
if [ -n "$VISION_SRC" ]; then
  cp -p "$VISION_SRC" "$TMP_REL/bin/strata-vision-x99-hip"
fi
chmod 755 "$TMP_REL/bin/"*

python3 - "$REPO_DIR/terminal" "$TMP_REL/serve" <<'PY'
import fnmatch, pathlib, shutil, sys
src, dst = pathlib.Path(sys.argv[1]), pathlib.Path(sys.argv[2])
skip_top = {"tests", "tools", "__pycache__", ".pytest_cache"}
for item in sorted(src.iterdir()):
    if item.name in skip_top or item.name.startswith(".") or fnmatch.fnmatch(item.name, "*.bak-*"):
        continue
    target = dst / item.name
    if item.is_dir():
        shutil.copytree(item, target, ignore=shutil.ignore_patterns("__pycache__", "*.pyc", "*.pyo", ".git", "*.bak-*"))
    else:
        shutil.copy2(item, target)
# Stage Qwen4 runtime tokenizer/reader modules imported via sys.path.insert(0, ROOT / "tools") in serve/server.py
tools_src = src / "tools"
if tools_src.is_dir():
    tools_dst = dst / "tools"
    tools_dst.mkdir(parents=True, exist_ok=True)
    for mod in ("strata_tokenizer.py", "gguf_reader.py"):
        mp = tools_src / mod
        if mp.is_file():
            shutil.copy2(mp, tools_dst / mod)
PY

cp -p "$BUNDLE_STRATA/profiles/q4lite-par4-512k.env" "$TMP_REL/profiles/"
cp -p "$BUNDLE_STRATA/scripts/strata-q4lite.sh" "$TMP_REL/scripts/"
cp -p "$BUNDLE_STRATA/scripts/switch_newapi_model.py" "$TMP_REL/scripts/"
cp -p "$BUNDLE_STRATA/scripts/verify_q4lite_v2_prod.py" "$TMP_REL/scripts/"
cp -p "$BUNDLE_STRATA/scripts/verify_q4lite_spill.py" "$TMP_REL/scripts/"
if [ -f "$BUNDLE_STRATA/scripts/test_verify_q4lite_scripts.py" ]; then
  cp -p "$BUNDLE_STRATA/scripts/test_verify_q4lite_scripts.py" "$TMP_REL/scripts/"
fi
chmod 755 "$TMP_REL/scripts/strata-q4lite.sh" "$TMP_REL/scripts/verify_q4lite_v2_prod.py"

cp -p "$BUNDLE_STRATA/tuning/q4lite-gfx906-rocblas-5.5.0.cd957402309.txt" "$DATA_DIR/tuning/"

(
  cd "$TMP_REL"
  find bin profiles scripts serve -type f ! -name "*.pyc" ! -name "*.pyo" ! -path "*/__pycache__/*" ! -name "*.bak-*" | sort | xargs sha256sum > SHA256SUMS
  sha256sum -c --quiet SHA256SUMS
)

rm -rf "${REL_DIR}.old"
[ -d "$REL_DIR" ] && mv "$REL_DIR" "${REL_DIR}.old"
mv "$TMP_REL" "$REL_DIR"
rm -rf "${REL_DIR}.old"

echo "=== PACKAGE COMPLETE: $REL_DIR ==="
