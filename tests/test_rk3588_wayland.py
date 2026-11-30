"""Native Wayland playback and persistent service configuration contracts."""

import asyncio
import importlib.util
import socket
import struct
import subprocess
import sys
from pathlib import Path
from unittest.mock import MagicMock

import pytest

from host_services import config, engine_adapter, main
from host_services import runtime_health


def test_mpv_uses_native_wayland_and_immediate_black_window(monkeypatch, tmp_path):
    monkeypatch.setenv("XDG_SESSION_TYPE", "wayland")
    monkeypatch.setenv("WAYLAND_DISPLAY", "wayland-1")
    monkeypatch.setenv("XDG_RUNTIME_DIR", str(tmp_path))
    monkeypatch.delenv("DISPLAY", raising=False)
    monkeypatch.delenv("XAUTHORITY", raising=False)
    monkeypatch.setattr(config, "wayland_display_available", lambda: True)
    monkeypatch.setattr(config, "wayland_session_environment", lambda: {
        "XDG_SESSION_TYPE": "wayland", "WAYLAND_DISPLAY": "wayland-1",
        "XDG_RUNTIME_DIR": str(tmp_path),
    })
    monkeypatch.setattr(config, "wayland_display_socket", lambda _env: True)
    monkeypatch.setattr(engine_adapter, "_mpv", None)
    monkeypatch.setattr(engine_adapter, "_mpv_proc", None)
    monkeypatch.setattr(engine_adapter.os.path, "exists", lambda _path: False)
    monkeypatch.setattr(engine_adapter.os, "makedirs", lambda *_args, **_kwargs: None)
    monkeypatch.setattr(engine_adapter, "_wait_until", lambda *_args, **_kwargs: True)
    client = MagicMock()
    client._send.side_effect = lambda cmd: {
        "error": "success",
        "data": {"idle-active": True, "vo-configured": True,
                 "fullscreen": True, "options/gpu-context": "wayland",
                 "osd-dimensions": {"w": 1920, "h": 1080}}[cmd[-1]],
    }
    monkeypatch.setattr(engine_adapter, "MpvClient", lambda _path: client)
    process = MagicMock(stderr=iter([]))
    process.poll.return_value = None
    popen = MagicMock(return_value=process)
    monkeypatch.setattr(engine_adapter.subprocess, "Popen", popen)

    engine_adapter._ensure_mpv()

    args, options = popen.call_args
    assert "--force-window=immediate" in args[0]
    assert "--gpu-context=wayland" in args[0]
    assert "--vo=gpu" in args[0]
    assert options["env"]["WAYLAND_DISPLAY"] == "wayland-1"
    assert "DISPLAY" not in options["env"]
    assert "XAUTHORITY" not in options["env"]


def test_wayland_startup_does_not_run_x11_dpms(monkeypatch):
    monkeypatch.setenv("XDG_SESSION_TYPE", "wayland")
    run = MagicMock()
    monkeypatch.setattr(engine_adapter.subprocess, "run", run)
    asyncio.run(main._disable_dpms())
    run.assert_not_called()


def test_user_host_unit_uses_session_runtime_and_optional_local_settings():
    text = Path("systemd/user/light-belt-host.service").read_text(encoding="utf-8")
    assert "WantedBy=default.target" in text
    assert "RuntimeDirectory=light-belt" in text
    assert "MPV_SOCKET_PATH=%t/light-belt/mpv.sock" in text
    assert "EnvironmentFile=-%h/.config/light-belt/host.env" in text
    assert "DISPLAY=:0" not in text
    assert "XAUTHORITY=" not in text


def test_session_activation_imports_actual_wayland_environment():
    text = Path("scripts/deploy/rk3588/start-host-session.sh").read_text(encoding="utf-8")
    assert "import-environment" in text
    assert "WAYLAND_DISPLAY" in text
    assert "restart light-belt-host.service" not in text
    assert "without restart" in text
    assert "gsettings" not in text
    assert "wayland-0" not in text


def test_wayland_backend_waits_for_graphical_login_without_launching_x11(monkeypatch):
    monkeypatch.setenv("MPV_GPU_CONTEXT", "wayland")
    monkeypatch.delenv("WAYLAND_DISPLAY", raising=False)
    monkeypatch.setattr(config, "wayland_session_environment", lambda: None)
    monkeypatch.setattr(engine_adapter.os.path, "exists", lambda _path: False)
    popen = MagicMock()
    monkeypatch.setattr(engine_adapter.subprocess, "Popen", popen)
    with pytest.raises(engine_adapter.MpvUnavailableError, match="GNOME Wayland"):
        engine_adapter._ensure_mpv()
    popen.assert_not_called()


