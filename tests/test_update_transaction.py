"""Run the actual updater with external systems replaced by local executables."""
from __future__ import annotations

import os
from pathlib import Path
import shutil
import subprocess
import shlex
import sys

import pytest
from types import SimpleNamespace

ROOT = Path(__file__).resolve().parents[1]
OLD = "a" * 40
NEW = "b" * 40


def _probe_bash(candidate: str) -> bool:
    if not Path(candidate).is_file():
        return False
    try:
        if os.name == "nt":
            result = subprocess.run(
                [candidate, "-c", 'printf "%s\\n" "$BASH_VERSION"; uname -s'],
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                timeout=5,
            )
            lines = (result.stdout or "").splitlines()
            return (
                result.returncode == 0
                and len(lines) >= 2
                and bool(lines[0])
                and lines[1].startswith(("MINGW", "MSYS"))
            )
        result = subprocess.run(
            [candidate, "--version"],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=5,
        )
        return result.returncode == 0 and "bash" in (result.stdout or "").lower()
    except (OSError, subprocess.SubprocessError):
        return False


def _find_bash() -> str | None:
    override = os.environ.get("LIGHT_BELT_BASH")
    if override:
        if _probe_bash(override):
            return override
        raise RuntimeError(
            "LIGHT_BELT_BASH must name a runnable Git Bash executable"
        )

    candidates: list[str] = []
    if os.name == "nt":
        git = shutil.which("git.exe") or shutil.which("git")
        if git:
            git_dir = Path(git).resolve().parent
            candidates.extend(
                str(path)
                for path in (
                    git_dir / "bash.exe",
                    git_dir.parent / "bin" / "bash.exe",
                    git_dir.parent / "usr" / "bin" / "bash.exe",
                )
            )
        for name in ("bash.exe", "bash"):
            found = shutil.which(name)
            if found:
                candidates.append(found)
    else:
        found = shutil.which("bash")
        if found:
            candidates.append(found)

    for candidate in dict.fromkeys(candidates):
        if _probe_bash(candidate):
            return candidate
    return None


BASH = _find_bash()


def test_bash_discovery_honors_validated_environment_override(monkeypatch, tmp_path):
    update_tests = sys.modules[__name__]

    candidate = tmp_path / "git-bash.exe"
    candidate.touch()
    monkeypatch.setenv("LIGHT_BELT_BASH", str(candidate))
    monkeypatch.setattr(update_tests, "_probe_bash", lambda _path: True)

    assert update_tests._find_bash() == str(candidate)


def test_bash_discovery_rejects_environment_override_that_is_not_git_bash(monkeypatch, tmp_path):
    update_tests = sys.modules[__name__]

    candidate = tmp_path / "wsl-shim.exe"
    candidate.touch()
    monkeypatch.setenv("LIGHT_BELT_BASH", str(candidate))
    monkeypatch.setattr(update_tests, "_probe_bash", lambda _path: False)

    with pytest.raises(RuntimeError, match="LIGHT_BELT_BASH.*Git Bash"):
        update_tests._find_bash()


def test_bash_discovery_finds_bash_next_to_git_installation(monkeypatch, tmp_path):
    update_tests = sys.modules[__name__]
    git = tmp_path / "Git" / "cmd" / "git.exe"
    bash = tmp_path / "Git" / "bin" / "bash.exe"
    git.parent.mkdir(parents=True)
    bash.parent.mkdir(parents=True)
    git.touch()
    bash.touch()
    monkeypatch.delenv("LIGHT_BELT_BASH", raising=False)
    monkeypatch.setattr(
        update_tests,
        "os",
        SimpleNamespace(name="nt", environ=update_tests.os.environ),
    )
    monkeypatch.setattr(
        update_tests.shutil,
        "which",
        lambda name: str(git) if name in {"git.exe", "git"} else None,
    )
    monkeypatch.setattr(update_tests, "_probe_bash", lambda path: path == str(bash))

    assert update_tests._find_bash() == str(bash)


def test_windows_bash_probe_rejects_wsl_linux_shell(monkeypatch, tmp_path):
    update_tests = sys.modules[__name__]

    candidate = tmp_path / "bash.exe"
    candidate.touch()
    monkeypatch.setattr(update_tests, "os", SimpleNamespace(name="nt"))
    monkeypatch.setattr(
        update_tests.subprocess,
        "run",
        lambda *_args, **_kwargs: SimpleNamespace(
            returncode=0, stdout="5.2.15\nLinux\n", stderr=""
        ),
    )

    assert not update_tests._probe_bash(str(candidate))


