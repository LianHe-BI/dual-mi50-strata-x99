#!/usr/bin/env bash
# Unified operations entrypoint for x99-p12-full versioned runtime ($HOME/strata-data/current).
# Usage:
#   strata-env.sh switch <tier-d-par2|tier-c-solo>
#   strata-env.sh start [tier-d-par2|tier-c-solo]
#   strata-env.sh stop
#   strata-env.sh restart
#   strata-env.sh status
#   strata-env.sh rollback [release-name|toggle-script]
set -euo pipefail

DATA_DIR="${DATA_DIR:-$HOME/strata-data}"
CUR_HOST="$DATA_DIR/current"
PROFILE_STATE="$DATA_DIR/current-profile"
C="${STRATA_CONTAINER:-strata-run}"
URL="http://127.0.0.1:8080/health"
ROLLBACK_TOGGLE="${ROLLBACK_TOGGLE:-}"

alive() { curl --noproxy '*' -s -m 3 "$URL" 2>/dev/null | grep -Eq '"status":[[:space:]]*"ok"'; }
tcp_dead() { ! curl --noproxy '*' -s -m 2 "$URL" >/dev/null 2>&1; }

stop_engine() {
  if ! tcp_dead; then
    echo "engine up -> stopping ..."
    docker exec "$C" bash -c 'pkill -f "serve[.]server"' 2>/dev/null || true
    for _ in $(seq 1 45); do
      tcp_dead && break
      sleep 2
    done
    sleep 3
  fi
  if tcp_dead; then
    echo "engine stopped, port 8080 free"
    return 0
  fi
  echo "ERROR: port 8080 still bound after 90s" >&2
  return 1
}

