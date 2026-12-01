#!/usr/bin/env bash
set -Eeuo pipefail

if [[ "$#" -eq 0 ]]; then
    printf 'usage: run-idle-probe.sh <repository>\n' >&2
    exit 2
fi
repo_arg="$1"
if [[ "$#" -lt 2 ]]; then
    exec unshare --mount --net --pid --fork --mount-proc bash "$0" "$repo_arg" --inside
fi
if [[ "$2" != --inside ]]; then
    printf 'usage: run-idle-probe.sh <repository>\n' >&2
    exit 2
fi

repo="$(realpath -- "$repo_arg")"
mount --make-rprivate /
ip link set lo up
mount -t tmpfs tmpfs /run
mkdir -p /run/dbus
dbus-daemon --system --fork
probe_dir="$(mktemp -d /tmp/light-belt-idle.XXXXXX)"
chmod 755 "$probe_dir"
mkdir "$probe_dir/pulse"
chown pulse:pulse "$probe_dir/pulse"
export PULSE_SERVER="unix:$probe_dir/pulse/native"
pulseaudio --system --daemonize=no --exit-idle-time=-1 -n --log-level=debug \
    --load="module-native-protocol-unix socket=$probe_dir/pulse/native auth-anonymous=1" \
    --load="module-cli-protocol-unix socket=$probe_dir/pulse/cli" \
    >"$probe_dir/pulseaudio.log" 2>&1 &
pulse_pid=$!
export LIGHT_BELT_IDLE_PULSE_PID="$pulse_pid"

cleanup() {
    local status=$?
    kill "$pulse_pid" 2>/dev/null || true
    wait "$pulse_pid" 2>/dev/null || true
    local evidence="$repo/tmp/maintenance-1108-round2/f01/runtime"
    mkdir -p "$evidence"
    cp "$probe_dir/"*.log "$evidence/" || true
    case "$probe_dir" in
        /tmp/light-belt-idle.*) rm -rf -- "$probe_dir" ;;
        *) printf 'Unexpected temporary directory %s\n' "$probe_dir" >&2 ;;
    esac
    exit "$status"
}
trap cleanup EXIT

for _ in $(seq 1 60); do
    pactl info >/dev/null 2>&1 && break
    sleep 0.1
done
pactl info >/dev/null
pulseaudio --version
mpv --version | sed -n '1p'
dpkg-query -W pulseaudio mpv libasound2
export PYTHONDONTWRITEBYTECODE=1
probe_python=/tmp/light-belt-1108-venv/bin/python
configured_python="$(printenv LIGHT_BELT_PROBE_PYTHON || true)"
[[ -z "$configured_python" ]] || probe_python="$configured_python"
if [[ "$(printenv LIGHT_BELT_IDLE_RECOVERY_ONLY || true)" == 1 ]]; then
    "$probe_python" "$repo/tests/integration/maintenance-1108/idle_suspend_probe.py" --work-dir "$probe_dir" --recovery-only
else
    "$probe_python" "$repo/tests/integration/maintenance-1108/idle_suspend_probe.py" --work-dir "$probe_dir"
fi