def test_wayland_display_detection_uses_mutter_and_not_xrandr(monkeypatch):
    monkeypatch.setenv("XDG_SESSION_TYPE", "wayland")
    monkeypatch.setenv("WAYLAND_DISPLAY", "wayland-2")
    monkeypatch.setenv("XDG_RUNTIME_DIR", "/run/user/1002")
    monkeypatch.setattr(engine_adapter, "VIDEO_DETECT_ENABLED", True)
    monkeypatch.setattr(config, "wayland_session_environment", lambda: {
        "XDG_SESSION_TYPE": "wayland", "WAYLAND_DISPLAY": "wayland-2",
        "XDG_RUNTIME_DIR": "/run/user/1002",
    })
    monkeypatch.setattr(config, "wayland_display_socket", lambda _env: True)
    def run(args, **_kwargs):
        assert args[0] == "gdbus"
        return MagicMock(returncode=0, stdout="(uint32 1, [], [(0, 0, 1, uint32 1, true, [('HDMI-1', 'HDMI-1', 'panel')], @a{sv} {})], @a{sv} {})")
    monkeypatch.setattr(engine_adapter.subprocess, "run", run)
    monkeypatch.setattr(engine_adapter, "_drm_connection_state", lambda: "connected")
    assert engine_adapter._detect_video_available() is True


def test_live_wayland_session_without_connected_display_stays_waiting(monkeypatch):
    monkeypatch.setenv("MPV_GPU_CONTEXT", "wayland")
    monkeypatch.setattr(engine_adapter, "VIDEO_DETECT_ENABLED", True)
    monkeypatch.setattr(engine_adapter, "_mpv", None)
    monkeypatch.setattr(engine_adapter, "_mpv_proc", None)
    monkeypatch.setitem(engine_adapter._state, "playback_state", "idle")
    monkeypatch.setattr(config, "wayland_session_environment", lambda: {"XDG_RUNTIME_DIR": "/run/user/1000"})
    monkeypatch.setattr(config, "wayland_display_socket", lambda _: True)
    monkeypatch.setattr(engine_adapter, "_drm_connection_state", lambda: "disconnected")
    monkeypatch.setattr(engine_adapter.subprocess, "run", lambda *_, **__: MagicMock(
        returncode=0, stdout="(uint32 1, [], @a(iiduba(ssss)a{sv}) [], @a{sv} {})",
    ))
    ensure = MagicMock()
    monkeypatch.setattr(engine_adapter, "_ensure_mpv_at_startup", ensure)
    engine_adapter.observe_media()

    status = engine_adapter.get_status()["display"]
    assert status["graphical_session"] is True
    assert status["compositor_output"] is False
    assert status["physical_connection"] == "disconnected"
    ensure.assert_not_called()


def test_nonexistent_wayland_socket_is_not_a_display(monkeypatch, tmp_path):
    monkeypatch.setenv("WAYLAND_DISPLAY", "missing-wayland-socket")
    monkeypatch.setenv("XDG_RUNTIME_DIR", str(tmp_path))
    assert config.wayland_display_available() is False


def test_failed_session_probe_reports_unknown_and_keeps_idle_session_identity(monkeypatch, tmp_path):
    (tmp_path / "bus").touch()
    monkeypatch.setenv("MPV_GPU_CONTEXT", "wayland")
    monkeypatch.setenv("XDG_RUNTIME_DIR", str(tmp_path))
    monkeypatch.setattr(engine_adapter, "VIDEO_DETECT_ENABLED", True)
    monkeypatch.setattr(engine_adapter, "_display_session_id", "session-1")
    monkeypatch.setattr(engine_adapter, "_drm_connection_state", lambda: "connected")
    monkeypatch.setattr(engine_adapter.os, "getuid", lambda: 1000, raising=False)
    monkeypatch.setattr(subprocess, "run", MagicMock(side_effect=subprocess.TimeoutExpired("loginctl", 2)))

    assert engine_adapter._detect_video_available() is False

    status = engine_adapter.get_status()["display"]
    assert status["graphical_session"] is None
    assert status["compositor_output"] is None
    assert status["physical_connection"] == "connected"
    assert "loginctl" in status["session_error"]
    assert engine_adapter._display_session_id == "session-1"


