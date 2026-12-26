#!/usr/bin/env bash
# Unified dual-route phased installer for Ubuntu 24.04 dual-MI50 (gfx906) Strata servers.
# Supports selecting Route A (Qwen3.8-Flash-Next IQ3_S), Route B (Qwen4-35B-A3B UD-Q4_K_XL), or both side-by-side.
#
# Usage:
#   bash ./install-fresh-ubuntu.sh --preflight
#   sudo bash ./install-fresh-ubuntu.sh --host [--dry-run]
#   bash ./install-fresh-ubuntu.sh --container [--dry-run]
#   bash ./install-fresh-ubuntu.sh --build --route qwen4-35b|qfn|both [--dry-run]
#   sudo MONITOR_BIND=<Tailscale_or_LAN_IP> bash ./install-fresh-ubuntu.sh --services [--dry-run]
#   sudo bash ./install-fresh-ubuntu.sh --doc-router [--dry-run]   # Optional offline document routing sidecar (v2.2.5)
set -euo pipefail

BUNDLE_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
SVC_USER="${SVC_USER:-${SUDO_USER:-${USER:-$(id -un)}}}"
SVC_GROUP="${SVC_GROUP:-$(id -gn "$SVC_USER" 2>/dev/null || echo "$SVC_USER")}"
SVC_HOME="${SVC_HOME:-$(eval echo "~$SVC_USER")}"
DATA_DIR="${DATA_DIR:-$SVC_HOME/strata-data}"
STRATA_DIR="${STRATA_DIR:-$SVC_HOME/strata}"
REPO_DIR_QFN="${REPO_DIR_QFN:-$SVC_HOME/strata-0218}"
REPO_DIR_Q4LITE="${REPO_DIR_Q4LITE:-$SVC_HOME/strata-0218-q4lite}"
BUILD_TOOLS="${BUILD_TOOLS:-$SVC_HOME/strata-build-tools}"
REPO_URL="${REPO_URL:-https://github.com/Niko1221/Strata.git}"
MONITOR_BIND="${MONITOR_BIND:-127.0.0.1}"
HIP_ARCH="${HIP_ARCH:-gfx906:sramecc+:xnack-}"
JOBS="${JOBS:-6}"
ROUTE="${ROUTE:-qwen4-35b}"
BUILD_VISION="${BUILD_VISION:-1}"
BUILD_TESTS="${BUILD_TESTS:-1}"
DRY_RUN=0

DO_PREFLIGHT=0
DO_HOST=0
DO_CONTAINER=0
DO_BUILD=0
DO_SERVICES=0
DO_DOC_ROUTER=0

usage() {
  cat >&2 <<EOF
Usage: $0 [--preflight] [--host] [--container] [--build] [--services] [--doc-router] [--route qwen4-35b|qfn|both] [--dry-run]

Routes for --build:
  qwen4-35b  Build & package Route B (x99-p18-q4lite-v2.2.4, Qwen4-35B-A3B UD-Q4_K_XL, default)
  qfn        Build & package Route A (x99-p18-v1.0, Qwen3.8-Flash-Next IQ3_S)
  both       Build & package both isolated releases side-by-side for one-command switching

Optional v2.2.5 sidecar:
  --doc-router  Install & start x99-doc-router.service (127.0.0.1:8095 -> 127.0.0.1:8080, 100% offline, 0 AGPL/GPL/LGPL).
                Run 'bash ./services/x99-doc-router/setup-doc-router.sh' as regular user first to create .venv & fetch ONNX models.
EOF
}

