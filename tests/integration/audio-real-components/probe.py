"""Exercise the Host program observer with real mpv and native PulseAudio."""

import array
import asyncio
import math
import os
import struct
import subprocess
import time
import wave
from pathlib import Path

from host_services import engine_adapter as host
from host_services.audio_routing import PulseAudioRouter
from host_services.bluez_backend import LinuxBluezBackend
from host_services.bluetooth import AudioPolicyConflict
from host_services.control_preferences import ControlPreferences


def pactl(*args):
    return subprocess.check_output(["pactl", *args], text=True, timeout=5).strip()


def wait_for(predicate, message, seconds=12):
    deadline = time.monotonic() + seconds
    while time.monotonic() < deadline:
        result = predicate()
        if result:
            return result
        time.sleep(0.1)
    raise AssertionError(message() if callable(message) else message)


def read_pcm(monitor, *, index=None):
    stream = [f"--monitor-stream={index}"] if index is not None else []
    result = subprocess.run(
        ["timeout", "--signal=INT", "3", "parec", "--raw", f"--device={monitor}", *stream,
         "--format=s16le", "--rate=48000", "--channels=2", "--latency-msec=100"],
        capture_output=True, timeout=5,
    )
    assert result.returncode in (0, 124), result.stderr.decode(errors="replace")
    samples = array.array("h", result.stdout)
    assert len(samples) >= 4800, (monitor, index, len(samples))
    return math.sqrt(sum(sample * sample for sample in samples) / len(samples))


def write_tone(path):
    with wave.open(path, "wb") as audio:
        audio.setparams((2, 2, 48000, 0, "NONE", "not compressed"))
        audio.writeframes(b"".join(
            struct.pack("<h", round(9000 * math.sin(2 * math.pi * 440 * tick / 48000))) * 2
            for tick in range(48000 * 20)
        ))


def exercise():
    write_tone("/tmp/known-tone.wav")
    with open("/tmp/mpv.log", "w", encoding="utf-8") as log:
        player = subprocess.Popen([
            "mpv", "--no-config", "--no-video", "--audio-client-name=LIGHT-BELT-LocalMedia",
            "--audio-device=null/", "--audio-fallback-to-null=yes", "--pulse-allow-suspended=yes",
            "--input-ipc-server=/tmp/mpv.sock", "--mute=yes", "--loop-file=inf",
            "/tmp/known-tone.wav",
        ], stdout=log, stderr=log)
        try:
            exercise_program(player)
        except Exception:
            print(Path("/tmp/mpv.log").read_text(encoding="utf-8"))
            raise
        finally:
            player.terminate()
            player.wait(timeout=5)


def exercise_program(player):
    client = host.MpvClient("/tmp/mpv.sock")
    client.peer_pid = player.pid
    host.MANAGED_PULSE_AUDIO = True
    host._mpv, host._mpv_proc = client, player
    host._preferences = ControlPreferences(Path("/tmp/preferences"))
    host._state["playback_state"] = "playing"
    host._route_gate = False
    router = PulseAudioRouter()
    backend = LinuxBluezBackend(
        bus=object(), router=router, sink="rt5616", program_pid=host.program_mpv_pid, require_program_pid=True,
    )

    def probe():
        return asyncio.run(backend.program_audio_facts(converge=False))

    def property_value(name):
        return client._send(["get_property", name]).get("data")

    wait_for(lambda: Path("/tmp/mpv.sock").is_socket(), "mpv IPC did not start")
    assert property_value("audio-device") == "null/"
    assert property_value("mute") is True
    assert pactl("get-default-sink") == "decoy"

    def applied():
        host.observe_media(probe_program_audio=probe)
        return host._program_audio_observation.get("pulse_stream") if host.get_audio()["mpv_applied"] else None

    def require_applied():
        return wait_for(applied, lambda: repr(host._program_audio_observation))

    for volume in (0.29, 0.57, 0.333, 0.501, 0.7251, 0, 1, 0.57):
        reply, error = host.audio_set(volume, False, 0)
        assert error is None and reply["preferences_saved"] and reply["application_status"] == "pending", reply
        stream = require_applied()
        assert math.isclose(property_value("volume"), volume * 100, abs_tol=1e-5)
        assert stream["pid"] == player.pid and property_value("ao-volume") == 100
    print("MPV_VOLUME_READBACK=29,57,33.3,50.1,72.51,0,100,57")
    facts = probe()
    target = facts["program_pcm"]
    assert target["pa_sink"] == "rt5616" and target["pa_sink_index"] == stream["sink_index"], facts
    live_rms = read_pcm(target["device"], index=target["monitor_stream"])
    silence = subprocess.Popen([
        "pacat", "--playback", "--raw", "--device=decoy", "--format=s16le", "--rate=48000",
        "--channels=2", "--latency-msec=100", "/dev/zero",
    ])
    try:
        decoy_rms = read_pcm("decoy.monitor")
    finally:
        silence.terminate()
        silence.wait(timeout=5)
    assert live_rms > 50 and decoy_rms <= 1, (live_rms, decoy_rms)

    host.gate_program(True)
    assert property_value("mute") is True and property_value("ao-mute") is True
    muted_rms = read_pcm(target["device"], index=target["monitor_stream"])
    assert muted_rms <= 1, muted_rms
    host.gate_program(False)
    assert property_value("mute") is True
    require_applied()
    released_rms = read_pcm(target["device"], index=target["monitor_stream"])
    assert released_rms > 50, released_rms
    print(f"PCM_RMS target={live_rms:.2f} decoy={decoy_rms:.2f} gated={muted_rms:.2f} released={released_rms:.2f}")

    client._command(["ao-reload"])
    replacement = wait_for(
        lambda: (row if (row := applied()) and row["index"] != stream["index"] else None),
        lambda: repr(host._program_audio_observation),
    )
    assert read_pcm("rt5616.monitor", index=replacement["index"]) > 50
    backend.sink = "decoy"
    switched = require_applied()
    assert switched["sink_index"] != replacement["sink_index"]
    assert read_pcm("decoy.monitor", index=switched["index"]) > 50

    backend.sink = "rt5616"
    before_loss = require_applied()
    pactl("unload-module", os.environ["LIGHT_BELT_TEST_SINK_MODULE"])

    def null_fallback():
        host.observe_media(probe_program_audio=probe)
        return property_value("audio-device") == "null/" and property_value("mute") is True

    wait_for(null_fallback, "removed sink did not fall back to muted null output")
    pactl("load-module", "module-null-sink", "sink_name=rt5616")
    restored = require_applied()
    assert restored["sink_index"] != before_loss["sink_index"]
    restored_rms = read_pcm("rt5616.monitor", index=restored["index"])
    assert restored_rms > 50, restored_rms
    print(f"RECOVERY_SINK_INPUTS initial={stream['index']} reload={replacement['index']} "
          f"switched={switched['index']} restored={restored['index']} restored_pcm={restored_rms:.2f}")

    phone_source = "bluez_source.TEST.a2dp_source"
    pactl("load-module", "module-null-source", f"source_name={phone_source}")
    asyncio.run(router.assert_no_phone_route())
    competing = pactl("load-module", "module-loopback", f"source={phone_source}", "sink=rt5616")
    try:
        asyncio.run(router.assert_no_phone_route())
    except AudioPolicyConflict:
        pass
    else:
        raise AssertionError("live capture-to-playback graph was not detected")
    pactl("unload-module", competing)
    asyncio.run(router.assert_no_phone_route())
    print("SOFTWARE_ROUTE_AND_TARGETED_PCM_PASS; NOT HARDWARE VERIFIED")


if __name__ == "__main__":
    exercise()
