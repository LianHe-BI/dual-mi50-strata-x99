#!/usr/bin/env bash
# Assemble versioned release directory $HOME/strata-data/releases/<VERSION>/,
# manifest.json, SHA256SUMS, offline archive bundle, and atomic $HOME/strata-data/current symlink.
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
BUNDLE_STRATA="$(cd "$SCRIPT_DIR/.." && pwd)"
REPO_DIR="${REPO_DIR:-$(cd "$SCRIPT_DIR/../.." && pwd)}"
VERSION="${VERSION:-x99-p18-v1.0}"
OUT_DIR="${OUT_DIR:-$REPO_DIR/.x99-out}"
DATA_DIR="${DATA_DIR:-$HOME/strata-data}"
RELEASES_DIR="$DATA_DIR/releases"
REL_DIR="$RELEASES_DIR/$VERSION"
ROCM_IMAGE="${ROCM_IMAGE:-mixa3607/rocm-gfx906:7.14-complete}"
HIP_ARCH="${HIP_ARCH:-gfx906:sramecc+:xnack-}"
UPDATE_SYMLINK="${UPDATE_SYMLINK:-1}"

for b in strata-x99-p12-full strata-vision-x99-hip qsa_prompt_attn_parity; do
  if [ ! -x "$OUT_DIR/bin/$b" ]; then
    echo "ERROR: missing built binary $OUT_DIR/bin/$b (run build-x99-p12.sh first)" >&2
    exit 1
  fi
done

TMP_REL="$RELEASES_DIR/.${VERSION}.staging.$$"
rm -rf "$TMP_REL"
mkdir -p "$TMP_REL/bin" "$TMP_REL/serve" "$TMP_REL/profiles" "$TMP_REL/scripts"

echo "=== [1/6] Staging binaries ==="
cp -p "$OUT_DIR/bin/strata-x99-p12-full" "$TMP_REL/bin/"
cp -p "$OUT_DIR/bin/strata-vision-x99-hip" "$TMP_REL/bin/"
cp -p "$OUT_DIR/bin/qsa_prompt_attn_parity" "$TMP_REL/bin/"
chmod 755 "$TMP_REL/bin/"*

echo "=== [2/6] Exporting clean serve/ runtime from git branch terminal/ ==="
python3 - "$REPO_DIR/terminal" "$TMP_REL/serve" <<'PY'
import pathlib, shutil, sys
src = pathlib.Path(sys.argv[1])
dst = pathlib.Path(sys.argv[2])
skip_top = {"tests", "tools", "__pycache__", ".pytest_cache"}
for item in sorted(src.iterdir()):
    if item.name in skip_top or item.name.startswith("."):
        continue
    target = dst / item.name
    if item.is_dir():
        shutil.copytree(item, target, ignore=shutil.ignore_patterns("__pycache__", "*.pyc", "*.pyo", ".git"))
    else:
        shutil.copy2(item, target)
PY

echo "=== [3/6] Staging profiles & ops scripts ==="
if [ ! -f "$BUNDLE_STRATA/profiles/tier-d-par2.env" ] || [ ! -f "$BUNDLE_STRATA/scripts/strata-env.sh" ]; then
  echo "ERROR: missing required QFN profiles/scripts under $BUNDLE_STRATA (incomplete repro bundle)" >&2
  exit 1
fi
STAGE_SRC="$BUNDLE_STRATA"
for p in "$STAGE_SRC/profiles"/tier-*.env; do
  [ -f "$p" ] || continue
  cp -p "$p" "$TMP_REL/profiles/"
done
for s in build-x99-p12.sh package-x99-p12.sh strata-env.sh verify-x99-p12.sh; do
  cp -p "$STAGE_SRC/scripts/$s" "$TMP_REL/scripts/"
done
chmod 755 "$TMP_REL/scripts/"*.sh

echo "=== [4/6] Freezing pylibs-lock.txt & generating manifest.json ==="
python3 - "$REPO_DIR" "$DATA_DIR" "$TMP_REL" "$VERSION" "$ROCM_IMAGE" "$HIP_ARCH" <<'PY'
import hashlib, json, os, pathlib, subprocess, sys
from datetime import datetime, timezone, timedelta