@pytest.mark.parametrize("reply,ready", [
    ("(uint32 1, [], [(0, 0, 1, uint32 1, true, [('HDMI-1', 'HDMI-1', 'panel')], @a{sv} {})], @a{sv} {})", True),
    ("(uint32 1, [], @a(iiduba(ssss)a{sv}) [], @a{sv} {})", False),
    ("not a Mutter reply", None),
])
def test_mutter_probe_reads_logical_monitor_tuple_member(reply, ready):
    assert config.mutter_has_logical_output(reply) is ready


@pytest.mark.parametrize("vo,fullscreen,size,ready", [
    (True, True, {"w": 1366, "h": 768}, True),
    (False, True, {"w": 1920, "h": 1080}, False),
    (True, False, {"w": 1920, "h": 1080}, False),
    (True, True, {"w": 1, "h": 1}, False),
    (True, True, None, False),
])
def test_mpv_health_requires_configured_fullscreen_video(monkeypatch, vo, fullscreen, size, ready):
    from light_engine.media import mpv_adapter
    client = MagicMock()
    values = {"vo-configured": vo, "fullscreen": fullscreen,
              "idle-active": True, "options/gpu-context": "wayland", "osd-dimensions": size}
    client.get_property.side_effect = values.__getitem__
    monkeypatch.setattr(mpv_adapter, "MpvIPCAdapter", lambda _path: client)
    result = runtime_health.check_mpv("audit.sock")
    assert result["mpv_ready"] is ready
    client.close.assert_called_once()


@pytest.mark.parametrize("playback", ["playing", "paused"])
def test_degenerate_window_retires_current_player_without_replaying(monkeypatch, playback):
    properties = {
        "idle-active": False, "vo-configured": True, "fullscreen": True,
        "options/gpu-context": "wayland", "osd-dimensions": {"w": 1, "h": 1},
        "track-list": [{"type": "video", "selected": True}], "time-pos": 4.25,
    }
    player = MagicMock(display_session_id="seat-1")
    player._send.side_effect = lambda command: {"error": "success", "data": properties[command[1]]}
    monkeypatch.setattr(engine_adapter, "_mpv", player)
    monkeypatch.setattr(engine_adapter, "_mpv_proc", MagicMock(poll=MagicMock(return_value=None)))
    monkeypatch.setattr(engine_adapter, "_session_generation", 21)
    monkeypatch.setattr(engine_adapter, "_session_show", {"show_id": "video"})
    monkeypatch.setattr(engine_adapter, "_display_session_id", "seat-1")
    monkeypatch.setattr(engine_adapter, "_detect_video_available", lambda: True)
    monkeypatch.setattr(engine_adapter, "_state", {**engine_adapter._state, "playback_state": playback})
    monkeypatch.setattr(engine_adapter, "_media_observation", dict(engine_adapter._media_observation))
    monkeypatch.setattr(engine_adapter, "_real_adapter", None)
    monkeypatch.setattr(engine_adapter, "_mpv_observer", None)
    discard = MagicMock()
    monkeypatch.setattr(engine_adapter, "_discard_mpv", discard)

    engine_adapter.observe_media()
    assert engine_adapter.get_status()["display"]["mpv_vo"] is False
    assert engine_adapter._state["playback_state"] == playback
    properties["osd-dimensions"] = {"w": 1366, "h": 768}
    engine_adapter.observe_media()
    assert engine_adapter.get_status()["display"]["mpv_vo"] is True
    assert engine_adapter._state["playback_state"] == playback
    discard.assert_not_called()

    properties["osd-dimensions"] = {"w": 1, "h": 1}
    engine_adapter.observe_media()
    engine_adapter.observe_media()
    discard.assert_called_once()
    assert engine_adapter._state["playback_state"] == "error"
    assert engine_adapter._session_show is None
    player.play_file.assert_not_called()