def posix(path: Path) -> str:
    text = path.resolve().as_posix()
    return "/" + text[0].lower() + text[2:] if len(text) > 1 and text[1] == ":" else text


FAKES = r'''#!/usr/bin/env bash
set -eu
name="${0##*/}"
printf '%s %s\n' "$name" "$*" >> "$CASE/events"
head() { IFS= read -r value < "$CASE/head"; printf '%s\n' "$value"; }
case "$name" in
id) echo pi;;
git)
 case "$1" in
 status) [[ "$MODE" != status-fail ]] || exit 1; [[ "$MODE" != dirty ]] || echo ' M user.txt';;
 branch) [[ "$2" == --show-current ]] && { echo cabin-unified; exit 0; }; exit 1;;
 config) [[ "$2" == --get && "$3" == branch.cabin-unified.remote ]] && { echo origin; exit 0; }
         [[ "$2" == --get && "$3" == branch.cabin-unified.merge ]] && { echo refs/heads/cabin-unified; exit 0; }; exit 1;;
 rev-parse) if [[ "${*: -1}" == origin/* || "${*: -1}" == FETCH_HEAD ]]; then
   if [[ "$MODE" == no-update ]]; then printf '%040d\n' 0 | tr 0 a; else printf '%040d\n' 0 | tr 0 b; fi
   else head; fi;;
 fetch) [[ "$MODE" != offline ]];;
 merge-base) exit 0;;
 merge)
   printf '%040d\n' 0 | tr 0 b > "$CASE/head"
   if [[ "$MODE" == terminate ]]; then kill -TERM "$PPID"; fi;;
 reset) [[ "$MODE" != rollback-code-fail ]] || exit 1; printf '%040d\n' 0 | tr 0 a > "$CASE/head";;
 *) exit 0;;
 esac;;
uv)
 case "$1" in
 --version) if [[ "$MODE" == wrong-uv ]]; then echo 'uv 0.9.50'; else echo 'uv 0.9.5'; fi;;
 python)
   if [[ "$2" == list ]]; then
     [[ "$MODE" != python-list-missing ]] || exit 0
     echo 'cpython-3.11.14-linux-aarch64-gnu <download> (3.11.14)'
   elif [[ "$2" == install ]]; then
     [[ "$MODE" != python-download-fail ]] || exit 1
   fi;;
 lock) [[ "$MODE" != stale-lock && !( "$(head)" == b* && "$MODE" == stale-new-lock ) ]];;
 sync)
   [[ "$(cat "$CASE/active")" == 0 ]] || { echo UNSAFE_RUNNING_SYNC; exit 99; }
   if [[ "$(head)" == b* && "$MODE" == sync-fail ]]; then exit 1; fi
   if [[ "$(head)" == a* && "$MODE" == rollback-env-fail ]]; then exit 1; fi;;
 esac;;
sudo)
 [[ "${1:-}" != -n ]] || shift
 if [[ "$1" == install && "${*: -1}" == */session.service && "$MODE" == unit-copy-fail ]]; then exit 1; fi
 exec "$@";;
flock) [[ "$MODE" != lock-held ]];;
systemctl)
 scope=system; if [[ "${1:-}" == --user ]]; then scope=user; shift; fi
 case "$1" in
 show-environment) [[ "$MODE" != user-manager-absent ]];;
 daemon-reload) [[ !( "$(head)" == b* && "$MODE" == reload-fail ) ]];;
 is-active) if [[ "${*: -1}" == light-belt-plc-status.service ]]; then
                [[ "$PLC_ACTIVE" == 1 ]]
            else
                [[ "$2" != *.timer && "$(cat "$CASE/active")" == 1 ]]
            fi;;
 is-enabled) [[ "${*: -1}" == light-belt-plc-status.service ]];;
 stop) [[ "$MODE" != stop-fail ]] || exit 1; echo 0 > "$CASE/active";;
 start|restart)
   if [[ "$2" == light-belt-host.service ]]; then
     if [[ "$(head)" == b* && "$MODE" == start-fail ]]; then exit 1; fi
     echo 1 > "$CASE/active"
   elif [[ "$2" == light-belt-plc-status.service ]]; then
     IFS= read -r template < "$LIGHT_BELT_USER_UNIT_DIR/$2"
     printf 'PLC %s %s\n' "$(head)" "$template" >> "$CASE/events"
   fi;;
 esac;;
curl)
 if [[ "$MODE" == tls && "${*: -1}" == http://* ]]; then exit 1; fi
 if [[ "$(head)" == b* && "$MODE" == *fail* ]]; then exit 1; fi
 if [[ "$MODE" == legacy-health ]]; then printf '{"commit":"%.12s"}\n' "$(head)"; exit 0; fi
 printf '{"ok":true,"data":{"service":"light-belt-host","adapter":"real","ready":true,"source_clean":true,"software_health_version":1,"display":{"graphical_session":true,"physical_connection":"disconnected","mpv_ipc":false},"commit":"%s"}}\n' "$(head)";;
pactl)
 case "$*" in
 info) if [[ "$MODE" == pipewire ]]; then echo 'Server Name: PulseAudio (on PipeWire)'; else echo 'Server Name: pulseaudio'; fi;;
 'list short modules')
   if [[ "$MODE" != policy-fail ]] && grep -q 'a2dp_source=false' "$CASE/.config/pulse/default.pa"; then
     printf '1\tmodule-bluetooth-policy\tauto_switch=2 a2dp_source=false\n'
   else
     printf '1\tmodule-bluetooth-policy\tauto_switch=2\n'
   fi;;
 *) exit 2;;
 esac;;
esac
'''


