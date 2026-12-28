#!/usr/bin/env bash
set -u
SCRIPT_DIR="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd)"
source "$SCRIPT_DIR/lib/common.sh"
source "$SCRIPT_DIR/lib/session.sh"
source "$SCRIPT_DIR/lib/python-env.sh"
kiosk=0
require_wayland=0
require_program_audio=0
for argument in "$@"; do
    case "$argument" in
        --kiosk) kiosk=1 ;;
        --require-wayland) require_wayland=1 ;;
        --require-program-audio) require_program_audio=1 ;;
        *) die "Usage: $0 [--kiosk] [--require-wayland] [--require-program-audio]" ;;
    esac
done

PASS=0
WARN=0
FAIL=0

pass() { PASS=$((PASS+1)); printf '[PASS] %s\n' "$*"; }
warning() { WARN=$((WARN+1)); printf '[WARN] %s\n' "$*"; }
fail() { FAIL=$((FAIL+1)); printf '[FAIL] %s\n' "$*"; }

check_cmd() {
    command -v "$1" >/dev/null 2>&1 && pass "command: $1" || fail "missing command: $1"
}

check_tool_version() {
    if ! command -v "$1" >/dev/null 2>&1; then
        fail "missing command: $1"
    elif timeout 5 "$@" >/dev/null 2>&1; then
        pass "command runs: $*"
    else
        fail "cannot execute $*"
    fi
}

printf '%s\n' '===== LIGHT-BELT RK3588 VERIFY ====='

[[ "$(id -un)" == "$LB_USER" ]] && pass "user=$LB_USER" || fail "current user is $(id -un), expected $LB_USER"
[[ -d "$LB_REPO" ]] && pass "repo=$LB_REPO" || fail "repo missing: $LB_REPO"

for cmd in ssh avahi-resolve iw curl mpv git bluetoothctl pactl gdbus timeout; do
    check_cmd "$cmd"
done
check_tool_version ffprobe -version
check_tool_version ffmpeg -version
check_tool_version parec --version

systemctl is-enabled ssh >/dev/null 2>&1 && pass "ssh enabled" || fail "ssh not enabled"
systemctl is-active ssh >/dev/null 2>&1 && pass "ssh active" || fail "ssh not active"
systemctl is-active avahi-daemon >/dev/null 2>&1 && pass "avahi active" || fail "avahi not active"

systemctl is-enabled bluetooth.service >/dev/null 2>&1 && pass "bluetooth enabled" || fail "bluetooth not enabled"
systemctl is-active bluetooth.service >/dev/null 2>&1 && pass "bluetooth active" || fail "bluetooth not active"
bluetooth_pairing_policy && pass "BlueZ pairing policy" || fail "BlueZ pairing policy"
for unit in bluetooth-auto-agent.service bluetooth-public-mode.service; do
    if systemctl is-enabled "$unit" >/dev/null 2>&1 || systemctl is-active "$unit" >/dev/null 2>&1; then
        fail "$unit must be disabled; Host owns pairing behavior"
    else
        pass "$unit disabled"
    fi
done
for unit in light-belt-audio-default-sink.service light-belt-bluetooth-priority.service bluetooth-audio-loopback.service; do
    if user_systemctl is-enabled "$unit" >/dev/null 2>&1 || user_systemctl is-active "$unit" >/dev/null 2>&1; then
        fail "$unit must be disabled; Host owns audio policy"
    else
        pass "$unit disabled"
    fi
done

if native_pulseaudio 2>/dev/null; then
    pass "PulseAudio reachable for $LB_USER"
    MODULES="$(pactl list short modules 2>/dev/null || true)"
    bluetooth_policy_disables_autoplay "$MODULES" && pass "automatic A2DP loopback disabled" || fail "automatic A2DP loopback is not confirmed disabled"
    [[ "$MODULES" == *'module-bluetooth-discover'* ]] && pass "module-bluetooth-discover present" || fail "module-bluetooth-discover missing"
    bluetooth_routes_exclusive "$MODULES" && pass "Bluetooth playback routes are exclusive" || fail "foreign or competing Bluetooth playback routes"
else
    fail "pi PulseAudio session unavailable; inspect the pulseaudio user service"
fi

if check_uv; then
    pass "uv $LB_UV_VERSION installed"
else
    fail "uv missing"
fi