def test_paused_mpv_ipc_loss_is_reported_without_replaying(monkeypatch):
    player = MagicMock()
    player._send.return_value = {"error": "timeout"}
    monkeypatch.setattr(engine_adapter, "_mpv", player)
    monkeypatch.setattr(engine_adapter, "_mpv_proc", None)
    monkeypatch.setattr(engine_adapter, "_detect_video_available", lambda: True)
    monkeypatch.setitem(engine_adapter._state, "playback_state", "paused")
    failures = []
    monkeypatch.setattr(engine_adapter, "_finalize_playback_error",
                        lambda generation, code, message: failures.append((code, message)))

    engine_adapter.observe_media()

    assert failures and failures[0][0] == "MPV_UNAVAILABLE"
    assert "ipc_unavailable" in failures[0][1]


@pytest.mark.parametrize("playback", ["playing", "paused"])
def test_display_loss_preserves_live_media_clock_and_phone_source(monkeypatch, playback):
    values = {
        "idle-active": False, "vo-configured": False, "fullscreen": True,
        "options/gpu-context": "wayland", "track-list": [], "time-pos": 4.25,
    }
    player = MagicMock(display_session_id="old-seat")
    player._send.side_effect = lambda command: {"error": "success", "data": values[command[1]]}
    backend = MagicMock()
    backend.snapshot.return_value = {"digital_target": {"kind": "phone_pcm"}}
    monkeypatch.setattr(engine_adapter, "_mpv", player)
    monkeypatch.setattr(engine_adapter, "_mpv_proc", MagicMock(poll=MagicMock(return_value=None)))
    monkeypatch.setattr(engine_adapter, "_display_session_id", None)
    monkeypatch.setattr(engine_adapter, "_audio_system", backend)
    monkeypatch.setattr(engine_adapter, "_detect_video_available", lambda: False)
    monkeypatch.setattr(engine_adapter, "_state", {**engine_adapter._state, "playback_state": playback})
    discard = MagicMock()
    restart = MagicMock()
    monkeypatch.setattr(engine_adapter, "_discard_mpv", discard)
    monkeypatch.setattr(engine_adapter, "_ensure_mpv_at_startup", restart)

    engine_adapter.observe_media()

    assert engine_adapter._state["playback_state"] == playback
    assert engine_adapter._state["position_ms"] == 4250
    assert engine_adapter._state["audio_available"] is True
    discard.assert_not_called()
    restart.assert_not_called()


def test_idle_host_retries_mpv_after_graphical_session_appears(monkeypatch):
    monkeypatch.setattr(engine_adapter, "_mpv", None)
    monkeypatch.setattr(engine_adapter, "_mpv_proc", None)
    monkeypatch.setattr(engine_adapter, "_detect_video_available", lambda: True)
    monkeypatch.setitem(engine_adapter._state, "playback_state", "idle")
    monkeypatch.setattr(engine_adapter, "_mpv_retry_at", 0)
    ensure = MagicMock()
    monkeypatch.setattr(engine_adapter, "_ensure_mpv_at_startup", ensure)

    engine_adapter.observe_media()

    ensure.assert_called_once()


def test_idle_player_is_replaced_in_new_graphical_session(monkeypatch):
    facts = {
        "idle-active": True, "vo-configured": True, "fullscreen": True,
        "options/gpu-context": "wayland", "osd-dimensions": {"w": 1920, "h": 1080},
    }
    player = MagicMock(display_session_id="previous-seat")
    player._send.side_effect = lambda command: {"error": "success", "data": facts[command[1]]}
    monkeypatch.setattr(engine_adapter, "_mpv", player)
    monkeypatch.setattr(engine_adapter, "_mpv_proc", MagicMock(poll=MagicMock(return_value=None)))
    monkeypatch.setattr(engine_adapter, "_display_session_id", "new-seat")
    monkeypatch.setattr(engine_adapter, "_detect_video_available", lambda: True)
    monkeypatch.setattr(engine_adapter, "_mpv_retry_at", 0)
    monkeypatch.setattr(engine_adapter, "_state", {**engine_adapter._state, "playback_state": "idle"})
    actions = MagicMock()
    monkeypatch.setattr(engine_adapter, "_discard_mpv", actions.discard)
    monkeypatch.setattr(engine_adapter, "_ensure_mpv_at_startup", actions.start)

    engine_adapter.observe_media()

    assert [call[0] for call in actions.mock_calls] == ["discard", "start"]
    assert engine_adapter._state["playback_state"] == "idle"


