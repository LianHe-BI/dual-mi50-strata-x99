#!/usr/bin/env bash
# Reproducible build of x99-p18-q4lite-v2.2.4 (Strata v0.2.18 + Qwen4-35B-A3B q4_lite Wave 1-5 gfx906 kernels, Root Cause A/B, spill pacing, answer guard, slot-phase telemetry & non-blocking CPU vision / persistent .sve cache + vision binary).
# Uses mixa3607/rocm-gfx906:7.14-complete + $HOME/strata-build-tools (zero pollution of strata-run).
set -euo pipefail

REPO_DIR="${REPO_DIR:-$HOME/strata-0218-q4lite}"
OUT_DIR="${OUT_DIR:-$REPO_DIR/.x99-q4lite-out}"
BUILD_TOOLS="${BUILD_TOOLS:-$HOME/strata-build-tools}"
ROCM_IMAGE="${ROCM_IMAGE:-mixa3607/rocm-gfx906:7.14-complete}"
HIP_ARCH="${HIP_ARCH:-gfx906:sramecc+:xnack-}"
ENGINE_BUILD_SUBDIR="${ENGINE_BUILD_SUBDIR:-build-q4lite-v2}"
VISION_BUILD_SUBDIR="${VISION_BUILD_SUBDIR:-build-vision-906}"
JOBS="${JOBS:-6}"
CLEAN_BUILD="${CLEAN_BUILD:-1}"
BUILD_VISION="${BUILD_VISION:-1}"
BUILD_TESTS="${BUILD_TESTS:-1}"

mkdir -p "$OUT_DIR/bin"

echo "=== [x99-p18-q4lite-v2.2.4 build] ==="
echo "REPO_DIR=$REPO_DIR OUT_DIR=$OUT_DIR HIP_ARCH=$HIP_ARCH JOBS=$JOBS"

docker run --rm --name "strata-build-q4lite-v2-$$" \
  -v "$REPO_DIR:/work" \
  -v "$BUILD_TOOLS:/build-tools:ro" \
  -v "$OUT_DIR:/out" \
  -e "HIP_ARCH=$HIP_ARCH" \
  -e "JOBS=$JOBS" \
  -e "ENGINE_BUILD_SUBDIR=$ENGINE_BUILD_SUBDIR" \
  -e "VISION_BUILD_SUBDIR=$VISION_BUILD_SUBDIR" \
  -e "CLEAN_BUILD=$CLEAN_BUILD" \
  -e "BUILD_VISION=$BUILD_VISION" \
  -e "BUILD_TESTS=$BUILD_TESTS" \
  -e "HOST_UID=$(id -u)" \
  -e "HOST_GID=$(id -g)" \
  "$ROCM_IMAGE" \
  bash -euo pipefail -c '
    EXTRA_PATH=""
    for d in /build-tools/lib/python*/site-packages/cmake/data/bin /build-tools/lib/python*/site-packages/ninja/data/bin; do
      [ -d "$d" ] && EXTRA_PATH="${EXTRA_PATH:+${EXTRA_PATH}:}$d"
    done
    export PATH="${EXTRA_PATH:+${EXTRA_PATH}:}/build-tools/bin:$PATH"
    cmake --version | head -n 1
    ninja --version
    /opt/rocm/llvm/bin/clang++ --version | head -n 1

    echo "--- [1/3] Configure & build Strata Engine ($HIP_ARCH Release, -j $JOBS) ---"
    cmake -S /work/engine -B "/work/$ENGINE_BUILD_SUBDIR" -G Ninja \
      -DCMAKE_BUILD_TYPE=Release \
      -DSTRATA_HIP_GFX906=ON -DSTRATA_GEOMETRY=q4_lite \
      -DCMAKE_HIP_ARCHITECTURES="$HIP_ARCH" \
      -DSTRATA_BUILD_TESTS="$( [ "$BUILD_TESTS" = "1" ] && echo ON || echo OFF )" \
      -DSTRATA_BUILD_CONVERSATION_TESTS="$( [ "$BUILD_TESTS" = "1" ] && echo ON || echo OFF )" \
      -DCMAKE_C_COMPILER=/opt/rocm/llvm/bin/clang \
      -DCMAKE_CXX_COMPILER=/opt/rocm/llvm/bin/clang++ \
      -DCMAKE_HIP_COMPILER=/opt/rocm/llvm/bin/clang++
    if [ "$BUILD_TESTS" = "1" ]; then
      cmake --build "/work/$ENGINE_BUILD_SUBDIR" --target strata native_expert_bench conversation_{cache,buffer_pool,segment_pool,split_failure,memory,file,spill}_test -j "$JOBS"
      ctest --test-dir "/work/$ENGINE_BUILD_SUBDIR" -R "^conversation_(cache|buffer_pool|segment_pool|split_failure|memory|file|spill)_test$" --output-on-failure --no-tests=error --timeout 240
    else
      cmake --build "/work/$ENGINE_BUILD_SUBDIR" --target strata -j "$JOBS"
    fi

    if [ "$BUILD_VISION" = "1" ]; then
      echo "--- [2/3] Configure & build Strata Vision (own-tower AVX2 CPU + HIP binary, -j $JOBS) ---"
      cmake -S /work/terminal/tools/vision -B "/work/$VISION_BUILD_SUBDIR" -G Ninja \
        -DCMAKE_BUILD_TYPE=Release \
        -DSTRATA_VISION_HIP=ON \
        -DSTRATA_VISION_HIP_ARCHS=gfx906 \
        -DCMAKE_C_COMPILER=/opt/rocm/llvm/bin/clang \
        -DCMAKE_CXX_COMPILER=/opt/rocm/llvm/bin/clang++ \
        -DCMAKE_HIP_COMPILER=/opt/rocm/llvm/bin/clang++
      cmake --build "/work/$VISION_BUILD_SUBDIR" --target strata-vision -j "$JOBS"
    else
      echo "--- [2/3] Skipping Strata Vision (BUILD_VISION=0) ---"
    fi

    echo "--- [3/3] Stage binaries ---"
    find_bin() {
      for p in "$@"; do
        if [ -x "$p" ]; then echo "$p"; return 0; fi
      done
      echo "ERROR: none of ($*) found" >&2
      return 1
    }
    STRATA_BIN=$(find_bin "/work/$ENGINE_BUILD_SUBDIR/strata" "/work/$ENGINE_BUILD_SUBDIR/bin/strata")
    cp -f "$STRATA_BIN" /out/bin/strata-x99-q4lite
    chmod 755 /out/bin/strata-x99-q4lite
    if [ "$BUILD_VISION" = "1" ]; then
      VISION_BIN=$(find_bin \
        "/work/$VISION_BUILD_SUBDIR/bin/strata-vision-hip" \
        "/work/$VISION_BUILD_SUBDIR/strata-vision-hip" \
        "/work/$VISION_BUILD_SUBDIR/bin/strata-vision" \
        "/work/$VISION_BUILD_SUBDIR/strata-vision")
      cp -f "$VISION_BIN" /out/bin/strata-vision-x99-hip
      chmod 755 /out/bin/strata-vision-x99-hip
    fi
    ls -lh /out/bin/
    chown -R "${HOST_UID}:${HOST_GID}" /out 2>/dev/null || true
    if [ "$CLEAN_BUILD" = "1" ]; then
      rm -rf "/work/$ENGINE_BUILD_SUBDIR" "/work/$VISION_BUILD_SUBDIR"
    fi
  '

echo "=== BUILD DONE: $OUT_DIR/bin ==="
