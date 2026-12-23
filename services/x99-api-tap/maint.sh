#!/usr/bin/env bash
# Loopback-only CLI helper for x99-api-tap Maintenance / Debug IP Isolation Mode.
# Talks strictly to http://127.0.0.1:3009/maintenance on the x99 host.
#
# Usage:
#   ./maint.sh status
#   ./maint.sh on    [reason] [--allow ip1,ip2] [--allow-me] [--abort-others]
#   ./maint.sh debug [reason] [--allow ip1,ip2] [--allow-me] [--abort-others]
#   ./maint.sh off
#
# Notes:
#   - 127.0.0.1 and ::1 are ALWAYS whitelisted so x99-monitor and local checks keep running.
#   - When --allow is omitted, x99-api-tap preserves the active allowlist (initialized from
#     TAP_MAINTENANCE_ALLOW_IPS or TAP_PRIORITY_IPS).
#   - Use --allow-me over SSH to append the caller's SSH_CLIENT IP automatically.
#   - Use --abort-others to immediately terminate in-flight requests from non-whitelisted IPs.
set -euo pipefail

ADMIN_URL="${TAP_ADMIN_URL:-http://127.0.0.1:3009}/maintenance"

usage() {
  cat <<'EOF'
Usage:
  maint.sh status
  maint.sh on    [reason] [--allow ip1,ip2] [--allow-me] [--abort-others]
  maint.sh debug [reason] [--allow ip1,ip2] [--allow-me] [--abort-others]
  maint.sh off
EOF
}

cmd="${1:-status}"
if [[ "$cmd" == "-h" || "$cmd" == "--help" || "$cmd" == "help" ]]; then
  usage
  exit 0
fi
shift || true

case "$cmd" in
  status)
    curl --noproxy '*' -fsS "$ADMIN_URL" | python3 -m json.tool
    ;;
  off)
    curl --noproxy '*' -fsS -X POST "$ADMIN_URL" \
      -H "Content-Type: application/json" \
      -d '{"enabled":false,"mode":"off"}' | python3 -m json.tool
    ;;
  on|maintenance|debug)
    mode="maintenance"
    [[ "$cmd" == "debug" ]] && mode="debug"
    reason=""
    allow_ips=""
    add_allow_ips=""
    abort_others="false"
    while [[ $# -gt 0 ]]; do
      case "$1" in
        --allow)
          allow_ips="${2:-}"
          shift 2
          ;;
        --add-allow)
          add_allow_ips="${2:-}"
          shift 2
          ;;
        --allow-me)
          ssh_client="${SSH_CLIENT:-}"
          ssh_ip="${ssh_client%% *}"
          if [[ -n "$ssh_ip" ]]; then
            add_allow_ips="${add_allow_ips:+${add_allow_ips},}${ssh_ip}"
          fi
          shift
          ;;
        --abort-others)
          abort_others="true"
          shift
          ;;
        -*)
          echo "Unknown option: $1" >&2
          usage >&2
          exit 2
          ;;
        *)
          if [[ -z "$reason" ]]; then
            reason="$1"
          else
            reason="${reason} $1"
          fi
          shift
          ;;
      esac
    done

    payload="$(python3 - "$mode" "$reason" "$allow_ips" "$add_allow_ips" "$abort_others" <<'PY'
import json, sys
mode, reason, allow_ips, add_allow_ips, abort_others = sys.argv[1:6]
obj = {"enabled": True, "mode": mode, "abort_others": abort_others == "true"}
if reason:
    obj["reason"] = reason
if allow_ips:
    obj["allow_ips"] = [x.strip() for x in allow_ips.split(",") if x.strip()]
elif add_allow_ips:
    obj["add_allow_ips"] = [x.strip() for x in add_allow_ips.split(",") if x.strip()]
print(json.dumps(obj, ensure_ascii=False))
PY
)"
    curl --noproxy '*' -fsS -X POST "$ADMIN_URL" \
      -H "Content-Type: application/json" \
      -d "$payload" | python3 -m json.tool
    ;;
  *)
    echo "Unknown subcommand: $cmd" >&2
    usage >&2
    exit 2
    ;;
esac