def run_case(tmp_path: Path, mode: str, entry="scripts/maintenance/update.sh", entry_args=(), *, plc_active=False):
    if BASH is None:
        raise RuntimeError(
            "Update transaction tests require Git Bash on Windows or bash on POSIX; "
            "set LIGHT_BELT_BASH to the executable path"
        )
    repo = tmp_path / "repo"
    (repo / ".git").mkdir(parents=True)
    for directory in ("scripts/maintenance", "scripts/deploy/rk3588/lib", "systemd/user", ".venv/bin"):
        (repo / directory).mkdir(parents=True, exist_ok=True)
    for source in (ROOT / "scripts/deploy/rk3588/lib").glob("*.sh"):
        shutil.copyfile(source, repo / "scripts/deploy/rk3588/lib" / source.name)
    shutil.copyfile(ROOT / "scripts/maintenance/update.sh", repo / "scripts/maintenance/update.sh")
    shutil.copyfile(ROOT / "scripts/deploy/rk3588/setup-python.sh", repo / "scripts/deploy/rk3588/setup-python.sh")
    shutil.copyfile(ROOT / "scripts/deploy/rk3588/setup-pulseaudio-policy.sh", repo / "scripts/deploy/rk3588/setup-pulseaudio-policy.sh")
    shutil.copyfile(ROOT / "scripts/deploy/rk3588/pulseaudio_policy.py", repo / "scripts/deploy/rk3588/pulseaudio_policy.py")
    pa_config = tmp_path / ".config/pulse/default.pa"
    pa_config.parent.mkdir(parents=True)
    pa_config.write_text("load-module module-bluetooth-policy auto_switch=2\n", encoding="utf-8")
    (repo / "host_services").mkdir()
    (repo / "host_services/__init__.py").touch()
    shutil.copyfile(ROOT / "host_services/runtime_health.py", repo / "host_services/runtime_health.py")
    (repo / "pyproject.toml").write_text('[project]\nname="fixture"\nversion="1"\n')
    (repo / "uv.lock").write_text("fixture lock\n")
    (repo / "systemd/disabled.timer").write_text("new timer\n")
    (repo / "systemd/user/session.service").write_text("new session unit\n")
    (repo / "systemd/user/light-belt-plc-status.service").write_text("new PLC unit\n")
    (repo / "systemd/light-belt-host-session.desktop").write_text("new login hook\n")
    desktop = tmp_path / ".config/autostart/light-belt-host-session.desktop"
    desktop.parent.mkdir(parents=True)
    desktop.write_text("previous login hook\n")
    venv_python = repo / ".venv/bin/python"
    venv_python.write_text(
        '#!/usr/bin/env bash\nexec ' + shlex.quote(sys.executable.replace('\\', '/')) + ' "$@"\n',
        encoding='utf-8', newline='\n',
    )
    if mode == "wrong-host-python":
        venv_python.write_text("#!/usr/bin/env bash\nexit 1\n", encoding="utf-8", newline="\n")
    if mode == "python-download-fail":
        venv_python.unlink()
    (tmp_path / "head").write_text(OLD + "\n")
    (tmp_path / "active").write_text("0\n" if mode == "python-download-fail" else "1\n")
    (tmp_path / "units").mkdir()
    (tmp_path / "units/disabled.timer").write_text("previous timer\n")
    if plc_active:
        (tmp_path / "user-units").mkdir()
        (tmp_path / "user-units/light-belt-plc-status.service").write_text("previous PLC unit\n")
    (tmp_path / "recovery").mkdir()
    tools = tmp_path / "bin"
    tools.mkdir()
    for name in ("git", "uv", "sudo", "systemctl", "curl", "flock", "id", "pactl"):
        (tools / name).write_text(FAKES, encoding="utf-8", newline="\n")
    env = os.environ.copy()
    env.update(CASE=posix(tmp_path), MODE=mode, PLC_ACTIVE="1" if plc_active else "0",
               TMPDIR=posix(tmp_path / "recovery"), LIGHT_BELT_REPO=posix(repo),
               LIGHT_BELT_HOME=posix(tmp_path), LIGHT_BELT_UV=posix(tools / "uv"),
               LIGHT_BELT_SYSTEM_UNIT_DIR=posix(tmp_path / "units"),
               LIGHT_BELT_USER_UNIT_DIR=posix(tmp_path / "user-units"),
               LIGHT_BELT_UPDATE_LOG=posix(tmp_path / "update.log"),
               LIGHT_BELT_HEALTH_RETRIES="1", LIGHT_BELT_HEALTH_INTERVAL="0")
    if mode == "uv-absent":
        env["LIGHT_BELT_UV"] = posix(tmp_path / "missing-uv")
    if mode == "explicit-update":
        env["LIGHT_BELT_UPDATE_BRANCH"] = "mirror/approved-release"
    command = f'export PATH="{posix(tools)}:$PATH"; chmod +x "{posix(tools)}"/*; if [[ -f "{posix(repo)}/.venv/bin/python" ]]; then chmod +x "{posix(repo)}/.venv/bin/python"; fi; bash "{posix(repo)}/{entry}" {shlex.join(entry_args)}'
    # The harness launches many MSYS processes on Windows. Health polling still
    # uses one attempt and zero retry delay, and the event assertions fix order.
    result = subprocess.run([BASH, "-c", command], env=env, capture_output=True, text=True, encoding="utf-8", timeout=60)
    events = (tmp_path / "events").read_text() if (tmp_path / "events").exists() else ""
    log = (tmp_path / "update.log").read_text(encoding="utf-8", errors="replace") if (tmp_path / "update.log").exists() else ""
    return result, events, log