def test_mpv_startup_rejects_early_process_exit(monkeypatch):
    monkeypatch.setattr(config, "wayland_session_environment", lambda: None)
    monkeypatch.setattr(engine_adapter, "_mpv", None)
    monkeypatch.setattr(engine_adapter, "_mpv_proc", None)
    monkeypatch.setattr(engine_adapter.os.path, "exists", lambda _path: False)
    monkeypatch.setattr(engine_adapter.os, "makedirs", lambda *_a, **_k: None)
    process = MagicMock(stderr=iter([]))
    process.poll.return_value = 17
    monkeypatch.setattr(engine_adapter.subprocess, "Popen", lambda *_a, **_k: process)
    monkeypatch.setattr(engine_adapter, "_wait_until", lambda predicate: predicate())
    with pytest.raises(engine_adapter.MpvUnavailableError, match="did not become ready"):
        engine_adapter._ensure_mpv()
    assert engine_adapter._mpv is None


def test_mpv_startup_rejects_ipc_no_reply_and_cleans_owned_child(monkeypatch):
    monkeypatch.setattr(config, "wayland_session_environment", lambda: None)
    monkeypatch.setattr(engine_adapter, "_mpv", None)
    monkeypatch.setattr(engine_adapter, "_mpv_proc", None)
    started = {"process": False}
    removed = []
    monkeypatch.setattr(engine_adapter.os.path, "exists", lambda _path: started["process"])
    monkeypatch.setattr(engine_adapter.os, "makedirs", lambda *_a, **_k: None)
    monkeypatch.setattr(engine_adapter, "_unlink_unserved_socket", lambda path: removed.append(path))
    process = MagicMock(stderr=iter([]))
    process.poll.side_effect = [None, None, 0, 0]
    process.wait.return_value = 0
    def popen(*_args, **_kwargs):
        started["process"] = True
        return process
    monkeypatch.setattr(engine_adapter.subprocess, "Popen", popen)
    monkeypatch.setattr(engine_adapter, "_wait_until", lambda predicate: predicate())
    client = MagicMock()
    client._send.return_value = {"error": "timeout"}
    monkeypatch.setattr(engine_adapter, "MpvClient", lambda _path: client)
    with pytest.raises(engine_adapter.MpvUnavailableError, match="did not answer"):
        engine_adapter._ensure_mpv()
    process.terminate.assert_called_once()
    assert removed
    assert engine_adapter._mpv is None


def test_real_mpv_never_deletes_foreign_live_socket(monkeypatch):
    monkeypatch.setattr(engine_adapter, "ENGINE_ADAPTER", "real")
    monkeypatch.setattr(engine_adapter, "_mpv_proc", None)
    monkeypatch.setattr(engine_adapter.os.path, "exists", lambda _path: True)
    monkeypatch.setattr(engine_adapter.os, "getuid", lambda: 1000, raising=False)
    monkeypatch.setattr(engine_adapter.socket, "AF_UNIX", 1, raising=False)
    monkeypatch.setattr(engine_adapter.socket, "SO_PEERCRED", 1, raising=False)
    probe = MagicMock()
    probe.getsockopt.return_value = struct.pack("iII", 4050, 1000, 0)
    monkeypatch.setattr(engine_adapter.socket, "socket", lambda *_args: probe)
    unlink = MagicMock()
    monkeypatch.setattr(engine_adapter.os, "unlink", unlink)
    with pytest.raises(engine_adapter.MpvUnavailableError, match="unowned process"):
        engine_adapter._ensure_mpv()
    unlink.assert_not_called()


def test_program_gate_without_owned_mpv_never_contacts_stale_or_foreign_socket(monkeypatch, tmp_path):
    endpoint = tmp_path / "mpv.sock"
    endpoint.touch()
    create_client = MagicMock()
    monkeypatch.setattr(config, "MPV_SOCKET_PATH", str(endpoint))
    monkeypatch.setattr(engine_adapter, "ENGINE_ADAPTER", "real")
    monkeypatch.setattr(engine_adapter, "_mpv", None)
    monkeypatch.setattr(engine_adapter, "_mpv_proc", None)
    monkeypatch.setattr(engine_adapter, "MpvClient", create_client)
    monkeypatch.setattr(engine_adapter, "_route_gate", False)
    monkeypatch.setattr(engine_adapter, "_audio_pending", False)

    engine_adapter.gate_program(True)

    assert engine_adapter._route_gate is True
    assert engine_adapter._audio_pending is True
    create_client.assert_not_called()


