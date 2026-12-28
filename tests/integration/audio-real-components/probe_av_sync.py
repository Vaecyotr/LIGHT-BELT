"""Observe real selected PCM and authored audio/video colors in UDP frames."""

import asyncio
import json
import os
import shutil
import signal
import socket
import subprocess
import tempfile
import time
import wave
from collections import deque
from contextlib import ExitStack, nullcontext
from pathlib import Path
from unittest.mock import patch

import numpy as np
import yaml

from host_services import config, engine_adapter as host
from host_services.audio_routing import PulseAudioRouter
from host_services.bluetooth import AudioSystem
from host_services.bluez_backend import LinuxBluezBackend
from host_services.control_preferences import ControlPreferences
from host_services.managed_adapter import ManagedAdapter
from probe import pactl, pactl_with_installed_bt_policy, wait_for
from probe_playback import compositor, inspect, invoke_play, runtime_client


LOW, HIGH, PHONE_B = 300, 1800, 1050
TIMING = os.environ.get("LIGHT_BELT_AV_TIMING")
DURATION = 154 if TIMING in {"pcm", "file"} else 64
MARKER = 24
LAST_MARKER = DURATION - 10
SILENCE_START = 35
SILENCE_END = 40
AFTER_MARKER_MS = (MARKER + 3) * 1000
MEDIA_RATE = 44100
FAULT = os.environ.get("LIGHT_BELT_AV_NEGATIVE")
HEADLESS = os.environ.get("LIGHT_BELT_AV_HEADLESS") == "1"


def tone(path, cues, *, duration=DURATION):
    """Write stereo PCM with discontinuities at the declared media seconds."""
    samples = np.zeros(MEDIA_RATE * duration, dtype="<i2")
    for start, end, frequency in cues:
        elapsed = np.arange(MEDIA_RATE * (end - start)) / MEDIA_RATE
        samples[start * MEDIA_RATE:end * MEDIA_RATE] = np.round(12000 * np.sin(2 * np.pi * frequency * elapsed))
    with wave.open(str(path), "wb") as output:
        output.setparams((2, 2, MEDIA_RATE, 0, "NONE", "not compressed"))
        output.writeframes(np.repeat(samples[:, None], 2, axis=1).tobytes())


def ffmpeg(*args):
    subprocess.run(["ffmpeg", "-nostdin", "-v", "error", *args], check=True, timeout=30)


OBSERVATION_STRIPS = {"audio_ddp": "strip_32", "fusion_ddp": "strip_12", "video_ddp": "strip_22"}


def fixtures(root):
    base = root / "picture.mp4"
    embedded, external = root / "embedded.wav", root / "external.wav"
    tone(embedded, [(0, MARKER, LOW), (MARKER, SILENCE_START, HIGH),
                    (SILENCE_END, LAST_MARKER, HIGH), (LAST_MARKER, DURATION, LOW)])
    tone(external, [(0, MARKER, HIGH), (MARKER, SILENCE_START, LOW),
                    (SILENCE_END, LAST_MARKER, LOW), (LAST_MARKER, DURATION, HIGH)])
    ffmpeg("-f", "lavfi", "-i",
           f"color=red:size=160x120:rate=24,drawbox=c=blue:t=fill:enable='between(t,{MARKER},{LAST_MARKER})'",
           "-t", str(DURATION), "-c:v", "mpeg4", "-threads", "1", str(base))
    movie = root / "program.mp4"
    ffmpeg("-i", str(base), "-i", str(embedded), "-c:v", "copy", "-c:a", "aac", str(movie))
    # A legitimate second container carrying its own start and track mapping.
    # SoundFile cannot index its sample zero as the attached track in mpv.
    shifted = root / "shifted.mka"
    ffmpeg("-itsoffset", "1.25", "-i", str(external), "-c:a", "flac", str(shifted))
    short = root / "short.wav"
    tone(short, [(0, 3, HIGH)], duration=3)
    disappearing = root / "disappearing.wav"
    shutil.copyfile(short, disappearing)
    bad = root / "invalid.wav"
    bad.write_text("not audio")
    show = root / "analysis.yaml"
    color_sources = (
        (OBSERVATION_STRIPS["audio_ddp"], {"type": "dominant_frequency_palette", "frequency_min_hz": LOW,
                      "frequency_max_hz": HIGH, "palette": [[0, 0, 1], [1, 0, 0]],
                      "fallback": [0, 1, 0]}),
        (OBSERVATION_STRIPS["video_ddp"], {"type": "video_average", "fallback": [0, 1, 0]}),
    )
    cues = [{"id": target, "start": 0, "end": DURATION,
             "target": {"type": "digital_strip", "id": target},
             "effect": {"mode": "fixed", "id": "static", "params": {}},
             "color_source": colors} for target, colors in color_sources]
    cues.append({"id": "fusion", "start": 0, "end": DURATION,
                 "target": {"type": "digital_strip", "id": OBSERVATION_STRIPS["fusion_ddp"]},
                 "effect": {"mode": "fixed", "id": "video_audio_fusion",
                            "params": {"video_weight": .65, "audio_weight": .5, "treble_limit": 0.0}},
                 "color": {"mode": "effect_default"}})
    show.write_text(yaml.safe_dump({"schema_version": 2, "show": {
        "id": "stage04", "duration": DURATION,
        "defaults": {"fade_in": 0.0, "fade_out": 0.0, "blend": "replace"}, "cues": cues}}))
    return {
        key: {"show_id": key, "media_path": str(media), "duration_ms": DURATION * 1000,
              "show_yaml": str(show), **({"audio_path": str(sidecar)} if sidecar else {})}
        for key, media, sidecar in (
            ("embedded", movie, None), ("external", movie, external), ("fallback", movie, bad),
            ("silent", base, None), ("audio-only", embedded, None), ("shifted", movie, shifted),
            ("short", movie, short), ("disappearing", movie, disappearing),
        )
    }