@pytest.mark.parametrize("mode", ["no-update", "offline", "dirty", "status-fail", "lock-held", "stale-lock", "wrong-uv", "pipewire"])
def test_preflight_does_not_mutate_service_or_environment(tmp_path, mode):
    result, events, _ = run_case(tmp_path, mode)
    assert result.returncode == (0 if mode in ("no-update", "offline") else 1), result.stderr
    assert "uv sync " not in events
    assert "systemctl --user stop " not in events
    assert "git merge " not in events
    assert (tmp_path / "head").read_text().strip() == OLD


def test_approved_fetch_failure_keeps_running_release(tmp_path, monkeypatch):
    monkeypatch.setenv("LIGHT_BELT_APPROVED_COMMIT", NEW)
    result, events, log = run_case(tmp_path, "offline")
    assert result.returncode == 1, result.stderr
    assert "git fetch " in events
    assert "Fetch unavailable" in log
    assert "systemctl --user stop " not in events
    assert "git merge " not in events
    assert "uv sync " not in events
    assert (tmp_path / "head").read_text().strip() == OLD
    assert (tmp_path / "active").read_text().strip() == "1"


def test_lock_only_update_syncs_stopped_host_and_preserves_disabled_units(tmp_path):
    result, events, log = run_case(tmp_path, "lock-only")
    assert result.returncode == 0, (result.stderr, log, events)
    assert events.index("systemctl --user stop ") < events.index("uv sync ") < events.index("systemctl --user start ")
    assert "--locked" in events and "--extra host" in events and "--no-dev" in events
    assert "systemctl enable " not in events and "restart disabled.timer" not in events
    assert (tmp_path / "units/disabled.timer").read_text() == "new timer\n"
    assert (tmp_path / "user-units/session.service").read_text() == "new session unit\n"
    assert (tmp_path / "user-units/light-belt-plc-status.service").read_text() == "new PLC unit\n"
    assert "systemctl --user restart light-belt-plc-status.service" in events
    assert f"PLC {NEW} new PLC unit\n" in events
    assert (tmp_path / ".config/autostart/light-belt-host-session.desktop").read_text() == "new login hook\n"
    assert "a2dp_source=false" in (tmp_path / ".config/pulse/default.pa").read_text()
    assert "pulseaudio_policy.py" in events or "pulseaudio.service" in events