start_engine() {
  local profile="${1:-}"
  if [ -z "$profile" ]; then
    if [ -f "$PROFILE_STATE" ]; then
      profile="$(tr -d '[:space:]' < "$PROFILE_STATE")"
    else
      profile="tier-d-par2"
    fi
  fi
  local prof_file="$CUR_HOST/profiles/${profile}.env"
  if [ ! -f "$prof_file" ]; then
    echo "ERROR: profile not found: $prof_file" >&2
    exit 1
  fi
  if alive; then
    echo "engine already up: $(curl --noproxy '*' -s -m 3 "$URL")"
    return 0
  fi

  # shellcheck disable=SC1090
  source "$prof_file"
  printf '%s\n' "$PROFILE_NAME" > "$PROFILE_STATE"

  docker start "$C" >/dev/null 2>&1 || true
  for _ in $(seq 1 30); do
    tcp_dead && break
    sleep 2
  done
  sleep 4

  local SERVE_DIR="/data/current/serve"
  local ENGINE_BIN="/data/current/bin/strata-x99-p12-full"
  local VISION_EXE="/data/current/bin/strata-vision-x99-hip"
  local CFG="/data/config/${CFG_NAME}"

  local A1_DECODE_ENV="STRATA_GR_NORM_FAST=1 STRATA_IQ_STAGE_GRID_MMVQ=1 STRATA_MMVF_ROWS=1"
  local GB_B5_ENV="STRATA_MMVQ_XLDS=1 STRATA_MMVQ_Q6X4=1 STRATA_MMVQ_Q4X4=1 STRATA_IQ_MMVQ_XLDS=1 STRATA_IQ_MMVQ_RB=8 STRATA_IQ_MMVQ_R2=1 STRATA_GR_SPLIT=1 STRATA_GR_DOWN_ROWS=1 STRATA_GR_SPLIT_NORM=2"
  local P12_PREFILL_ENV="STRATA_PF_RP=1 STRATA_SPLIT_MTP_BATCH=1 STRATA_SELECT_SIMT=2 STRATA_TOPK_REG_MIN_BLOCKS=2048"
  local P12_STRETCH_ENV="STRATA_QSA_DOT2_FAST=${QSA_DOT2_FAST} STRATA_MTP_HIP_PRIO=1 STRATA_COPY_HIP_PRIO=1 STRATA_HOST_MLOCK=1 STRATA_POST_LOAD_DROP_CACHE=1"
  local P13_R2_EXACT_ENV=""
  if [ "${P13_R2_EXACT:-1}" -gt 0 ]; then
    P13_R2_EXACT_ENV="STRATA_PREFILL_CPU_SHARE_BATCH=1 STRATA_PF_RP_IQ3=2 STRATA_ATTN_MERGE_V2=1 STRATA_ATTN_LANECELL=1 STRATA_BATCH_SLOT_RUNS=1 STRATA_QFUSE_HC=1 STRATA_QFUSE=1 STRATA_LFUSE=1 STRATA_TSUM=1 STRATA_L2_PF=1 STRATA_HEAD_MIX_MULTI=1 STRATA_MMVQ_Q5X4=1 STRATA_HIP_ROUTER_W64=1 STRATA_EXP_MODE=8 STRATA_EXP_DOWN_IQ4NL_CUDA=1 STRATA_GR_DOWN_PIPE=1"
  fi
  local P17_V1_ENV=""
  if [ "${P17_V1_EXACT:-1}" -gt 0 ]; then
    P17_V1_ENV="STRATA_SH_STREAM=${P17_SH_STREAM:-0} STRATA_P17_ROUTER_TOPK=3 STRATA_P16=1 STRATA_P16_EXP_GU=1 STRATA_P16_EXP_DOWN=1 STRATA_P16_MMVQ=1 STRATA_MMVQ_Q8_GFX906=1 STRATA_QSA_ROWS=1 STRATA_TOPK_MB_GFX906=1 STRATA_SELECT_LONG=1 STRATA_SELECT_LONG_AT=8192 STRATA_MULTI_BLOCK_ARGMAX=1 STRATA_ARGMAX_ROWS=1 STRATA_BF16_W64=0 STRATA_L2_PF=0 STRATA_MTP_SHARED_BRANCH=0 STRATA_NORM_ROPE=1 STRATA_VERIFY_QDEDUP=1 STRATA_AUX_CPUS=auto STRATA_CPU_IQ_ALL_EXACT1=1 STRATA_ROW_PF=2048 STRATA_P17_HOST_PIPE=1 STRATA_P17_CPU_AVX2=1 STRATA_P17_SHEXP=1 STRATA_P17_COMBINE=1 STRATA_P17_HC=1 STRATA_P17_Q6K=1 STRATA_P17_GDN=1 STRATA_P17_QSA_ATTN=1 STRATA_P17_SKIP_NOPCIE=1"
  fi
  local P18_V1_ENV=""
  if [ "${P18_V1_EXACT:-1}" -gt 0 ]; then
    P18_V1_ENV="STRATA_HC_MIX_H16=1 STRATA_GDN_Z_H16=1 STRATA_PF_QKV_H16=1 STRATA_PF_BO_H16=1 STRATA_PF_SHEXP_H16=1 STRATA_PF_LO_H16=1"
  fi
  local P12_PAR2_ENV=""
  local SCHED_ENV=""

  if [ "${PIPED_READ_PIECE:-0}" -gt 0 ]; then
    SCHED_ENV="${SCHED_ENV} STRATA_PIPED_READ_PIECE=${PIPED_READ_PIECE}"
  fi
  if [ "${PIPED_READ_YIELD_ON_DEMAND:-0}" -gt 0 ]; then
    SCHED_ENV="${SCHED_ENV} STRATA_PIPED_READ_YIELD_ON_DEMAND=${PIPED_READ_YIELD_ON_DEMAND}"
  fi
  if [ "${PIPED_DECODE_MAX_MS:-0}" -gt 0 ]; then
    SCHED_ENV="${SCHED_ENV} STRATA_PIPED_DECODE_MAX_MS=${PIPED_DECODE_MAX_MS}"
  fi
  if [ "${ADMIT_SHORT_FIRST:-0}" -gt 0 ]; then
    SCHED_ENV="${SCHED_ENV} STRATA_ADMIT_SHORT_FIRST=${ADMIT_SHORT_FIRST}"
  fi
  if [ "${HANDOFF_PIPE:-0}" -gt 1 ]; then
    SCHED_ENV="${SCHED_ENV} STRATA_HANDOFF_PIPE=${HANDOFF_PIPE}"
  fi
  if [ "${SLOT_READ:-0}" -gt 0 ]; then
    SCHED_ENV="${SCHED_ENV} STRATA_SLOT_READ=1"
    if [ "${SLOT_READ_MAX:-0}" -gt 0 ]; then
      SCHED_ENV="${SCHED_ENV} STRATA_SLOT_READ_MAX=${SLOT_READ_MAX}"
    fi
  fi
  if [ "${KV_COPY_RESIDENT:-0}" -gt 0 ]; then
    SCHED_ENV="${SCHED_ENV} STRATA_KV_COPY_RESIDENT=1"
  fi

  local SPILL_TTL_LINES=""
  if [ "${CONV_SPILL_TTL_S:-0}" -gt 0 ]; then
    SPILL_TTL_LINES='        "--conversation-spill-ttl-s",
        "'"$CONV_SPILL_TTL_S"'",'
  fi
  local PW_LINES=""
  if [ "$PIPELINE_WINDOWS" -gt 0 ]; then
    PW_LINES='        "--pipeline-windows",
        "'"$PIPELINE_WINDOWS"'",'
  fi
  local BATCH_ARGS=""
  local PAR_JSON=""
  if [ "$PARALLEL" -gt 1 ]; then
    BATCH_ARGS='        "--batch-mtp",
        "--batch-groups",
        "'"$BATCH_GROUPS"'",'
    PAR_JSON='    "parallel": '"$PARALLEL"','
    P12_PAR2_ENV="STRATA_PW_WITH_BATCH=1 STRATA_PIPED_MTP=${PIPED_MTP:-1}"
  fi

  docker exec "$C" mkdir -p /data/config "$CONV_SPILL_DIR"
  docker exec -i "$C" bash -c "cat > '$CFG'" <<JSON
{
    "exe": "$ENGINE_BIN",
    "args": [
        "--pack",
        "/data/pack-coder",
        "--native",
        "/data/models/IQ3_S/Qwen3.8-Flash-Next-GSQ-RCO-IQ3_S-00001-of-00002.gguf",
        "--ple-gguf",
        "/data/models/IQ3_S/Qwen3.8-Flash-Next-GSQ-RCO-IQ3_S-00002-of-00002.gguf",
        "--expert-profile",
        "/strata/data/expert-profile.bin",
        "--expert-cache",
        "auto",
        "--prefill",
        "auto",
        "--spec",
        "$SPEC",
        "--spec-min-p",
        "$SPEC_MIN_P",
        "--mtp",
        "/data/mtp/rt",
        "--max-context",
        "$MAX_CONTEXT",
        "--kv",
        "int8",
        "--vram-reserve-mib",
        "$VRAM_RESERVE_MIB",
        "--kv-resident",
        "$KV_RESIDENT",
        "--mmap-experts",
        "--resident-budget-gib",
        "$RES_BUDGET",
        "--pcie-frac",
        "0",
        "--prompt-cache",
        "$PROMPT_CACHE",
        "--prompt-cache-every",
        "$PROMPT_CACHE_EVERY",
        "--conversation-cache-slots",
        "$CONV_CACHE_SLOTS",
        "--conversation-cache-mib",
        "$CONV_CACHE_MIB",
        "--conversation-cache-min-free-mib",
        "$CONV_CACHE_MIN_FREE_MIB",
        "--conversation-cache-min-tokens",
        "$CONV_CACHE_MIN_TOK",
        "--conversation-cache-long-tokens",
        "$CONV_CACHE_LONG_TOK",
        "--conversation-cache-short-ttl-s",
        "$CONV_CACHE_SHORT_TTL",
        "--conversation-cache-short-slots",
        "$CONV_CACHE_SHORT_SLOTS",
        "--conversation-spill-dir",
        "$CONV_SPILL_DIR",
        "--conversation-spill-mib",
        "$CONV_SPILL_MIB",
${SPILL_TTL_LINES:+$SPILL_TTL_LINES
}${PW_LINES:+$PW_LINES
}${BATCH_ARGS:+$BATCH_ARGS
}        "--vision"
    ],
    "cwd": "/strata",
    "tokenizer": "/data/pack-coder/tokenizer",
    "model_name": "qwen3.8-flash-next",
    "log": "/data/${LOG_NAME}",
    "lib_dirs": [],
    "sampling": {
        "temperature": $TEMPERATURE,
        "top_p": $TOP_P,
        "top_k": $TOP_K,
        "min_p": $MIN_P,
        "repetition_penalty": $REPEAT_PENALTY,
        "frequency_penalty": $FREQ_PENALTY,
        "presence_penalty": $PRESENCE_PENALTY
    },
    "reasoning_budget_tokens": $THINK_BUDGET,
${PAR_JSON:+$PAR_JSON
}    "max_queue": $MAX_QUEUE,
    "queue_timeout": $QUEUE_TIMEOUT,
    "vision": {
        "exe": "$VISION_EXE",
        "mmproj": "/data/models/vision/mmproj-Qwen3.8-Flash-Next-BF16.gguf",
        "model": "/data/models/IQ3_S/Qwen3.8-Flash-Next-GSQ-RCO-IQ3_S-00001-of-00002.gguf",
        "threads": 8,
        "gpu": $VISION_GPU
    },
    "port": 8080,
    "host": "127.0.0.1",
    "gpu": [
        $GPU_A,
        $GPU_B
    ],
    "layer_split": "$LAYER_SPLIT"
}
JSON

  local LAUNCH="cd $SERVE_DIR && STRATA_ROCBLAS_TUNING=/data/tuning STRATA_HIP_PROMPT_F16=1 STRATA_GDN_HEAD=1 STRATA_GDN_PP=2 STRATA_GDN_CONVL2=1 STRATA_GDN_NOY=1 STRATA_QSA_DOT2=1 STRATA_MTP_PREFILL_SYNC=1 STRATA_STAGE_TRIM=1 STRATA_ARENA_MMAP=0 STRATA_ROUTE_TAIL_SKIP=$ROUTE_TAIL_SKIP STRATA_PREFILL_RING=$PREFILL_RING STRATA_PREFILL_PIPE=$PREFILL_PIPE $A1_DECODE_ENV $GB_B5_ENV $P12_PREFILL_ENV $P12_STRETCH_ENV $P13_R2_EXACT_ENV $P12_PAR2_ENV $SCHED_ENV $P17_V1_ENV $P18_V1_ENV PYTHONPATH=/data/pylibs python3 -m serve.server --engine strata --config $CFG --port 8080 > /data/serve.log 2>&1"

  echo "starting release=$(readlink -f "$CUR_HOST") profile=$PROFILE_NAME (parallel=$PARALLEL, cache=${CONV_CACHE_MIB}MiB, min_free=${CONV_CACHE_MIN_FREE_MIB}MiB, spill_ttl=${CONV_SPILL_TTL_S:-0}s, piece=${PIPED_READ_PIECE}, yod=${PIPED_READ_YIELD_ON_DEMAND:-0}, dec_cap=${PIPED_DECODE_MAX_MS:-0}ms, pmtp=${PIPED_MTP:-1}, hpipe=${HANDOFF_PIPE:-0}, sread=${SLOT_READ:-0}, kvcr=${KV_COPY_RESIDENT:-0}, spill=${CONV_SPILL_MIB}MiB@${CONV_CACHE_LONG_TOK}, short_first=${ADMIT_SHORT_FIRST}, p13_exact=${P13_R2_EXACT:-1}, p17=${P17_V1_EXACT:-1}, p18=${P18_V1_EXACT:-1}, sh=${P17_SH_STREAM:-0})"
  for _ in 1 2 3; do
    docker exec -d "$C" bash -c "$LAUNCH"
    local raced=""
    for _ in $(seq 1 180); do
      sleep 2
      if alive; then
        echo "engine up: $(curl --noproxy '*' -s -m 3 "$URL")"
        return 0
      fi
      if docker exec "$C" grep -q "already in use" /data/serve.log 2>/dev/null; then
        raced=1
        break
      fi
    done
    if [ "$raced" != "1" ]; then break; fi
    docker exec "$C" bash -c 'pkill -f "serve[.]server"' 2>/dev/null || true
    sleep 15
  done
  echo "ERROR: engine did not come up within 360s" >&2
  return 1
}

