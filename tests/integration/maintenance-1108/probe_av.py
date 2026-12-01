#!/usr/bin/env python3
"""Exercise the 1108 Host playback path with real Jammy media components."""

from __future__ import annotations

import argparse
import json
import math
import os
from pathlib import Path
import signal
import socket
import struct
import subprocess
import sys
import tempfile
import threading
import time
import urllib.error
import urllib.request

import yaml


ROOT = Path(os.environ.get("LIGHT_BELT_PROBE_ROOT", Path(__file__).resolve().parents[3]))
ASSET_DIR = ROOT / "assets"
PROFILE = ROOT / "config" / "profiles" / "maintenance-1108-av.yaml"
MPV_SOCKET = Path(os.environ.get("MPV_SOCKET_PATH", "/tmp/maintenance-1108-mpv.sock"))
PORT = int(os.environ.get("LIGHT_BELT_PROBE_PORT", "8443"))
PIXELS_BY_NODE = {1: 19, 2: 10, 3: 35, 4: 75, 5: 75, 6: 10, 7: 35, 8: 10, 9: 10}


def require(condition: bool, message: str) -> None:
    if not condition:
        raise AssertionError(message)


def wait_for(predicate, message: str, timeout: float = 8.0) -> None:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if predicate():
            return
        time.sleep(0.05)
    raise AssertionError(message)


def request(method: str, path: str, token: str | None = None, body: dict | None = None) -> dict:
    headers = {"Content-Type": "application/json"}
    if token:
        headers["Authorization"] = f"Bearer {token}"
    data = None if body is None else json.dumps(body).encode()
    req = urllib.request.Request(f"http://127.0.0.1:{PORT}{path}", data=data, headers=headers, method=method)
    try:
        with urllib.request.urlopen(req, timeout=20) as response:
            return json.loads(response.read())
    except urllib.error.HTTPError as exc:
        raise AssertionError(f"{method} {path} returned {exc.code}: {exc.read().decode(errors='replace')}") from exc


def ipc(command: list) -> object:
    with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as client:
        client.settimeout(2)
        client.connect(str(MPV_SOCKET))
        client.sendall(json.dumps({"command": command, "request_id": 1}).encode() + b"\n")
        with client.makefile("rb") as response_stream:
            for line in response_stream:
                message = json.loads(line)
                if not isinstance(message, dict):
                    continue
                if message.get("request_id") == 1:
                    require(message.get("error") == "success", f"mpv IPC command failed: {message}")
                    return message.get("data")
    raise AssertionError(f"mpv did not answer {command}")


def pulse_items(kind: str) -> list[dict]:
    output = subprocess.check_output(["pactl", "--format=json", "list", kind], text=True)
    return json.loads(output)