def test_incompatible_running_health_rejects_update_before_mutation(tmp_path):
    result, events, log = run_case(tmp_path, 'legacy-health')
    assert result.returncode == 1, (result.stderr, log)
    assert 'systemctl --user stop ' not in events
    assert 'git merge ' not in events
    assert 'uv sync ' not in events
    assert (tmp_path / 'head').read_text().strip() == OLD


def test_tls_loopback_health_and_default_upstream(tmp_path):
    result, events, log = run_case(tmp_path, "tls")
    assert result.returncode == 0, (result.stderr, log, events)
    assert events.count("https://127.0.0.1:8443/api/v1/status") == 2
    assert "git fetch -- origin refs/heads/cabin-unified" in events


def test_explicit_update_source_overrides_tracking_branch(tmp_path):
    result, events, log = run_case(tmp_path, "explicit-update")
    assert result.returncode == 0, (result.stderr, log, events)
    assert "git fetch -- mirror refs/heads/approved-release" in events
    assert "git branch --show-current" not in events


@pytest.mark.parametrize("approved", [NEW, OLD])
def test_friday_update_checks_fetched_commit_before_mutation(tmp_path, monkeypatch, approved):
    monkeypatch.setenv("LIGHT_BELT_UPDATE_BRANCH", "origin/1130-1201-forFriday")
    monkeypatch.setenv("LIGHT_BELT_APPROVED_COMMIT", approved)
    result, events, log = run_case(tmp_path, "tls")
    assert "git fetch -- origin refs/heads/1130-1201-forFriday" in events
    if approved == NEW:
        assert result.returncode == 0, (result.stderr, log)
        assert (tmp_path / "head").read_text().strip() == NEW
    else:
        assert result.returncode == 1, (result.stderr, log)
        assert "git merge " not in events
        assert "systemctl --user stop " not in events
        assert (tmp_path / "head").read_text().strip() == OLD


def test_interrupt_after_fast_forward_restores_running_release(tmp_path):
    result, events, log = run_case(tmp_path, "terminate")
    assert result.returncode == 143, (result.stderr, log, events)
    assert "Update interrupted (status 143)" in log
    assert "Rollback succeeded" in log
    assert (tmp_path / "head").read_text().strip() == OLD
    assert (tmp_path / "active").read_text().strip() == "1"
    assert events.index("git reset --hard ") < events.index("uv sync ") < events.index("systemctl --user start ")


@pytest.mark.parametrize("mode", ["sync-fail", "start-fail", "health-fail", "stale-new-lock", "unit-copy-fail", "reload-fail", "policy-fail"])
def test_failure_restores_code_and_resynchronizes_old_lock_before_start(tmp_path, mode):
    plc_active = mode == "health-fail"
    result, events, log = run_case(tmp_path, mode, plc_active=plc_active)
    assert result.returncode == 1, (result.stderr, log, events)
    assert (tmp_path / "head").read_text().strip() == OLD
    rollback = events.index("git reset --hard ")
    assert "uv sync " in events[rollback:]
    assert events.rindex("uv sync ") < events.rindex("systemctl --user start ")
    assert (tmp_path / "active").read_text().strip() == "1"
    assert (tmp_path / "units/disabled.timer").read_text() == "previous timer\n"
    assert not (tmp_path / "user-units/session.service").exists()
    plc_unit = tmp_path / "user-units/light-belt-plc-status.service"
    if plc_active:
        assert plc_unit.read_text() == "previous PLC unit\n"
        assert f"PLC {NEW} " not in events
        assert rollback < events.index(f"PLC {OLD} previous PLC unit\n")
    else:
        assert not plc_unit.exists()
    assert (tmp_path / ".config/autostart/light-belt-host-session.desktop").read_text() == "previous login hook\n"
    assert (tmp_path / ".config/pulse/default.pa").read_text() == "load-module module-bluetooth-policy auto_switch=2\n"


