#!/usr/bin/env bash
# Operations entrypoint for Qwen4-35B-A3B (UD-Q4_K_XL, q4_lite) release: x99-p18-q4lite-v2.2.4
# Coexists cleanly with Qwen3.8-Flash-Next (x99-p18-v1.0) without modifying $DATA_DIR/current.
# Usage:
#   strata-q4lite.sh start [q4lite-par4-512k]
#   strata-q4lite.sh switch <profile>
#   strata-q4lite.sh stop
#   strata-q4lite.sh restart [profile]
#   strata-q4lite.sh status
#   strata-q4lite.sh switch-to-q4lite [profile]
#   strata-q4lite.sh switch-to-qfn [tier-d-par2|tier-c-solo]
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
REL_HOST="${REL_HOST:-$(cd "$SCRIPT_DIR/.." && pwd)}"
DATA_DIR="${DATA_DIR:-$(cd "$REL_HOST/../.." && pwd)}"
REL_CTR="/data/releases/$(basename "$REL_HOST")"
if [ -z "${QFN_SCRIPT:-}" ]; then
  if [ -x "$DATA_DIR/current/scripts/strata-env.sh" ]; then
    QFN_SCRIPT="$DATA_DIR/current/scripts/strata-env.sh"
  else
    QFN_SCRIPT="$DATA_DIR/releases/x99-p18-v1.0/scripts/strata-env.sh"
  fi
fi
PROFILE_STATE="$DATA_DIR/current-q4lite-profile"
C="${STRATA_CONTAINER:-strata-run}"
URL="http://127.0.0.1:8080/health"

alive() { curl --noproxy '*' -s -m 3 "$URL" 2>/dev/null | grep -Eq '"status":[[:space:]]*"ok"'; }
tcp_dead() { ! curl --noproxy '*' -s -m 2 "$URL" >/dev/null 2>&1; }

resolve_aux_cpus() {
  local val="${1:-auto}"
  if [ -n "$val" ] && [ "$val" != "auto" ]; then
    printf '%s\n' "$val"
    return 0
  fi
  local ncpu="${STRATA_HOST_NCPU:-$(nproc 2>/dev/null || echo 8)}"
  if [ "$ncpu" -eq 32 ]; then
    printf '%s\n' "2-15,17-31"
  elif [ "$ncpu" -ge 4 ]; then
    printf '2-%d\n' $((ncpu - 1))
  elif [ "$ncpu" -ge 2 ]; then
    printf '1-%d\n' $((ncpu - 1))
  else
    printf '0\n'
  fi
}

resolve_vision_threads() {
  local val="${1:-auto}"
  if [ -n "$val" ] && [ "$val" != "auto" ]; then
    printf '%s\n' "$val"
    return 0
  fi
  local ncpu="${STRATA_HOST_NCPU:-$(nproc 2>/dev/null || echo 8)}"
  if [ "$ncpu" -gt 4 ]; then
    printf '%d\n' $((ncpu - 4))
  elif [ "$ncpu" -gt 1 ]; then
    printf '%d\n' $((ncpu - 1))
  else
    printf '1\n'
  fi
}

