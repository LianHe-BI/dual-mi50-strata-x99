#!/bin/sh
# Parameterized MI50 thermal & power guard (bound by silicon unique_id, immune to PCIe/DRM renumbering).
# Reads optional overrides from /etc/mi50-guard.conf:
#   DEFAULT_CAP_W=180
#   CAP_<unique_id>=170
set -eu

DEFAULT_CAP_W=180
CONF="/etc/mi50-guard.conf"
if [ -r "$CONF" ]; then
    # shellcheck disable=SC1090
    . "$CONF"
fi

for D in /sys/class/drm/card*/device/hwmon/hwmon*; do
    [ -e "$D/power1_cap" ] && [ -e "$D/pwm1" ] || continue
    UID_HEX=$(cat "$D/../../unique_id" 2>/dev/null | tr -cd '0-9a-fA-F' || true)
    CAP_W="$DEFAULT_CAP_W"
    if [ -n "$UID_HEX" ]; then
        VAR_NAME="CAP_${UID_HEX}"
        eval "OVR=\${${VAR_NAME}:-}"
        if [ -n "$OVR" ]; then
            CAP_W="$OVR"
        fi
    fi
    CAP_UW=$((CAP_W * 1000000))
    [ "$(cat "$D/power1_cap" 2>/dev/null || true)" = "$CAP_UW" ] || echo "$CAP_UW" > "$D/power1_cap"
    [ "$(cat "$D/pwm1_enable" 2>/dev/null || true)" = "1" ] || echo 1 > "$D/pwm1_enable"
    [ "$(cat "$D/pwm1" 2>/dev/null || true)" = "255" ] || echo 255 > "$D/pwm1"
done
exit 0