if [ $# -eq 0 ]; then
  usage
  exit 2
fi

while [ $# -gt 0 ]; do
  case "$1" in
    --preflight) DO_PREFLIGHT=1 ;;
    --host) DO_HOST=1 ;;
    --container) DO_CONTAINER=1 ;;
    --build) DO_BUILD=1 ;;
    --services) DO_SERVICES=1 ;;
    --doc-router) DO_DOC_ROUTER=1 ;;
    --route)
      shift
      [ $# -gt 0 ] || { echo "ERROR: --route requires a value (qwen4-35b|qfn|both)" >&2; exit 2; }
      ROUTE="$1"
      ;;
    --route=*)
      ROUTE="${1#*=}"
      ;;
    --all)
      echo "ERROR: --all is disabled because --host requires sudo + GRUB reboot, while --container and --build must run as a regular user (without sudo) before downloading models and running sudo --services." >&2
      echo "Run phased steps in order: --preflight -> sudo --host (+ reboot) -> --container -> --build --route <qwen4-35b|qfn|both> -> download/pack models (docs/qfn/01 or docs/qwen4-35b/01) -> sudo MONITOR_BIND=<IP> --services" >&2
      exit 2
      ;;
    --dry-run) DRY_RUN=1 ;;
    -h|--help)
      usage
      exit 0
      ;;
    *) echo "Unknown argument: $1" >&2; exit 2 ;;
  esac
  shift
done

case "$ROUTE" in
  qwen4-35b|qfn|both) ;;
  *) echo "ERROR: invalid --route '$ROUTE' (expected qwen4-35b, qfn, or both)" >&2; exit 2 ;;
esac

run_cmd() {
  if [ "$DRY_RUN" = "1" ]; then
    echo "[dry-run] $*"
  else
    "$@"
  fi
}

render_tmpl() {
  local src="$1" dst="$2"
  if [ "$DRY_RUN" = "1" ]; then
    echo "[dry-run] render $src -> $dst (USER=$SVC_USER HOME=$SVC_HOME DATA_DIR=$DATA_DIR MONITOR_BIND=$MONITOR_BIND)"
    return 0
  fi
  sed \
    -e "s|__SVC_USER__|$SVC_USER|g" \
    -e "s|__SVC_GROUP__|$SVC_GROUP|g" \
    -e "s|__SVC_HOME__|$SVC_HOME|g" \
    -e "s|__DATA_DIR__|$DATA_DIR|g" \
    -e "s|__MONITOR_BIND__|$MONITOR_BIND|g" \
    "$src" > "$dst"
}

ensure_build_tools() {
  if [ ! -x "$BUILD_TOOLS/bin/ninja" ]; then
    HOST_PY="/usr/bin/python3"
    [ -x "$HOST_PY" ] || HOST_PY="python3"
    run_cmd "$HOST_PY" -m venv "$BUILD_TOOLS"
    run_cmd "$BUILD_TOOLS/bin/pip" install --upgrade cmake ninja
  fi
}

build_route_qfn() {
  echo "=== [Route A: Qwen3.8-Flash-Next] Checkout, patch, build & package x99-p18-v1.0 ==="
  if [ ! -d "$REPO_DIR_QFN/.git" ]; then
    run_cmd git clone "$REPO_URL" "$REPO_DIR_QFN"
    run_cmd git -C "$REPO_DIR_QFN" checkout -b x99-p18-v1.0 6e38f588a
    run_cmd git -C "$REPO_DIR_QFN" -c user.name=repro -c user.email=repro@localhost am --keep-cr "$BUNDLE_DIR/strata/patches/x99-p18-full-v1.0.patch"
    run_cmd git -C "$REPO_DIR_QFN" -c user.name=repro -c user.email=repro@localhost tag -fa x99-p18-v1.0 -m "x99 P18 Full v1.0"
  else
    echo "QFN repo already exists at $REPO_DIR_QFN; verifying x99-p18-v1.0 patch signature..."
    if [ "${ALLOW_EXISTING_REPO:-0}" != "1" ] && ! grep -rq 'STRATA_PF_QKV_H16' "$REPO_DIR_QFN/engine" 2>/dev/null; then
      echo "ERROR: existing repo $REPO_DIR_QFN does not appear to have x99-p18-full-v1.0.patch applied (missing STRATA_PF_QKV_H16)." >&2
      echo "       Move or remove $REPO_DIR_QFN before re-running --build --route qfn (or pass ALLOW_EXISTING_REPO=1 to override)." >&2
      exit 1
    fi
  fi
  ensure_build_tools
  run_cmd env REPO_DIR="$REPO_DIR_QFN" JOBS="$JOBS" HIP_ARCH="$HIP_ARCH" RUN_ASAN_TESTS="$BUILD_TESTS" CLEAN_BUILD=1 BUILD_TOOLS="$BUILD_TOOLS" \
    bash "$BUNDLE_DIR/strata/scripts/build-x99-p12.sh"
  run_cmd env REPO_DIR="$REPO_DIR_QFN" DATA_DIR="$DATA_DIR" VERSION="x99-p18-v1.0" HIP_ARCH="$HIP_ARCH" \
    bash "$BUNDLE_DIR/strata/scripts/package-x99-p12.sh"
}