def local_profile(root, port, destinations):
    source = config.WLED_TEMPLATE_PROFILE.parent.parent
    profile = root / "config/profiles/loopback.yaml"
    profile.parent.mkdir(parents=True)
    data = yaml.safe_load((source / "profiles/rk3588-host-service.yaml").read_text())
    data["outputs"]["ddp"]["port"] = port
    data["system"]["audio"]["source"]["kind"] = "disabled"
    for node in data["layout"]["digital_nodes"]:
        node.update(port=port, enabled=node["node_id"] in destinations,
                    host=f"127.0.0.{node['node_id']}")
    for name in ("system.yaml", "layout.yaml", "effects.yaml", "outputs.yaml"):
        shutil.copyfile(source / name, profile.parent.parent / name)
    profile.write_text(yaml.safe_dump(data))
    return profile


def peak(monitor, stream):
    try:
        result = subprocess.run(
            ["timeout", "--signal=INT", "0.85s", "/usr/bin/parec", "--raw",
             f"--device={monitor}", f"--monitor-stream={stream}", "--format=s16le",
             "--rate=48000", "--channels=2", "--latency-msec=50"],
            capture_output=True, timeout=3,
        )
    except subprocess.TimeoutExpired as exc:
        raise AssertionError("PCM_ORACLE: independent parec hung") from exc
    assert result.returncode in (0, 124), ("PCM_ORACLE", result.stderr)
    samples = np.frombuffer(result.stdout[:len(result.stdout) // 4 * 4], dtype="<i2")[::2]
    assert len(samples) >= 2400, ("PCM_ORACLE: too few samples", len(samples), result.stderr)
    rms = float(np.sqrt(np.mean(samples.astype(float) ** 2)))
    return np.argmax(np.abs(np.fft.rfft(samples * np.hanning(len(samples))))) * 48000 / len(samples), rms


def assert_frequency(target, expected):
    observed, rms = peak(target["device"], target["monitor_stream"])
    if expected == 0:
        assert rms <= 1, ("PCM_ORACLE: expected zero PCM", rms)
    else:
        assert abs(observed - expected) <= 12 and rms > 100, ("PCM_ORACLE", observed, rms, expected)
    return {"hz": round(float(observed), 2), "rms": round(rms, 2)}


def audio_color(pixel, expected):
    r, g, b = pixel
    if expected == "low":
        return b > 30 and r * 3 < b and g < 6
    if expected == "high":
        return r > 30 and b * 3 < r and g < 6
    if expected == "middle":
        return r > 30 and b > 30 and g < 6 and abs(r - b) < 30
    return g > 30 and r < 6 and b < 6


class Receiver:
    def __init__(self, sockets, observe, adapter, endpoint):
        self.sockets, self.observe, self.adapter, self.endpoint = sockets, observe, adapter, endpoint
        self.latest = {}
        self.recent = deque(maxlen=12)

    def sample(self):
        for name, (udp, expected_size) in self.sockets.items():
            while True:
                try:
                    packet = udp.recv(4096)
                except BlockingIOError:
                    break
                size = int.from_bytes(packet[8:10], "big")
                if size == expected_size and len(packet) == size + 10 and packet[0] & 1:
                    self.latest[name] = (tuple(packet[10:13]), time.monotonic())
                    self.recent.append((name, self.latest[name][0]))

    def require(self, audio, video, label, *, seconds=7, silent=None):
        def matched():
            self.observe()
            self.sample()
            # 低频与静音都可能产生蓝色，不能仅凭颜色断定音源已切换。
            if silent is not None and self.adapter.status.get("audio", {}).get("silent") is not silent:
                self.latest.clear()
                return None
            audio_data = self.latest.get("audio_ddp")
            fusion = self.latest.get("fusion_ddp")
            video_data = self.latest.get("video_ddp")
            if (audio_data and video_data and fusion and audio_color(audio_data[0], audio)
                    and (video is None or audio_color(video_data[0], video))):
                return {"audio_ddp": list(audio_data[0]), "video_ddp": list(video_data[0]),
                        "fusion_ddp": list(fusion[0]),
                        "media_s": inspect(self.endpoint, "time-pos"), "frame_at": audio_data[1]}
            return None

        self.latest.clear()
        self.sample()
        self.latest.clear()
        return wait_for(matched, lambda: f"DDP_{label}_ORACLE: {list(self.recent)}; {self.adapter.status}", seconds)


class VirtualPhones:
    """Controlled transport activity, with the production PA routing owner."""

    def __init__(self, linux):
        self.linux = linux
        self.active = []

    async def start(self, callback):
        pass

    async def close(self):
        await self.linux.close_speaker_route()

    async def snapshot(self):
        return {**await self.linux.snapshot(), "available": True, "devices": [
            {"id": phone, "connected": True, "transport_state": "active" if phone in self.active else "idle",
             "source_available": True} for phone in ("A", "B")
        ]}

    def __getattr__(self, name):
        return getattr(self.linux, name)


def capture_pid(sender):
    # The subprocess tree is owned by this integration probe; unrelated
    # parec processes (including the independent oracle) are never signalled.
    children = set()
    for task in Path(f"/proc/{sender.pid}/task").iterdir():
        try:
            children.update(map(int, (task / "children").read_text().split()))
        except FileNotFoundError:
            continue
    for child in children:
        try:
            if Path(f"/proc/{child}/comm").read_text().strip() == "parec":
                return child
        except FileNotFoundError:
            continue
    return None


def print_sample(event, frame, *, pcm=None, elapsed=None, **facts):
    print("AV_SAMPLE", json.dumps({"event": event, **frame, **facts, "pcm": pcm,
          "elapsed_ms": round(elapsed * 1000, 1) if elapsed is not None else None}), flush=True)


def measure_markers(frames, program_target, adapter):
    pcm = TIMING == "pcm"
    invoke_play("embedded" if pcm else "external", (MARKER - 8) * 1000)
    frames.require("low" if pcm else "high", "high", "BEFORE_FIRST_MARKER")
    target = wait_for(program_target, "TIMING_ORACLE: program route unavailable")
    recorder = subprocess.Popen(
        ["/usr/bin/parec", "--raw", f"--device={target['device']}", f"--monitor-stream={target['monitor_stream']}",
         "--format=s16le", "--rate=48000", "--channels=2", "--latency-msec=50"],
        stdout=subprocess.PIPE,
    )
    assert recorder.stdout is not None
    os.set_blocking(recorder.stdout.fileno(), False)
    recent_audio = b""
    observed_markers = []
    try:
        with runtime_client(frames.endpoint) as player:
            started = time.monotonic()
            for mark, video, high_pcm in ((MARKER, "low", pcm), (LAST_MARKER, "high", not pcm)):
                expected = "high" if high_pcm else "low"
                arrival = {}
                frequency = HIGH if high_pcm else LOW
                other_frequency = LOW if high_pcm else HIGH
                while len(arrival) < 4 and time.monotonic() - started < DURATION:
                    position = player.get_property("time-pos")
                    now = time.monotonic()
                    if position >= mark:
                        arrival.setdefault("mpv", now)
                    frames.sample()
                    if position >= mark - 0.15:
                        for name, color in (("audio_ddp", expected), ("video_ddp", video)):
                            if (data := frames.latest.get(name)) and audio_color(data[0], color):
                                arrival.setdefault(name, data[1])
                    try:
                        recent_audio += os.read(recorder.stdout.fileno(), 65536)
                    except BlockingIOError:
                        pass
                    recent_audio = recent_audio[-9600:]
                    if position >= mark - 0.15 and len(recent_audio) == 9600:
                        wave_data = np.frombuffer(recent_audio, dtype="<i2")[::2]
                        spectrum = np.abs(np.fft.rfft(wave_data * np.hanning(len(wave_data))))
                        if spectrum[round(frequency / 20)] > max(50_000, 4 * spectrum[round(other_frequency / 20)]):
                            arrival.setdefault("directed_pcm", now)
                    time.sleep(.01)
                assert len(arrival) == 4, ("TIMING_ORACLE", mark, arrival, list(frames.recent), adapter.status)
                offsets = {name: round((tick - arrival["mpv"]) * 1000, 1) for name, tick in arrival.items()}
                observed_markers.append(offsets)
                print("AV_TIMING", json.dumps({"source": TIMING, "marker_s": mark,
                       "offset_from_observed_mpv_ms": offsets}), flush=True)
            print("AV_TIMING_CHANGE", json.dumps({name: round(observed_markers[1][name] - offset, 1)
                  for name, offset in observed_markers[0].items()}), flush=True)
    finally:
        recorder.terminate()
        recorder.wait(timeout=4)


async def exercise(root, endpoint, adapter, sockets, shows):
    router = PulseAudioRouter(runner=pactl_with_installed_bt_policy)
    linux = LinuxBluezBackend(bus=object(), router=router, sink="rt5616",
                              program_pid=host.program_mpv_pid, require_program_pid=True)

    async def noop():
        pass

    linux._started = True
    linux._read_objects = noop
    linux._ensure_pairing_guard = noop
    phones = VirtualPhones(linux)
    system = AudioSystem(phones, gate_mpv=lambda value: asyncio.to_thread(host.gate_program, value),
                         notify=lambda: asyncio.to_thread(host._refresh_lighting_audio))
    host._audio_system = system

    def program_facts():
        return asyncio.run(linux.program_audio_facts(converge=False))

    def observe():
        host.observe_media(probe_program_audio=program_facts)

    def program_target():
        observe()
        if host.get_audio()["mpv_applied"]:
            return program_facts().get("program_pcm")
        return None

    frames = Receiver(sockets, observe, adapter, endpoint)
    await system.start()
    feeds = []
    try:
        if TIMING in {"pcm", "file"}:
            finished = asyncio.Event()

            async def observe_during_playback():
                while not finished.is_set():
                    await asyncio.to_thread(observe)
                    try:
                        await asyncio.wait_for(finished.wait(), config.STATE_PUBLISH_INTERVAL_SECONDS)
                    except asyncio.TimeoutError:
                        pass

            observer = asyncio.create_task(observe_during_playback())
            try:
                await asyncio.to_thread(measure_markers, frames, program_target, adapter)
            finally:
                finished.set()
                await observer
            return

        def observe_initial_sources():
            start = time.monotonic()
            invoke_play("external", 500)
            tracks = inspect(endpoint, "track-list")
            assert any(t.get("selected") and t.get("external-filename") == shows["external"]["audio_path"]
                       for t in tracks), ("TRACK_ORACLE", tracks)
            selected = wait_for(program_target, "external program route unavailable")
            pcm = assert_frequency(selected, HIGH)
            frame = frames.require("high", "high", "EXTERNAL")
            assert adapter.status["audio"]["effective"] == "file", adapter.status
            if HEADLESS:
                assert config.wayland_session_environment() is None
                state = host.get_state()
                assert state["video_available"], state
                display_status = host.get_status()["display"]
                assert not display_status["mpv_vo"], display_status
                assert inspect(endpoint, "current-vo") == "null"
            print_sample("external", frame, pcm=pcm, elapsed=time.monotonic() - start)
            pid = host.program_mpv_pid()
            sender = adapter.sender
            assert host.audio_set(0, True, 0)[1] is None
            assert_frequency(wait_for(program_target, "external muted route"), 0)
            frames.require("high", "high", "USER_MUTED_FILE")
            assert host.audio_set(0, False, 0)[1] is None
            assert_frequency(wait_for(program_target, "external zero volume route"), 0)
            frames.require("high", "high", "ZERO_VOLUME_FILE")
            assert host.audio_set(.42, False, 0)[1] is None

            # mpv changes track while the original sidecar remains readable.
            embedded_id = next(t["id"] for t in tracks if t["type"] == "audio" and not t.get("external"))
            start = time.monotonic()
            host.MpvClient(endpoint)._command(["set_property", "aid", embedded_id])
            assert inspect(endpoint, "aid") == embedded_id
            frame = frames.require("low", "high", "CURRENT_TRACK")
            selected = wait_for(program_target, "embedded route unavailable")
            print_sample("external_to_embedded", frame, pcm=assert_frequency(selected, LOW),
                         elapsed=frame["frame_at"] - start)
            assert host.program_mpv_pid() == pid and adapter.sender is sender

            start = time.monotonic()
            assert host.playback_seek(AFTER_MARKER_MS)[1] is None
            frame = frames.require("high", "low", "POST_SEEK")
            print_sample("seek", frame, pcm=assert_frequency(wait_for(program_target, "post seek route"), HIGH),
                         elapsed=frame["frame_at"] - start)
            assert host.playback_pause()[1] is None
            paused = inspect(endpoint, "time-pos")
            time.sleep(.25)
            assert inspect(endpoint, "time-pos") == paused
            assert host.playback_resume()[1] is None
            frames.require("high", "low", "RESUME")
            if HEADLESS:
                assert MARKER < frame["media_s"] < SILENCE_START, frame
                invoke_play("embedded", (MARKER - 8) * 1000)
                before = frames.require("low", "high", "HEADLESS_BEFORE_MARKER")
                assert before["media_s"] < MARKER, before
                after = frames.require("high", "low", "HEADLESS_AFTER_MARKER", seconds=10)
                assert MARKER - .15 <= after["media_s"] < SILENCE_START, after
                print_sample("headless_natural_marker", after, before=before,
                             pcm=assert_frequency(wait_for(program_target, "marker route"), HIGH))
            invoke_play("fallback", 500)
            assert all(not t.get("external") for t in inspect(endpoint, "track-list") if t.get("selected"))
            frames.require("low", "high", "FAILED_EXTERNAL")
            assert_frequency(wait_for(program_target, "fallback route"), LOW)
            original_add = host.MpvClient.add_audio_track

            def remove_before_player_load(player, path):
                Path(path).unlink()
                original_add(player, path)

            with patch.object(host.MpvClient, "add_audio_track", remove_before_player_load):
                invoke_play("disappearing", 500)
            assert all(not t.get("external") for t in inspect(endpoint, "track-list") if t.get("selected"))
            frames.require("low", "high", "LATE_EXTERNAL_FAILURE")
            invoke_play("silent", AFTER_MARKER_MS)
            assert all(t["type"] != "audio" for t in inspect(endpoint, "track-list"))
            frames.require("none", "low", "SILENT_VIDEO")
            invoke_play("audio-only", AFTER_MARKER_MS)
            frames.require("high", "none", "AUDIO_ONLY")
            assert_frequency(wait_for(program_target, "audio-only route"), HIGH)
            invoke_play("shifted", AFTER_MARKER_MS)
            assert any(t.get("selected") and t.get("external") for t in inspect(endpoint, "track-list"))
            frame = frames.require("low", "low", "SHIFTED_EXTERNAL")
            print_sample("shifted_external", frame, pcm=assert_frequency(wait_for(program_target, "shifted route"), LOW))
            assert adapter.status["audio"]["effective"] == "program_pcm"
            invoke_play("short", AFTER_MARKER_MS)
            # 前一节目也输出蓝色，先确认短音轨已切换并结束，再采集新的 DDP。
            def sidecar_ended():
                observe()
                audio = adapter.status.get("audio", {})
                return audio.get("effective") == "file" and audio.get("silent")

            wait_for(sidecar_ended, lambda: f"SIDECAR_EOF: {adapter.status}")
            frames.require("low", "low", "SIDECAR_EOF")

        await asyncio.to_thread(observe_initial_sources)
        for phone, frequency in (("A", LOW), ("B", PHONE_B)):
            path = root / f"phone-{phone}.wav"
            tone(path, [(0, 32, frequency), (35, 60, frequency)], duration=60)
            name = f"bluez_source.STAGE04_{phone}"
            module = pactl("load-module", "module-null-sink", f"sink_name={name}", f"rate={MEDIA_RATE}")
            linux._sources[phone] = f"{name}.monitor"
            feeds.append((module, subprocess.Popen(["pacat", "--playback", f"--device={name}",
                                                    "--latency-msec=100", str(path)])))
        await asyncio.to_thread(invoke_play, "embedded", AFTER_MARKER_MS)
        before = inspect(endpoint, "time-pos")
        sender = adapter.sender
        phones.active[:] = ["A", "B"]
        await system._on_backend_event()
        for phone, frequency, color in (("A", LOW, "low"), ("B", PHONE_B, "middle")):
            start = time.monotonic()
            routed = await system.set_speaker(phone)
            assert routed["status"] == "routed", routed
            target = system.snapshot()["digital_target"]
            frame = await asyncio.to_thread(frames.require, color, "low", f"PHONE_{phone}", silent=False)
            pcm = await asyncio.to_thread(assert_frequency, target, frequency)
            print_sample(f"phone_{phone}", frame, pcm=pcm, elapsed=frame["frame_at"] - start)
            assert inspect(endpoint, "time-pos") > before and inspect(endpoint, "mute") is True
            assert adapter.sender is sender
        assert host.audio_set(.37, True, 0)[1] is None
        phones.active.clear()
        await system._on_backend_event()

        async def release():
            deadline = time.monotonic() + 5
            while system.snapshot()["speaker"]["status"] in {"routed", "switching"}:
                assert time.monotonic() < deadline, system.snapshot()["speaker"]
                await asyncio.sleep(.1)
        await release()
        await asyncio.to_thread(frames.require, "low", "low", "RELEASE_USER_MUTE", silent=True)
        assert inspect(endpoint, "mute") is True
        assert adapter.status["audio"]["silent"] is True, adapter.status
        assert host.audio_set(None, False, 0)[1] is None
        assert host.playback_seek((SILENCE_END + 1) * 1000)[1] is None
        frame = await asyncio.to_thread(frames.require, "high", "low", "RELEASE_PROGRAM")
        assert inspect(endpoint, "volume") == 37
        print_sample("released_phone", frame)

        def recorder_recovery():
            child = wait_for(lambda: capture_pid(adapter.sender), "managed capture child not found")
            start = time.monotonic()
            suppress = root / "disable-capture"
            suppress.touch()
            os.kill(child, signal.SIGTERM)
            frames.require("none", "low", "CAPTURE_LOSS")
            if FAULT != "capture":
                suppress.unlink()
            # Require a live replacement and its independently observable DDP.
            wait_for(lambda: (observe() is None and (new := capture_pid(adapter.sender)) and new != child),
                     "CAPTURE_RECOVERY_ORACLE: managed parec never recovered", seconds=6)
            frame = frames.require("high", "low", "CAPTURE_RECOVERY")
            print_sample("recorder_restart", frame, elapsed=frame["frame_at"] - start)

        await asyncio.to_thread(recorder_recovery)

        assert host.playback_seek((SILENCE_START + 1) * 1000)[1] is None
        frame = await asyncio.to_thread(frames.require, "low", "low", "NATURAL_SILENCE", silent=True)
        assert adapter.status["audio"]["effective"] == "program_pcm" and adapter.status["audio"]["silent"]
        assert inspect(endpoint, "mute") is False
        print_sample("natural_silence", frame,
                     pcm=await asyncio.to_thread(assert_frequency, await asyncio.to_thread(
                         wait_for, program_target, "natural silence program route"), 0))
        silent_blue = frame["fusion_ddp"][2]
        assert audio_color(frame["fusion_ddp"], "low"), ("FUSION_ORACLE: video without audio", frame)
        assert host.playback_seek((SILENCE_END + 1) * 1000)[1] is None

        def amplified_blue():
            current = frames.require("high", "low", "FUSION_TONE")
            rgb = current["fusion_ddp"]
            return current if audio_color(rgb, "low") and rgb[2] > silent_blue else None

        frame = await asyncio.to_thread(wait_for, amplified_blue, "FUSION_ORACLE: tone did not amplify blue video")
        print_sample("fusion_audio_amplifies_blue_video", frame, silent_blue=silent_blue)
    finally:
        await system.close()
        for module, feed in feeds:
            if feed.poll() is None:
                feed.terminate()
                feed.wait(timeout=5)
            pactl("unload-module", module)
        host._audio_system = None


def main():
    with tempfile.TemporaryDirectory(prefix="light-belt-av-") as directory, ExitStack() as stack:
        root = Path(directory)
        endpoint = str(root / "mpv.sock")
        sockets, destinations = {}, {}
        template = yaml.safe_load(config.WLED_TEMPLATE_PROFILE.read_text(encoding="utf-8"))
        routes = {route["strip_id"]: route["node_id"] for route in template["layout"]["digital_outputs"]}
        observation_nodes = {name: routes[strip] for name, strip in OBSERVATION_STRIPS.items()}
        port = 0
        for name, node in observation_nodes.items():
            udp = stack.enter_context(socket.socket(socket.AF_INET, socket.SOCK_DGRAM))
            udp.bind((f"127.0.0.{node}", port))
            address, port = udp.getsockname()
            udp.setblocking(False)
            sockets[name], destinations[node] = udp, address
        profile = local_profile(root, port, {} if FAULT == "output" else destinations)
        layout = yaml.safe_load(profile.read_text(encoding="utf-8"))["layout"]
        pixels = {strip["id"]: strip["pixel_count"] for strip in layout["strips"]}
        channels = {output["node_id"]: pixels[output["strip_id"]] * 3
                    for output in layout["digital_outputs"]}
        sockets = {name: (udp, channels[observation_nodes[name]]) for name, udp in sockets.items()}
        shows = fixtures(root)
        adapter = ManagedAdapter(str(profile), endpoint)
        host._preferences = ControlPreferences(root)
        host._real_adapter = adapter
        host.MANAGED_PULSE_AUDIO = True
        host.ENGINE_ADAPTER = "real"
        host.VIDEO_DETECT_ENABLED = True
        host.ENGINE_PROFILE_PATH = str(profile)
        _, _, host._devices = host._load_layout_vocab()
        host._shows = list(shows.values())
        shim = root / "parec"
        shim.write_text(f'#!/bin/sh\n[ ! -e "{root}/disable-capture" ] || exit 1\nexec /usr/bin/parec "$@"\n')
        shim.chmod(0o700)
        choose = host._lighting_audio_target
        last_file = None

        def wrong_source(spec):
            nonlocal last_file
            target = choose(spec)
            if target.get("kind") == "file" and target["path"].endswith("external.wav"):
                if FAULT == "source":
                    return dict(target, path=str(root / "embedded.wav"))
                last_file = target
            if FAULT == "stale" and target.get("kind") == "program_pcm" and last_file:
                return last_file
            return target

        display_environment = {"MPV_GPU_CONTEXT": "wayland"}
        display = compositor(root, 800, 600)
        if HEADLESS:
            runtime = root / "no-display"
            runtime.mkdir(mode=0o700)
            display_environment |= {"XDG_RUNTIME_DIR": str(runtime), "WAYLAND_DISPLAY": ""}
            display = nullcontext()

        with patch.object(config, "MPV_SOCKET_PATH", endpoint), \
                patch.object(host, "_lighting_audio_target", wrong_source if FAULT in {"source", "stale"} else choose), \
                patch.dict(os.environ, {"PATH": f"{root}:{os.environ['PATH']}", **display_environment}), display:
            try:
                asyncio.run(exercise(root, endpoint, adapter, sockets, shows))
            finally:
                host.shutdown()
    print("AV_SOURCE_AND_DDP_PASS; NOT HARDWARE VERIFIED", f"headless={HEADLESS}")


if __name__ == "__main__":
    main()