def record_pcm(
    sink: str,
    seconds: float = 0.6,
    monitor_stream: int | None = None,
    *,
    allow_empty: bool = False,
) -> tuple[float, float]:
    channels = 1 if monitor_stream is not None else 2
    command = ["parec", "--raw", "--format=s16le", "--rate=44100", "--channels", str(channels), "--latency-msec=30"]
    if monitor_stream is not None:
        command.append(f"--monitor-stream={monitor_stream}")
    else:
        command.extend(["--device", f"{sink}.monitor"])
    process = subprocess.Popen(
        command,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
    )
    try:
        data, stderr = process.communicate(timeout=seconds)
    except subprocess.TimeoutExpired:
        process.send_signal(signal.SIGINT)
        try:
            data, stderr = process.communicate(timeout=2)
        except subprocess.TimeoutExpired:
            process.kill()
            data, stderr = process.communicate()
    minimum_bytes = 4410 * channels * 2
    if len(data) < minimum_bytes:
        if allow_empty and not data and process.returncode == 0:
            print(f"PCM_MONITOR_EMPTY sink={sink} stream={monitor_stream}; no PCM frames arrived during {seconds:.2f}s")
            return 0.0, 0.0
        error = stderr.decode(errors="replace").strip()
        raise AssertionError(
            f"PCM capture exited {process.returncode} with {len(data)} bytes, "
            f"expected at least {minimum_bytes}. {error}"
        )
    samples = struct.unpack("<" + "h" * (len(data) // 2), data[: len(data) // 2 * 2])
    square = sum(value * value for value in samples) / len(samples)
    rms = math.sqrt(square)
    mono = samples[::channels]
    crossings = sum((left < 0 <= right) or (left >= 0 > right) for left, right in zip(mono, mono[1:]))
    frequency = crossings * 44100 / (2 * len(mono))
    return rms, frequency


def ddp_frames(receivers: list[tuple[int, socket.socket]], seconds: float = 0.7) -> list[tuple[int, bytes]]:
    frames: list[tuple[int, bytes]] = []
    deadline = time.monotonic() + seconds
    while time.monotonic() < deadline:
        for node, receiver in receivers:
            try:
                packet, _ = receiver.recvfrom(4096)
            except TimeoutError:
                continue
            if len(packet) < 10 or packet[2] != 0x0B:
                continue
            offset = int.from_bytes(packet[4:8], "big")
            payload_size = int.from_bytes(packet[8:10], "big")
            payload = packet[10 : 10 + payload_size]
            if offset == 0 and payload:
                frames.append((node, payload))
    return frames


def pixel_counts(frames: list[tuple[int, bytes]]) -> dict[int, int]:
    return {node: len(payload) // 3 for node, payload in frames}


def mean_rgb(payload: bytes) -> tuple[float, float, float]:
    count = len(payload) // 3
    return tuple(sum(payload[channel::3]) / count for channel in range(3))


def node_rgb(frames: list[tuple[int, bytes]], node: int) -> tuple[float, float, float]:
    payloads = [payload for frame_node, payload in frames if frame_node == node]
    require(bool(payloads), f"no DDP frames observed for node {node}")
    return mean_rgb(payloads[-1])


def drain_ddp(receivers: list[tuple[int, socket.socket]]) -> None:
    for _, receiver in receivers:
        receiver.setblocking(False)
        try:
            while receiver.recv(4096):
                pass
        except BlockingIOError:
            pass
        receiver.setblocking(True)
        receiver.settimeout(0.001)


def make_show(directory: Path, *, video_link: bool = True, audio_link: bool = True) -> None:
    effect = {
        "mode": "fixed",
        "id": "video_ambient" if video_link else "static",
        "intensity": 1.0,
        "params": {"smoothing": 0.0} if video_link else {"color": [0.0, 0.0, 1.0]},
    }
    cue = {
        "id": "av-analysis",
        "start": 0.0,
        "end": 4.0,
        "target": {"type": "digital_strip", "id": "strip_32"},
        "effect": effect,
        "transition": {"fade_in": 0.0, "fade_out": 0.0, "blend": "replace"},
    }
    audio_cue = {
        "id": "audio-analysis",
        "start": 0.0,
        "end": 4.0,
        "target": {"type": "digital_strip", "id": "strip_31"},
        "effect": {"mode": "fixed", "id": "static", "intensity": 1.0, "params": {"color": [0.1, 0.4, 0.1]}},
        "transition": {"fade_in": 0.0, "fade_out": 0.0, "blend": "replace"},
    }
    if audio_link:
        cue["audio_modulation"] = {
            "brightness": {"source": "audio.rms", "amount": 0.75, "min_multiplier": 0.25, "max_multiplier": 1.75, "smoothing_seconds": 0.05}
        }
        audio_cue["audio_modulation"] = {
            "brightness": {"source": "audio.rms", "amount": 0.75, "min_multiplier": 0.25, "max_multiplier": 1.75, "smoothing_seconds": 0.05}
        }
    show = {"schema_version": 2, "show": {"id": "av-probe", "duration": 4.0, "cues": [cue, audio_cue]}}
    directory.mkdir(parents=True, exist_ok=True)
    (directory / "show.yaml").write_text(yaml.safe_dump(show, sort_keys=False), encoding="utf-8")


def make_media() -> dict[str, Path]:
    ASSET_DIR.mkdir(parents=True, exist_ok=True)
    tone = ASSET_DIR / "a-tone-440.wav"
    second_track = ASSET_DIR / "b-tone-880.wav"
    external_tone = ASSET_DIR / "external-tone-660.wav"
    embedded = ASSET_DIR / "embedded.mp4"
    silent = ASSET_DIR / "silent.mp4"
    subprocess.run([
        "ffmpeg", "-nostdin", "-y", "-v", "error",
        "-f", "lavfi", "-i", "sine=frequency=440:sample_rate=44100:duration=2",
        "-f", "lavfi", "-i", "anullsrc=channel_layout=mono:sample_rate=44100:d=2",
        "-filter_complex", "[0:a][1:a]concat=n=2:v=0:a=1[a]", "-map", "[a]", "-c:a", "pcm_s16le", str(tone),
    ], check=True)
    subprocess.run(["ffmpeg", "-nostdin", "-y", "-v", "error", "-f", "lavfi", "-i", "sine=frequency=880:sample_rate=44100:duration=4", "-c:a", "pcm_s16le", str(second_track)], check=True)
    subprocess.run([
        "ffmpeg", "-nostdin", "-y", "-v", "error",
        "-f", "lavfi", "-i", "sine=frequency=660:sample_rate=44100:duration=2",
        "-f", "lavfi", "-i", "anullsrc=channel_layout=mono:sample_rate=44100:d=2",
        "-filter_complex", "[0:a][1:a]concat=n=2:v=0:a=1[a]", "-map", "[a]", "-c:a", "pcm_s16le", str(external_tone),
    ], check=True)
    subprocess.run([
        "ffmpeg", "-nostdin", "-y", "-v", "error",
        "-f", "lavfi", "-i", "color=c=red:s=320x240:r=24:d=2",
        "-f", "lavfi", "-i", "color=c=blue:s=320x240:r=24:d=2",
        "-i", str(second_track), "-i", str(tone),
        "-filter_complex", "[0:v][1:v]concat=n=2:v=1:a=0[v]", "-map", "[v]", "-map", "2:a", "-map", "3:a",
        "-disposition:a:0", "0", "-disposition:a:1", "default", "-metadata:s:a:1", "title=expected-440Hz",
        "-c:v", "mpeg4", "-c:a", "aac", "-shortest", str(embedded),
    ], check=True)
    subprocess.run(["ffmpeg", "-nostdin", "-y", "-v", "error", "-i", str(embedded), "-map", "0:v:0", "-c:v", "copy", "-an", str(silent)], check=True)
    for name, media, audio in (("probe-embedded", embedded, None), ("probe-external", silent, external_tone), ("probe-silent", silent, None)):
        target = ASSET_DIR / name
        target.mkdir(exist_ok=True)
        (target / media.name).write_bytes(media.read_bytes())
        if audio:
            (target / "tone.wav").write_bytes(audio.read_bytes())
        make_show(target)
    make_show(ASSET_DIR / "probe-no-link", video_link=False, audio_link=False)
    (ASSET_DIR / "probe-no-link" / "silent.mp4").write_bytes(silent.read_bytes())
    return {"embedded": embedded, "silent": silent, "tone": tone}


def prepare_profile() -> None:
    profile = yaml.safe_load((ROOT / "config" / "profiles" / "rk3588-host-service.yaml").read_text(encoding="utf-8"))
    profile["outputs"]["ddp"]["port"] = 4048
    profile["system"]["audio"]["source"] = {
        "kind": "wled_audio_sync_v2", "multicast_group": "239.0.0.1", "port": 11988,
        "interface_ipv4": "127.0.0.1", "stale_after_ms": 500,
    }
    profile["layout"]["digital_nodes"] = [
        {**node, "host": f"127.0.0.{10 + node['node_id']}"} for node in profile["layout"]["digital_nodes"]
    ]
    PROFILE.write_text(yaml.safe_dump(profile, sort_keys=False), encoding="utf-8")


def start_host() -> subprocess.Popen:
    environment = os.environ.copy()
    environment.update({
        "ENGINE_ADAPTER": "real",
        "ENGINE_PROFILE_PATH": str(PROFILE),
        "LIGHT_BELT_JWT_SECRET": "maintenance-1108-probe-secret-32-bytes-minimum",
        "LIGHT_BELT_PAIRING_CODE": "1108-probe",
        "MPV_SOCKET_PATH": str(MPV_SOCKET),
        "MPV_GPU_CONTEXT": "wayland",
        "PYTHONPATH": str(ROOT),
        "PYTHONDONTWRITEBYTECODE": "1",
    })
    log_path = ROOT / "tmp" / "maintenance-1108-host.log"
    log_path.parent.mkdir(parents=True, exist_ok=True)
    log = open(log_path, "ab", buffering=0)
    process = subprocess.Popen([sys.executable, "-m", "host_services"], cwd=ROOT, env=environment, stdout=log, stderr=log)
    wait_for(lambda: _host_ready(), "Host API did not become ready")
    return process


def _host_ready() -> bool:
    try:
        with urllib.request.urlopen(f"http://127.0.0.1:{PORT}/api/v1/status", timeout=0.3) as response:
            return response.status == 200
    except Exception:
        return False


def pair() -> str | None:
    if os.environ.get("LIGHT_BELT_PROBE_ANONYMOUS") == "1":
        return None
    result = request("POST", "/api/v1/auth/pair", body={
        "pairing_code": "1108-probe", "client_id": "maintenance-1108", "client_name": "Jammy probe",
        "client_type": "debug", "app_version": "1.0",
    })
    return result["data"]["access_token"]


def stop_host(process: subprocess.Popen) -> None:
    process.send_signal(signal.SIGTERM)
    try:
        process.wait(timeout=8)
    except subprocess.TimeoutExpired:
        process.kill()
        process.wait()


def play(token: str | None, show_id: str, start_ms: int | None = None) -> None:
    body = {"show_id": show_id}
    if start_ms is not None:
        body["start_position_ms"] = start_ms
    request("POST", "/api/v1/playback/play", token, body)


def start_wled_audio_sender() -> tuple[threading.Event, threading.Thread]:
    stop = threading.Event()
    packet = struct.pack(
        "<6s2sffBB16sHff",
        b"00002\x00",
        b"\x00\x00",
        180.0,
        255.0,
        1,
        0,
        bytes([220] + [0] * 15),
        0,
        1.0,
        440.0,
    )
    sender = socket.socket(socket.AF_INET, socket.SOCK_DGRAM, socket.IPPROTO_UDP)
    sender.setsockopt(socket.IPPROTO_IP, socket.IP_MULTICAST_IF, socket.inet_aton("127.0.0.1"))
    sender.setsockopt(socket.IPPROTO_IP, socket.IP_MULTICAST_TTL, 1)

    def send() -> None:
        while not stop.is_set():
            sender.sendto(packet, ("239.0.0.1", 11988))
            stop.wait(0.05)
        sender.close()

    thread = threading.Thread(target=send, name="wled-audio-probe", daemon=True)
    thread.start()
    return stop, thread


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--baseline", action="store_true", help="record old behavior without failing expected defects")
    args = parser.parse_args()
    started = time.monotonic()
    outcomes: list[tuple[str, bool, str]] = []
    prepare_profile()
    make_media()
    receivers = []
    for node_id in PIXELS_BY_NODE:
        receiver = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        receiver.bind((f"127.0.0.{10 + node_id}", 4048))
        receiver.settimeout(0.001)
        receivers.append((node_id, receiver))
    host = start_host()
    token = pair()
    try:
        shows = request("GET", "/api/v1/shows", token)["data"]["shows"]
        require(
            {show["show_id"] for show in shows} >= {"probe-embedded", "probe-external", "probe-silent", "probe-no-link"},
            f"synthetic shows missing from production discovery: {[show.get('show_id') for show in shows]}",
        )
        if args.baseline:
            try:
                play(token, "probe-embedded")
            except AssertionError as exc:
                evidence = str(exc)
                passed = "MEDIA_NOT_READY" in evidence
                print(f"{'EXPECTED_BASELINE_DEFECT' if passed else 'UNEXPECTED_BASELINE_FAILURE'}: {evidence}")
                print(f"RESULT BASELINE: API play rejected the valid embedded-audio MP4; exit={0 if passed else 1}")
                return 0 if passed else 1
            print("UNEXPECTED_BASELINE_SUCCESS: captured 1108 source accepted embedded-audio playback")
            request("POST", "/api/v1/playback/stop", token)
            return 1
        play(token, "probe-embedded")
        wait_for(lambda: float(ipc(["get_property", "time-pos"]) or 0) > 0.1, "mpv clock did not advance")
        tracks = ipc(["get_property", "track-list"])
        selected = [track for track in tracks if track.get("type") == "audio" and track.get("selected")]
        require(len(selected) == 1 and selected[0].get("ff-index") == 2, f"unexpected selected embedded stream: {selected}")
        screenshot_path = ASSET_DIR / "mpv-window.png"
        ipc(["screenshot-to-file", str(screenshot_path), "window"])
        screenshot = screenshot_path.read_bytes()
        screenshot_size = struct.unpack(">II", screenshot[16:24]) if screenshot.startswith(b"\x89PNG\r\n\x1a\n") else (0, 0)
        import cv2
        rendered_window = cv2.imread(str(screenshot_path))
        center_bgr = tuple(float(value) for value in rendered_window[280:320, 380:420].mean(axis=(0, 1))) if rendered_window is not None else (0.0, 0.0, 0.0)
        loaded_path = ipc(["get_property", "path"])
        expected_path = (ASSET_DIR / "probe-embedded" / "embedded.mp4").resolve()
        pos0 = float(ipc(["get_property", "time-pos"]) or 0)
        time.sleep(0.7)
        pos1 = float(ipc(["get_property", "time-pos"]) or 0)
        sink_inputs = pulse_items("sink-inputs")
        mpv_stream = next((item for item in sink_inputs if item["properties"].get("application.name") == "LIGHT-BELT-LocalMedia"), None)
        require(mpv_stream is not None, "mpv PulseAudio sink-input is missing")
        mpv_pid = int(mpv_stream["properties"]["application.process.id"]) if mpv_stream else -1
        require(mpv_stream is not None and mpv_pid > 1, "mpv PulseAudio stream has no process identity")
        mpv_parent = subprocess.check_output(["ps", "-o", "ppid=", "-p", str(mpv_pid)], text=True).strip()
        rt5616_index = next(sink["index"] for sink in pulse_items("sinks") if sink["name"] == "rt5616")
        outcomes.append(("MPV_VIDEO_WINDOW", screenshot_size == (800, 600), f"screenshot={screenshot_size}, parent_pid={mpv_parent}, host_pid={host.pid}"))
        outcomes.append(("MPV_VIDEO_FRAME_AND_PATH", Path(loaded_path).resolve() == expected_path and center_bgr[2] > center_bgr[0] * 1.5, f"path={loaded_path}, center BGR={center_bgr}"))
        outcomes.append(("MPV_PULSE_STREAM_IDENTITY", mpv_stream["sink"] == rt5616_index and mpv_parent == str(host.pid), f"stream={mpv_stream['index']} sink={mpv_stream['sink']} process={mpv_pid} parent={mpv_parent}"))
        decoy_index = next(sink["index"] for sink in pulse_items("sinks") if sink["name"] == "decoy")
        request("POST", "/api/v1/playback/seek", token, {"position_ms": 300})
        wait_for(lambda: abs(float(ipc(["get_property", "time-pos"]) or 0) - 0.3) < 0.4, "initial verification seek was not reflected by mpv")
        drain_ddp(receivers)
        embedded_rms, embedded_hz = record_pcm("rt5616", monitor_stream=mpv_stream["index"])
        sink_rms, sink_hz = record_pcm("rt5616")
        frames = ddp_frames(receivers, seconds=0.4)
        count_map = pixel_counts(frames)
        red_rgb = node_rgb(frames, 1)
        loud_audio_rgb = node_rgb(frames, 6)
        outcomes.extend([
            ("HOST_API_PLAY", pos1 > pos0 + 0.2, f"mpv position {pos0:.3f}->{pos1:.3f}s"),
            ("EMBEDDED_TRACK_SELECTED", bool(selected), json.dumps(selected, sort_keys=True)),
            ("PULSE_STREAM_PRESENT", mpv_stream is not None, json.dumps(mpv_stream, sort_keys=True)),
            ("RT5616_PCM_440HZ", embedded_rms > 20 and 390 <= embedded_hz <= 490, f"RMS={embedded_rms:.1f} frequency={embedded_hz:.1f}Hz"),
            ("RT5616_SINK_MONITOR_440HZ", sink_rms > 20 and 390 <= sink_hz <= 490, f"RMS={sink_rms:.1f} frequency={sink_hz:.1f}Hz"),
            ("DDP_PER_NODE_PIXEL_COUNTS", count_map == PIXELS_BY_NODE, json.dumps(count_map, sort_keys=True)),
            ("VIDEO_ANALYSIS_RED_DDP", red_rgb[0] > red_rgb[2] * 1.5, f"strip_32 mean RGB={red_rgb}"),
        ])
        request("POST", "/api/v1/playback/seek", token, {"position_ms": 300})
        wait_for(lambda: abs(float(ipc(["get_property", "time-pos"]) or 0) - 0.3) < 0.4, "wrong-track negative-control seek was not reflected by mpv")
        ipc(["set_property", "aid", 1])
        wait_for(
            lambda: any(track.get("type") == "audio" and track.get("id") == 1 and track.get("selected") for track in ipc(["get_property", "track-list"])),
            "mpv did not switch to the deliberately wrong 880 Hz track",
        )
        wrong_source_rms, wrong_source_hz = record_pcm("rt5616", monitor_stream=mpv_stream["index"])
        outcomes.append(("WRONG_AUDIO_TRACK_NEGATIVE_CONTROL", wrong_source_rms > 20 and not 390 <= wrong_source_hz <= 490, f"wrong-track RMS={wrong_source_rms:.1f} frequency={wrong_source_hz:.1f}Hz"))
        ipc(["set_property", "aid", 2])
        wait_for(
            lambda: any(track.get("type") == "audio" and track.get("id") == 2 and track.get("selected") for track in ipc(["get_property", "track-list"])),
            "mpv did not restore the selected 440 Hz default track",
        )
        request("POST", "/api/v1/playback/seek", token, {"position_ms": 300})
        wait_for(lambda: abs(float(ipc(["get_property", "time-pos"]) or 0) - 0.3) < 0.4, "route negative-control seek was not reflected by mpv")
        subprocess.run(["pactl", "move-sink-input", str(mpv_stream["index"]), "decoy"], check=True)
        routed_streams = [
            item for item in pulse_items("sink-inputs")
            if item["properties"].get("application.process.id") == str(mpv_pid)
        ]
        require(len(routed_streams) == 1 and routed_streams[0]["sink"] == decoy_index,
                f"PulseAudio did not move the Host mpv stream to decoy: {routed_streams}")
        wrong_target_rms, _ = record_pcm("rt5616", seconds=0.4, allow_empty=True)
        wrong_decoy_rms, _ = record_pcm("decoy", seconds=0.4)
        outcomes.append(("WRONG_SINK_NEGATIVE_CONTROL", wrong_target_rms < 10 and wrong_decoy_rms > 20, f"RT5616={wrong_target_rms:.1f}, decoy={wrong_decoy_rms:.1f}"))
        subprocess.run(["pactl", "move-sink-input", str(mpv_stream["index"]), str(rt5616_index)], check=True)
        request("POST", "/api/v1/playback/seek", token, {"position_ms": 300})
        wait_for(lambda: abs(float(ipc(["get_property", "time-pos"]) or 0) - 0.3) < 0.4, "mute negative-control seek was not reflected by mpv")
        request("POST", "/api/v1/audio/set", token, {"muted": True})
        muted_stream = next(item for item in pulse_items("sink-inputs") if item["index"] == mpv_stream["index"])
        muted_state = request("GET", "/api/v1/audio", token)["data"]
        require(
            ipc(["get_property", "mute"]) is True
            and muted_state["muted"] is True
            and muted_stream["sink"] == rt5616_index,
            f"Host mute state was not applied to the active mpv session: {muted_state} {muted_stream}",
        )
        time.sleep(0.25)
        muted_rms, _ = record_pcm("rt5616", seconds=0.3, monitor_stream=mpv_stream["index"])
        request("POST", "/api/v1/audio/set", token, {"muted": False})
        unmuted_stream = next(item for item in pulse_items("sink-inputs") if item["index"] == mpv_stream["index"])
        unmuted_state = request("GET", "/api/v1/audio", token)["data"]
        require(
            ipc(["get_property", "mute"]) is False
            and unmuted_state["muted"] is False
            and unmuted_stream["sink"] == rt5616_index,
            f"Host did not restore the active stream after unmute: {unmuted_state} {unmuted_stream}",
        )
        time.sleep(0.25)
        unmuted_rms, _ = record_pcm("rt5616", seconds=0.3, monitor_stream=mpv_stream["index"])
        outcomes.append(("MUTE_NEGATIVE_CONTROL", muted_rms < 10 and unmuted_rms > 20, f"muted={muted_rms:.1f}, unmuted={unmuted_rms:.1f}"))
        request("POST", "/api/v1/playback/pause", token)
        paused0 = float(ipc(["get_property", "time-pos"]) or 0)
        time.sleep(0.35)
        paused1 = float(ipc(["get_property", "time-pos"]) or 0)
        request("POST", "/api/v1/playback/resume", token)
        request("POST", "/api/v1/playback/seek", token, {"position_ms": 2500})
        wait_for(lambda: abs(float(ipc(["get_property", "time-pos"]) or 0) - 2.5) < 0.5, "seek was not reflected by mpv")
        time.sleep(0.4)
        drain_ddp(receivers)
        blue_frames = ddp_frames(receivers)
        blue_rgb = node_rgb(blue_frames, 1)
        quiet_audio_rgb = node_rgb(blue_frames, 6)
        outcomes.append(("VIDEO_ANALYSIS_BLUE_DDP", blue_rgb[2] > blue_rgb[0] * 1.5, f"strip_32 mean RGB={blue_rgb}"))
        outcomes.append(("AUDIO_ANALYSIS_MODULATES_DDP", sum(loud_audio_rgb) > sum(quiet_audio_rgb) * 1.5, f"strip_31 loud={loud_audio_rgb} quiet={quiet_audio_rgb}"))
        outcomes.append(("PAUSE_RESUME_SEEK", abs(paused1 - paused0) < 0.15, f"paused {paused0:.3f}->{paused1:.3f}s"))
        request("POST", "/api/v1/playback/stop", token)
        wait_for(lambda: ipc(["get_property", "idle-active"]) is True, "stop did not make mpv idle")
        outcomes.append(("STOP_IDLE", True, "mpv reports idle"))
        play(token, "probe-external")
        external_tracks = ipc(["get_property", "track-list"])
        external_selected = [track for track in external_tracks if track.get("type") == "audio" and track.get("selected")]
        external_stream = next((item for item in pulse_items("sink-inputs") if item["properties"].get("application.name") == "LIGHT-BELT-LocalMedia"), None)
        require(bool(external_selected) and external_selected[0].get("external") is True, f"mpv did not select the external audio track: {external_selected}")
        require(external_stream is not None, "external MPV sink-input is missing")
        external_rms, external_hz = record_pcm("rt5616", monitor_stream=external_stream["index"])
        outcomes.append(("EXTERNAL_AUDIO_660HZ", external_rms > 20 and 590 <= external_hz <= 690, f"RMS={external_rms:.1f} frequency={external_hz:.1f}Hz track={external_selected[0]}"))
        play(token, "probe-silent")
        wait_for(
            lambda: not any(track.get("type") == "audio" and track.get("selected") for track in ipc(["get_property", "track-list"])),
            "silent video unexpectedly selected an audio track",
        )
        require(
            not any(item["properties"].get("application.name") == "LIGHT-BELT-LocalMedia" for item in pulse_items("sink-inputs")),
            "silent video unexpectedly created a local-media PulseAudio stream",
        )
        silent_rms, silent_hz = record_pcm("rt5616", allow_empty=True)
        outcomes.append(("SILENT_VIDEO_HAS_NO_PCM", silent_rms < 10, f"RMS={silent_rms:.1f} frequency={silent_hz:.1f}Hz"))
        drain_ddp(receivers)
        no_mic_frames = ddp_frames(receivers, seconds=0.3)
        no_mic_audio_rgb = node_rgb(no_mic_frames, 6)
        sender_stop, sender_thread = start_wled_audio_sender()
        time.sleep(0.35)
        drain_ddp(receivers)
        wled_frames = ddp_frames(receivers, seconds=0.5)
        wled_audio_rgb = node_rgb(wled_frames, 6)
        sender_stop.set()
        sender_thread.join(timeout=2)
        outcomes.append(("WLED_AUDIO_SYNC_FALLBACK", sum(wled_audio_rgb) > sum(no_mic_audio_rgb) * 1.5, f"stale={no_mic_audio_rgb} active={wled_audio_rgb}"))
        request("POST", "/api/v1/playback/stop", token)
        play(token, "probe-embedded", 1000)
        outcomes.append(("REPLAY_AT_POSITION", abs(float(ipc(["get_property", "time-pos"]) or 0) - 1.0) < 0.5, "start_position_ms=1000"))
        request("POST", "/api/v1/playback/stop", token)
        play(token, "probe-no-link")
        wait_for(lambda: float(ipc(["get_property", "time-pos"]) or 0) > 0.3, "no-link negative control did not start")
        no_link_start = node_rgb(ddp_frames(receivers), 1)
        request("POST", "/api/v1/playback/seek", token, {"position_ms": 2500})
        wait_for(lambda: abs(float(ipc(["get_property", "time-pos"]) or 0) - 2.5) < 0.5, "no-link seek was not reflected by mpv")
        time.sleep(0.4)
        drain_ddp(receivers)
        no_link_end = node_rgb(ddp_frames(receivers), 1)
        no_link_delta = sum(abs(left - right) for left, right in zip(no_link_start, no_link_end))
        outcomes.append(("NO_LINK_NEGATIVE_CONTROL", no_link_delta < 5.0, f"strip_32 start={no_link_start} end={no_link_end}"))
        request("POST", "/api/v1/playback/stop", token)
        stop_host(host)

        correct_profile = PROFILE.read_bytes()
        wrong_profile = yaml.safe_load(correct_profile)
        strip_32 = next(strip for strip in wrong_profile["layout"]["strips"] if strip["id"] == "strip_32")
        strip_32["pixel_count"] += 1
        PROFILE.write_text(yaml.safe_dump(wrong_profile, sort_keys=False), encoding="utf-8")
        host = start_host()
        token = pair()
        play(token, "probe-no-link")
        wrong_count = pixel_counts(ddp_frames(receivers))
        outcomes.append(("WRONG_PIXEL_COUNT_NEGATIVE_CONTROL", wrong_count != PIXELS_BY_NODE, f"expected={PIXELS_BY_NODE} observed={wrong_count}"))
        request("POST", "/api/v1/playback/stop", token)
        stop_host(host)
        PROFILE.write_bytes(correct_profile)
        host = start_host()
        token = pair()
        play(token, "probe-embedded", 500)
        restart_position = float(ipc(["get_property", "time-pos"]) or 0)
        outcomes.append(("HOST_RESTART_REPLAY", abs(restart_position - 0.5) < 0.5, f"mpv position={restart_position:.3f}s"))
        request("POST", "/api/v1/playback/stop", token)
    finally:
        stop_host(host)
        for _, receiver in receivers:
            receiver.close()
    elapsed = time.monotonic() - started
    failed = [row for row in outcomes if not row[1]]
    for name, passed, evidence in outcomes:
        print(f"{'PASS' if passed else 'FAIL'} {name}: {evidence}")
    print(f"RESULT {'BASELINE' if args.baseline else 'FINAL'}: {len(outcomes)-len(failed)}/{len(outcomes)} checks passed in {elapsed:.2f}s; return={0 if args.baseline or not failed else 1}")
    if failed and not args.baseline:
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