build_route_q4lite() {
  echo "=== [Route B: Qwen4-35B-A3B] Checkout, patch, build & package x99-p18-q4lite-v2.2.4 ==="
  if [ ! -d "$REPO_DIR_Q4LITE/.git" ]; then
    run_cmd git clone "$REPO_URL" "$REPO_DIR_Q4LITE"
    run_cmd git -C "$REPO_DIR_Q4LITE" checkout -b x99-p18-q4lite-v2.2.4 6e38f588a
    run_cmd git -C "$REPO_DIR_Q4LITE" apply "$BUNDLE_DIR/strata/patches/x99-p18-q4lite-v2.2.4.patch"
    run_cmd git -C "$REPO_DIR_Q4LITE" add -A
    run_cmd git -C "$REPO_DIR_Q4LITE" -c user.name=repro -c user.email=repro@localhost commit -m "Apply x99-p18-q4lite-v2.2.4 patch"
    run_cmd git -C "$REPO_DIR_Q4LITE" -c user.name=repro -c user.email=repro@localhost tag -fa x99-p18-q4lite-v2.2.4 -m "x99 P18 Q4Lite v2.2.4"
  else
    echo "Qwen4-35B repo already exists at $REPO_DIR_Q4LITE; verifying x99-p18-q4lite-v2.2.4 patch signature..."
    if [ "${ALLOW_EXISTING_REPO:-0}" != "1" ] && { ! grep -rq 'STRATA_V22_TOPK_R11' "$REPO_DIR_Q4LITE/engine" 2>/dev/null || ! grep -q 'STRATA_SPILL_WRITE_MBS' "$REPO_DIR_Q4LITE/engine/include/strata/core/conversation_spill.hpp" 2>/dev/null || ! grep -q 'STRATA_PIPED_DECODE_REFILL' "$REPO_DIR_Q4LITE/engine/src/program/generate.cpp" 2>/dev/null || ! grep -q 'answer_repeat_period' "$REPO_DIR_Q4LITE/terminal/serve/server_parts/base.py" 2>/dev/null || ! grep -q 'max_output_tokens_cap' "$REPO_DIR_Q4LITE/terminal/serve/server.py" 2>/dev/null || ! grep -q 'live_by_id' "$REPO_DIR_Q4LITE/terminal/serve/server.py" 2>/dev/null || ! grep -q '_vision_turn' "$REPO_DIR_Q4LITE/terminal/serve/server.py" 2>/dev/null || ! grep -q 'runs_on_cpu' "$REPO_DIR_Q4LITE/terminal/serve/server.py" 2>/dev/null || ! grep -q '_check_context_room' "$REPO_DIR_Q4LITE/terminal/serve/server.py" 2>/dev/null || [ ! -f "$REPO_DIR_Q4LITE/terminal/serve/test_vision_nonblocking_preflight.py" ]; }; then
      echo "ERROR: existing repo $REPO_DIR_Q4LITE does not appear to have x99-p18-q4lite-v2.2.4 applied (missing v2.2.4 concurrency, spill pacing, answer-guard, slot-phase telemetry, or non-blocking vision / persistent cache changes)." >&2
      echo "       Move or remove $REPO_DIR_Q4LITE for a clean build, apply strata/patches/x99-p18-q4lite-v2.2.4-delta.patch on a v2.2.3 checkout (or v2.2.3-delta + v2.2.4-delta on a v2.2.1 checkout), or pass ALLOW_EXISTING_REPO=1." >&2
      exit 1
    fi
  fi
  ensure_build_tools
  run_cmd env REPO_DIR="$REPO_DIR_Q4LITE" JOBS="$JOBS" HIP_ARCH="$HIP_ARCH" CLEAN_BUILD=1 BUILD_TOOLS="$BUILD_TOOLS" BUILD_VISION="$BUILD_VISION" BUILD_TESTS="$BUILD_TESTS" \
    bash "$BUNDLE_DIR/strata/scripts/build-q4lite-v2.sh"
  run_cmd env REPO_DIR="$REPO_DIR_Q4LITE" DATA_DIR="$DATA_DIR" VERSION="x99-p18-q4lite-v2.2.4" BUILD_VISION="$BUILD_VISION" \
    bash "$BUNDLE_DIR/strata/scripts/package-q4lite-v2.sh"
}

