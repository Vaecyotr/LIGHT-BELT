#!/usr/bin/env bash
set -Eeuo pipefail

LB_USER="${LIGHT_BELT_USER:-pi}"
LB_HOME="${LIGHT_BELT_HOME:-/home/$LB_USER}"
LB_REPO="${LIGHT_BELT_REPO:-$LB_HOME/LIGHT-BELT}"
LB_PYTHON_VERSION="${LIGHT_BELT_PYTHON_VERSION:-3.11.14}"
LB_REGDOM="${LIGHT_BELT_REGDOM:-CN}"

_ts() { date '+%Y-%m-%d %H:%M:%S'; }
log()  { printf '[%s] %s\n' "$(_ts)" "$*"; }
ok()   { printf '[PASS] %s\n' "$*"; }
warn() { printf '[WARN] %s\n' "$*" >&2; }
die()  { printf '[FAIL] %s\n' "$*" >&2; exit 1; }

require_target_user() {
    if [[ "$(id -un)" != "$LB_USER" ]]; then
        die "请以 $LB_USER 用户运行，不要用 sudo 启动整个脚本。需要 root 的步骤会自动调用 sudo。"
    fi
    if [[ "$HOME" != "$LB_HOME" ]]; then
        warn "HOME=$HOME，与预期 $LB_HOME 不同。"
    fi
}

require_repo() {
    [[ -d "$LB_REPO/.git" || -f "$LB_REPO/.git" ]] || die "找不到 Git 仓库: $LB_REPO"
    [[ -f "$LB_REPO/pyproject.toml" ]] || die "缺少 $LB_REPO/pyproject.toml"
}

ensure_sudo() {
    sudo -v || die "无法获得 sudo 权限"
}

native_pulseaudio() {
    local server
    server="$(LC_ALL=C pactl info | sed -n 's/^Server Name: //p')" || return 1
    [[ "${server,,}" == pulseaudio ]]
}

bluetooth_pairing_policy() {
    /usr/bin/python3 - "${LIGHT_BELT_BLUEZ_CONFIG:-/etc/bluetooth/main.conf}" <<'PY'
from configparser import ConfigParser
import sys

config = ConfigParser(interpolation=None, strict=False)
config.optionxform = str
with open(sys.argv[1], encoding="utf-8") as stream:
    config.read_file(stream)
if (config.get("General", "JustWorksRepairing", fallback=None) != "confirm"
        or not config.getboolean("Policy", "AutoEnable", fallback=False)):
    sys.exit("Expected [General] JustWorksRepairing=confirm and [Policy] AutoEnable=true")
PY
}

bluetooth_policy_disables_autoplay() {
    awk '$2 == "module-bluetooth-policy" {
        count++
        for (i = 3; i <= NF; i++) if ($i ~ /^a2dp_source=(false|no|0)$/) disabled++
    } END { exit !(count == 1 && disabled == 1) }' <<<"$1"
}

bluetooth_routes_exclusive() {
    awk '$2 == "module-loopback" && $0 ~ /bluez_source\./ {
        if ($0 !~ /sink_input_properties=["\047]?light_belt\.route_owner=/) foreign++
        else owned++
    } END { exit !(foreign == 0 && owned <= 1) }' <<<"$1"
}

run_repo_script() {
    local script="$1"
    shift || true
    bash "$LB_REPO/scripts/deploy/rk3588/$script" "$@"
}
