"""Host playback lifecycle with real mpv, Weston, ffprobe and PulseAudio."""

import asyncio
import json
import os
import shutil
import socket
import struct
import subprocess
import tempfile
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from pathlib import Path
from unittest.mock import patch

import yaml

from host_services import config, engine_adapter as host, runtime_health
from host_services.audio_routing import PulseAudioRouter
from host_services.bluez_backend import LinuxBluezBackend
from host_services.control_preferences import ControlPreferences
from host_services.managed_adapter import ManagedAdapter
from probe import pactl, read_pcm, wait_for, write_tone


@contextmanager
def compositor(root, width, height):
    runtime = root / f"wayland-{width}"
    runtime.mkdir(mode=0o700, exist_ok=True)
    env = {"XDG_RUNTIME_DIR": str(runtime), "WAYLAND_DISPLAY": "probe-wayland",
           "XDG_SESSION_ID": runtime.name, "XDG_SESSION_TYPE": "wayland"}
    socket = runtime / env["WAYLAND_DISPLAY"]
    log = runtime / "weston.log"
    child = subprocess.Popen([
        "weston", "--no-config", "--backend=headless-backend.so", "--use-gl",
        *(["--shell=desktop-shell.so", "--debug"] if width == 800 else ["--shell=kiosk-shell.so"]),
        f"--width={width}", f"--height={height}",
        f"--socket={socket.name}", f"--log={log}", "--idle-time=0",
    ], env={**os.environ, **env, "LIBGL_ALWAYS_SOFTWARE": "1"})
    try:
        wait_for(lambda: socket.is_socket(), lambda: log.read_text())
        with patch.object(config, "wayland_session_environment", lambda: env), \
                patch.object(host, "_detect_video_available", lambda: True), \
                patch.dict(os.environ, {"LIBGL_ALWAYS_SOFTWARE": "1"}):
            host._display_session_id = env["XDG_SESSION_ID"]
            yield child
    except Exception:
        print(log.read_text())
        raise
    finally:
        if child.poll() is None:
            child.terminate()
            child.wait(timeout=5)


def generate_media(root):
    tone = root / "tone.wav"
    first = root / "first.mp4"
    silent = root / "silent.mp4"
    write_tone(str(tone))
    subprocess.run([
        "ffmpeg", "-nostdin", "-v", "error", "-f", "lavfi", "-i", "testsrc2=size=320x240:rate=24",
        "-i", str(tone), "-shortest", "-c:v", "mpeg4", "-c:a", "aac", str(first),
    ], check=True, timeout=20)
    subprocess.run([
        "ffmpeg", "-nostdin", "-v", "error", "-i", str(first), "-map", "0:v", "-c", "copy", str(silent),
    ], check=True, timeout=10)
    cover = root / "covered.mp3"
    subprocess.run([
        "ffmpeg", "-nostdin", "-v", "error", "-i", str(tone), "-f", "lavfi", "-i",
        "color=red:s=128x128:d=0.1", "-frames:v", "1", "-c:v", "mjpeg",
        "-disposition:v", "attached_pic", str(cover),
    ], check=True, timeout=10)
    disappearing = root / "disappearing.mp4"
    shutil.copyfile(first, disappearing)
    damaged = root / "damaged.mp4"
    damaged.write_text("invalid media")
    return {
        name: {"show_id": name, "media_path": str(media), "duration_ms": 20_000, **extras}
        for name, media, extras in (
            ("first", first, {}), ("external", silent, {"audio_path": str(tone)}), ("audio-only", tone, {}), ("covered", cover, {}),
            ("silent", silent, {}), ("damaged", damaged, {}),
            ("missing", root / "missing.mp4", {}), ("disappearing", disappearing, {}),
        )
    }


def invoke_play(name, position=None):
    data, error = host.playback_play(name, position)
    assert error is None and data["show_id"] == name, (name, error, data)