@pytest.mark.parametrize("mode", ["rollback-env-fail", "rollback-code-fail"])
def test_failed_rollback_keeps_host_stopped(tmp_path, mode):
    result, events, log = run_case(tmp_path, mode)
    assert result.returncode == 2, (result.stderr, log, events)
    assert (tmp_path / "active").read_text().strip() == "0"
    assert "ROLLBACK FAILED" in log
    assert "Recovery state retained" in log
    snapshots = list((tmp_path / "recovery").glob("tmp.*"))
    assert len(snapshots) == 1
    assert (snapshots[0] / "system/disabled.timer").read_text() == "previous timer\n"


def test_stop_failure_never_merges_or_syncs(tmp_path):
    result, events, log = run_case(tmp_path, "stop-fail")
    assert result.returncode == 1, (result.stderr, log)
    assert "git merge --ff-only" not in events and "uv sync " not in events
    assert (tmp_path / "head").read_text().strip() == OLD


def test_unavailable_user_manager_rejects_update_before_mutation(tmp_path):
    result, events, log = run_case(tmp_path, "user-manager-absent")
    assert result.returncode == 1, (result.stderr, log)
    assert "Host user manager unavailable" in log
    assert "systemctl --user stop " not in events
    assert "uv sync " not in events
    assert "systemctl enable " not in events


def test_installer_rejects_running_host_before_environment_operations(tmp_path):
    # The required target-user check is retained: choose this fixture's current
    # OS account through the documented configuration boundary.
    result, events, _ = run_case(tmp_path, "install-active", entry="scripts/deploy/rk3588/setup-python.sh")
    assert result.returncode == 1
    assert "Host 正在运行" in result.stderr
    assert "uv sync " not in events and "uv python install " not in events


def test_installer_rejects_updater_lock_before_service_or_environment_checks(tmp_path):
    result, events, _ = run_case(tmp_path, "lock-held", entry="scripts/deploy/rk3588/setup-python.sh")
    assert result.returncode == 1
    assert "uv sync " not in events and "uv python install " not in events
    assert "systemctl is-active " not in events


@pytest.mark.parametrize("mode,expected", [("install-check", 0), ("python-list-missing", 1), ("wrong-uv", 0)])
def test_installer_preflight_is_read_only_and_checks_fixed_python_download(tmp_path, mode, expected):
    result, events, _ = run_case(
        tmp_path, mode, entry="scripts/deploy/rk3588/setup-python.sh", entry_args=("--check",)
    )
    assert result.returncode == expected, (result.stdout, result.stderr, events)
    if mode == "wrong-uv":
        assert "uv python list " not in events
    else:
        assert "uv python list --all-versions --all-platforms --all-arches 3.11.14" in events
    assert "uv python install " not in events
    assert "uv sync " not in events
    assert "systemctl " not in events
    assert "flock " not in events


def test_installer_preflight_without_uv_validates_pinned_contract_without_installing(tmp_path):
    result, events, _ = run_case(
        tmp_path, "uv-absent", entry="scripts/deploy/rk3588/setup-python.sh", entry_args=("--check",)
    )
    assert result.returncode == 0, (result.stdout, result.stderr, events)
    assert "curl " not in events and "uv python install " not in events


def test_python_download_failure_keeps_environment_absent(tmp_path):
    result, events, _ = run_case(
        tmp_path, "python-download-fail", entry="scripts/deploy/rk3588/setup-python.sh"
    )
    assert result.returncode == 1, (result.stdout, result.stderr, events)
    assert "uv python list --all-versions --all-platforms --all-arches 3.11.14" in events
    assert "uv python install 3.11.14" in events
    assert not (tmp_path / "repo/.venv/bin/python").exists()


def test_installer_preflight_rejects_existing_non_311_venv_before_any_mutation(tmp_path):
    result, events, _ = run_case(
        tmp_path, "wrong-host-python", entry="scripts/deploy/rk3588/setup-python.sh", entry_args=("--check",)
    )
    assert result.returncode == 1, (result.stdout, result.stderr, events)
    assert "uv python list " not in events
    assert "uv python install " not in events and "uv sync " not in events
    assert "systemctl " not in events and "flock " not in events

