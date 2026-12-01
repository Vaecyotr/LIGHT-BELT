"""Round-two production Host tests for selected audio and decoder lifetime."""

from contextlib import closing
import os
from pathlib import Path
import shutil
import signal
import socket
import subprocess
import time

import yaml

from probe_av import (
    ASSET_DIR, ROOT, ddp_frames, drain_ddp, ipc, make_media, make_show, node_rgb,
    pair, play, prepare_profile, pulse_items, record_pcm, request, require, start_host,
    stop_host, wait_for,
)


def process_children(pid):
    children = set()
    for task in Path(f"/proc/{pid}/task").iterdir():
        try:
            children.update((task / "children").read_text().split())
        except FileNotFoundError:
            continue
    return children


def decoder_for(host):
    renderers = [pid for pid in process_children(host.pid) if b"light_engine" in cmdline(pid)]
    require(len(renderers) == 1, f"expected one renderer, found {renderers}")
    renderer = renderers[0]
    decoders = [pid for pid in process_children(renderer) if b"ffmpeg" in cmdline(pid)]
    require(len(decoders) == 1, f"expected one active decoder, found {decoders}")
    return renderer, decoders[0]


def cmdline(pid):
    try:
        return Path(f"/proc/{pid}/cmdline").read_bytes()
    except FileNotFoundError:
        return b""


def prepare_inputs():
    media = make_media()
    external = ASSET_DIR / "probe-external"
    (external / "silent.mp4").unlink()
    shutil.copyfile(media["embedded"], external / "embedded.mp4")

    long = ASSET_DIR / "probe-long"
    make_show(long)
    subprocess.run([
        "ffmpeg", "-y", "-nostdin", "-v", "error", "-stream_loop", "-1",
        "-i", str(media["embedded"]), "-f", "lavfi", "-i", "sine=f=440:r=8000:d=1800",
        "-t", "1800", "-map", "0:v", "-map", "1:a", "-c:v", "copy", "-c:a", "aac",
        str(long / "program.mp4"),
    ], check=True)
    show = long / "show.yaml"
    specification = yaml.safe_load(show.read_text())
    specification["show"]["duration"] = 1800.0
    for cue in specification["show"]["cues"]:
        cue["end"] = 1800.0
    show.write_text(yaml.safe_dump(specification, sort_keys=False))

    short = ASSET_DIR / "probe-short-audio"
    make_show(short)
    subprocess.run([
        "ffmpeg", "-y", "-nostdin", "-v", "error", "-i", str(media["silent"]),
        "-f", "lavfi", "-i", "sine=f=650:d=0.75", "-map", "0:v", "-map", "1:a",
        "-c:v", "copy", "-c:a", "aac", str(short / "short.mkv"),
    ], check=True)
    return media


def install_decoder_control() -> Path:
    directory = ROOT / "tmp" / "test-decoder"
    directory.mkdir()
    control = directory / "mode"
    wrapper = directory / "ffmpeg"
    wrapper.write_text("""#!/usr/bin/env python3
import os
from pathlib import Path
import sys
args = sys.argv[1:]
control = Path(__file__).with_name("mode")
mode = control.read_text().strip() if control.exists() else ""
if args[-2:] == ["f32le", "pipe:1"]:
    if mode == "wrong-track":
        args[args.index("-map") + 1] = "0:1"
    elif mode == "fail":
        print("controlled decoder failure", file=sys.stderr)
        sys.exit(7)
os.execv("/usr/bin/ffmpeg", ["ffmpeg", *args])
""")
    wrapper.chmod(0o755)
    os.environ["PATH"] = f"{directory}:{os.environ['PATH']}"
    return control


def seek(token, seconds):
    request("POST", "/api/v1/playback/seek", token, {"position_ms": round(seconds * 1000)})
    position = float(ipc(["get_property", "time-pos"]))
    require(abs(position - seconds) < 0.4, f"seek {seconds}s landed at {position}s")
    return position


def frame_green(receivers):
    drain_ddp(receivers)
    return node_rgb(ddp_frames(receivers, seconds=0.30), 6)[1]


def selected_track():
    return next(track for track in ipc(["get_property", "track-list"])
                if track["type"] == "audio" and track.get("selected"))


def programme_pcm():
    streams = [item for item in pulse_items("sink-inputs")
               if item["properties"].get("application.name") == "LIGHT-BELT-LocalMedia"]
    require(len(streams) == 1, f"expected one live programme stream, saw {len(streams)}")
    return record_pcm("rt5616", monitor_stream=streams[0]["index"])