if [[ -x "$LB_REPO/.venv/bin/python" ]]; then
    PYVER="$($LB_REPO/.venv/bin/python -c 'import sys; print("%d.%d.%d" % sys.version_info[:3])' 2>/dev/null)"
    [[ "$PYVER" == 3.11.* ]] && pass "Python $PYVER" || fail "unexpected Python version: ${PYVER:-unknown}"
else
    fail ".venv missing"
fi

RUNTIME="$LB_REPO/config/runtime/wled-ddp-mdns.yaml"
[[ -f "$RUNTIME" ]] && pass "runtime profile exists" || fail "runtime profile missing"

user_systemctl is-enabled light-belt-host.service >/dev/null 2>&1 && pass "Host user service enabled" || fail "Host user service not enabled"
user_systemctl is-active light-belt-host.service >/dev/null 2>&1 && pass "Host user service active" || fail "Host user service not active"
if systemctl is-active --quiet light-belt-host.service || systemctl is-enabled --quiet light-belt-host.service; then
    fail "Legacy system Host is still active or enabled"
fi
HOST_UNIT="$(user_systemctl show --property=FragmentPath --value light-belt-host.service 2>/dev/null)"
HOST_UNIT_RELOAD="$(user_systemctl show --property=NeedDaemonReload --value light-belt-host.service 2>/dev/null)"
HOST_EXEC="$(user_systemctl show --property=ExecStart --value light-belt-host.service 2>/dev/null)"
if [[ -n "$HOST_UNIT" && "$HOST_UNIT_RELOAD" == no && "$HOST_EXEC" == *' LIGHT_BELT_MANAGED_PULSE_AUDIO=1 '* ]] &&
    cmp -s "$LB_REPO/systemd/user/light-belt-host.service" "$HOST_UNIT"; then
    pass "Loaded Host unit matches the release"
else
    fail "Loaded Host unit differs from the release or needs systemctl --user daemon-reload"
fi
HOST_ENV="$LB_HOME/.config/light-belt/host.env"
if [[ ! -e "$HOST_ENV" ]]; then
    pass "optional Host environment file absent"
elif [[ -f "$HOST_ENV" && ! -L "$HOST_ENV" && "$(stat -c '%a:%u' "$HOST_ENV")" == "600:$(id -u)" ]]; then
    pass "Host environment file preserved with owner-only permissions"
else
    fail "Host environment file is not a regular owner-only file: $HOST_ENV"
fi
if cmp -s "$LB_REPO/systemd/light-belt-host-session.desktop" "$LB_HOME/.config/autostart/light-belt-host-session.desktop"; then
    pass "GNOME Host login entry installed"
else
    fail "GNOME Host login entry missing or different"
fi
[[ "$(loginctl show-user "$LB_USER" -p Linger --value)" == yes ]] && pass "Host starts at boot through user linger" || fail "user linger is not enabled"
if systemctl is-enabled --quiet lb-update.timer 2>/dev/null || systemctl is-active --quiet lb-update.timer; then
    fail "LIGHT-BELT automatic update timer must remain disabled"
else
    pass "LIGHT-BELT automatic update disabled"
fi

PY="$LB_REPO/.venv/bin/python"
EXPECTED_COMMIT="$(git -C "$LB_REPO" rev-parse HEAD)" || EXPECTED_COMMIT=""
ready=0
for ((attempt=0; attempt<30; attempt++)); do
    STATUS="$(host_status_json 2>/dev/null || true)"
    if [[ -n "$EXPECTED_COMMIT" && -n "$STATUS" ]] && \
        "$PY" "$LB_REPO/host_services/runtime_health.py" --host-status "$EXPECTED_COMMIT" <<<"$STATUS" 2>/dev/null; then
        ready=1
        break
    fi
    sleep 1
done
if (( ready )); then
    pass "GET /api/v1/status confirms the real Host software and release identity"
else
    fail "Host did not become ready; inspect systemctl --user status light-belt-host and journalctl --user -u light-belt-host"
fi

