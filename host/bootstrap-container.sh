#!/usr/bin/env bash
# Create the persistent `strata-run` ROCm 7.14 gfx906 runtime container and populate tuning + pylibs for both routes.
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
BUNDLE_DIR="$(cd "$SCRIPT_DIR/.." && pwd)"
DATA_DIR="${DATA_DIR:-$HOME/strata-data}"
STRATA_DIR="${STRATA_DIR:-$HOME/strata}"
CONTAINER_NAME="${STRATA_CONTAINER:-strata-run}"
ROCM_IMAGE="${ROCM_IMAGE:-mixa3607/rocm-gfx906:7.14-complete}"
DRY_RUN="${DRY_RUN:-0}"

run_cmd() {
  if [ "$DRY_RUN" = "1" ]; then
    echo "[dry-run] $*"
  else
    "$@"
  fi
}

echo "=== [bootstrap-container] ==="
echo "DATA_DIR=$DATA_DIR STRATA_DIR=$STRATA_DIR CONTAINER=$CONTAINER_NAME IMAGE=$ROCM_IMAGE"

run_cmd mkdir -p \
  "$DATA_DIR/models/IQ3_S" \
  "$DATA_DIR/models/vision" \
  "$DATA_DIR/models/qwen4-35b-a3b" \
  "$DATA_DIR/mtp/rt" \
  "$DATA_DIR/pack-coder" \
  "$DATA_DIR/tuning" \
  "$DATA_DIR/pylibs" \
  "$DATA_DIR/config" \
  "$DATA_DIR/conversation-spill" \
  "$DATA_DIR/conversation-spill-q4lite" \
  "$DATA_DIR/releases" \
  "$STRATA_DIR/data"

echo "--- Staging rocBLAS tuning tables, expert profiles, and strata_tokenizer.py ---"
run_cmd cp -p "$BUNDLE_DIR/strata/tuning/gfx906-rocblas-5.5.0.cd957402309.txt" "$DATA_DIR/tuning/"
run_cmd cp -p "$BUNDLE_DIR/strata/tuning/q4lite-gfx906-rocblas-5.5.0.cd957402309.txt" "$DATA_DIR/tuning/"
run_cmd cp -p "$BUNDLE_DIR/strata/tuning/expert-profile.bin" "$STRATA_DIR/data/"
run_cmd cp -p "$BUNDLE_DIR/strata/tuning/expert-profile-q4lite.bin" "$DATA_DIR/models/qwen4-35b-a3b/"
run_cmd cp -p "$BUNDLE_DIR/strata/runtime/strata_tokenizer.py" "$DATA_DIR/pylibs/"

echo "--- Pulling pinned ROCm gfx906 image ---"
run_cmd docker pull "$ROCM_IMAGE"

if [ "$DRY_RUN" = "0" ] && docker ps -a --format '{{.Names}}' | grep -qx "$CONTAINER_NAME"; then
  echo "Container $CONTAINER_NAME already exists; starting it..."
  docker start "$CONTAINER_NAME" >/dev/null
else
  echo "--- Creating persistent container $CONTAINER_NAME ---"
  run_cmd docker run -d \
    --name "$CONTAINER_NAME" \
    --restart unless-stopped \
    --network host \
    --ipc host \
    --security-opt label=disable \
    --ulimit memlock=-1:-1 \
    --device /dev/kfd \
    --device /dev/dri \
    --group-add video \
    -v "$DATA_DIR:/data" \
    -v "$STRATA_DIR:/strata" \
    "$ROCM_IMAGE" \
    sleep infinity
fi

echo "--- Installing Python runtime dependencies into $DATA_DIR/pylibs ---"
run_cmd docker exec "$CONTAINER_NAME" python3 -m pip install \
  --no-cache-dir --upgrade --target /data/pylibs \
  pillow==13.0.0 regex==2026.9.29 jinja2 markupsafe

echo "=== bootstrap-container complete ==="
