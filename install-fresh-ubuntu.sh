#!/usr/bin/env bash
# Phased installer for a fresh Ubuntu 24.04 dual-MI50 (gfx906) Strata P18 Qwen4-35B-A3B (x99-p18-q4lite-v2.0) inference server.
# Supports dry-run and independent phases so every step stays auditable.
#
# Usage:
#   bash ./install-fresh-ubuntu.sh --preflight
#   sudo bash ./install-fresh-ubuntu.sh --host [--dry-run]
#   bash ./install-fresh-ubuntu.sh --container [--dry-run]     # run as regular user (not sudo)
#   bash ./install-fresh-ubuntu.sh --build [--dry-run]         # run as regular user (not sudo)
#   sudo MONITOR_BIND=<Tailscale_or_LAN_IP> bash ./install-fresh-ubuntu.sh --services [--dry-run]
set -euo pipefail

BUNDLE_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
SVC_USER="${SVC_USER:-${SUDO_USER:-$USER}}"
SVC_GROUP="${SVC_GROUP:-$(id -gn "$SVC_USER" 2>/dev/null || echo "$SVC_USER")}"
SVC_HOME="${SVC_HOME:-$(eval echo "~$SVC_USER")}"
DATA_DIR="${DATA_DIR:-$SVC_HOME/strata-data}"
STRATA_DIR="${STRATA_DIR:-$SVC_HOME/strata}"
REPO_DIR="${REPO_DIR:-$SVC_HOME/strata-0218-q4lite}"
BUILD_TOOLS="${BUILD_TOOLS:-$SVC_HOME/strata-build-tools}"
REPO_URL="${REPO_URL:-https://github.com/Niko1221/Strata.git}"
MONITOR_BIND="${MONITOR_BIND:-127.0.0.1}"
HIP_ARCH="${HIP_ARCH:-gfx906:sramecc+:xnack-}"
JOBS="${JOBS:-6}"
DRY_RUN=0

DO_PREFLIGHT=0
DO_HOST=0
DO_CONTAINER=0
DO_BUILD=0
DO_SERVICES=0

if [ $# -eq 0 ]; then
  echo "Usage: $0 [--preflight] [--host] [--container] [--build] [--services] [--dry-run]" >&2
  exit 2
fi

for arg in "$@"; do
  case "$arg" in
    --preflight) DO_PREFLIGHT=1 ;;
    --host) DO_HOST=1 ;;
    --container) DO_CONTAINER=1 ;;
    --build) DO_BUILD=1 ;;
    --services) DO_SERVICES=1 ;;
    --all)
      echo "ERROR: --all is disabled because --host requires sudo + GRUB reboot, while --container and --build must run as a regular user (without sudo) before downloading models and running sudo --services." >&2
      echo "Run phased steps in order: --preflight -> sudo --host (+ reboot) -> --container -> --build -> download models (docs/01 §6) -> sudo MONITOR_BIND=<IP> --services" >&2
      exit 2
      ;;
    --dry-run) DRY_RUN=1 ;;
    -h|--help)
      echo "Usage: $0 [--preflight] [--host] [--container] [--build] [--services] [--dry-run]"
      exit 0
      ;;
    *) echo "Unknown argument: $arg" >&2; exit 2 ;;
  esac
done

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
    echo "[dry-run] render $src -> $dst (USER=$SVC_USER HOME=$SVC_HOME MONITOR_BIND=$MONITOR_BIND)"
    return 0
  fi
  sed \
    -e "s|__SVC_USER__|$SVC_USER|g" \
    -e "s|__SVC_GROUP__|$SVC_GROUP|g" \
    -e "s|__SVC_HOME__|$SVC_HOME|g" \
    -e "s|__MONITOR_BIND__|$MONITOR_BIND|g" \
    "$src" > "$dst"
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
      echo "ERROR: missing required command '$req_cmd' (install prerequisites from README / docs/01 §2.1 first)" >&2
      PREFLIGHT_FAIL=1
    fi
  done
  if command -v docker >/dev/null 2>&1 && ! docker info >/dev/null 2>&1; then
    echo "ERROR: cannot talk to Docker daemon as '$USER' (re-login after 'usermod -aG docker' or start docker.service)" >&2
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

  echo "Verify bundle SHA256SUMS:"
  (cd "$BUNDLE_DIR" && sha256sum -c --quiet SHA256SUMS)
  echo "  SHA256SUMS PASS"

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
  echo "=== [2/5] Host sysctl, journald, and MI50 thermal guard ==="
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
  run_cmd systemctl daemon-reload
  run_cmd systemctl enable --now mi50-guard.timer
  run_cmd systemctl start mi50-guard.service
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
    echo "ERROR: run --build as regular user '$SVC_USER' (without sudo) so $REPO_DIR and $DATA_DIR are not owned by root." >&2
    exit 1
  fi
  echo "=== [4/5] Source checkout, patch apply, build, and release package ==="
  if [ ! -d "$REPO_DIR/.git" ]; then
    run_cmd git clone "$REPO_URL" "$REPO_DIR"
    run_cmd git -C "$REPO_DIR" checkout -b x99-p18-q4lite-v2.0 6e38f588a
    run_cmd git -C "$REPO_DIR" apply "$BUNDLE_DIR/strata/patches/x99-p18-q4lite-v2.0.patch"
    run_cmd git -C "$REPO_DIR" -c user.name=repro -c user.email=repro@localhost commit -am "Apply x99-p18-q4lite-v2.0 patch"
    run_cmd git -C "$REPO_DIR" -c user.name=repro -c user.email=repro@localhost tag -fa x99-p18-q4lite-v2.0 -m "x99 P18 Q4Lite v2.0"
  else
    echo "Repo already exists at $REPO_DIR; skipping clone/apply."
  fi
  if [ ! -x "$BUILD_TOOLS/bin/ninja" ]; then
    HOST_PY="/usr/bin/python3"
    [ -x "$HOST_PY" ] || HOST_PY="python3"
    run_cmd "$HOST_PY" -m venv "$BUILD_TOOLS"
    run_cmd "$BUILD_TOOLS/bin/pip" install --upgrade cmake ninja
  fi
  run_cmd env REPO_DIR="$REPO_DIR" JOBS="$JOBS" HIP_ARCH="$HIP_ARCH" CLEAN_BUILD=1 BUILD_TOOLS="$BUILD_TOOLS" \
    bash "$BUNDLE_DIR/strata/scripts/build-q4lite-v2.sh"
  run_cmd env REPO_DIR="$REPO_DIR" DATA_DIR="$DATA_DIR" VERSION="x99-p18-q4lite-v2.0" \
    bash "$BUNDLE_DIR/strata/scripts/package-q4lite-v2.sh"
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

echo "=== Done ==="
