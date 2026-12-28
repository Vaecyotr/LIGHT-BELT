"""Run deployment orchestration with isolated system commands and modules."""

import os
from pathlib import Path
import shutil
import subprocess
import sys

import pytest

from tests.test_update_transaction import BASH, posix
from tests.test_rk3588_bluetooth_deployment import prepare_pairing_check


STAGES = ["preflight.sh", "setup-python.sh", "setup-update-policy.sh", "setup-system.sh",
          "setup-bluetooth.sh", "setup-kiosk.sh", "setup-runtime.sh", "install-services.sh",
          "verify-install.sh"]


def run_bootstrap(tmp_path, *arguments, fail="", active=False, legacy=False, previous=False, timer=False,
                  install_missing_package=False, plc_active=False):
    if BASH is None:
        pytest.fail("Deployment tests require runnable Git Bash")
    root = tmp_path / "LIGHT-BELT"
    deploy = root / "scripts/deploy/rk3588"
    (deploy / "lib").mkdir(parents=True)
    (root / ".git").mkdir()
    (root / "pyproject.toml").touch()
    source = Path("scripts/deploy/rk3588")
    shutil.copy2(source / "bootstrap.sh", deploy / "bootstrap.sh")
    for path in (source / "lib").glob("*.sh"):
        shutil.copy2(path, deploy / "lib" / path.name)
    for path, content in {
        ".config/pulse/default.pa": "previous PA profile\n",
        ".config/systemd/user/light-belt-host.service": "previous Host unit\n",
        ".config/systemd/user/light-belt-plc-status.service": "previous PLC unit\n",
        "system-units/lb-update.service": "previous updater unit\n",
        "bluez.conf": "previous BlueZ config\n",
        "LIGHT-BELT/config/runtime/wled-ddp-mdns.yaml": "previous runtime profile\n",
    }.items():
        fixture = tmp_path / path
        fixture.parent.mkdir(parents=True, exist_ok=True)
        fixture.write_text(content, encoding="utf-8", newline="\n")
    for name in STAGES:
        (deploy / name).write_text('''#!/usr/bin/env bash
name="$(basename "$0")"
printf 'stage %s %s\\n' "$name" "$*" >> "$CASE/events"
[[ "$name" != "$FAIL_STAGE" || "${1:-}" == --check ]] || exit 9
if [[ "$name" == install-services.sh ]]; then
    printf 'new Host unit\n' > "$CASE/.config/systemd/user/light-belt-host.service"
    printf 'new PLC unit\n' > "$CASE/.config/systemd/user/light-belt-plc-status.service"
    printf 'new sink unit\n' > "$CASE/.config/systemd/user/light-belt-audio-default-sink.service"
    printf 'new updater unit\n' > "$CASE/system-units/lb-update.service"
    mkdir -p "$CASE/.config/autostart"
    printf 'new login entry\n' > "$CASE/.config/autostart/light-belt-host-session.desktop"
    systemctl --user enable light-belt-host.service
    systemctl --user start light-belt-host.service
    systemctl disable light-belt-host.service
fi
if [[ "$name" == setup-bluetooth.sh ]]; then
    printf 'new PA profile\n' > "$CASE/.config/pulse/default.pa"
    printf 'new BlueZ config\n' > "$CASE/bluez.conf"
fi
if [[ "$name" == setup-runtime.sh ]]; then
    printf 'new runtime profile\n' > "$CASE/LIGHT-BELT/config/runtime/wled-ddp-mdns.yaml"
fi
''', encoding="utf-8", newline="\n")
    if install_missing_package:
        packages = source / "setup-system.sh"
        package_script = packages.read_text(encoding="utf-8").replace(
            "/etc/modprobe.d", posix(tmp_path / "modprobe.d")).replace(
                "/etc/modules-load.d", posix(tmp_path / "modules-load.d")).replace(
                    "/sys/class/bluetooth", posix(tmp_path / "sys/class/bluetooth"))
        (deploy / "setup-system.sh").write_text(
            'printf "stage setup-system.sh %s\\n" "$*" >> "$CASE/events"\n' + package_script,
            encoding="utf-8", newline="\n")
        (tmp_path / "modprobe.d").mkdir()
        (tmp_path / "modules-load.d").mkdir()
    tools = tmp_path / "bin"
    tools.mkdir()
    fake = '''#!/usr/bin/env bash
name="$(basename "$0")"
printf 'tool %s %s\\n' "$name" "$*" >> "$CASE/events"
case "$name" in
id) case "$1" in -un) echo pi;; *) echo 1000;; esac;;
sudo) [[ "$1" != -v ]] || exit 0; while [[ "$1" == *=* ]]; do export "$1"; shift; done; exec "$@";;
loginctl) exit 0;;
git) if [[ "$3" == rev-parse ]]; then printf '%s\\n' "$LIGHT_BELT_PREVIOUS_COMMIT"; fi;;
systemctl)
 scope=system
 if [[ "${1:-}" == --user ]]; then scope=user; shift; fi
 if [[ "${*: -1}" == lb-update.timer ]]; then
    case "$1" in
     is-active) [[ "$(cat "$CASE/active-timer")" == 1 ]];;
     is-enabled) [[ "$(cat "$CASE/enabled-timer")" == 1 ]];;
     cat) [[ "$TIMER" == 1 ]];;
     start) echo 1 > "$CASE/active-timer";;
     enable) echo 1 > "$CASE/enabled-timer";;
     disable) echo 0 > "$CASE/enabled-timer"; echo 0 > "$CASE/active-timer";;
    esac
    exit
 fi
 if [[ "${*: -1}" == light-belt-plc-status.service ]]; then
    case "$1" in
     is-active|is-enabled) [[ "$PLC_ACTIVE" == 1 ]];;
     restart) IFS= read -r template < "$CASE/.config/systemd/user/light-belt-plc-status.service"
              printf 'PLC restarted with %s\\n' "$template" >> "$CASE/events";;
    esac
    exit
 fi
 case "$1" in
 is-active) [[ "${*: -1}" == bluetooth.service ]] || \
            [[ "${*: -1}" == light-belt-host.service && "$(cat "$CASE/active-$scope")" == 1 ]];;
 is-enabled) [[ "${*: -1}" == light-belt-host.service && "$(cat "$CASE/enabled-$scope")" == 1 ]];;
 cat) [[ "$scope" == system && "$LEGACY" == 1 ]];;
 start|restart) if [[ "${*: -1}" == light-belt-host.service ]]; then echo 1 > "$CASE/active-$scope"; fi;;
 stop) echo 0 > "$CASE/active-$scope";;
 enable) if [[ "${*: -1}" == light-belt-host.service ]]; then echo 1 > "$CASE/enabled-$scope"; fi;;
 disable) if [[ "${*: -1}" == light-belt-host.service ]]; then echo 0 > "$CASE/enabled-$scope"; fi;;
 esac;;
esac
'''
    for name in ["id", "sudo", "systemctl", "git", "loginctl"]:
        path = tools / name
        path.write_text(fake, encoding="utf-8", newline="\n")
        path.chmod(0o755)
    if install_missing_package:
        extra_tools = {
            "dpkg-query": '[[ "${*: -1}" != "$MISSING" ]] || exit 1; printf "install ok installed"',
            "apt-get": 'printf "%s\\n" "$*" >> "$CASE/apt-events"',
            "iw": "exit 0",
            "modprobe": 'mkdir -p "$CASE/sys/class/bluetooth"; printf "%s\\n" "$*" >> "$CASE/modprobe-events"',
        }
        for name, content in extra_tools.items():
            path = tools / name
            path.write_text("#!/usr/bin/env bash\n" + content + "\n", encoding="utf-8", newline="\n")
            path.chmod(0o755)
    for scope, value in [("user", active), ("system", legacy)]:
        (tmp_path / f"active-{scope}").write_text("1" if value else "0")
        (tmp_path / f"enabled-{scope}").write_text("1" if value else "0")
    (tmp_path / "active-timer").write_text("1" if timer else "0")
    (tmp_path / "enabled-timer").write_text("1" if timer else "0")
    env = {**os.environ, "CASE": posix(tmp_path), "FAIL_STAGE": fail,
           "LIGHT_BELT_HOME": posix(tmp_path), "LIGHT_BELT_REPO": posix(root),
           "LIGHT_BELT_SYSTEM_UNIT_DIR": posix(tmp_path / "system-units"),
           "LIGHT_BELT_BLUEZ_CONFIG": posix(tmp_path / "bluez.conf"),
           "TIMER": "1" if timer else "0",
           "PLC_ACTIVE": "1" if plc_active else "0",
           "LEGACY": "1" if legacy else "0"}
    if install_missing_package:
        env["MISSING"] = "pulseaudio-utils"
    if previous:
        env.update(LIGHT_BELT_PREVIOUS_COMMIT="a" * 40, LIGHT_BELT_PREVIOUS_BRANCH="1108")
    command = f'export PATH="{posix(tools)}:$PATH"; bash "{posix(deploy / "bootstrap.sh")}" ' + " ".join(arguments)
    result = subprocess.run([BASH, "-c", command], env=env, capture_output=True,
                            text=True, encoding="utf-8", errors="replace", timeout=60)
    events = (tmp_path / "events").read_text(encoding="utf-8")
    return result, events, (tmp_path / "active-user").read_text().strip()