if [ "$DO_PREFLIGHT" = "1" ]; then
  echo "=== [1/5] Preflight hardware & OS check ==="
  grep -E '^(PRETTY_NAME|VERSION_ID)=' /etc/os-release 2>/dev/null || true
  echo "Kernel : $(uname -r)"
  echo "CPU    : $(nproc) threads"
  awk '/MemTotal|MemAvailable/ {printf "%-14s %.1f GiB\n", $1, $2/1048576}' /proc/meminfo
  df -h / | tail -n 1
  echo "GPUs (Vega 20 / 1002:66a1):"
  lspci -nn 2>/dev/null | grep -iE '1002:66a1|vega 20|mi50' || echo "  (none detected on this host)"
  for c in /sys/class/drm/card*/device; do
    if [ -r "$c/mem_info_vram_total" ]; then
      vram_gb=$(($(cat "$c/mem_info_vram_total") / 1073741824))
      uid=$(cat "$c/unique_id" 2>/dev/null || echo "n/a")
      echo "  $(basename "$(dirname "$c")"): vram=${vram_gb}GiB unique_id=${uid}"
    fi
  done
  echo "/dev/kfd : $(ls -l /dev/kfd 2>/dev/null || echo 'missing')"
  echo "git      : $(git --version 2>/dev/null || echo 'missing')"
  echo "zstd     : $(zstd --version 2>/dev/null | head -n 1 || echo 'missing')"
  echo "docker   : $(docker --version 2>/dev/null || echo 'missing')"
  echo "node     : $(node --version 2>/dev/null || echo 'missing')"
  echo "python3  : $(python3 --version 2>/dev/null || echo 'missing')"

  PREFLIGHT_FAIL=0
  for req_cmd in git zstd docker python3 curl openssl; do
    if ! command -v "$req_cmd" >/dev/null 2>&1; then
      echo "ERROR: missing required command '$req_cmd' (install prerequisites from docs/00-公共宿主机与网关底座.md first)" >&2
      PREFLIGHT_FAIL=1
    fi
  done
  if command -v docker >/dev/null 2>&1 && ! docker info >/dev/null 2>&1; then
    echo "ERROR: cannot talk to Docker daemon as '${USER:-$(id -un)}' (re-login after 'usermod -aG docker' or start docker.service)" >&2
    PREFLIGHT_FAIL=1
  fi

  if ! command -v node >/dev/null 2>&1; then
    echo "ERROR: Node.js >= 22.5 is required for x99-api-tap (built-in node:sqlite), but 'node' is not installed." >&2
    echo "       Ubuntu 24.04 apt defaults to Node v18.19. Install Node 22 LTS:" >&2
    echo "       curl -fsSL https://deb.nodesource.com/setup_22.x | sudo -E bash - && sudo apt-get install -y nodejs" >&2
    PREFLIGHT_FAIL=1
  else
    NODE_RAW="$(node --version 2>/dev/null || true)"
    NODE_CLEAN="${NODE_RAW#v}"
    NODE_MAJ="${NODE_CLEAN%%.*}"
    NODE_REST="${NODE_CLEAN#*.}"
    NODE_MIN="${NODE_REST%%.*}"
    if ! [ "$NODE_MAJ" -ge 22 ] 2>/dev/null || { [ "$NODE_MAJ" -eq 22 ] && [ "${NODE_MIN:-0}" -lt 5 ]; }; then
      echo "ERROR: Node.js >= 22.5 is required for x99-api-tap (built-in node:sqlite), found ${NODE_RAW:-unknown}." >&2
      echo "       Ubuntu 24.04 apt defaults to Node v18.19. Install Node 22 LTS:" >&2
      echo "       curl -fsSL https://deb.nodesource.com/setup_22.x | sudo -E bash - && sudo apt-get install -y nodejs" >&2
      PREFLIGHT_FAIL=1
    fi
  fi

  if command -v python3 >/dev/null 2>&1; then
    if ! python3 -c 'import numpy, regex' >/dev/null 2>&1; then
      echo "ERROR: host python3 is missing 'numpy' and/or 'regex' (required by strata/tools/qwen4/iq_pack.py & strata_tokenizer.py)." >&2
      echo "       Install with: sudo apt-get install -y python3-numpy python3-regex" >&2
      PREFLIGHT_FAIL=1
    fi
  fi

  if [ "$PREFLIGHT_FAIL" != "0" ]; then
    if [ "$DRY_RUN" = "1" ]; then
      echo "[dry-run] preflight reported missing/outdated host prerequisites above (would abort in non-dry-run mode)." >&2
    else
      echo "Preflight FAILED: fix the missing/outdated prerequisites above before running --host/--container/--build/--services." >&2
      exit 1
    fi
  fi