MPV_SOCKET="/run/user/$(id -u)/light-belt/mpv.sock"
if (( require_wayland )); then
    if "$PY" "$LB_REPO/host_services/runtime_health.py" --display-status <<<"$STATUS" && \
       "$PY" "$LB_REPO/host_services/runtime_health.py" --mpv-socket "$MPV_SOCKET"; then
        pass "mpv IPC confirms configured fullscreen Wayland video output"
    else
        fail "Graphical acceptance requires an active pi Wayland session, connected configured output and responsive fullscreen mpv"
    fi
    mapfile -t MPV_PROCESSES < <(pgrep -a -u "$LB_USER" -x mpv 2>/dev/null | grep -F -- "--input-ipc-server=$MPV_SOCKET")
    if (( ${#MPV_PROCESSES[@]} == 1 )); then
        MPV_ARGS="${MPV_PROCESSES[0]}"
        [[ "$MPV_ARGS" == *'--fullscreen'* ]] && pass "mpv fullscreen kiosk" || fail "mpv missing --fullscreen"
        [[ "$MPV_ARGS" == *'--force-window=immediate'* ]] && pass "mpv creates its startup window immediately" || fail "mpv startup window is not immediate"
        [[ "$MPV_ARGS" == *'--gpu-context=wayland'* ]] && pass "mpv native Wayland context" || fail "mpv is not using native Wayland"
        [[ "$MPV_ARGS" != *'--vo=xv'* ]] && pass "mpv does not force legacy xv" || fail "mpv still forces --vo=xv"
        [[ "$MPV_ARGS" == *'--audio-client-name=LIGHT-BELT-LocalMedia'* ]] && pass "mpv PulseAudio identity present" || fail "mpv missing LIGHT-BELT-LocalMedia identity"
    else
        fail "Expected exactly one pi mpv process serving $MPV_SOCKET"
    fi
fi


if (( require_program_audio )); then
    CONTROL_STATE="$(host_local_json /control/state 2>/dev/null || true)"
    if "$PY" "$LB_REPO/host_services/runtime_health.py" --program-audio <<<"$CONTROL_STATE"; then
        pass "Program audio has a selected track and verified unmuted PulseAudio output"
    else
        fail "Program audio route is not confirmed; inspect /control/state during an unmuted audio track"
    fi
fi

FORBIDDEN_LOOPBACK_CREATE="pactl load-module"" module-loopback"
if grep -R -n -F -- "$FORBIDDEN_LOOPBACK_CREATE" \
    "$LB_REPO/scripts/deploy/rk3588" "$LB_REPO/systemd" >/dev/null 2>&1; then
    fail "permanent deployment contains manual Bluetooth loopback creation"
else
    pass "deployment contains no manual Bluetooth loopback creation"
fi

# 监管域是厂家/BSP 与现场部署的交界。脚本写入持久兜底并尝试 iw reg set，
# 但不盲改 bootloader；如果内核仍为 00，这里明确警告而不是伪造 PASS。
REGDOM="$(cat /sys/module/cfg80211/parameters/ieee80211_regdom 2>/dev/null || true)"
if [[ "$REGDOM" == "$LB_REGDOM" ]]; then
    pass "Wi-Fi regulatory domain=$LB_REGDOM"
else
    warning "Wi-Fi regulatory domain=${REGDOM:-unknown}, expected $LB_REGDOM；请由厂家镜像/bootloader 固化后重启验收"
fi

if bash "$SCRIPT_DIR/setup-update-policy.sh" --check; then
    pass "Independent system update, proposed and popup policy verified"
else
    fail "Independent update policy is not effective"
fi

UID_NOW="$(id -u)"
if (( kiosk )) && [[ -S "/run/user/$UID_NOW/bus" ]]; then
    export XDG_RUNTIME_DIR="/run/user/$UID_NOW"
    export DBUS_SESSION_BUS_ADDRESS="unix:path=$XDG_RUNTIME_DIR/bus"
    BANNERS="$(gsettings get org.gnome.desktop.notifications show-banners 2>/dev/null || true)"
    [[ "$BANNERS" == "false" ]] && pass "GNOME notification banners disabled" || warning "GNOME banner setting=${BANNERS:-unknown}"
elif (( kiosk )); then
    warning "GNOME DBus session unavailable；kiosk settings will be replayed by autostart at login"
fi

printf '\nRESULT: PASS=%d WARN=%d FAIL=%d\n' "$PASS" "$WARN" "$FAIL"
if (( FAIL > 0 )); then
    printf 'LIGHT-BELT RK3588 DEPLOYMENT: FAIL\n'
    exit 1
fi
printf 'LIGHT-BELT RK3588 DEPLOYMENT: PASS\n'
if (( WARN > 0 )); then
    printf 'Deployment passed with %d warning(s).\n' "$WARN"
fi