def test_default_deployment_runs_policy_before_packages_and_skips_kiosk(tmp_path):
    result, events, _ = run_bootstrap(tmp_path)
    assert result.returncode == 0, result.stderr
    stages = [line for line in events.splitlines() if line.startswith("stage ")]
    assert stages[:4] == ["stage preflight.sh ", "stage setup-python.sh --check",
                          "stage setup-update-policy.sh ", "stage setup-system.sh "]
    assert not any("setup-kiosk.sh" in line for line in stages)
    assert stages.index("stage setup-bluetooth.sh ") < stages.index("stage install-services.sh ")
    assert stages[-1] == "stage verify-install.sh "


@pytest.mark.parametrize(("fail", "expected"), [("", 0), ("verify-install.sh", 1)])
def test_bootstrap_installs_missing_package_and_uses_software_verification(tmp_path, fail, expected):
    result, events, _ = run_bootstrap(
        tmp_path, fail=fail, install_missing_package=True)
    assert result.returncode == expected, result.stdout + result.stderr
    assert (tmp_path / "apt-events").read_text().splitlines() == [
        "update", "install --no-upgrade -y pulseaudio-utils"]
    assert (tmp_path / "modules-load.d/light-belt-bluetooth.conf").read_text() == "bluetooth\n"
    assert "stage verify-install.sh " in events
    assert not any(f"tool {command} " in events for command in (
        "bluetoothctl", "pactl", "mpv", "avahi-resolve"))