fi

if [ "$DO_HOST" = "1" ]; then
  echo "=== [2/5] Host sysctl, journald, daily fstrim, and MI50 thermal guard ==="
  run_cmd install -m 644 "$BUNDLE_DIR/host/99-mi50-vm.conf" /etc/sysctl.d/99-mi50-vm.conf
  run_cmd install -m 644 "$BUNDLE_DIR/host/99-autoreboot.conf" /etc/sysctl.d/99-autoreboot.conf
  run_cmd sysctl --system
  run_cmd mkdir -p /etc/systemd/journald.conf.d
  run_cmd install -m 644 "$BUNDLE_DIR/host/99-journald-size.conf" /etc/systemd/journald.conf.d/99-journald-size.conf
  run_cmd systemctl restart systemd-journald
  run_cmd install -m 755 "$BUNDLE_DIR/host/mi50-thermal-guard.sh" /usr/local/sbin/mi50-thermal-guard.sh
  if [ ! -f /etc/mi50-guard.conf ]; then
    run_cmd install -m 644 "$BUNDLE_DIR/host/mi50-guard.conf.example" /etc/mi50-guard.conf
  fi
  run_cmd install -m 644 "$BUNDLE_DIR/host/mi50-guard.service" /etc/systemd/system/mi50-guard.service
  run_cmd install -m 644 "$BUNDLE_DIR/host/mi50-guard.timer" /etc/systemd/system/mi50-guard.timer
  HAS_FSTRIM_TIMER=0
  if command -v systemctl >/dev/null 2>&1 && systemctl list-unit-files fstrim.timer 2>/dev/null | grep -q '^fstrim\.timer'; then
    HAS_FSTRIM_TIMER=1
    run_cmd mkdir -p /etc/systemd/system/fstrim.timer.d
    run_cmd install -m 644 "$BUNDLE_DIR/host/fstrim-daily.conf" /etc/systemd/system/fstrim.timer.d/override.conf
  fi
  run_cmd systemctl daemon-reload
  run_cmd systemctl enable --now mi50-guard.timer
  run_cmd systemctl start mi50-guard.service
  if [ "$HAS_FSTRIM_TIMER" = "1" ]; then
    run_cmd systemctl enable --now fstrim.timer
  else
    echo "Notice: fstrim.timer unit not present on this host; skipped installing and enabling daily fstrim timer."
  fi
  echo "Reminder: verify /etc/default/grub includes 'intel_iommu=off pcie_aspm=off' (see host/grub-dual-mi50.example) and reboot once if updated."