def inspect(endpoint, name):
    # Use an independent connection even when the Host's IO is faulted.
    with runtime_client(endpoint) as client:
        return client.get_property(name)


@contextmanager
def runtime_client(endpoint):
    from light_engine.media.mpv_adapter import MpvIPCAdapter
    client = MpvIPCAdapter(endpoint)
    try:
        yield client
    finally:
        client.close()


def window_snapshot(endpoint, output):
    client = host.MpvClient(endpoint)
    client._command(["screenshot-to-file", str(output), "window"])
    blob = output.read_bytes()
    assert blob.startswith(b"\x89PNG\r\n\x1a\n")
    return struct.unpack(">II", blob[16:24])


def assert_idle(endpoint, pid):
    assert inspect(endpoint, "idle-active") is True, "STOP_IDLE_ORACLE: mpv still plays media"
    clock = host.MpvClient(endpoint)._send(["get_property", "time-pos"])
    assert clock.get("error") == "property unavailable", clock
    rows = json.loads(pactl("--format=json", "list", "sink-inputs"))
    assert all(row["properties"].get("application.process.id") != str(pid) for row in rows), rows


def stop_during_replacement(endpoint, pid):
    entered_load = threading.Event()
    issue_load = threading.Event()
    requested_stop = threading.Event()
    real_load = host.MpvClient.play_file

    def delay_load(player, path):
        entered_load.set()
        assert issue_load.wait(5), "probe failed to release its load barrier"
        real_load(player, path)

    def request_stop():
        requested_stop.set()
        return host.playback_stop()

    with patch.object(host.MpvClient, "play_file", delay_load), ThreadPoolExecutor(max_workers=2) as pool:
        play = pool.submit(host.playback_play, "external", None)
        try:
            assert entered_load.wait(5)
            stop = pool.submit(request_stop)
            assert requested_stop.wait(5)
            wait_for(lambda: host._playback_operation.kind == "stop",
                     "Stop could not revoke the media operation while load was pending")
            assert not stop.done()
        finally:
            issue_load.set()
        assert play.result(timeout=10)[1] == "PLAYBACK_SUPERSEDED"
        assert stop.result(timeout=10)[1] is None
    assert_idle(endpoint, pid)
    wait_for(lambda: all(t.name != "mpv-events" for t in threading.enumerate()), "cancelled observer remains")


def exercise_lighting_during_stop(receiver, endpoint, adapter):
    from light_engine.outputs.ddp_output import DDP_HEADER_LEN

    def find_frame(check):
        try:
            packet = receiver.recv(4096)
        except TimeoutError:
            return False
        payload = packet[DDP_HEADER_LEN:]
        return bool(payload) and check(payload)

    def red(payload):
        return payload[0] > 0 and not any(payload[1:3])

    # 清掉前面播放阶段积压的帧，避免把旧画面当成手动灯光的输出。
    receiver.setblocking(False)
    try:
        while receiver.recv(4096):
            pass
    except BlockingIOError:
        pass
    receiver.settimeout(0.2)
    preferences = host._preferences
    target = {"target_id": "strip_32", "effect_type": "static", "color": [1, 0, 0]}
    preferences.set_intent("manual", preferences.token, targets={"strip_32": target})
    assert host._reconcile_lighting(playing=True, wait=True) is None, adapter.status
    wait_for(lambda: find_frame(red), "manual light did not emit red DDP before Stop")
    sender = adapter.sender
    with patch.object(host._mpv, "stop", side_effect=host.MpvUnavailableError("injected IPC loss")):
        assert host.playback_stop()[1] is None
    assert host.program_mpv_pid() is None and not Path(endpoint).exists()
    assert adapter.sender is sender and sender.poll() is None
    receiver.setblocking(False)
    try:
        while receiver.recv(4096):
            pass
    except BlockingIOError:
        pass
    receiver.settimeout(0.2)
    wait_for(lambda: find_frame(red), "independent light stopped emitting red DDP")
    preferences.set_intent("off", preferences.token)
    assert host._reconcile_lighting() is None
    wait_for(lambda: find_frame(lambda payload: not any(payload)), "sender did not emit a safe black DDP frame")
    wait_for(lambda: sender.poll() is not None, "sender remained alive after Off")
    preferences.set_intent("follow", preferences.token)
    print("DDP_MANUAL_SURVIVES_MPV_STOP_FAULT; EXPLICIT_OFF_SENDS_BLACK")