def test_explicit_kiosk_is_independent_of_mandatory_update_policy(tmp_path):
    result, events, _ = run_bootstrap(tmp_path, "--configure-kiosk")
    assert result.returncode == 0, result.stderr
    assert events.count("stage setup-update-policy.sh ") == 1
    assert events.count("stage setup-kiosk.sh ") == 1


def test_failure_stops_deployment_and_restores_previously_running_host(tmp_path):
    result, events, active = run_bootstrap(tmp_path, fail="setup-python.sh", active=True)
    assert result.returncode != 0
    assert "stage setup-bluetooth.sh " not in events
    assert "tool systemctl --user stop light-belt-host.service" in events
    assert "tool systemctl --user start light-belt-host.service" in events
    assert active == "1"


def test_policy_failure_prevents_package_and_environment_changes(tmp_path):
    result, events, _ = run_bootstrap(tmp_path, fail="setup-update-policy.sh", timer=True)
    assert result.returncode != 0
    assert "stage setup-system.sh " not in events
    assert "stage setup-python.sh \n" not in events
    assert (tmp_path / "active-timer").read_text().strip() == "1"
    assert (tmp_path / "enabled-timer").read_text().strip() == "1"


def test_failed_migration_restores_only_the_previous_boot_service(tmp_path):
    result, events, active = run_bootstrap(
        tmp_path, fail="verify-install.sh", legacy=True, previous=True, timer=True, plc_active=True,
    )
    assert result.returncode != 0
    assert active == "0"
    assert (tmp_path / "enabled-user").read_text().strip() == "0"
    assert (tmp_path / "active-system").read_text().strip() == "1"
    assert (tmp_path / "enabled-system").read_text().strip() == "1"
    assert events.rindex("tool systemctl --user disable light-belt-host.service") < events.rindex("tool systemctl start light-belt-host.service")
    assert events.rindex("switch -- 1108") < events.rindex("stage setup-python.sh ") < events.rindex("tool systemctl start light-belt-host.service")
    assert (tmp_path / ".config/pulse/default.pa").read_text() == "previous PA profile\n"
    assert (tmp_path / ".config/systemd/user/light-belt-host.service").read_text() == "previous Host unit\n"
    assert (tmp_path / "system-units/lb-update.service").read_text() == "previous updater unit\n"
    assert (tmp_path / "bluez.conf").read_text() == "previous BlueZ config\n"
    assert (tmp_path / "LIGHT-BELT/config/runtime/wled-ddp-mdns.yaml").read_text() == "previous runtime profile\n"
    assert (tmp_path / "active-timer").read_text().strip() == "1"
    assert not (tmp_path / ".config/autostart/light-belt-host-session.desktop").exists()
    assert not (tmp_path / ".config/systemd/user/light-belt-audio-default-sink.service").exists()
    assert (tmp_path / ".config/systemd/user/light-belt-plc-status.service").read_text() == "previous PLC unit\n"
    assert events.index("switch -- 1108") < events.index("PLC restarted with previous PLC unit")