repo_dir, data_dir, rel_dir, version, rocm_image, hip_arch = sys.argv[1:7]
rel_p = pathlib.Path(rel_dir)
data_p = pathlib.Path(data_dir)

def sh(cmd, cwd=None):
    try:
        p = subprocess.run(cmd, cwd=cwd, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True)
    except FileNotFoundError:
        return ""
    return p.stdout.strip() if p.returncode == 0 else ""

def sha256_file(fp: pathlib.Path) -> str:
    h = hashlib.sha256()
    with open(fp, "rb") as f:
        for chunk in iter(lambda: f.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()

pylibs_dir = data_p / "pylibs"
lock_lines = [
    f"# Frozen pylibs manifest for {version}",
    f"# Source: {pylibs_dir}",
    f"# Container python: {sh(['docker', 'exec', os.environ.get('STRATA_CONTAINER', 'strata-run'), 'python3', '--version'])}",
]
if pylibs_dir.is_dir():
    for dist in sorted(pylibs_dir.glob("*.dist-info")):
        meta = dist / "METADATA"
        name = dist.name
        ver = ""
        if meta.is_file():
            for l in meta.read_text(errors="replace").splitlines():
                if l.startswith("Name: "): name = l.split(": ", 1)[1].strip()
                elif l.startswith("Version: "): ver = l.split(": ", 1)[1].strip()
        lock_lines.append(f"{name}=={ver}" if ver else name)
    for top in sorted(pylibs_dir.iterdir()):
        if top.is_file() and top.suffix == ".py":
            lock_lines.append(f"module:{top.name} sha256={sha256_file(top)}")
        elif top.is_dir() and not top.name.endswith((".dist-info", ".libs")) and top.name != "__pycache__":
            init_py = top / "__init__.py"
            if init_py.is_file():
                lock_lines.append(f"package:{top.name} init_sha256={sha256_file(init_py)}")
(rel_p / "pylibs-lock.txt").write_text("\n".join(lock_lines) + "\n", encoding="utf-8")

tuning_hashes = {}
tuning_dir = data_p / "tuning"
if tuning_dir.is_dir():
    for f in sorted(tuning_dir.glob("*.txt")):
        tuning_hashes[f.name] = sha256_file(f)

gpu_caps = {}
for card_p in sorted(pathlib.Path("/sys/class/drm").glob("card[0-9]*")):
    if not card_p.name[4:].isdigit():
        continue
    dev = card_p / "device"
    hws = sorted((dev / "hwmon").glob("hwmon*")) if (dev / "hwmon").is_dir() else []
    if hws and (hws[0] / "power1_cap").is_file() and (hws[0] / "pwm1").is_file():
        uid = (dev / "unique_id").read_text().strip() if (dev / "unique_id").is_file() else "unknown"
        cap_w = int((hws[0] / "power1_cap").read_text().strip()) // 1000000
        gpu_caps[f"{card_p.name}_{uid}"] = cap_w

cmdline_p = pathlib.Path("/proc/cmdline")
cmdline_toks = cmdline_p.read_text(errors="replace").split() if cmdline_p.is_file() else []
memmap_args = [tok for tok in cmdline_toks if tok.startswith("memmap=")]
grub_bad_page_quarantine = " ".join(memmap_args) if memmap_args else None

cst = timezone(timedelta(hours=8))
manifest = {
    "version": version,
    "built_at": datetime.now(cst).isoformat(timespec="seconds"),
    "git": {
        "repo": repo_dir,
        "branch": sh(["git", "-c", "safe.directory=*", "rev-parse", "--abbrev-ref", "HEAD"], cwd=repo_dir),
        "commit": sh(["git", "-c", "safe.directory=*", "rev-parse", "HEAD"], cwd=repo_dir),
        "describe": sh(["git", "-c", "safe.directory=*", "describe", "--tags", "--always", "--dirty"], cwd=repo_dir),
        "base_tag": "v0.2.18 (6e38f588a)",
    },
    "toolchain": {
        "rocm_image": rocm_image,
        "rocm_image_digest": sh(["docker", "image", "inspect", "--format", "{{index .RepoDigests 0}}", rocm_image]),
        "rocm_image_id": sh(["docker", "image", "inspect", "--format", "{{.Id}}", rocm_image]),
        "cmake_flags_engine": [
            "-DCMAKE_BUILD_TYPE=Release",
            "-DSTRATA_HIP_GFX906=ON",
            f"-DCMAKE_HIP_ARCHITECTURES={hip_arch}",
            "-DSTRATA_BUILD_TESTS=ON",
            "-DCMAKE_C_COMPILER=/opt/rocm/llvm/bin/clang",
            "-DCMAKE_CXX_COMPILER=/opt/rocm/llvm/bin/clang++",
            "-DCMAKE_HIP_COMPILER=/opt/rocm/llvm/bin/clang++",
        ],
        "cmake_flags_vision": [
            "-DCMAKE_BUILD_TYPE=Release",
            "-DSTRATA_VISION_HIP=ON",
            "-DSTRATA_VISION_HIP_ARCHS=gfx906",
        ],
    },
    "features": [
        "v0.2.18 stable base (avoids gfx906 #6838 regression)",
        "rocBLAS tuning gate + P6.2c qsa_dot2",
        "Group B gfx906 decode kernels (gb-B5)",
        "PR #6622 repacked prefill GEMM",
        "Scheme C dual-tier RAM/48G O_DIRECT NVMe cache (format v2 2-stage)",
        "Stretch Prio: STRATA_QSA_DOT2_FAST=1, STRATA_HOST_MLOCK=1, STRATA_POST_LOAD_DROP_CACHE=1, HIP prio streams",
        "#6936 oversize long snapshot direct-to-NVMe spill + spill_writer reclaim before RAM eviction",
        "NVMe spill policy (48K long-session threshold, 48 GiB O_DIRECT cap, 172800s / 48h TTL with 60s idle background sweep)",
        "Zero-bubble adaptive prefill & in-slot short turns in tier-d-par2 (v1.2): STRATA_PIPED_READ_YIELD_ON_DEMAND=1 (continuous solo + chunk-boundary BYIELD/BSTOP wakeup + short-segment lead-in bypass), STRATA_PIPED_READ_PIECE=32768, STRATA_PIPED_DECODE_MAX_MS=3500, STRATA_SLOT_READ=1 (MAX=96), STRATA_ADMIT_SHORT_FIRST=8192, QUEUE_TIMEOUT=360, --conversation-cache-min-free-mib 1024",
        "x99-p13-v1.0 (R2_Exact, 5-domain 4,995-pos decode KL=0.000000): 1-cycle DPP row_ror:8 shfl_xor(8), Q5_K wave4 MMVQ, 1-dp4a nib_sign_nonzero + inline IQ4_NL LUT + hoisted DotG/Split + EXP_GU_OCC (mode 8) + EXP_DOWN_IQ4NL_CUDA=1, carry-free 4-op Q2_0 decode (lshl_or+perm), Wave64 bracketed router_top10, zero-spill gr_up_fast_kernel (T=1..7) + 2-row pipelined gr_down_rows_kernel (GR_DOWN_PIPE=1), AVX2 256-bit vpshufb/vpabsb iq4nl_rows, PF_RP_IQ3=2 + QFUSE/LFUSE/TSUM/ATTN_MERGE_V2/LANECELL",
        "x99-p14-v1.0 (gfx906:sramecc+:xnack-, 6-kernel zero-spill/occupancy/NT-load/DPP bundle, 475/475 frozen-cache KL=0.000000): qsa_prompt_attn dot2 141->79 VGPR (Occ 1->3, 2.34x) & SPLIT 256+32B->84V/0B (2.22x), qsa_decode_attn LANECELL 116-123->67-70V (Occ 2->3, 1.57x), fused_gr Occ 2->3 & 0B spill + NT weight loads, router_top10 zero-LDS DPP+ballot+s_ff1 (48->32V, 0B LDS, Occ 4->8, 2.02x), iq_kernels Mode 8 83->63V/0B (Occ 4) & Mode 7 68->64V/0B (Occ 4), native_mmvq Q5_K 4-to-1 vh+mul24 & Q4_K T=3 Occ 4 & multi_kernel 19/19 spillers->0B; E2E 40K prefill +8.18% (1,253.3 tok/s; DOT2_FAST=0 FP32-exact 1,205.9 tok/s), 32K c=1 +4.47%, 32K c=2 +6.26%",
        "x99-p17-v1.0 (115/115 P16+P17 gfx906 kernels 0-spill, 448/448 frozen-cache top-5 KL=0.000000): surgical STRATA_HIP_GFX906 guards (L2_PF=0, MTP_SHARED_BRANCH=0), HC v2 + fused shared-expert GU+SwiGLU+Q8_1 + C3 combine, SDWA-free Q6_K single/pair (explicit fmaf order), gdn_conv_ab_fused (exact log1pf) + commit + rec, QSA swizzle+merge_v2+gate_q8_1, Wave64 0-barrier route_p17_w64 (1.67x-1.73x, 250/250 exact), --pcie-frac 0 no_pcie skip (240 dead launches/w), host pipe + AVX2 CPU experts (54/54 memcmp=0) + batch-2-safe P17PrefillAuxGuard; E2E symmetric A/B/A vs P14 (SH_STREAM=0): prefill +0.1%..+0.2%, solo decode +17.1%..+30.4% (-13.1%..-21.0% ms/w), c=2 batch +7.7%..+14.5%",
        "x99-p18-v1.0 (20/20 P18 prefill H16 kernels 0-spill, 448/448 frozen-cache top-5 KL=0.000000): hardware thermal reset (PTM7950 + slot swap + 180W/180W + sddm masked, peak junction 97C->91C, delta 11C->3C), --spec-min-p 0.75 (Latin-square +3.8%..+4.4% at t=0.0/0.7, +12.8% at 46K), --layer-split 24 (eliminates 4.85s Stage-1 prefill starvation), and 6 bit-exact FP16-output no-widen prefill projections (HC_MIX_H16, GDN_Z_H16, PF_QKV_H16, PF_BO_H16, PF_SHEXP_H16, PF_LO_H16: saves ~1.28 TB HBM2/80K prompt); E2E symmetric A1/B/A2 vs P17: ctx32k prefill +4.49% (1,278.5 tok/s), ctx64k prefill +4.89% (1,392.2 tok/s), ctx64k decode +6.18% (98.0 tok/s), short_c2 +2.52% (117.8 tok/s)",
    ],
    "rocblas_tuning_sha256": tuning_hashes,
    "hardware_guardrails": {
        "gpu_power_caps_w": gpu_caps,
        "gpu_fans": "pwm1_enable=1, pwm1=255 (mi50-guard.timer)",
        "grub_bad_page_quarantine": grub_bad_page_quarantine,
        "secrets_excluded": True,
        "models_excluded": True,
    },
    "binaries": {
        b: {"size_bytes": (rel_p / "bin" / b).stat().st_size, "sha256": sha256_file(rel_p / "bin" / b)}
        for b in ["strata-x99-p12-full", "strata-vision-x99-hip", "qsa_prompt_attn_parity"]
    },
}
(rel_p / "manifest.json").write_text(json.dumps(manifest, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
PY

echo "=== [5/6] Generating SHA256SUMS ==="
(
  cd "$TMP_REL"
  find bin profiles scripts serve -type f ! -name "*.pyc" | sort | xargs sha256sum > SHA256SUMS
  sha256sum pylibs-lock.txt manifest.json >> SHA256SUMS
)

echo "=== [6/6] Atomic publish release & offline bundle ==="
if [ -d "$REL_DIR" ]; then
  rm -rf "${REL_DIR}.old"
  mv "$REL_DIR" "${REL_DIR}.old"
fi
mv "$TMP_REL" "$REL_DIR"
rm -rf "${REL_DIR}.old"

if command -v zstd >/dev/null 2>&1; then
  BUNDLE="$RELEASES_DIR/${VERSION}-bundle.tar.zst"
  tar -C "$RELEASES_DIR" -cf - "$VERSION" | zstd -T0 -9 -f -o "$BUNDLE"
else
  BUNDLE="$RELEASES_DIR/${VERSION}-bundle.tar.gz"
  tar -C "$RELEASES_DIR" -czf "$BUNDLE" "$VERSION"
fi

if [ "$UPDATE_SYMLINK" = "1" ]; then
  ln -sfn "releases/$VERSION" "$DATA_DIR/.current.new"
  mv -Tf "$DATA_DIR/.current.new" "$DATA_DIR/current"
fi

ls -lh "$REL_DIR/bin" "$BUNDLE"
ls -la "$DATA_DIR/current"
echo "=== PACKAGE COMPLETE: $REL_DIR ==="
