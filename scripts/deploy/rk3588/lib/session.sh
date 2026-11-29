#!/usr/bin/env bash

user_systemctl() {
    local runtime="/run/user/$(id -u)"
    XDG_RUNTIME_DIR="$runtime" DBUS_SESSION_BUS_ADDRESS="unix:path=$runtime/bus" \
        systemctl --user "$@"
}

reject_competing_audio_stack() {
    local info unit
    for unit in pipewire-pulse.service pipewire-pulse.socket; do
        if user_systemctl is-active --quiet "$unit" 2>/dev/null; then
            die "$unit is active. The existing audio stack requires operator review."
        fi
    done
    if command -v pactl >/dev/null && info="$(LC_ALL=C pactl info 2>/dev/null)"; then
        grep -qix 'Server Name: pulseaudio' <<< "$info" || \
            die "The active pi audio server is unsupported. The existing stack was preserved."
    fi
}

start_native_pulseaudio() {
    local attempt
    reject_competing_audio_stack
    user_systemctl enable --now pulseaudio.socket
    user_systemctl start pulseaudio.service
    for ((attempt=0; attempt<10; attempt++)); do
        if native_pulseaudio 2>/dev/null; then return 0; fi
        sleep 0.2
    done
    die "Cannot establish native PulseAudio for $LB_USER"
}

host_status_json() {
    if [[ -n "${1:-}" ]]; then
        curl -fsS --max-time 3 "$1"
        return
    fi
    host_local_json /api/v1/status
}

host_local_json() {
    local endpoint="$1"
    curl -fsS --noproxy '*' --max-time 2 "http://127.0.0.1:8443$endpoint" 2>/dev/null ||
        curl -kfsS --noproxy '*' --max-time 2 "https://127.0.0.1:8443$endpoint"
}

install_owned_file() {
    local source="$1" destination="$2" mode="${3:-0644}"
    [[ ! -L "$destination" ]] || die "Refusing to replace symlink: $destination"
    if [[ -f "$destination" ]] && cmp -s "$source" "$destination"; then return; fi
    if [[ -e "$destination" && ! -e "$destination.light-belt.bak" ]]; then
        cp -p -- "$destination" "$destination.light-belt.bak"
    fi
    install -m "$mode" "$source" "$destination"
}