@pytest.mark.parametrize(("flag", "audio_policy", "expected", "message"), [
    ("", "false", 0, "[PASS] GET /api/v1/status confirms the real Host software"),
    ("--require-wayland", "false", 1, "[FAIL] Graphical acceptance requires"),
    ("--require-program-audio", "false", 1, "[FAIL] Program audio route is not confirmed"),
    ("", "mismatched-unit", 1, "[FAIL] Loaded Host unit differs"),
    ("", "true", 1, "[FAIL] automatic A2DP loopback is not confirmed disabled"),
    ("", "broken-ffprobe", 1, "[FAIL] cannot execute ffprobe -version"),
])
def test_verifier_accepts_headless_software_and_can_require_graphical_output(tmp_path, flag, audio_policy, expected, message):
    if BASH is None:
        pytest.fail("Deployment tests require runnable Git Bash")
    deploy = tmp_path / "scripts/deploy/rk3588"
    deploy.mkdir(parents=True)
    source = Path("scripts/deploy/rk3588")
    shutil.copytree(source / "lib", deploy / "lib")
    shutil.copy2(source / "verify-install.sh", deploy / "verify-install.sh")
    pairing_config = prepare_pairing_check(deploy)
    scripts = {
        "scripts/deploy/rk3588/setup-update-policy.sh": '[[ "$*" == --check ]]',
        ".venv/bin/python": 'exec "' + sys.executable.replace("\\", "/") + '" "$@"',
        ".local/bin/uv": 'echo uv 0.9.5',
        "bin/id": 'if [[ "$1" == -un ]]; then echo pi; else echo 1000; fi',
        "bin/stat": 'echo 600:1000',
        "bin/loginctl": 'echo yes',
        "bin/systemctl": '''if [[ "$1" == --user ]]; then
  case "$*" in
    *--property=FragmentPath*) echo "$LIGHT_BELT_HOME/.config/systemd/user/light-belt-host.service"; exit 0;;
    *--property=NeedDaemonReload*) echo no; exit 0;;
    *--property=ExecStart*) echo '/usr/bin/env LIGHT_BELT_MANAGED_PULSE_AUDIO=1 /path/to/python'; exit 0;;
  esac
  case "${*: -1}" in light-belt-audio-default-sink.service|light-belt-bluetooth-priority.service|bluetooth-audio-loopback.service) exit 1;; esac
  exit 0; fi
case "${*: -1}" in light-belt-host.service|lb-update.timer|bluetooth-auto-agent.service|bluetooth-public-mode.service) exit 1;; esac''',
        "bin/bluetoothctl": 'echo "No default controller available"; exit 1',
        "bin/pactl": '''if [[ "$1" == info ]]; then echo 'Server Name: pulseaudio';
elif [[ "$*" == "list short modules" ]]; then printf '%s\\n' "1 module-bluetooth-policy a2dp_source=$AUDIO_POLICY" '2 module-bluetooth-discover'; fi''',
        "bin/git": 'printf "%040d\\n" 0',
        "bin/curl": """printf '%s\\n' '{"ok":true,"data":{"service":"light-belt-host","adapter":"real","ready":true,"source_clean":true,"software_health_version":1,"commit":"0000000000000000000000000000000000000000","display":{"graphical_session":true,"compositor_output":false,"physical_connection":"disconnected","mpv_ipc":false,"mpv_vo":false}}}'""",
        "bin/pgrep": "exit 1",
        "bin/ffprobe": '[[ "$1" == -version && "$FFPROBE_BROKEN" == 0 ]]',
        "bin/ffmpeg": '[[ "$1" == -version ]]',
        "bin/parec": '[[ "$1" == --version ]]',
        **{f"bin/{cmd}": "exit 0" for cmd in ("ssh", "avahi-resolve", "iw", "mpv", "gdbus")},
    }
    files = {
        "host_services/engine_adapter.py": "--audio-client-name=LIGHT-BELT-LocalMedia",
        "config/runtime/wled-ddp-mdns.yaml": "",
        ".config/light-belt/host.env": "",
        "systemd/light-belt-host-session.desktop": "Host login entry",
        ".config/autostart/light-belt-host-session.desktop": "Host login entry",
        "systemd/user/light-belt-host.service": "approved Host unit",
        ".config/systemd/user/light-belt-host.service": "old Host unit" if audio_policy == "mismatched-unit" else "approved Host unit",
        ".local/bin/bluetooth-audio-loopback.sh": "prior helper remains dormant",
    }
    for name, content in files.items():
        path = tmp_path / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(content, encoding="utf-8")
    (tmp_path / "host_services").mkdir(exist_ok=True)
    shutil.copy2(Path("host_services/runtime_health.py"), tmp_path / "host_services/runtime_health.py")
    for name, script in scripts.items():
        path = tmp_path / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text("#!/usr/bin/env bash\n" + script + "\n", encoding="utf-8", newline="\n")
        path.chmod(0o755)
    env = {**os.environ, "LIGHT_BELT_HOME": posix(tmp_path), "LIGHT_BELT_REPO": posix(tmp_path),
           "LIGHT_BELT_BLUEZ_CONFIG": pairing_config,
           "LIGHT_BELT_USER": "pi", "AUDIO_POLICY": "true" if audio_policy == "true" else "false",
           "FFPROBE_BROKEN": "1" if audio_policy == "broken-ffprobe" else "0"}
    command = f'export PATH="{posix(tmp_path / "bin")}:$PATH"; bash "{posix(deploy / "verify-install.sh")}" {flag}'
    result = subprocess.run([BASH, "-c", command], env=env, capture_output=True,
                            text=True, encoding="utf-8", errors="replace", timeout=20)
    assert result.returncode == expected, result.stdout + result.stderr
    assert message in result.stdout
    assert "Independent system update, proposed and popup policy verified" in result.stdout
    assert "RESULT:" in result.stdout