def test_mpv_observer_rejects_replaced_socket_before_starting_reader(monkeypatch):
    monkeypatch.setattr(engine_adapter, "ENGINE_ADAPTER", "real")
    monkeypatch.setattr(engine_adapter, "_mpv_proc", MagicMock(pid=1234))
    monkeypatch.setattr(engine_adapter, "_mpv_observer", None)
    monkeypatch.setattr(engine_adapter.os, "getuid", lambda: 1000, raising=False)
    monkeypatch.setattr(engine_adapter.socket, "AF_UNIX", 1, raising=False)
    monkeypatch.setattr(engine_adapter.socket, "SO_PEERCRED", 1, raising=False)
    probe = MagicMock()
    probe.getsockopt.return_value = struct.pack("iII", 4050, 1000, 0)
    monkeypatch.setattr(engine_adapter.socket, "socket", lambda *_args: probe)
    reader = MagicMock()
    monkeypatch.setattr(engine_adapter.threading, "Thread", reader)

    with pytest.raises(engine_adapter.MpvUnavailableError, match="unowned process"):
        engine_adapter._start_mpv_observer("/run/user/1000/light-belt/mpv.sock", 1)

    assert engine_adapter._mpv_observer is None
    reader.assert_not_called()
    probe.close.assert_called_once()


@pytest.mark.parametrize("answer", [True, False])
def test_mpv_handshake_and_cleanup_use_real_local_ipc(monkeypatch, tmp_path, answer):
    child_source = r"""
import json
from pathlib import Path
import socket
import sys
import time

use_unix = sys.argv[2] == "unix"
with socket.socket(socket.AF_UNIX if use_unix else socket.AF_INET, socket.SOCK_STREAM) as listener:
    listener.bind("player.sock" if use_unix else ("127.0.0.1", 0))
    listener.listen()
    if not use_unix:
        Path("player.sock").write_text(str(listener.getsockname()[1]))
    while True:
        with listener.accept()[0] as peer, peer.makefile("rb") as incoming:
            if sys.argv[1] == "hang":
                time.sleep(10)
                continue
            raw = incoming.readline()
            if not raw:
                continue
            request = json.loads(raw)
            reply = {"request_id": request["request_id"], "error": "success", "data": True}
            peer.sendall((json.dumps(reply) + "\n").encode())
"""
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(config, "MPV_SOCKET_PATH", "./player.sock")
    monkeypatch.setattr(config, "uses_wayland", lambda: False)
    monkeypatch.setattr(config, "wayland_session_environment", lambda: None)
    monkeypatch.setattr(engine_adapter, "ENGINE_ADAPTER", "mock")
    monkeypatch.setattr(engine_adapter, "_mpv", None)
    monkeypatch.setattr(engine_adapter, "_mpv_proc", None)
    monkeypatch.setattr(engine_adapter, "_preferences", None)
    monkeypatch.setattr(engine_adapter.MpvClient, "_SEND_TIMEOUT_S", 0.25)
    use_unix = hasattr(socket, "AF_UNIX")
    if not use_unix:
        real_client = engine_adapter.MpvClient

        class LoopbackSocket(socket.socket):
            def connect(self, marker):
                return super().connect(("127.0.0.1", int(Path(marker).read_text())))

        monkeypatch.setattr(engine_adapter, "MpvClient", lambda path: real_client(
            path, socket_factory=LoopbackSocket,
        ))
    real_popen = subprocess.Popen
    children = []
    remove_unserved = MagicMock(wraps=engine_adapter._unlink_unserved_socket)
    monkeypatch.setattr(engine_adapter, "_unlink_unserved_socket", remove_unserved)

    def spawn(_command, **options):
        child = real_popen([
            sys.executable, "-c", child_source, "answer" if answer else "hang",
            "unix" if use_unix else "tcp",
        ], **options)
        children.append(child)
        return child

    monkeypatch.setattr(engine_adapter.subprocess, "Popen", spawn)
    try:
        if answer:
            player = engine_adapter._ensure_mpv()
            assert player.get_idle_active()
            engine_adapter.shutdown()
            remove_unserved.assert_called_once_with(config.MPV_SOCKET_PATH)
        else:
            with pytest.raises(engine_adapter.MpvUnavailableError, match="did not answer"):
                engine_adapter._ensure_mpv()
            assert children[0].returncode is not None
            assert engine_adapter._mpv_proc is engine_adapter._mpv is None
    finally:
        engine_adapter._discard_mpv(config.MPV_SOCKET_PATH)
        for child in children:
            if child.poll() is None:
                child.kill()
                child.wait(timeout=3)
    assert len(children) == 1
    assert children[0].returncode is not None