fi

if [ "$DO_CONTAINER" = "1" ]; then
  if [ "$(id -u)" -eq 0 ] && [ "$SVC_USER" != "root" ] && [ "$DRY_RUN" != "1" ]; then
    echo "ERROR: run --container as regular user '$SVC_USER' (without sudo) so $DATA_DIR is not owned by root." >&2
    exit 1
  fi
  echo "=== [3/5] ROCm 7.14 container & runtime data layout ==="
  DRY_RUN="$DRY_RUN" DATA_DIR="$DATA_DIR" STRATA_DIR="$STRATA_DIR" \
    bash "$BUNDLE_DIR/host/bootstrap-container.sh"
fi

if [ "$DO_BUILD" = "1" ]; then
  if [ "$(id -u)" -eq 0 ] && [ "$SVC_USER" != "root" ] && [ "$DRY_RUN" != "1" ]; then
    echo "ERROR: run --build as regular user '$SVC_USER' (without sudo) so repos and $DATA_DIR are not owned by root." >&2
    exit 1
  fi
  echo "=== [4/5] Source checkout, patch apply, build, and release package (route=$ROUTE) ==="
  case "$ROUTE" in
    qfn)
      build_route_qfn
      ;;
    qwen4-35b)
      build_route_q4lite
      ;;
    both)
      build_route_qfn
      build_route_q4lite
      ;;
  esac
fi

if [ "$DO_SERVICES" = "1" ]; then
  echo "=== [5/5] Install x99-api-tap, x99-monitor, rapl, and new-api service units ==="
  run_cmd mkdir -p \
    "$SVC_HOME/services/new-api/data" \
    "$SVC_HOME/services/new-api/logs" \
    "$SVC_HOME/services/x99-api-tap" \
    "$SVC_HOME/services/x99-monitor" \
    /usr/local/lib/x99-monitor

  run_cmd install -m 755 "$BUNDLE_DIR/services/x99-api-tap/tap.mjs" "$SVC_HOME/services/x99-api-tap/tap.mjs"
  run_cmd install -m 755 "$BUNDLE_DIR/services/x99-api-tap/maint.sh" "$SVC_HOME/services/x99-api-tap/maint.sh"
  run_cmd install -m 755 "$BUNDLE_DIR/services/x99-monitor/server.py" "$SVC_HOME/services/x99-monitor/server.py"
  run_cmd install -m 644 "$BUNDLE_DIR/services/x99-monitor/index.html" "$SVC_HOME/services/x99-monitor/index.html"
  run_cmd install -m 644 "$BUNDLE_DIR/services/x99-monitor/rapl.py" /usr/local/lib/x99-monitor/rapl.py
  run_cmd chown -R "$SVC_USER:$SVC_GROUP" "$SVC_HOME/services"

  render_tmpl "$BUNDLE_DIR/services/new-api/new-api.service.tmpl" /etc/systemd/system/new-api.service
  render_tmpl "$BUNDLE_DIR/services/x99-api-tap/x99-api-tap.service.tmpl" /etc/systemd/system/x99-api-tap.service
  render_tmpl "$BUNDLE_DIR/services/x99-monitor/x99-monitor.service.tmpl" /etc/systemd/system/x99-monitor.service
  render_tmpl "$BUNDLE_DIR/services/x99-monitor/x99-monitor-rapl.service.tmpl" /etc/systemd/system/x99-monitor-rapl.service

  if [ ! -f "$SVC_HOME/services/new-api/new-api.env" ]; then
    if [ "$DRY_RUN" = "1" ]; then
      echo "[dry-run] generate 0600 $SVC_HOME/services/new-api/new-api.env with random secrets"
    else
      cat > "$SVC_HOME/services/new-api/new-api.env" <<ENVEOF