@pytest.mark.parametrize("missing", ["", "mpv", "ffmpeg", "pulseaudio-utils"])
def test_packages_install_only_missing_dependencies_without_system_upgrade(tmp_path, missing):
    if BASH is None:
        pytest.fail("Deployment tests require runnable Git Bash")
    source = Path("scripts/deploy/rk3588")
    deploy = tmp_path / "deploy"
    (deploy / "lib").mkdir(parents=True)
    shutil.copy2(source / "lib/common.sh", deploy / "lib/common.sh")
    (tmp_path / "repo/.git").mkdir(parents=True)
    (tmp_path / "repo/pyproject.toml").touch()
    conf = tmp_path / "modprobe.d"
    conf.mkdir()
    modules_dir = tmp_path / "modules-load.d"
    modules_dir.mkdir()
    bluetooth_class = tmp_path / "sys/class/bluetooth"
    (conf / "regdom.conf").write_text("original regulatory settings\n")
    script = (source / "setup-system.sh").read_text(encoding="utf-8")
    (deploy / "setup-system.sh").write_text(
                                           script.replace("/etc/modprobe.d", posix(conf)).replace(
                                               "/etc/modules-load.d", posix(modules_dir)).replace(
                                               "/sys/class/bluetooth", posix(bluetooth_class)),
                                           encoding="utf-8", newline="\n")
    tools = tmp_path / "bin"
    tools.mkdir()
    commands = {
        "id": "echo pi",
        "sudo": '[[ "$1" != -v ]] || exit 0; while [[ "$1" == *=* ]]; do export "$1"; shift; done; exec "$@"',
        "systemctl": "exit 0",
        "modprobe": f'mkdir -p "{posix(bluetooth_class)}"; printf "%s\\n" "$*" >> "$CASE/modprobe-events"',
        "iw": "exit 0",
        "dpkg-query": '[[ "${*: -1}" != "$MISSING" ]] || exit 1; printf "install ok installed"',
        "apt-get": 'printf "%s\\n" "$*" >> "$CASE/apt-events"',
    }
    for name, content in commands.items():
        path = tools / name
        path.write_text("#!/usr/bin/env bash\n" + content + "\n", encoding="utf-8", newline="\n")
        path.chmod(0o755)
    env = {**os.environ, "CASE": posix(tmp_path), "MISSING": missing,
           "LIGHT_BELT_HOME": posix(tmp_path), "LIGHT_BELT_REPO": posix(tmp_path / "repo")}
    command = f'export PATH="{posix(tools)}:$PATH"; bash "{posix(deploy / "setup-system.sh")}"'
    result = subprocess.run([BASH, "-c", command], env=env, capture_output=True,
                            text=True, encoding="utf-8", errors="replace", timeout=15)
    assert result.returncode == 0, result.stdout + result.stderr
    if missing:
        assert (tmp_path / "apt-events").read_text().splitlines() == [
            "update", f"install --no-upgrade -y {missing}"]
    else:
        assert not (tmp_path / "apt-events").exists()
    assert (conf / "regdom.conf.light-belt.bak").read_text() == "original regulatory settings\n"
    assert (bluetooth_class / "").is_dir()
    assert (tmp_path / "modprobe-events").read_text().splitlines() == ["bluetooth"]
    assert (tmp_path / "modules-load.d/light-belt-bluetooth.conf").read_text() == "bluetooth\n"


