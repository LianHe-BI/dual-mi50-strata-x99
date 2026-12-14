#!/bin/sh
# Parameterized MI50 thermal & power guard (bound by silicon unique_id, immune to PCIe/DRM renumbering).
# Reads optional overrides from /etc/mi50-guard.conf (or MI50_GUARD_CONF):
#   DEFAULT_CAP_W=180
#   CAP_<unique_id>=170
set -eu

DEFAULT_CAP_W=180
CONF="${MI50_GUARD_CONF:-/etc/mi50-guard.conf}"
DRM_ROOT="${DRM_ROOT:-/sys/class/drm}"

if [ -r "$CONF" ]; then
    # shellcheck disable=SC1090
    . "$CONF"
fi

lookup_uid_cap() {
    uid_lc="$1"
    [ -r "$CONF" ] || return 0
    awk -v target="cap_${uid_lc}" '
        {
            sub(/#.*/, "")
            gsub(/^[[:space:]]+|[[:space:]]+$/, "")
            if ($0 == "" || index($0, "=") == 0) next
            eq = index($0, "=")
            k = substr($0, 1, eq - 1)
            v = substr($0, eq + 1)
            gsub(/^[[:space:]]+|[[:space:]]+$/, "", k)
            gsub(/^[[:space:]]+|[[:space:]]+$/, "", v)
            gsub(/^["'\'']|["'\'']$/, "", v)
            if (tolower(k) == target && v ~ /^[0-9]+$/) val = v
        }
        END { if (val != "") print val }
    ' "$CONF"
}

for D in "$DRM_ROOT"/card*/device/hwmon/hwmon*; do
    [ -e "$D/power1_cap" ] && [ -e "$D/pwm1" ] || continue
    DEV_DIR="$D/../.."
    if [ -f "$DEV_DIR/vendor" ]; then
        VEND=$(tr 'A-F' 'a-f' < "$DEV_DIR/vendor" | tr -d '[:space:]')
        [ "$VEND" = "0x1002" ] || continue
    fi
    if [ -f "$DEV_DIR/device" ]; then
        DEVID=$(tr 'A-F' 'a-f' < "$DEV_DIR/device" | tr -d '[:space:]')
        case "$DEVID" in
            0x66a0|0x66a1|0x66a2|0x66a3|0x66a7|0x66af) ;;
            *) continue ;;
        esac
    fi
    UID_HEX=$(cat "$DEV_DIR/unique_id" 2>/dev/null | tr -cd '0-9a-fA-F' | tr 'A-F' 'a-f' || true)
    CAP_W="$DEFAULT_CAP_W"
    if [ -n "$UID_HEX" ]; then
        OVR=$(lookup_uid_cap "$UID_HEX")
        if [ -n "$OVR" ]; then
            CAP_W="$OVR"
        fi
    fi
    CAP_UW=$((CAP_W * 1000000))
    [ "$(cat "$D/power1_cap" 2>/dev/null || true)" = "$CAP_UW" ] || echo "$CAP_UW" > "$D/power1_cap"
    if [ -e "$D/pwm1_enable" ]; then
        [ "$(cat "$D/pwm1_enable" 2>/dev/null || true)" = "1" ] || echo 1 > "$D/pwm1_enable"
    fi
    [ "$(cat "$D/pwm1" 2>/dev/null || true)" = "255" ] || echo 255 > "$D/pwm1"
done
exit 0
