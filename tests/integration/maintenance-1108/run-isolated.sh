#!/usr/bin/env bash
set -Eeuo pipefail

repo_arg="${1:?usage: run-isolated.sh <repository> [source-root] [--baseline]}"
source_arg="${2:-$repo_arg}"
mode="${3:-}"
if [[ "${4:-}" != "--inside" ]]; then
    exec unshare --mount --net --pid --fork --mount-proc bash "$0" \
        "$repo_arg" "$source_arg" "$mode" --inside
fi

repo="$(realpath -- "$repo_arg")"
tmpbase="$(mktemp -d /tmp/lb-maintenance-1108.XXXXXX)"
pa_pid=""
weston_pid=""

cleanup() {
    local status=$?
    if (( status != 0 )) && [[ -f "$tmpbase/project/tmp/maintenance-1108-host.log" ]]; then
        tail -n 45 "$tmpbase/project/tmp/maintenance-1108-host.log" >&2
    fi
    [[ -z "$weston_pid" ]] || kill "$weston_pid" 2>/dev/null || true
    [[ -z "$pa_pid" ]] || kill "$pa_pid" 2>/dev/null || true
    case "$tmpbase" in
        /tmp/lb-maintenance-1108.*) rm -rf -- "$tmpbase" ;;
        *) printf 'refusing to remove unexpected temporary path %s\n' "$tmpbase" >&2 ;;
    esac
    exit "$status"
}
trap cleanup EXIT

mount --make-rprivate /
ip link set lo up
mkdir -p /work
mount --bind "$repo" /work
mount -o remount,ro,bind /work
case "$source_arg" in
    "$repo") source_root=/work ;;
    "$repo"/*) source_root="/work/${source_arg#"$repo"/}" ;;
    /work|/work/*) source_root="$source_arg" ;;
    *) printf 'source root must be the repository or a path inside it\n' >&2; exit 2 ;;
esac
mount -t tmpfs tmpfs /run
mkdir -p /run/dbus
dbus-daemon --system --fork

project="$tmpbase/project"
mkdir -p "$project"
for item in host_services light_engine config assets; do
    cp -a "$source_root/$item" "$project/"
done
mkdir -p "$project/scripts/runtime" "$project/tests/integration/maintenance-1108"
cp -a "$source_root/scripts/runtime/resolve_nodes.py" "$project/scripts/runtime/"
cp /work/tests/integration/maintenance-1108/{probe_av.py,probe_round2.py} \
    "$project/tests/integration/maintenance-1108/"
mkdir -p "$project/tmp"

chmod 755 "$tmpbase"
mkdir "$tmpbase/pulse"
chown pulse:pulse "$tmpbase/pulse"
pulse_socket="$tmpbase/pulse/native"
export PULSE_SERVER="unix:$pulse_socket"
pulseaudio --system --daemonize=no --exit-idle-time=-1 -n --log-target=stderr \
    --load="module-native-protocol-unix socket=$pulse_socket auth-anonymous=1" \
    >"$tmpbase/pulseaudio.log" 2>&1 &
pa_pid=$!
export LIGHT_BELT_PROBE_PA_PID="$pa_pid"
for _ in $(seq 1 60); do
    pactl info >/dev/null 2>&1 && break
    sleep 0.1
done
pactl info >/dev/null
pactl load-module module-null-sink sink_name=rt5616 >/dev/null
pactl load-module module-null-sink sink_name=decoy >/dev/null
pactl set-default-sink rt5616

mkdir -m 700 "$tmpbase/wayland"
export XDG_RUNTIME_DIR="$tmpbase/wayland"
export WAYLAND_DISPLAY=wlprobe
export XDG_SESSION_ID=maintenance-1108-probe
export XDG_SESSION_TYPE=wayland
export MPV_GPU_CONTEXT=wayland
weston --no-config --backend=headless-backend.so --use-gl --shell=kiosk-shell.so \
    --width=800 --height=600 --socket=wlprobe --log="$tmpbase/weston.log" --idle-time=0 \
    >"$tmpbase/weston-stdout.log" 2>&1 &
weston_pid=$!
for _ in $(seq 1 80); do
    [[ -S "$XDG_RUNTIME_DIR/$WAYLAND_DISPLAY" ]] && break
    sleep 0.1
done
[[ -S "$XDG_RUNTIME_DIR/$WAYLAND_DISPLAY" ]]

printf 'Jammy mpv %s\n' "$(mpv --version | sed -n '1p')"
printf 'PulseAudio %s\n' "$(pulseaudio --version)"
printf 'Weston %s\n' "$(weston --version)"
printf 'FFmpeg %s\n' "$(ffmpeg -version | sed -n '1p')"

cd "$project"
export PYTHONPATH="$project"
export PYTHONDONTWRITEBYTECODE=1
export PYTHONUNBUFFERED=1
export MPV_SOCKET_PATH="$tmpbase/mpv.sock"
python_args=()
probe=probe_av.py
case "$mode" in
    --baseline) python_args+=(--baseline) ;;
    --round2) probe=probe_round2.py ;;
    "") ;;
    *) printf 'unknown probe mode: %s\n' "$mode" >&2; exit 2 ;;
esac
python_bin="${LIGHT_BELT_PROBE_PYTHON:-/tmp/light-belt-1108-venv/bin/python}"
[[ -x "$python_bin" ]]
"$python_bin" \
    "$project/tests/integration/maintenance-1108/$probe" "${python_args[@]}"