def test_system_setup_accepts_loaded_bluetooth_core_without_controller(tmp_path):
    if BASH is None:
        pytest.fail("Deployment tests require runnable Git Bash")
    source = Path("scripts/deploy/rk3588")
    deploy = tmp_path / "deploy"
    (deploy / "lib").mkdir(parents=True)
    shutil.copy2(source / "lib/common.sh", deploy / "lib/common.sh")
    (tmp_path / "repo/.git").mkdir(parents=True)
    (tmp_path / "repo/pyproject.toml").touch()
    conf = tmp_path / "modprobe.d"
    conf.mkdir()
    modules_dir = tmp_path / "modules-load.d"
    modules_dir.mkdir()
    bluetooth_class = tmp_path / "sys/class/bluetooth"
    bluetooth_class.mkdir(parents=True)
    script = (source / "setup-system.sh").read_text(encoding="utf-8")
    (deploy / "setup-system.sh").write_text(
        script.replace("/etc/modprobe.d", posix(conf)).replace(
            "/etc/modules-load.d", posix(modules_dir)).replace(
            "/sys/class/bluetooth", posix(bluetooth_class)),
        encoding="utf-8", newline="\n")
    tools = tmp_path / "bin"
    tools.mkdir()
    commands = {
        "id": "echo pi",
        "sudo": '[[ "$1" != -v ]] || exit 0; while [[ "$1" == *=* ]]; do export "$1"; shift; done; exec "$@"',
        "systemctl": 'if [[ "$1" == is-active && "$2" == --quiet && "$3" == bluetooth.service ]]; then exit 0; fi; exit 0',
        "iw": "exit 0",
        "dpkg-query": 'printf "install ok installed"',
        "apt-get": 'printf "%s\\n" "$*" >> "$CASE/apt-events"',
        "modprobe": 'printf "%s\\n" "$*" >> "$CASE/modprobe-events"; exit 99',
    }
    for name, content in commands.items():
        path = tools / name
        path.write_text("#!/usr/bin/env bash\n" + content + "\n", encoding="utf-8", newline="\n")
        path.chmod(0o755)
    env = {**os.environ, "CASE": posix(tmp_path), "MISSING": "",
           "LIGHT_BELT_HOME": posix(tmp_path), "LIGHT_BELT_REPO": posix(tmp_path / "repo")}
    command = f'export PATH="{posix(tools)}:$PATH"; bash "{posix(deploy / "setup-system.sh")}"'
    result = subprocess.run([BASH, "-c", command], env=env, capture_output=True,
                            text=True, encoding="utf-8", errors="replace", timeout=15)
    assert result.returncode == 0, result.stdout + result.stderr
    assert not (tmp_path / "modprobe-events").exists()
    assert not (tmp_path / "apt-events").exists()
    assert (modules_dir / "light-belt-bluetooth.conf").read_text() == "bluetooth\n"