def exercise(root, endpoint, shows, adapter, receiver):
    backend = LinuxBluezBackend(
        bus=object(), router=PulseAudioRouter(), sink="rt5616",
        program_pid=host.program_mpv_pid, require_program_pid=True,
    )

    def audio_facts():
        return asyncio.run(backend.program_audio_facts(converge=False))

    def applied():
        host.observe_media(probe_program_audio=audio_facts)
        facts = host.get_audio()
        return audio_facts()["program_pcm"] if facts["mpv_applied"] else None

    def hear_program():
        target = wait_for(applied, lambda: repr(host._program_audio_observation))
        assert inspect(endpoint, "current-ao") == "pulse"
        rms = read_pcm(target["device"], index=target["monitor_stream"])
        assert rms > 50, rms
        return rms

    with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as stale:
        stale.bind(endpoint)
    invoke_play("covered")
    audio_pid = host.program_mpv_pid()
    assert inspect(endpoint, "vo-configured") is False
    print("HEADLESS_AUDIO_RMS", hear_program(), flush=True)
    assert host.playback_seek(3500)[1] is None
    assert host.playback_pause()[1] is None
    host.observe_media(probe_program_audio=audio_facts)
    saved = host.get_playback_state()["position_ms"] / 1000
    assert saved >= 3.4
    host._mpv_proc.kill()
    host._mpv_proc.wait(timeout=3)
    wait_for(lambda: host.program_mpv_pid() not in (audio_pid, None)
             and host._media_output_phase == (host._session_generation, "ready")
             and not host._playback_operation.pending, "paused audio recovery failed")
    assert inspect(endpoint, "pause") is True
    assert abs(inspect(endpoint, "time-pos") - saved) < 0.3
    assert host.playback_resume()[1] is None
    print("RECOVERED_PAUSED_AUDIO", saved, hear_program(), flush=True)
    audio_pid = host.program_mpv_pid()
    invoke_play("first")
    assert host.program_mpv_pid() != audio_pid
    assert inspect(endpoint, "current-vo") == "null"
    print("HEADLESS_VIDEO_RMS", hear_program(), flush=True)
    assert host.get_state()["video_available"] is True
    assert not host.get_status()["display"]["mpv_vo"]
    invoke_play("silent")
    start = inspect(endpoint, "time-pos")
    wait_for(lambda: inspect(endpoint, "time-pos") > start + 0.2, "silent video clock stalled")
    assert host.playback_pause()[1] is None
    assert host.playback_seek(4500)[1] is None
    old = host._mpv_proc
    old.kill()
    old.wait(timeout=3)
    wait_for(lambda: host.program_mpv_pid() not in (old.pid, None)
             and host._media_output_phase == (host._session_generation, "ready")
             and not host._playback_operation.pending, "paused video recovery failed")
    assert inspect(endpoint, "current-vo") == "null"
    assert inspect(endpoint, "pause") is True
    assert abs(inspect(endpoint, "time-pos") - 4.5) < 0.3
    invoke_play("covered")
    audio_pid = host.program_mpv_pid()
    assert inspect(endpoint, "idle-active") is False
    assert host.playback_pause()[1] is None
    assert host.playback_reset()[1] is None
    assert inspect(endpoint, "pause") is False
    assert host.playback_resume()[1] is None
    hear_program()
    with compositor(root, 800, 600):
        host.observe_media(probe_program_audio=audio_facts)
        assert host.program_mpv_pid() == audio_pid
        assert inspect(endpoint, "idle-active") is False
        assert host.playback_stop()[1] is None
        assert_idle(endpoint, audio_pid)
        host.observe_media(probe_program_audio=audio_facts)
        assert runtime_health.check_mpv(endpoint)["mpv_ready"]
        assert inspect(endpoint, "idle-active") is True
        invoke_play("covered")
        hear_program()
        assert runtime_health.check_mpv(endpoint)["mpv_ready"]
        subprocess.run(["weston-screenshooter"], cwd=root, check=True, timeout=8,
                       env={**os.environ, "XDG_RUNTIME_DIR": str(root / "wayland-800"),
                            "WAYLAND_DISPLAY": "probe-wayland"})
        curtain, = root.glob("wayland-screenshot*.png")
        rgb = subprocess.check_output([
            "ffmpeg", "-nostdin", "-v", "error", "-i", str(curtain), "-f", "rawvideo", "-pix_fmt", "rgb24", "-",
        ], timeout=10)
        assert len(rgb) == 800 * 600 * 3 and max(rgb) < 10, max(rgb)
        print("ALBUM_ART_BLACK_CURTAIN", max(rgb), flush=True)
        idle_pid = host.program_mpv_pid()
        host._close_mpv_observer()
        host.MpvClient(endpoint).stop()
        wait_for(lambda: host.get_playback_state()["playback_state"] == "stopped",
                 "watchdog did not reclaim the idle player")
        assert_idle(endpoint, idle_pid)
        assert host.program_mpv_pid() == idle_pid
        print("WATCHDOG_IDLE_PLAYER_RETAINED", flush=True)
        invoke_play("first")
        pid = host.program_mpv_pid()
        screenshot = root / "active.png"
        assert window_snapshot(endpoint, screenshot) == (800, 600)
        pixels = subprocess.check_output([
            "ffmpeg", "-nostdin", "-v", "error", "-i", str(screenshot), "-f", "rawvideo", "-pix_fmt", "rgb24", "-",
        ], timeout=10)
        assert len(pixels) == 800 * 600 * 3 and max(pixels) - min(pixels) > 100
        first_rms = hear_program()
        first_generation = host._session_generation
        for rejected in ("missing", "damaged"):
            assert host.playback_play(rejected, None)[1] == "CONTENT_NOT_READY"
            assert inspect(endpoint, "path") == shows["first"]["media_path"]
            assert host._session_generation == first_generation
        assert host.playback_pause()[1] is None
        paused = inspect(endpoint, "time-pos")
        time.sleep(0.2)
        assert inspect(endpoint, "time-pos") == paused
        stale = host._mpv_observer
        invoke_play("external", 2200)
        stale["thread"].join(2)
        assert not stale["thread"].is_alive()
        host._handle_mpv_event({"event": "end-file", "reason": "eof",
                                "playlist_entry_id": stale["entry_id"]}, first_generation, stale)
        assert inspect(endpoint, "pause") is False and inspect(endpoint, "time-pos") >= 2
        assert any(track.get("selected") and track.get("external") for track in inspect(endpoint, "track-list"))
        external_rms = hear_program()
        invoke_play("silent")
        assert not any(track.get("selected") and track["type"] == "audio"
                       for track in inspect(endpoint, "track-list"))
        invoke_play("first")

        def fd_counts():
            return len(list(Path("/proc/self/fd").iterdir())), len(list(Path(f"/proc/{pid}/fd").iterdir()))

        baseline_fds = fd_counts()
        for name in ("first", "first", "external", "silent") * 3:
            invoke_play(name)
        invoke_play("first")
        assert host.program_mpv_pid() == pid
        wait_for(lambda: sum(t.name == "mpv-events" for t in threading.enumerate()) == 1,
                 "obsolete observers accumulated")
        wait_for(lambda: all(current <= initial for current, initial in zip(fd_counts(), baseline_fds)),
                 lambda: f"descriptor count grew across replacement: {baseline_fds} -> {fd_counts()}")
        real_preflight = host._validate_playback_content

        def remove_after_preflight(show):
            result = real_preflight(show)
            assert result is None
            Path(show["media_path"]).unlink()
            return result

        with patch.object(host, "_validate_playback_content", remove_after_preflight):
            assert host.playback_play("disappearing", None)[1] == "MEDIA_NOT_READY"
        assert_idle(endpoint, pid)
        retirement_show = root / "retirement.yaml"
        retirement_show.write_text("""schema_version: 2
show:
  id: retirement
  duration: 20
  cues:
    - id: visible
      start: 0
      end: 20
      target: {type: digital_strip, id: strip_32}
      effect: {mode: fixed, id: static}
      color: {mode: solid, color: [1, 0, 0]}
""", encoding="utf-8")
        profile = host.ENGINE_PROFILE_PATH
        shown = dict(shows["first"], show_id="retirement", show_yaml=str(retirement_show))

        def refuse_retirement(process):
            process.wait(timeout=3)
            raise OSError("injected asynchronous sender retirement failure")

        host._shows.append(shown)
        with patch.object(adapter, "_profile", profile), \
                patch.object(host, "ENGINE_PROFILE_PATH", profile):
            invoke_play("retirement")
            hear_program()
            assert adapter.sender is not None
            with patch.object(adapter, "_reap_sender", refuse_retirement):
                if os.getenv("LIGHT_BELT_SUPPRESS_PLAYBACK_STOP") == "1":
                    with patch.object(host, "_stop_program_media"):
                        assert host.playback_stop()[1] == "ENGINE_UNAVAILABLE"
                else:
                    assert host.playback_stop()[1] == "ENGINE_UNAVAILABLE"
        assert_idle(endpoint, pid)
        assert host.playback_stop()[1] is None
        invoke_play("first")
        stop_during_replacement(endpoint, pid)
        invoke_play("first")
        assert host.audio_set(0.43, True, 0)[1] is None
        exercise_lighting_during_stop(receiver, endpoint, adapter)
        invoke_play("first")
        before = host._mpv_proc
        assert before.pid != pid
        assert inspect(endpoint, "mute") is True and abs(inspect(endpoint, "volume") - 43) < 0.01
        # Reproduce the field IPC geometry while using a real player; this does not claim
        # to reproduce the original compositor/driver fault.
        send = host._mpv._send

        def degenerate(command):
            if command == ["get_property", "osd-dimensions"]:
                return {"error": "success", "data": {"w": 1, "h": 1}}
            return send(command)

        with patch.object(host._mpv, "_send", degenerate):
            host.observe_media(probe_program_audio=audio_facts)
            assert host.get_status()["display"]["mpv_vo"] is False
            assert before.poll() is None
            if os.getenv("LIGHT_BELT_SUPPRESS_WINDOW_RECOVERY") == "1":
                with patch.object(host, "_discard_mpv"):
                    host.observe_media(probe_program_audio=audio_facts)
            else:
                host.observe_media(probe_program_audio=audio_facts)
        assert before.poll() is not None, "WINDOW_RECOVERY_ORACLE: old mpv process is still alive"
        assert host.get_playback_state()["playback_state"] == "error"
        host.observe_media(probe_program_audio=audio_facts)
        host.observe_media(probe_program_audio=audio_facts)
        assert inspect(endpoint, "idle-active") is True
        assert runtime_health.check_mpv(endpoint)["mpv_ready"]
        wait_for(lambda: all(t.name != "mpv-events" for t in threading.enumerate()), "old observer remains")
        invoke_play("audio-only")
        assert host.audio_set(None, False, 0)[1] is None
        hear_program()
        invoke_play("first")
        old_compositor_player = host._mpv_proc
        print(f"PLAYBACK_LIFECYCLE_PASS PCM_FIRST={first_rms:.2f} PCM_EXTERNAL={external_rms:.2f} VO=800x600")

    with compositor(root, 960, 540):
        host.observe_media(probe_program_audio=audio_facts)
        wait_for(lambda: old_compositor_player.poll() is not None, "old Wayland player survived into the next session")
        host.observe_media(probe_program_audio=audio_facts)
        host.observe_media(probe_program_audio=audio_facts)
        assert inspect(endpoint, "idle-active") is True
        invoke_play("first")
        assert window_snapshot(endpoint, root / "new-session.png") == (960, 540)
        assert host.playback_seek(4000)[1] is None
        host.observe_media(probe_program_audio=audio_facts)
        expected_position = host.get_playback_state()["position_ms"] / 1000
        assert expected_position >= 3.9
        same_session_player = host._mpv_proc
        print("WESTON_SESSION_REPLACED new_window=960x540")

    with compositor(root, 960, 540):
        wait_for(lambda: same_session_player.poll() is not None, "mpv survived compositor exit")
        wait_for(lambda: host.program_mpv_pid() not in (None, same_session_player.pid)
                 and host._media_output_phase == (host._session_generation, "ready")
                 and not host._playback_operation.pending, "mpv clock recovery failed")
        assert host.get_playback_state()["show"]["show_id"] == "first"
        assert inspect(endpoint, "idle-active") is False
        assert inspect(endpoint, "time-pos") >= expected_position - 0.3
        assert runtime_health.check_mpv(endpoint)["mpv_ready"]
        print("WESTON_SAME_SESSION_RECOVERED", expected_position, hear_program(), flush=True)
        assert host.playback_stop()[1] is None
        host.shutdown()

    with compositor(root, 1, 1):
        try:
            host._ensure_mpv()
        except host.MpvUnavailableError as exc:
            assert "fullscreen Wayland video output is not ready" in str(exc), exc
        else:
            raise AssertionError("1x1 output passed Host startup")
        assert host.program_mpv_pid() is None and not Path(endpoint).exists()
        print("WESTON_1X1_STARTUP_REJECTED")