stop_engine() {
  if ! tcp_dead; then
    echo "engine up -> stopping ..."
    docker exec "$C" bash -c 'pkill -f "serve[.]server"' 2>/dev/null || true
    for _ in $(seq 1 45); do
      tcp_dead && ! docker exec "$C" pgrep -f "strata-x99" >/dev/null 2>&1 && break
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
      profile="q4lite-par4-512k"
    fi
  fi
  local prof_file="$REL_HOST/profiles/${profile}.env"
  if [ ! -f "$prof_file" ]; then
    echo "ERROR: profile not found: $prof_file" >&2
    exit 1
  fi
  if alive; then
    echo "engine already up on :8080: $(curl --noproxy '*' -s -m 3 "$URL")"
    echo "use '$0 switch $profile' or '$0 switch-to-q4lite $profile' to replace the running model"
    return 0
  fi

  # shellcheck disable=SC1090
  source "$prof_file"
  AUX_CPUS="$(resolve_aux_cpus "${AUX_CPUS:-auto}")"
  VISION_THREADS="$(resolve_vision_threads "${VISION_THREADS:-auto}")"
  printf '%s\n' "$PROFILE_NAME" > "$PROFILE_STATE"

  docker start "$C" >/dev/null 2>&1 || true
  for _ in $(seq 1 30); do
    tcp_dead && break
    sleep 2
  done
  sleep 2

  local SERVE_DIR="$REL_CTR/serve"
  local ENGINE_BIN="$REL_CTR/bin/strata-x99-q4lite"
  local VISION_EXE="$REL_CTR/bin/strata-vision-x99-hip"
  local MODEL_DIR="/data/models/qwen4-35b-a3b"
  local CFG="/data/config/${CFG_NAME}"

  local BASE_ENV="STRATA_ROCBLAS_TUNING=/data/tuning/q4lite-gfx906-rocblas-5.5.0.cd957402309.txt STRATA_NO_ARENA_THP=1 STRATA_HIP_PROMPT_F16=1 STRATA_GDN_HEAD=1 STRATA_GDN_PP=2 STRATA_GDN_CONVL2=1 STRATA_GDN_NOY=1 STRATA_QSA_DOT2=1 STRATA_QSA_DOT2_FAST=${QSA_DOT2_FAST:-1} STRATA_MTP_PREFILL_SYNC=1 STRATA_MTP_HIP_PRIO=1 STRATA_COPY_HIP_PRIO=1 STRATA_MTP_STAGE0=${MTP_STAGE0:-0} STRATA_MTP_Q4_EXPERTS=0 STRATA_STAGE_TRIM=1 STRATA_ARENA_MMAP=1 STRATA_DROP_EXPERT_PAGES=1 STRATA_REFILL_PARTS=1 STRATA_STAGER_THREADS=8 STRATA_SPLIT_OWN_HEADROOM_MIB=256 STRATA_SPLIT_MTP_BATCH=1 STRATA_MTP_BATCH_F16=1 STRATA_SPLIT_CPU_SHARE=0 STRATA_PREFILL_CPU_SHARE_BATCH=0 STRATA_PIPED_CONCURRENT=0 STRATA_PREFILL_RING=${PREFILL_RING:-96} STRATA_PREFILL_PIPE=${PREFILL_PIPE:-400} STRATA_PIPELINE_THETA=0.05 STRATA_PIPELINE_LAZY_CHAIN=0 STRATA_BATCH_SPEC_MIN_P=${BATCH_SPEC_MIN_P:-0.55}"

  local KERNEL_ENV="STRATA_GR_NORM_FAST=1 STRATA_IQ_STAGE_GRID_MMVQ=1 STRATA_MMVF_ROWS=1 STRATA_MMVQ_XLDS=1 STRATA_MMVQ_Q6X4=1 STRATA_MMVQ_Q4X4=1 STRATA_MMVQ_Q5X4=1 STRATA_MMVQ_Q8_GFX906=3 STRATA_IQ_MMVQ_XLDS=1 STRATA_IQ_MMVQ_RB=8 STRATA_IQ_MMVQ_R2=1 STRATA_GR_SPLIT=1 STRATA_GR_DOWN_ROWS=1 STRATA_GR_SPLIT_NORM=2 STRATA_GR_DOWN_PIPE=1 STRATA_PF_RP=1 STRATA_PF_RP_KQ=0 STRATA_SELECT_SIMT=3 STRATA_TOPK_REG_MIN_BLOCKS=2048 STRATA_TOPK_STREAM=2 STRATA_ATTN_MERGE_V2=1 STRATA_ATTN_LANECELL=1 STRATA_BATCH_SLOT_RUNS=1 STRATA_QFUSE_HC=1 STRATA_QFUSE=1 STRATA_LFUSE=1 STRATA_TSUM=1 STRATA_HEAD_MIX_MULTI=1 STRATA_SH_STREAM=0 STRATA_P16=1 STRATA_P16_MMVQ=1 STRATA_QSA_ROWS=1 STRATA_TOPK_MB_GFX906=1 STRATA_SELECT_LONG=1 STRATA_SELECT_LONG_AT=8192 STRATA_MULTI_BLOCK_ARGMAX=1 STRATA_ARGMAX_ROWS=1 STRATA_BF16_W64=0 STRATA_L2_PF=0 STRATA_MTP_SHARED_BRANCH=0 STRATA_NORM_ROPE=1 STRATA_VERIFY_QDEDUP=1 STRATA_P17_HOST_PIPE=1 STRATA_P17_COMBINE=1 STRATA_P17_Q6K=3 STRATA_P17_Q40=1 STRATA_P17_ROUTER_TOPK=3 STRATA_P17_SKIP_NOPCIE=1 STRATA_P17_HC=1 STRATA_P17_SHEXP=0 STRATA_P17_GDN=1 STRATA_P17_QSA_ATTN=1 STRATA_HIP_ROUTER_W64=1 STRATA_SMALL_UNR=3 STRATA_EXPERT_V2K=${EXPERT_V2K:-0} STRATA_EXP_MODE=7 STRATA_PREFILL_MMQ=1 STRATA_MMQ_KQ=1 STRATA_KQ_SPLIT=1 STRATA_HIP_SWIGLU_FUSED=1 STRATA_Q4LITE_GU_LDS=8 STRATA_Q4LITE_GU_512=0 STRATA_Q4LITE_Q5_DOWN_SUB8=1 STRATA_Q4LITE_Q6_DOWN_SUB16=${Q6_DOWN_SUB16:-1} STRATA_Q4LITE_ROUTER_FUSE=1 STRATA_Q4LITE_UP_MODE=1 STRATA_FUSE_HEAD_GR=1 STRATA_GDN_DOT2=0 STRATA_HC_MIX_H16=1 STRATA_GDN_Z_H16=0 STRATA_PF_QKV_H16=0 STRATA_PF_BO_H16=1 STRATA_PF_SHEXP_H16=1 STRATA_PF_LO_H16=1 STRATA_PF_HC_INJ_FAST=1 STRATA_DENSE_MMQ=1 STRATA_DENSE_RP=1 STRATA_DENSE_MMQ_MIN_T=512 STRATA_DENSE_MMQ_FAST=${DENSE_MMQ_FAST:-1} STRATA_DENSE_MMQ_R=5120 STRATA_DENSE_MMQ_SKIP=attn_k.,attn_v.,shexp.,ssm_out.,attn_output. STRATA_Q8_PACKED=0 STRATA_Q6_PACKED=0 STRATA_HC_Q8=${HC_Q8:-2} STRATA_HC_Q8_UP_BLK=512 STRATA_HC_Q8_INJECT=0 STRATA_HC_BF16_INJ_FAST=1 STRATA_GROUP_COPY=${GROUP_COPY:-0}"

  local PAR_ENV=""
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
  if [ "${PIPED_LEAD_IN_SKIP_MAX:-0}" -gt 0 ]; then
    SCHED_ENV="${SCHED_ENV} STRATA_PIPED_LEAD_IN_SKIP_MAX=${PIPED_LEAD_IN_SKIP_MAX}"
  fi
  if [ "${SLOT_READ:-0}" -gt 0 ]; then
    SCHED_ENV="${SCHED_ENV} STRATA_SLOT_READ=1"
    if [ "${SLOT_READ_MAX:-0}" -gt 0 ]; then
      SCHED_ENV="${SCHED_ENV} STRATA_SLOT_READ_MAX=${SLOT_READ_MAX}"
    fi
    if [ "${SLOT_READ_WIDE:-0}" -gt 0 ]; then
      SCHED_ENV="${SCHED_ENV} STRATA_SLOT_READ_WIDE=1"
    fi
    if [ "${SLOT_READ_AHEAD:-0}" -gt 0 ]; then
      SCHED_ENV="${SCHED_ENV} STRATA_SLOT_READ_AHEAD=1"
    fi
  fi
  if [ -n "${PARALLEL_STICKY_S:-}" ]; then
    SCHED_ENV="${SCHED_ENV} STRATA_PARALLEL_STICKY_S=${PARALLEL_STICKY_S}"
  fi
  if [ "${POST_LOAD_DROP_CACHE:-0}" -gt 0 ]; then
    SCHED_ENV="${SCHED_ENV} STRATA_POST_LOAD_DROP_CACHE=1"
  fi
  if [ -n "${PLE_AUTO_RAM:-}" ]; then
    SCHED_ENV="${SCHED_ENV} STRATA_PLE_AUTO_RAM=${PLE_AUTO_RAM}"
  fi
  if [ "${KV_COPY_RESIDENT:-0}" -gt 0 ]; then
    SCHED_ENV="${SCHED_ENV} STRATA_KV_COPY_RESIDENT=1"
  fi
  if [ -z "${STRATA_PIPED_DECODE_REFILL+x}" ] && [ -n "${PIPED_DECODE_REFILL:-}" ]; then
    SCHED_ENV="${SCHED_ENV} STRATA_PIPED_DECODE_REFILL=${PIPED_DECODE_REFILL}"
  fi
  if [ -z "${STRATA_PIPED_DECODE_REFILL_MIN_MS+x}" ] && [ -n "${PIPED_DECODE_REFILL_MIN_MS:-}" ]; then
    SCHED_ENV="${SCHED_ENV} STRATA_PIPED_DECODE_REFILL_MIN_MS=${PIPED_DECODE_REFILL_MIN_MS}"
  fi
  if [ -z "${STRATA_PIPED_DECODE_REFILL_SUBTRACT+x}" ] && [ -n "${PIPED_DECODE_REFILL_SUBTRACT:-}" ]; then
    SCHED_ENV="${SCHED_ENV} STRATA_PIPED_DECODE_REFILL_SUBTRACT=${PIPED_DECODE_REFILL_SUBTRACT}"
  fi
  if [ -z "${STRATA_SPILL_WRITE_MBS+x}" ] && [ "${SPILL_WRITE_MBS:-0}" -gt 0 ] 2>/dev/null; then
    SCHED_ENV="${SCHED_ENV} STRATA_SPILL_WRITE_MBS=${SPILL_WRITE_MBS}"
  fi
  if [ -z "${STRATA_SPILL_WRITE_CHUNK_KIB+x}" ] && [ "${SPILL_WRITE_CHUNK_KIB:-0}" -gt 0 ] 2>/dev/null; then
    SCHED_ENV="${SCHED_ENV} STRATA_SPILL_WRITE_CHUNK_KIB=${SPILL_WRITE_CHUNK_KIB}"
  fi
  if [ -z "${STRATA_SKIP_SUPERSEDED_SLOT_PARK+x}" ] && [ -n "${SKIP_SUPERSEDED_SLOT_PARK:-}" ]; then
    SCHED_ENV="${SCHED_ENV} STRATA_SKIP_SUPERSEDED_SLOT_PARK=${SKIP_SUPERSEDED_SLOT_PARK}"
  fi
  if [ -z "${STRATA_EFFECTIVE_NEW_SCHED+x}" ] && [ -n "${EFFECTIVE_NEW_SCHED:-}" ]; then
    SCHED_ENV="${SCHED_ENV} STRATA_EFFECTIVE_NEW_SCHED=${EFFECTIVE_NEW_SCHED}"
  fi

  local PARK_GAIN_ARGS=""
  if [ "${CONV_CACHE_PARK_GAIN:-0}" -gt 0 ] 2>/dev/null; then
    PARK_GAIN_ARGS="$(printf '%b' "        \"--conversation-cache-park-gain\",\n        \"${CONV_CACHE_PARK_GAIN}\",")"
  fi
  SPILL_ARGS=""
  if [ "${CONV_SPILL_MIB:-0}" -gt 0 ] 2>/dev/null; then
      if [ -n "${CONV_SPILL_DIR:-}" ]; then
          SPILL_ARGS="        \"--conversation-spill-dir\",\n        \"${CONV_SPILL_DIR}\","
      fi
      if [ "${CONV_SPILL_TTL_S:-0}" -gt 0 ] 2>/dev/null; then
          SPILL_ARGS="${SPILL_ARGS:+${SPILL_ARGS}\n}        \"--conversation-spill-ttl-s\",\n        \"${CONV_SPILL_TTL_S}\","
      fi
      SPILL_ARGS="$(printf '%b' "$SPILL_ARGS")"
  fi
  local PLE_ARGS=""
  if [ -n "${PLE_IO:-}" ]; then
    PLE_ARGS="        \"--ple-io\",\n        \"${PLE_IO}\","
  fi
  if [ "${PLE_ROW_CACHE:-0}" -gt 0 ] 2>/dev/null; then
    PLE_ARGS="${PLE_ARGS:+${PLE_ARGS}\n}        \"--ple-row-cache\",\n        \"${PLE_ROW_CACHE}\","
  fi
  if [ -n "$PLE_ARGS" ]; then
    PLE_ARGS="$(printf '%b' "$PLE_ARGS")"
  fi
  local PW_LINES=""
  if [ "${PIPELINE_WINDOWS:-0}" -gt 0 ]; then
    PW_LINES='        "--pipeline-windows",
        "'"$PIPELINE_WINDOWS"'",'
  fi
  local BATCH_ARGS=""
  local PAR_JSON=""
  if [ "${PARALLEL:-1}" -gt 1 ]; then
    BATCH_ARGS='        "--batch-mtp",
        "--batch-groups",
        "'"$BATCH_GROUPS"'",'
    PAR_JSON='    "parallel": '"$PARALLEL"','
    if [ "${PIPELINE_WINDOWS:-0}" -gt 0 ]; then
      PAR_ENV="STRATA_PW_WITH_BATCH=1 STRATA_PIPED_MTP=${PIPED_MTP:-2} STRATA_PIPED_LOOKUP=0"
    else
      PAR_ENV="STRATA_PIPED_MTP=${PIPED_MTP:-2} STRATA_PIPED_LOOKUP=0"
    fi
  fi
  local MTP_Q4_LINES=""
  if [ -n "${MTP_Q4:-}" ]; then
    MTP_Q4_LINES='        "--mtp-q4",
        "'"$MTP_Q4"'",'
  fi
  local SUFFIX_LINES=""
  if [ -n "${SUFFIX_DRAFT:-}" ]; then
    SUFFIX_LINES='        "--suffix-draft",
        "'"$SUFFIX_DRAFT"'",'
  fi
  local VISION_ARG=""
  local VISION_JSON=""
  local VISION_CACHE_JSON=""
  if [ "${VISION_ENABLE:-1}" -gt 0 ]; then
    if [ -n "${VISION_CACHE_DIR:-}" ]; then
      VISION_CACHE_JSON=$(printf ',\n        "cache_dir": "%s",\n        "cache_limit": %s' "$VISION_CACHE_DIR" "${VISION_CACHE_LIMIT:-256}")
    fi
    VISION_ARG='        "--vision",'
    VISION_JSON='    "vision": {
        "exe": "'"$VISION_EXE"'",
        "mmproj": "'"$MODEL_DIR"'/mmproj-BF16.gguf",
        "model": "'"$MODEL_DIR"'/qwen4-35b-a3b-ud-q4_k_xl-trunk40.gguf",
        "threads": '"$VISION_THREADS"',
        "max_tokens": '"${VISION_MAX_TOKENS:-1024}"',
        "gpu": '"${VISION_GPU:-false}"''"$VISION_CACHE_JSON"'
    },'
  fi
  local LOOP_REC_JSON=""
  if [ -n "${REASONING_LOOP_RECOVERY:-}" ] && [ "${REASONING_LOOP_RECOVERY}" != "false" ]; then
    LOOP_REC_JSON='    "reasoning_loop_recovery": "'"$REASONING_LOOP_RECOVERY"'",'
  fi
  local ANSWER_GUARD_JSON=""
  if [ -n "${ANSWER_LOOP_STOP:-}" ]; then
    ANSWER_GUARD_JSON="    \"answer_loop_stop\": ${ANSWER_LOOP_STOP},"
  fi
  if [ "${MAX_OUTPUT_CAP:-0}" -gt 0 ] 2>/dev/null; then
    ANSWER_GUARD_JSON="${ANSWER_GUARD_JSON:+${ANSWER_GUARD_JSON}
}    \"max_output_tokens_cap\": ${MAX_OUTPUT_CAP},"
  fi
  if [ -n "$ANSWER_GUARD_JSON" ]; then
    ANSWER_GUARD_JSON="$(printf '%b' "$ANSWER_GUARD_JSON")"
  fi

  docker exec "$C" mkdir -p /data/config
  if [ "${VISION_ENABLE:-1}" -gt 0 ] && [ -n "${VISION_CACHE_DIR:-}" ]; then
    docker exec "$C" mkdir -p "$VISION_CACHE_DIR"
  fi
  docker exec -i "$C" bash -c "cat > '$CFG'" <<JSON
{
    "exe": "$ENGINE_BIN",
    "args": [
        "--pack",
        "$MODEL_DIR/pack-trunk40",
        "--native",
        "$MODEL_DIR/qwen4-35b-a3b-ud-q4_k_xl-trunk40.gguf",
        "--native-dense-gguf",
        "$MODEL_DIR/qwen4-35b-a3b-ud-q4_k_xl-trunk40.gguf",
        "--ple-gguf",
        "$MODEL_DIR/Qwen4-35B-A3B-UD-Q4_K_XL-00002-of-00002.gguf",
        "--expert-profile",
        "$MODEL_DIR/expert-profile-q4lite.bin",
        "--expert-cache",
        "auto",
        "--prefill",
        "${PREFILL_CHUNK:-5120}",
        "--prefill-pipe",
        "${PREFILL_PIPE:-400}",
        "--spec",
        "$SPEC",
        "--spec-min-p",
        "$SPEC_MIN_P",
${SUFFIX_LINES:+$SUFFIX_LINES
}        "--mtp",
        "$MODEL_DIR/${MTP_DIR:-mtp-rt}",
${MTP_Q4_LINES:+$MTP_Q4_LINES
}        "--max-context",
        "$MAX_CONTEXT",
        "--kv",
        "${KV_FORMAT:-int8}",
        "--vram-reserve-mib",
        "$VRAM_RESERVE_MIB",
        "--vram-reserve-later-mib",
        "${VRAM_RESERVE_LATER_MIB:-96}",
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
${PARK_GAIN_ARGS:+$PARK_GAIN_ARGS
}        "--conversation-spill-mib",
        "${CONV_SPILL_MIB:-0}",
${SPILL_ARGS:+$SPILL_ARGS
}
        "--pool-workers",
        "${POOL_WORKERS:-1}",
        "--aux-cpus",
        "$AUX_CPUS",
${PLE_ARGS:+$PLE_ARGS
}${PW_LINES:+$PW_LINES
}${BATCH_ARGS:+$BATCH_ARGS
}${VISION_ARG:+$VISION_ARG
}        "--placeholder-strip"
    ],
    "cwd": "$MODEL_DIR",
    "tokenizer": "$MODEL_DIR/pack-trunk40/tokenizer",
    "model_name": "qwen4-35b-a3b",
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
${LOOP_REC_JSON:+$LOOP_REC_JSON
}${ANSWER_GUARD_JSON:+$ANSWER_GUARD_JSON
}${PAR_JSON:+$PAR_JSON
}    "max_queue": $MAX_QUEUE,
    "queue_timeout": $QUEUE_TIMEOUT,
${VISION_JSON:+$VISION_JSON
}    "port": 8080,
    "host": "127.0.0.1",
    "gpu": [
        $GPU_A,
        $GPU_B
    ],
    "layer_split": "$LAYER_SPLIT"
}
JSON

  # Clean trailing placeholder arg cleanly in JSON
  docker exec "$C" python3 -c "import json,pathlib; p=pathlib.Path('$CFG'); d=json.loads(p.read_text()); d['args']=[a for a in d['args'] if a!='--placeholder-strip']; p.write_text(json.dumps(d,indent=4)+'\n')"

  local -a DOCKER_ENV_ARGS=()
  local -a V22_OVERRIDES=()
  local v
  for v in \
    STRATA_PIPED_DECODE_REFILL STRATA_PIPED_DECODE_REFILL_MIN_MS STRATA_PIPED_DECODE_REFILL_SUBTRACT \
    STRATA_SKIP_SUPERSEDED_SLOT_PARK STRATA_EFFECTIVE_NEW_SCHED \
    STRATA_SPILL_WRITE_MBS STRATA_SPILL_WRITE_CHUNK_KIB \
    STRATA_P18_Q8_FUSE \
    STRATA_V22_Q8_PAIR STRATA_V22_GDN STRATA_V22_BATCH_GDN_QFUSE STRATA_V22_GDN_DC \
    STRATA_V22_ADAPT_DVO STRATA_V22_ADAPT_DVO_LOG \
    STRATA_V22_MOE STRATA_V22_MOE_AB STRATA_V22_MOE_GU STRATA_V22_MOE_GU_PIPE \
    STRATA_V22_MOE_NT_GU STRATA_V22_MOE_Q5D STRATA_V22_MOE_Q6D \
    STRATA_V22_MOE_NT_Q5D STRATA_V22_MOE_NT_Q6D \
    STRATA_V22_SHEXP_FUSE STRATA_V22_ROUTER_FUSE \
    STRATA_V22_Q6K_HEAD STRATA_V22_Q6K_GRID \
    STRATA_V22_HC STRATA_V22_HC_FUSE STRATA_V22_HC_FUSE_MAX_T \
    STRATA_V22_PF_GROUP STRATA_V22_DENSE_MMQ STRATA_V22_TOPK_R11 \
    STRATA_SPEC_FIXED STRATA_SPEC_FIXED_TABLE; do
    if [ -n "${!v+x}" ]; then
      DOCKER_ENV_ARGS+=(-e "${v}=${!v}")
      V22_OVERRIDES+=("${v}=${!v}")
    fi
  done

  local LAUNCH="cd $SERVE_DIR && $BASE_ENV $KERNEL_ENV $PAR_ENV $SCHED_ENV PYTHONPATH=/data/pylibs python3 -m serve.server --engine strata --config $CFG --port 8080 > /data/serve-q4lite.log 2>&1"

  echo "starting q4lite release=$REL_HOST profile=$PROFILE_NAME (parallel=$PARALLEL, ctx=$MAX_CONTEXT, split=$LAYER_SPLIT, kv_res=$KV_RESIDENT, reserve=${VRAM_RESERVE_MIB}/${VRAM_RESERVE_LATER_MIB:-96}MiB, pw=${PIPELINE_WINDOWS:-0}, spec=$SPEC@${SPEC_MIN_P}${SUFFIX_DRAFT:+, suffix_draft=$SUFFIX_DRAFT}, mtp_q4=${MTP_Q4:-none}, hc_q8=${HC_Q8:-2}, q6_down=${Q6_DOWN_SUB16:-1}, aux_cpus=$AUX_CPUS, vision=${VISION_ENABLE:-1}@gpu=${VISION_GPU:-false}/th=$VISION_THREADS, v22_overrides=${V22_OVERRIDES[*]:-none})"
  for _ in 1 2 3; do
    docker exec -d ${DOCKER_ENV_ARGS[@]+"${DOCKER_ENV_ARGS[@]}"} "$C" bash -c "$LAUNCH"
    local raced=""
    for _ in $(seq 1 180); do
      sleep 2
      if alive; then
        echo "engine up: $(curl --noproxy '*' -s -m 3 "$URL")"
        return 0
      fi
      if docker exec "$C" grep -q "already in use" /data/serve-q4lite.log 2>/dev/null; then
        raced=1
        break
      fi
    done
    if [ "$raced" != "1" ]; then break; fi
    docker exec "$C" bash -c 'pkill -f "serve[.]server"' 2>/dev/null || true
    sleep 10
  done
  echo "ERROR: q4lite engine did not come up within 360s (see $DATA_DIR/serve-q4lite.log)" >&2
  return 1
}