@pytest.mark.parametrize("legacy", [False, True])
def test_service_installation_is_repeatable_and_keeps_manual_updates(tmp_path, legacy):
    if BASH is None:
        pytest.fail("Deployment tests require runnable Git Bash")
    source = Path("scripts/deploy/rk3588")
    root = tmp_path / "LIGHT-BELT"
    deploy = root / "scripts/deploy/rk3588"
    (deploy / "lib").mkdir(parents=True)
    (root / ".git").mkdir()
    (root / "pyproject.toml").touch()
    shutil.copytree("systemd", root / "systemd")
    for path in (source / "lib").glob("*.sh"):
        shutil.copy2(path, deploy / "lib" / path.name)
    system_units = tmp_path / "system-units"
    system_units.mkdir()
    (system_units / "bluetooth-auto-agent.service").write_text("original agent settings\n")
    if legacy:
        (system_units / "light-belt-host.service").write_text("original system Host\n")
    script = (source / "install-services.sh").read_text(encoding="utf-8")
    script = script.replace("/etc/systemd/system", posix(system_units))
    script = script.replace("/usr/bin/python3", "fake-python")
    (deploy / "install-services.sh").write_text(script, encoding="utf-8", newline="\n")
    tools = tmp_path / "bin"
    tools.mkdir()
    commands = {
        "id": 'if [[ "$1" == -un ]]; then echo pi; else echo 1000; fi',
        "sudo": '[[ "$1" != -v ]] || exit 0; exec "$@"',
        "loginctl": 'exit 0',
        "fake-python": 'exit 0',
        "systemctl": '''printf '%s\\n' "$*" >> "$CASE/events"
if [[ "$1" == --user ]]; then shift; fi
case "$1" in
  is-active) exit 1;;
      cat) if [[ "$2" == plc-status-api.service ]]; then
              [[ "$LEGACY" == 1 ]] && echo 'ExecStart=/opt/old/plc-status-api/server.py' || echo 'ExecStart=/opt/foreign/server.py'
              exit 0
          fi
          [[ "$LEGACY" == 1 ]] || exit 1
      case "$2" in
        bluetooth-auto-agent.service) echo "ExecStart=/usr/bin/python3 $LIGHT_BELT_REPO/scripts/deploy/rk3588/bluetooth-auto-agent.py";;
        bluetooth-public-mode.service) echo "ExecStart=/bin/bash $LIGHT_BELT_REPO/scripts/deploy/rk3588/bluetooth-public-mode.sh";;
        light-belt-bluetooth-priority.service) echo "ExecStart=/usr/bin/python3 $LIGHT_BELT_REPO/scripts/deploy/rk3588/bluetooth_audio_priority.py";;
        bluetooth-audio-loopback.service) echo "ExecStart=/bin/bash $LIGHT_BELT_HOME/.local/bin/bluetooth-audio-loopback.sh";;
        light-belt-host.service) echo 'Description=legacy Host';;
        *) exit 1;;
      esac;;
      restart) if [[ "${*: -1}" == light-belt-plc-status.service && "$PLC_RESTART_FAIL" == 1 ]]; then exit 1; fi; exit 0;;
      *) exit 0;;
esac''',
        "pactl": '''if [[ "$1" == info ]]; then echo 'Server Name: pulseaudio'; elif [[ "$1" == list ]]; then printf '%s\\n' '1 module-bluetooth-policy a2dp_source=false' '2 module-bluetooth-discover'; fi''',
    }
    for name, content in commands.items():
        path = tools / name
        path.write_text("#!/usr/bin/env bash\n" + content + "\n", encoding="utf-8", newline="\n")
        path.chmod(0o755)
    env = {**os.environ, "CASE": posix(tmp_path), "LIGHT_BELT_HOME": posix(tmp_path),
           "LIGHT_BELT_REPO": posix(root), "XDG_SESSION_TYPE": "", "WAYLAND_DISPLAY": "",
           "LEGACY": "1" if legacy else "0", "PLC_RESTART_FAIL": "1" if not legacy else "0"}
    command = f'export PATH="{posix(tools)}:$PATH"; bash "{posix(deploy / "install-services.sh")}"'
    def install():
        return subprocess.run([BASH, "-c", command], env=env, capture_output=True,
                              text=True, encoding="utf-8", errors="replace", timeout=60)
    first = install()
    assert first.returncode == 0, first.stdout + first.stderr
    user_units = tmp_path / ".config/systemd/user"
    before = {p.name: p.read_bytes() for p in user_units.iterdir()}
    second = install()
    assert second.returncode == 0, second.stdout + second.stderr
    assert before == {p.name: p.read_bytes() for p in user_units.iterdir()}
    assert not list(user_units.glob("*.bak"))
    events = (tmp_path / "events").read_text()
    assert "disable --now lb-update.timer" in events
    assert "enable --now lb-update.timer" not in events
    assert "--user enable --now pulseaudio.socket" in events
    assert "--user enable light-belt-host.service" in events
    assert "--user restart light-belt-audio-default-sink.service" not in events
    assert not (user_units / "light-belt-audio-default-sink.service").exists()
    assert "--user restart light-belt-host.service" in events
    assert (tmp_path / ".config/autostart/light-belt-host-session.desktop").is_file()
    assert not (tmp_path / ".config/autostart/light-belt-kiosk-settings.desktop").exists()
    assert (system_units / "bluetooth-auto-agent.service").read_text() == "original agent settings\n"
    if legacy:
        assert "disable --now bluetooth-auto-agent.service" in events
    else:
        assert "disable --now bluetooth-auto-agent.service" not in events
    if legacy:
        assert "disable --now light-belt-host.service" in events
        assert (system_units / "light-belt-host.service").read_text() == "original system Host\n"
    assert (user_units / "light-belt-plc-status.service").is_file()
    assert "--user enable light-belt-host.service" in events
    assert "--user enable light-belt-plc-status.service" in events
    assert "--user restart light-belt-plc-status.service" in events
    if legacy:
        assert "--user disable --now plc-status-api.service" in events
    else:
        assert "--user disable --now plc-status-api.service" not in events