def stop(token):
    request("POST", "/api/v1/playback/stop", token)
    wait_for(lambda: ipc(["get_property", "idle-active"]) is True, "mpv did not stop")


def pulse_restart(host, token, receivers):
    play(token, "probe-long", 60_300)
    require(ipc(["get_property", "current-ao"]) == "pulse", "PulseAudio was not initially active")
    renderer, decoder = decoder_for(host)
    old_pa = int(os.environ["LIGHT_BELT_PROBE_PA_PID"])
    os.kill(old_pa, signal.SIGTERM)
    wait_for(lambda: ipc(["get_property", "current-ao"]) == "null",
             "mpv did not preserve audio decoding when PulseAudio stopped")
    before = float(ipc(["get_property", "time-pos"]))
    green = frame_green(receivers)
    require(float(ipc(["get_property", "time-pos"])) > before and green > 40,
            "video clock or selected soundtrack analysis stopped during PulseAudio outage")
    require(selected_track()["ff-index"] == 1, "PulseAudio outage changed selected track")
    pulse_socket = os.environ["PULSE_SERVER"].removeprefix("unix:")
    with (ROOT / "tmp" / "probe-pulse-restart.log").open("wb") as log:
        server = subprocess.Popen([
            "pulseaudio", "--system", "--daemonize=no", "--exit-idle-time=-1", "-n",
            f"--load=module-native-protocol-unix socket={pulse_socket} auth-anonymous=1",
        ], stdout=log, stderr=log)
    try:
        wait_for(lambda: subprocess.run(["pactl", "info"], capture_output=True).returncode == 0,
                 "replacement PulseAudio did not become ready")
        subprocess.run(["pactl", "load-module", "module-null-sink", "sink_name=rt5616"], check=True)
        wait_for(lambda: ipc(["get_property", "current-ao"]) == "pulse",
                 "mpv did not recover the output in the active programme")
        wait_for(lambda: any(not item["corked"] for item in pulse_items("sink-inputs")),
                 "PulseAudio stream did not resume")
        # Exclude the new sink's startup buffer from the frequency sample.
        recovered_at = float(ipc(["get_property", "time-pos"]))
        wait_for(lambda: float(ipc(["get_property", "time-pos"])) >= recovered_at + 0.5,
                 "media time did not advance after audio output recovery")
        rms, hz = programme_pcm()
        require(rms > 20 and abs(hz - 440) < 60, f"recovered PCM {rms}, {hz}")
        require(decoder_for(host) == (renderer, decoder), "audio recovery restarted the light engine")
        stop(token)
        print(f"PULSE_RESTART in-place clock+DDP green={green}, recovered PCM RMS={rms:.1f} {hz:.1f}Hz")
    finally:
        server.terminate()
        server.wait(timeout=5)


