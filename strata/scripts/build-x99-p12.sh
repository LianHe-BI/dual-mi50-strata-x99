#!/usr/bin/env bash
# Reproducible build of the full x99 P12 stack (engine + vision + parity + ASan/UBSan conversation tests).
# Uses mixa3607/rocm-gfx906:7.14-complete + $HOME/strata-build-tools (zero pollution of strata-run).
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
REPO_DIR="${REPO_DIR:-$(cd "$SCRIPT_DIR/../.." && pwd)}"
OUT_DIR="${OUT_DIR:-$REPO_DIR/.x99-out}"
BUILD_TOOLS="${BUILD_TOOLS:-$HOME/strata-build-tools}"
ROCM_IMAGE="${ROCM_IMAGE:-mixa3607/rocm-gfx906:7.14-complete}"
HIP_ARCH="${HIP_ARCH:-gfx906:sramecc+:xnack-}"
ENGINE_BUILD_SUBDIR="${ENGINE_BUILD_SUBDIR:-build-906-full}"
VISION_BUILD_SUBDIR="${VISION_BUILD_SUBDIR:-build-vision-906-full}"
JOBS="${JOBS:-3}"
RUN_ASAN_TESTS="${RUN_ASAN_TESTS:-1}"
CLEAN_BUILD="${CLEAN_BUILD:-1}"

mkdir -p "$OUT_DIR/bin"

echo "=== [x99-p12 build] ==="
echo "REPO_DIR=$REPO_DIR"
echo "OUT_DIR=$OUT_DIR"
echo "ROCM_IMAGE=$ROCM_IMAGE"
echo "HIP_ARCH=$HIP_ARCH JOBS=$JOBS RUN_ASAN_TESTS=$RUN_ASAN_TESTS CLEAN_BUILD=$CLEAN_BUILD"