show_status() {
  echo "q4lite release  : $REL_HOST"
  echo "q4lite profile  : $(cat "$PROFILE_STATE" 2>/dev/null || echo 'UNSET')"
  echo "qfn current     : $(readlink -f "$DATA_DIR/current" 2>/dev/null || echo 'UNSET')"
  echo "health (:8080)  : $(curl --noproxy '*' -s -m 3 "$URL" 2>/dev/null || echo 'DOWN')"
  echo "models (:8080)  : $(curl --noproxy '*' -s -m 3 http://127.0.0.1:8080/v1/models 2>/dev/null || echo 'DOWN')"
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

cmd="${1:-status}"
case "$cmd" in
  start)
    start_engine "${2:-}"
    ;;
  switch|switch-to-q4lite)
    stop_engine
    start_engine "${2:-q4lite-par4-512k}"
    ;;
  switch-to-qfn)
    if [ ! -x "$QFN_SCRIPT" ]; then
      echo "ERROR: QFN launcher not found or not executable: $QFN_SCRIPT" >&2
      exit 1
    fi
    stop_engine
    DATA_DIR="$DATA_DIR" exec "$QFN_SCRIPT" start "${2:-tier-d-par2}"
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
  *)
    echo "Usage: $0 {start [profile]|switch <profile>|switch-to-q4lite [profile]|switch-to-qfn [tier-d-par2|tier-c-solo]|stop|restart [profile]|status}" >&2
    exit 2
    ;;
esac