show_status() {
  echo "current release : $(readlink -f "$CUR_HOST" 2>/dev/null || echo 'UNSET')"
  echo "active profile  : $(cat "$PROFILE_STATE" 2>/dev/null || echo 'UNSET')"
  echo "health (:8080)  : $(curl --noproxy '*' -s -m 3 "$URL" 2>/dev/null || echo 'DOWN')"
  grep -E '^(MemAvailable|Mlocked|SwapFree):' /proc/meminfo || true
  for cdir in /sys/class/drm/card[0-9]*; do
    case "$(basename "$cdir")" in *-*) continue ;; esac
    [ -d "$cdir/device" ] || continue
    if [ -f "$cdir/device/vendor" ]; then
      vend="$(tr 'A-F' 'a-f' < "$cdir/device/vendor" | tr -d '[:space:]')"
      [ "$vend" = "0x1002" ] || continue
    fi
    if [ -f "$cdir/device/device" ]; then
      devid="$(tr 'A-F' 'a-f' < "$cdir/device/device" | tr -d '[:space:]')"
      case "$devid" in
        0x66a0|0x66a1|0x66a2|0x66a3|0x66a7|0x66af) ;;
        *) continue ;;
      esac
    fi
    card="$(basename "$cdir")"
    hw=$(ls -d "$cdir/device/hwmon/hwmon"* 2>/dev/null | head -n 1 || true)
    if [ -n "$hw" ] && [ -r "$cdir/device/mem_info_vram_used" ] && [ -r "$hw/power1_cap" ] && [ -r "$hw/pwm1" ]; then
      used=$(($(cat "$cdir/device/mem_info_vram_used") / 1048576))
      tot=$(($(cat "$cdir/device/mem_info_vram_total") / 1048576))
      cap=$(($(cat "$hw/power1_cap") / 1000000))
      if [ -r "$hw/temp2_input" ]; then
        t_str="junc=$(($(cat "$hw/temp2_input") / 1000))C"
      elif [ -r "$hw/temp1_input" ]; then
        t_str="edge=$(($(cat "$hw/temp1_input") / 1000))C"
      else
        t_str="temp=n/a"
      fi
      pwm=$(cat "$hw/pwm1")
      echo "$card: vram=${used}/${tot}MiB ${t_str} cap=${cap}W pwm1=${pwm}"
    fi
  done
}