PORT=3001
SQLITE_PATH=$SVC_HOME/services/new-api/data/one-api.db
TZ=Asia/Shanghai
SESSION_SECRET=$(openssl rand -hex 32)
CRYPTO_SECRET=$(openssl rand -hex 32)
ENVEOF
      chmod 600 "$SVC_HOME/services/new-api/new-api.env"
      chown "$SVC_USER:$SVC_GROUP" "$SVC_HOME/services/new-api/new-api.env"
    fi
  fi

  run_cmd systemctl daemon-reload
  run_cmd systemctl enable x99-monitor-rapl.service x99-monitor.service x99-api-tap.service
  run_cmd systemctl restart x99-monitor-rapl.service x99-monitor.service x99-api-tap.service
  if [ -x "$SVC_HOME/services/new-api/new-api" ]; then
    run_cmd systemctl enable new-api.service
    run_cmd systemctl restart new-api.service
  else
    echo "Notice: place the official new-api v1.0.0-rc.51 binary at $SVC_HOME/services/new-api/new-api, then run: sudo systemctl enable --now new-api.service"
  fi
fi

if [ "$DO_DOC_ROUTER" = "1" ]; then
  echo "=== [Optional v2.2.5] Install x99-doc-router offline document sidecar (:8095 -> :8080) ==="
  DOC_DST="$SVC_HOME/services/x99-doc-router"
  run_cmd mkdir -p "$DOC_DST/tests" "$DATA_DIR/models/doc-router"
  for f in app.py config.py engines.py image_preprocess.py native_parsers.py openai_proxy.py router.py requirements.txt MANIFEST.json config.json.tmpl; do
    run_cmd install -m 644 "$BUNDLE_DIR/services/x99-doc-router/$f" "$DOC_DST/$f"
  done
  run_cmd install -m 755 "$BUNDLE_DIR/services/x99-doc-router/download_models.py" "$DOC_DST/download_models.py"
  run_cmd install -m 755 "$BUNDLE_DIR/services/x99-doc-router/setup-doc-router.sh" "$DOC_DST/setup-doc-router.sh"
  run_cmd install -m 644 "$BUNDLE_DIR/services/x99-doc-router/tests/test_doc_router.py" "$DOC_DST/tests/test_doc_router.py"

  if [ ! -f "$DOC_DST/config.json" ]; then
    render_tmpl "$BUNDLE_DIR/services/x99-doc-router/config.json.tmpl" "$DOC_DST/config.json"
  fi
  run_cmd chown -R "$SVC_USER:$SVC_GROUP" "$DOC_DST" "$DATA_DIR/models/doc-router"
  render_tmpl "$BUNDLE_DIR/services/x99-doc-router/x99-doc-router.service.tmpl" /etc/systemd/system/x99-doc-router.service
  run_cmd systemctl daemon-reload

  if [ "$DRY_RUN" = "1" ]; then
    echo "[dry-run] if $DOC_DST/.venv/bin/python and $DATA_DIR/models/doc-router/MANIFEST.json exist: systemctl enable --now x99-doc-router.service"
  elif [ -x "$DOC_DST/.venv/bin/python" ] && [ -f "$DATA_DIR/models/doc-router/MANIFEST.json" ]; then
    run_cmd systemctl enable x99-doc-router.service
    run_cmd systemctl restart x99-doc-router.service
  else
    echo "Notice: x99-doc-router unit installed, but .venv or offline ONNX models are not initialized yet."
    echo "        Run as regular user '$SVC_USER' (without sudo):"
    echo "          bash $DOC_DST/setup-doc-router.sh"
    echo "        Then start the service: sudo systemctl enable --now x99-doc-router.service"
  fi
fi

echo "=== Done ==="
