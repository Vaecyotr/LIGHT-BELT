"""Fault-inject the card boundary while observing real PA endpoints and PCM."""

import asyncio
import json
import subprocess
from types import SimpleNamespace

from host_services import bluez_backend
from host_services.audio_routing import PulseAudioRouter

from probe import pactl, read_pcm, wait_for, write_tone


def exercise_profile():
    sink = "alsa_output.platform-rt5616-recovery"
    card = "alsa_card.platform-rt5616-recovery"
    capture_module = pactl("load-module", "module-null-sink", "sink_name=profile_capture")
    active = "duplex"
    attempts = 0
    published = None
    clock = 0
    allow_publish = False

    async def run_pactl(*args):
        nonlocal active, attempts, published
        if args == ("--format=json", "list", "cards"):
            return json.dumps([{
                "name": card, "index": 42, "owner_module": capture_module,
                "active_profile": active, "profiles": {
                    "duplex": {"available": True, "sinks": 1, "sources": 1},
                    "off": {"available": True, "sinks": 0, "sources": 0},
                },
            }])
        if args[:2] == ("set-card-profile", card):
            active = args[2]
            if active == "duplex":
                attempts += 1
                if allow_publish:
                    published = pactl("load-module", "module-null-sink", f"sink_name={sink}")
            return ""
        return await asyncio.to_thread(pactl, *args)

    router = PulseAudioRouter(runner=run_pactl)
    backend = bluez_backend.LinuxBluezBackend(bus=object(), router=router)

    def observe():
        return asyncio.run(backend._audio_output_observation())

    original_time = bluez_backend.time
    bluez_backend.time = SimpleNamespace(monotonic=lambda: clock)
    try:
        pactl("set-default-sink", "decoy")
        assert not observe()["available"] and attempts == 0
        with subprocess.Popen(["parec", "--raw", "--device=profile_capture.monitor", "/dev/null"]) as capture:
            try:
                wait_for(lambda: pactl("list", "short", "source-outputs"), "capture did not attach")
                clock = 3
                observed = observe()
                assert not observed["available"] and "capture" in observed["reason"], observed
                assert attempts == 0 and capture.poll() is None
            finally:
                capture.terminate()
                capture.wait(timeout=5)
        wait_for(lambda: not pactl("list", "short", "source-outputs"), "capture did not detach")
        for expected in range(1, 4):
            assert not observe()["available"] and attempts == expected
            clock += 3
        for _ in range(10):
            assert not observe()["available"] and attempts == 3
            clock += 1
        clock += 60
        assert not observe()["available"] and attempts == 4
        allow_publish = True
        clock += 60
        observe()
        observation = observe()
        assert observation["available"] and observation["sink"] == sink, observation
        assert pactl("get-default-sink") == sink and attempts == 5
        clock += 60
        assert observe()["available"] and attempts == 5
        write_tone("/tmp/profile-tone.wav")
        with subprocess.Popen(["paplay", f"--device={sink}", "/tmp/profile-tone.wav"]) as player:
            try:
                rms = read_pcm(observation["monitor_source"])
                assert rms > 50, rms
            finally:
                player.terminate()
                player.wait(timeout=5)
        print(f"RT5616_PROFILE_BOUNDARY_CAPTURE_DEFERRED_RETRY_PCM_OK rms={rms:.2f}")
    finally:
        bluez_backend.time = original_time
        if published is not None:
            pactl("unload-module", published)
        pactl("unload-module", capture_module)


if __name__ == "__main__":
    exercise_profile()