do_rollback() {
  local target="${1:-}"
  if [ -n "$target" ] && [ -x "$target" ]; then
    ROLLBACK_TOGGLE="$target"
  fi
  if [ -n "$ROLLBACK_TOGGLE" ]; then
    if [ ! -x "$ROLLBACK_TOGGLE" ]; then
      echo "ERROR: ROLLBACK_TOGGLE is not executable: $ROLLBACK_TOGGLE" >&2
      exit 1
    fi
    stop_engine
    cp -p "$ROLLBACK_TOGGLE" "$DATA_DIR/strata-toggle.sh"
    echo "Restored $DATA_DIR/strata-toggle.sh from $ROLLBACK_TOGGLE; starting legacy baseline..."
    bash "$DATA_DIR/strata-toggle.sh"
    return 0
  fi

  local cur_real=""
  if [ -e "$CUR_HOST" ]; then
    cur_real="$(readlink -f "$CUR_HOST" 2>/dev/null || true)"
  fi
  local prev_rel=""
  if [ -n "$target" ]; then
    if [ -d "$DATA_DIR/releases/$target" ] && [ -x "$DATA_DIR/releases/$target/bin/strata-x99-p12-full" ]; then
      prev_rel="$target"
    else
      echo "ERROR: rollback release not found or missing bin/strata-x99-p12-full: $DATA_DIR/releases/$target" >&2
      exit 1
    fi
  elif [ -d "$DATA_DIR/releases" ]; then
    prev_rel="$(python3 - "$DATA_DIR/releases" "$cur_real" <<'PY'
import os, pathlib, sys
rel_root = pathlib.Path(sys.argv[1])
cur_real = sys.argv[2]
cands = []
for d in rel_root.iterdir():
    if not d.is_dir() or d.name.startswith("."):
        continue
    b = d / "bin" / "strata-x99-p12-full"
    s = d / "scripts" / "strata-env.sh"
    if not (b.is_file() and os.access(b, os.X_OK) and s.is_file() and os.access(s, os.X_OK)):
        continue
    real_p = str(d.resolve())
    if cur_real and real_p == cur_real:
        continue
    cands.append((d.stat().st_mtime, d.name))
cands.sort(reverse=True)
if cands:
    print(cands[0][1])
PY
)"
  fi

  if [ -z "$prev_rel" ]; then
    echo "ERROR: no previous QFN release found under $DATA_DIR/releases and ROLLBACK_TOGGLE is unset." >&2
    echo "       Pass a release name ('$0 rollback <release>') or set ROLLBACK_TOGGLE=/path/to/backup-toggle.sh." >&2
    exit 1
  fi

  local target_dir="$DATA_DIR/releases/$prev_rel"
  local target_prof=""
  if [ -f "$PROFILE_STATE" ]; then
    target_prof="$(tr -d '[:space:]' < "$PROFILE_STATE")"
  fi
  [ -n "$target_prof" ] || target_prof="tier-d-par2"
  if [ ! -f "$target_dir/profiles/${target_prof}.env" ]; then
    if [ -f "$target_dir/profiles/tier-d-par2.env" ]; then
      target_prof="tier-d-par2"
    elif [ -f "$target_dir/profiles/tier-c-solo.env" ]; then
      target_prof="tier-c-solo"
    else
      echo "ERROR: rollback target $target_dir has no matching profile (${target_prof}.env / tier-d-par2.env / tier-c-solo.env)." >&2
      exit 1
    fi
  fi

  if [ ! -x "$target_dir/scripts/strata-env.sh" ]; then
    echo "ERROR: rollback target $target_dir is missing executable scripts/strata-env.sh; aborting before stopping current engine." >&2
    exit 1
  fi

  stop_engine
  ln -sfn "releases/$prev_rel" "$DATA_DIR/.current.new"
  mv -Tf "$DATA_DIR/.current.new" "$DATA_DIR/current"
  echo "Rolled back $CUR_HOST -> releases/$prev_rel (profile=$target_prof); starting engine..."
  DATA_DIR="$DATA_DIR" STRATA_CONTAINER="$C" exec "$DATA_DIR/current/scripts/strata-env.sh" start "$target_prof"
}

cmd="${1:-status}"
case "$cmd" in
  switch)
    [ $# -ge 2 ] || { echo "Usage: $0 switch <tier-d-par2|tier-c-solo>" >&2; exit 2; }
    stop_engine
    start_engine "$2"
    ;;
  start)
    start_engine "${2:-}"
    ;;
  stop)
    stop_engine
    ;;
  restart)
    stop_engine
    start_engine "${2:-}"
    ;;
  status)
    show_status
    ;;
  rollback)
    do_rollback "${2:-}"
    ;;
  *)
    echo "Usage: $0 {switch <profile>|start [profile]|stop|restart|status|rollback [release|script]}" >&2
    exit 2
    ;;
esac