def run_checks(host, token, receivers, control, media):
    # At 2.6 s the selected 440-Hz track is intentionally silent, while
    # 880 Hz on index 1 is still loud. DDP checks both independently.
    play(token, "probe-embedded", 2600)
    require(selected_track()["ff-index"] == 2, "mpv did not use the requested default")
    quiet = frame_green(receivers)
    require(quiet < 25, f"selected track should be quiet, DDP green={quiet}")
    stop(token)

    control.write_text("wrong-track")
    play(token, "probe-embedded", 2600)
    require(selected_track()["ff-index"] == 2, "negative control changed playback selection")
    wrong = frame_green(receivers)
    require(wrong > quiet + 35, f"DDP failed to distinguish wrong analysis audio: {quiet}, {wrong}")
    seek(token, 0.3)
    rms, hz = programme_pcm()
    require(rms > 20 and abs(hz - 440) < 50, f"negative control altered playback PCM {rms}, {hz}")
    print(f"ANALYSIS_ONLY_NEGATIVE selected=2 PCM={hz:.1f}Hz quiet-green={quiet} wrong-green={wrong}")
    stop(token)
    control.unlink()

    play(token, "probe-embedded", 2600)
    ipc(["set_property", "aid", 1])
    seek(token, 2.60)
    rms, hz = programme_pcm()
    require(rms > 20 and abs(hz - 880) < 50, f"wrong player track did not reach PCM: {rms}, {hz}")
    require(frame_green(receivers) < 25, "unsupported direct IPC changed the bound analysis input")
    stop(token)
    play(token, "probe-embedded", 300)
    require(selected_track()["ff-index"] == 2, "next play inherited unsupported direct IPC selection")
    print("PLAYBACK_ONLY_NEGATIVE audible=880Hz renderer remained bound; replay restores default")

    play(token, "probe-external", 300)
    require(selected_track()["external"] is True, "explicit sidecar did not outrank embedded sound")
    rms, hz = programme_pcm()
    require(rms > 20 and abs(hz - 660) < 60, f"sidecar PCM {rms}, {hz}")
    play(token, "probe-silent")
    require(not [t for t in ipc(["get_property", "track-list"]) if t["type"] == "audio"],
            "audio persisted across transition to silent video")
    play(token, "probe-short-audio", 2200)
    require(frame_green(receivers) < 25, "short audio should be exhausted while video continues")
    stop(token)
    print("SOURCE_TRANSITIONS embedded -> external over embedded -> no audio -> exhausted short track")

    started = time.monotonic()
    play(token, "probe-long", 600400)
    opening = time.monotonic() - started
    renderer, decoder = decoder_for(host)
    samples = []
    for target in (1500.4, 60.3, 900.5, 30.5):
        started = time.monotonic()
        seek(token, target)
        samples.append(time.monotonic() - started)
        require(not cmdline(renderer) and not cmdline(decoder), "previous process survived seek")
        renderer, decoder = decoder_for(host)
        require(os.readlink(f"/proc/{decoder}/fd/1").startswith("pipe:"), "PCM is not streamed")
    request("POST", "/api/v1/audio/set", token, {"muted": True})
    request("POST", "/api/v1/playback/pause", token)
    seek(token, 32.3)
    require(ipc(["get_property", "pause"]) is True, "paused seek resumed playback")
    require(ipc(["get_property", "mute"]) is True, "paused seek lost user mute")
    request("POST", "/api/v1/playback/resume", token)
    request("POST", "/api/v1/audio/set", token, {"muted": False})
    seek(token, 60.3)
    rms, hz = programme_pcm()
    require(rms > 20 and abs(hz - 440) < 60, f"mute/recovery PCM {rms}, {hz}")
    renderer, decoder = decoder_for(host)
    stop(token)
    require(not cmdline(renderer) and not cmdline(decoder), "renderer/decoder survived stop")
    print(f"LONG_PLAYBACK seconds=1800 open={opening:.3f}s seeks={[round(t, 3) for t in samples]}")

    control.write_text("fail")
    try:
        play(token, "probe-embedded")
    except AssertionError as exc:
        require("ENGINE_UNAVAILABLE" in str(exc), f"wrong failure from decoder: {exc}")
    else:
        raise AssertionError("controlled decoder failure was reported as playback success")
    stop(token)
    control.unlink()
    play(token, "probe-external", 300)
    stop(token)
    print("PREPARE_FAILURE decoder error reported, stop and unrelated programme recovered")

    play(token, "probe-embedded", 300)
    active = ASSET_DIR / "probe-embedded" / "embedded.mp4"
    substitute = active.with_name("replacement.mp4")
    shutil.copyfile(media["embedded"], substitute)
    substitute.replace(active)
    try:
        seek(token, 0.5)
    except AssertionError as exc:
        require("ENGINE_UNAVAILABLE" in str(exc), f"wrong result for replaced path: {exc}")
    else:
        raise AssertionError("rebuild accepted different file under the active path")
    stop(token)
    play(token, "probe-embedded", 300)
    require(selected_track()["ff-index"] == 2, "new playback did not accept replacement")
    stop(token)
    print("ACTIVE_PATH_REPLACEMENT rebuild rejected; new playback accepted current file")
    pulse_restart(host, token, receivers)


def main():
    started = time.monotonic()
    prepare_profile()
    media = prepare_inputs()
    control = install_decoder_control()
    with closing(socket.socket(socket.AF_INET, socket.SOCK_DGRAM)) as receiver:
        receiver.bind(("127.0.0.16", 4048))
        receiver.settimeout(0.001)
        receivers = [(6, receiver)]
        host = start_host()
        try:
            run_checks(host, pair(), receivers, control, media)
        finally:
            stop_host(host)
    print(f"RESULT ROUND2: PASS ({time.monotonic() - started:.2f}s)")


if __name__ == "__main__":
    main()