def main():
    with tempfile.TemporaryDirectory(prefix="light-belt-playback-") as directory:
        root = Path(directory)
        endpoint = str(root / "mpv.sock")
        shows = generate_media(root)
        from light_engine.config import Config
        receiver = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        receiver.bind(("127.0.0.1", 0))
        receiver.settimeout(0.2)
        layout = Config(config.WLED_TEMPLATE_PROFILE).to_dict()
        layout["outputs"]["ddp"]["port"] = receiver.getsockname()[1]
        for node in layout["layout"]["digital_nodes"]:
            node.update(enabled=node["node_id"] == 1, host=f"127.0.0.{node['node_id']}")
        profile = root / "loopback.yaml"
        profile.write_text(yaml.safe_dump(layout), encoding="utf-8")
        host.ENGINE_PROFILE_PATH = str(profile)
        adapter = ManagedAdapter(str(profile), endpoint)
        host._preferences = ControlPreferences(root / "preferences.json")
        host._real_adapter = adapter
        host.MANAGED_PULSE_AUDIO = True
        host.ENGINE_ADAPTER = "real"
        host.VIDEO_DETECT_ENABLED = True
        _, _, host._devices = host._load_layout_vocab()
        host._shows = list(shows.values())
        config.MPV_SOCKET_PATH = endpoint
        os.environ.update(MPV_GPU_CONTEXT="wayland", XDG_RUNTIME_DIR=str(root))
        try:
            host._start_natural_end_watchdog()
            exercise(root, endpoint, shows, adapter, receiver)
        finally:
            receiver.close()
            host.shutdown()


if __name__ == "__main__":
    main()