docker run --rm --name "strata-build-x99-full-$$" \
  --cap-add=SYS_PTRACE \
  -v "$REPO_DIR:/work" \
  -v "$BUILD_TOOLS:/build-tools:ro" \
  -v "$OUT_DIR:/out" \
  -e "HIP_ARCH=$HIP_ARCH" \
  -e "JOBS=$JOBS" \
  -e "ENGINE_BUILD_SUBDIR=$ENGINE_BUILD_SUBDIR" \
  -e "VISION_BUILD_SUBDIR=$VISION_BUILD_SUBDIR" \
  -e "RUN_ASAN_TESTS=$RUN_ASAN_TESTS" \
  -e "CLEAN_BUILD=$CLEAN_BUILD" \
  -e "HOST_UID=$(id -u)" \
  -e "HOST_GID=$(id -g)" \
  "$ROCM_IMAGE" \
  bash -euo pipefail -c '
    EXTRA_PATH=""
    for d in /build-tools/lib/python*/site-packages/cmake/data/bin /build-tools/lib/python*/site-packages/ninja/data/bin; do
      [ -d "$d" ] && EXTRA_PATH="${EXTRA_PATH:+${EXTRA_PATH}:}$d"
    done
    export PATH="${EXTRA_PATH:+${EXTRA_PATH}:}/build-tools/bin:$PATH"
    echo "--- Tool versions ---"
    cmake --version | head -n 1
    ninja --version
    /opt/rocm/llvm/bin/clang++ --version | head -n 1

    if [ "$RUN_ASAN_TESTS" = "1" ]; then
      echo "--- [1/4] ASan + UBSan conversation cache unit tests ---"
      CXX=/opt/rocm/llvm/bin/clang++
      FLAGS="-std=c++20 -O1 -g -fsanitize=address,undefined -fno-omit-frame-pointer -I/work/engine/include"
      mkdir -p /tmp/conv-asan
      $CXX $FLAGS /work/engine/src/core/conversation_cache_test.cpp -pthread -o /tmp/conv-asan/conversation_cache_test
      $CXX $FLAGS /work/engine/src/core/conversation_file_test.cpp /work/engine/src/core/conversation_file.cpp -pthread -o /tmp/conv-asan/conversation_file_test
      $CXX $FLAGS /work/engine/src/core/conversation_spill_test.cpp /work/engine/src/core/conversation_file.cpp -pthread -o /tmp/conv-asan/conversation_spill_test
      $CXX $FLAGS /work/engine/src/core/conversation_memory_test.cpp /work/engine/src/core/conversation_memory.cpp -pthread -o /tmp/conv-asan/conversation_memory_test
      $CXX $FLAGS /work/engine/tests/program/batch_read_test.cpp -o /tmp/conv-asan/batch_read_test
      export ASAN_OPTIONS=detect_leaks=1:halt_on_error=1
      export UBSAN_OPTIONS=print_stacktrace=1:halt_on_error=1
      /tmp/conv-asan/conversation_cache_test
      /tmp/conv-asan/conversation_file_test
      /tmp/conv-asan/conversation_spill_test
      /tmp/conv-asan/conversation_memory_test
      /tmp/conv-asan/batch_read_test
    fi

    echo "--- [2/4] Configure & build Strata Engine ($HIP_ARCH Release, -j $JOBS) ---"
    cmake -S /work/engine -B "/work/$ENGINE_BUILD_SUBDIR" -G Ninja \
      -DCMAKE_BUILD_TYPE=Release \
      -DSTRATA_HIP_GFX906=ON \
      -DCMAKE_HIP_ARCHITECTURES="$HIP_ARCH" \
      -DSTRATA_BUILD_TESTS=ON \
      -DSTRATA_BUILD_CONVERSATION_TESTS=OFF \
      -DCMAKE_C_COMPILER=/opt/rocm/llvm/bin/clang \
      -DCMAKE_CXX_COMPILER=/opt/rocm/llvm/bin/clang++ \
      -DCMAKE_HIP_COMPILER=/opt/rocm/llvm/bin/clang++
    cmake --build "/work/$ENGINE_BUILD_SUBDIR" --target strata qsa_prompt_attn_parity -j "$JOBS"

    echo "--- [3/4] Configure & build Strata Vision HIP (gfx906 Release, -j $JOBS) ---"
    cmake -S /work/terminal/tools/vision -B "/work/$VISION_BUILD_SUBDIR" -G Ninja \
      -DCMAKE_BUILD_TYPE=Release \
      -DSTRATA_VISION_HIP=ON \
      -DSTRATA_VISION_HIP_ARCHS=gfx906 \
      -DCMAKE_C_COMPILER=/opt/rocm/llvm/bin/clang \
      -DCMAKE_CXX_COMPILER=/opt/rocm/llvm/bin/clang++ \
      -DCMAKE_HIP_COMPILER=/opt/rocm/llvm/bin/clang++
    cmake --build "/work/$VISION_BUILD_SUBDIR" --target strata-vision -j "$JOBS"

    echo "--- [4/4] Stage binaries & verify linkage ---"
    find_bin() {
      for p in "$@"; do
        if [ -x "$p" ]; then echo "$p"; return 0; fi
      done
      echo "ERROR: none of ($*) found" >&2
      return 1
    }
    STRATA_BIN=$(find_bin "/work/$ENGINE_BUILD_SUBDIR/strata" "/work/$ENGINE_BUILD_SUBDIR/bin/strata")
    PARITY_BIN=$(find_bin "/work/$ENGINE_BUILD_SUBDIR/qsa_prompt_attn_parity" "/work/$ENGINE_BUILD_SUBDIR/bin/qsa_prompt_attn_parity")
    VISION_BIN=$(find_bin \
      "/work/$VISION_BUILD_SUBDIR/bin/strata-vision-hip" \
      "/work/$VISION_BUILD_SUBDIR/strata-vision-hip" \
      "/work/$VISION_BUILD_SUBDIR/bin/strata-vision" \
      "/work/$VISION_BUILD_SUBDIR/strata-vision")
    cp -f "$STRATA_BIN" /out/bin/strata-x99-p12-full
    cp -f "$PARITY_BIN" /out/bin/qsa_prompt_attn_parity
    cp -f "$VISION_BIN" /out/bin/strata-vision-x99-hip
    chmod 755 /out/bin/strata-x99-p12-full /out/bin/qsa_prompt_attn_parity /out/bin/strata-vision-x99-hip
    ls -lh /out/bin/
    echo "ldd strata-x99-p12-full (hip/rocblas):"
    ldd /out/bin/strata-x99-p12-full | grep -iE "hip|rocblas|amd" || true
    echo "ldd strata-vision-x99-hip (hip/rocblas):"
    ldd /out/bin/strata-vision-x99-hip | grep -iE "hip|rocblas|amd" || true
    chown -R "${HOST_UID}:${HOST_GID}" /out 2>/dev/null || true
    if [ "$CLEAN_BUILD" = "1" ]; then
      echo "--- Cleaning temporary build dirs inside container to preserve host permissions & disk ---"
      rm -rf "/work/$ENGINE_BUILD_SUBDIR" "/work/$VISION_BUILD_SUBDIR"
    fi
  '

echo "=== BUILD DONE: $OUT_DIR/bin ==="