def test_program_audio_binds_owned_pulse_input_and_reconciles_stream_restore(monkeypatch):
    from types import SimpleNamespace

    class Player:
        peer_pid = 42

        def __init__(self):
            self.properties = {
                "idle-active": False, "current-ao": "null", "audio-device": "null/",
                "options/gpu-context": "wayland", "mute": False, "volume": 17,
                "vo-configured": True, "fullscreen": True,
                "track-list": [{"id": 1, "type": "audio", "selected": True}], "time-pos": 1.0,
                "path": "program.wav", "aid": 1,
            }
            self.changes = []

        def _send(self, command):
            operation, key, *values = command
            if operation == "set_property":
                if key not in self.properties:
                    return {"error": "property unavailable"}
                self.properties[key] = values[0]
                self.changes.append((key, values[0]))
            return {"error": "success", "data": self.properties.get(key)}

        def _command(self, command):
            return self._send(command)

        def set_mute(self, value):
            self._command(["set_property", "mute", value])

        def set_volume(self, value):
            self._command(["set_property", "volume", value * 100])

    player = Player()
    sink = "alsa_output.platform-rt5616-sound.analog-stereo"
    audio = {"audio_output": {"available": True, "sink": sink, "index": 7},
             "program_pa_generation": 1, "program_pa_cookie": "dead:beef"}

    def observe():
        def probe():
            stream = audio.get("program_stream")
            return {**audio, "program_observed_at": engine_adapter.time.monotonic(), "program_stream":
                    dict(stream, muted=player.properties["ao-mute"]) if stream else None}

        engine_adapter.observe_media(probe_program_audio=probe)
    monkeypatch.setattr(engine_adapter, "MANAGED_PULSE_AUDIO", True, raising=False)
    monkeypatch.setattr(engine_adapter, "_mpv", player)
    monkeypatch.setattr(engine_adapter, "_mpv_proc", None)
    monkeypatch.setattr(engine_adapter, "_audio_system", SimpleNamespace(snapshot=lambda: dict(audio)))
    monkeypatch.setattr(engine_adapter, "_route_gate", False)
    monkeypatch.setattr(engine_adapter, "_state", {
        **engine_adapter._state, "playback_state": "playing", "muted": False, "volume": 0.6,
    })
    monkeypatch.setattr(engine_adapter, "_preferences", None)
    monkeypatch.setattr(engine_adapter, "_detect_video_available", lambda: False)
    monkeypatch.setattr(engine_adapter, "_program_audio_observation", {}, raising=False)
    monkeypatch.setattr(engine_adapter, "_program_audio_recovery", None)
    monkeypatch.setattr(engine_adapter, "_audio_pending", True)

    observe()
    assert player.properties["audio-device"] == f"pulse/{sink}"
    assert player.properties["mute"] is True

    player.properties.update({"current-ao": "pulse", "ao-mute": True, "ao-volume": 0})
    audio["program_stream"] = {"pid": 42, "sink_index": 9, "index": 31,
                               "pa_generation": 1, "flow_generation": 1}
    observe()
    assert player.properties["mute"] is True
    assert player.properties["ao-mute"] is True

    audio["program_stream"] = {"pid": 42, "sink_index": 7, "index": 32,
                               "pa_generation": 1, "flow_generation": 2}
    observe()
    assert player.properties["volume"] == 60
    assert player.properties["ao-volume"] == 100
    assert player.properties["ao-mute"] is False
    assert player.properties["mute"] is False

    engine_adapter.gate_program(True)
    assert player.properties["ao-mute"] is True
    engine_adapter._state["muted"] = True
    engine_adapter.gate_program(False)
    assert player.properties["ao-mute"] is True
    assert player.properties["mute"] is True

    audio["audio_output"] = {"available": False, "sink": sink, "index": 7}
    observe()
    assert player.properties["audio-device"] == "null/"
    assert player.properties["mute"] is True
