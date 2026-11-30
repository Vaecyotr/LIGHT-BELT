"""Exercise the Host program observer with real mpv and native PulseAudio."""

import array
import asyncio
import json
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
from host_services.bluetooth import AudioSystem, BackendUnavailable
from host_services.control_preferences import ControlPreferences


def pactl(*args):
    return subprocess.check_output(["pactl", *args], text=True, timeout=5).strip()


async def pactl_with_installed_bt_policy(*args):
    response = await asyncio.to_thread(pactl, *args)
    if args == ("list", "short", "modules"):
        response += "\n987654\tmodule-bluetooth-policy\ta2dp_source=false\n"
    return response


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
            "mpv", "--no-config", "--no-video", "--audio-client-name=RenamedProgram",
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
    inputs = json.loads(pactl("--format=json", "list", "sink-inputs"))
    raw = next(row for row in inputs if row["index"] == stream["index"])
    assert raw["properties"]["application.name"] == "RenamedProgram", raw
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

    asyncio.run(exercise_subscription(backend, client, restored))

    phone_source = "bluez_source.TEST.monitor"
    phone_sink = pactl("load-module", "module-null-sink", "sink_name=bluez_source.TEST")
    unrelated_sink = pactl("load-module", "module-null-sink", "sink_name=unrelated")
    mic = pactl("load-module", "module-null-source", "source_name=probe_mic")
    system = AudioSystem(backend, gate_mpv=lambda value: asyncio.to_thread(host.gate_program, value))

    def reconcile():
        asyncio.run(system._restore_program_if_clear())
        return system._gate

    feed = subprocess.Popen(["paplay", "--device=bluez_source.TEST", "/tmp/known-tone.wav"])
    try:
        with subprocess.Popen(["parec", "--raw", f"--device={phone_source}", "/dev/null"]) as capture:
            try:
                wait_for(lambda: pactl("list", "short", "source-outputs"), "recording did not attach")
                playback = next(row for row in json.loads(pactl("--format=json", "list", "sink-inputs"))
                                if row["index"] == restored["index"])
                recording, = json.loads(pactl("--format=json", "list", "source-outputs"))
                print("N02_NATIVE_CLIENTS", [(row["owner_module"], row["client"]) for row in (playback, recording)])
                asyncio.run(backend.assert_no_phone_route())
                assert not reconcile()
            finally:
                capture.terminate()
                capture.wait(timeout=5)
        unrelated_route = pactl("load-module", "module-loopback", f"source={phone_source}", "sink=unrelated")
        try:
            real_runner = router._runner
            backend._sources["probe-phone"] = phone_source
            router._runner = pactl_with_installed_bt_policy
            try:
                asyncio.run(backend.preflight_speaker_route("probe-phone"))
            finally:
                router._runner = real_runner
                backend._sources.pop("probe-phone")
            assert not reconcile()
            assert read_pcm("unrelated.monitor") > 50
            assert read_pcm("rt5616.monitor", index=require_applied()["index"]) > 50
            bridge = pactl("load-module", "module-loopback", "source=unrelated.monitor", "sink=rt5616")
            try:
                assert reconcile(), "Bluetooth audio forwarded through a sink monitor must gate mpv"
            finally:
                pactl("unload-module", bridge)
            assert not reconcile()
            require_applied()

            def endpoint(kind):
                return next(row["index"] for row in json.loads(pactl("--format=json", "list", kind))
                            if row["owner_module"] == unrelated_route)

            playback = endpoint("sink-inputs")
            combined = pactl("load-module", "module-combine-sink", "sink_name=probe_combined", "slaves=rt5616,decoy")
            try:
                assert not reconcile()
                pactl("move-sink-input", str(playback), "probe_combined")
                assert reconcile(), "Bluetooth audio forwarded through a combine sink must gate mpv"
                pactl("move-sink-input", str(playback), "unrelated")
            finally:
                pactl("unload-module", combined)
            assert not reconcile()
            require_applied()
            pactl("move-sink-input", str(playback), "rt5616")
            assert reconcile()
            gated_rms = read_pcm("rt5616.monitor", index=restored["index"])
            mixed_rms = read_pcm("rt5616.monitor")
            assert gated_rms <= 1 and mixed_rms > 50, (gated_rms, mixed_rms)
            capture = endpoint("source-outputs")
            pactl("move-source-output", str(capture), "probe_mic")
            assert not reconcile()
            restored_rms = read_pcm("rt5616.monitor", index=require_applied()["index"])
            assert restored_rms > 50
            print(f"N02_RECORD_ONLY_UNRELATED_BRIDGED_MOVED_PCM_PASS gated={gated_rms:.2f} "
                  f"mixed={mixed_rms:.2f} resumed={restored_rms:.2f}")
        finally:
            pactl("unload-module", unrelated_route)
    finally:
        feed.terminate()
        feed.wait(timeout=5)
        pactl("unload-module", mic)
        pactl("unload-module", phone_sink)
        pactl("unload-module", unrelated_sink)
    asyncio.run(exercise_phone_switch(router))
    print("SOFTWARE_ROUTE_AND_TARGETED_PCM_PASS; NOT HARDWARE VERIFIED")


async def exercise_subscription(backend, client, stream):
    router = backend.router
    runner = router._runner
    events = []
    observe_event = router._observe_event

    def record(event):
        events.append(event)
        return observe_event(event)

    router._observe_event = record
    notifications = []
    unrelated = None
    await router.start_monitor(lambda: notifications.append(events[-1] if events else "observer invalidated"))
    try:
        deadline = time.monotonic() + 4
        while not events and time.monotonic() < deadline:
            await router._run("info")
            await asyncio.sleep(0.05)
        assert any(" on client " in event for event in events), events
        assert all(" on client " not in event for event in notifications), notifications

        unrelated = subprocess.Popen([
            "pacat", "--playback", "--raw", "--device=decoy", "--format=s16le", "--rate=48000",
            "--channels=2", "--latency-msec=100", "/dev/zero",
        ])
        deadline = time.monotonic() + 4
        while True:
            inputs = json.loads(await router._run("--format=json", "list", "sink-inputs"))
            row = next((row for row in inputs if row["properties"].get("application.process.id")
                        == str(unrelated.pid)), None)
            if row:
                break
            assert time.monotonic() < deadline, inputs
            await asyncio.sleep(0.02)
        other_index = row["index"]

        async def changing(*args):
            result = await runner(*args)
            if args == ("--format=json", "list", "sink-inputs"):
                start = len(events)
                await router._run("set-sink-input-volume", str(other_index), "47%")
                deadline = time.monotonic() + 3
                while not any(f"'change' on sink-input #{other_index}" in event for event in events[start:]):
                    assert time.monotonic() < deadline, events[start:]
                    await asyncio.sleep(0.01)
            return result

        router._runner = changing
        observed = await backend.program_audio_facts(converge=False)
        assert observed["program_stream"]["index"] == stream["index"], observed
        assert notifications
        router._runner = runner

        async def temporarily_unavailable(*args):
            if args == ("--format=json", "list", "sink-inputs"):
                raise BackendUnavailable("injected introspection failure")
            return await runner(*args)

        def observe():
            host.observe_media(probe_program_audio=lambda: asyncio.run(backend.program_audio_facts(converge=False)))

        await asyncio.to_thread(observe)
        router._runner = temporarily_unavailable
        await asyncio.to_thread(observe)
        assert client._command(["get_property", "mute"])["data"] is False
        assert host.get_audio()["mpv_applied"] is False
        router._runner = runner
        await asyncio.to_thread(observe)
        assert host.get_audio()["mpv_applied"] is True
        rms = await asyncio.to_thread(read_pcm, "rt5616.monitor", index=stream["index"])
        assert rms > 50, rms

        # A move during the release window is visible through native PA
        # even though the requested mpv audio-device property has not changed.
        host.gate_program(True)
        host.gate_program(False)

        def moved_while_observing():
            fresh = asyncio.run(backend.program_audio_facts(converge=False))
            if fresh["program_stream"]["sink_index"] == fresh["audio_output"]["index"]:
                pactl("move-sink-input", str(stream["index"]), "decoy")
            return fresh

        await asyncio.to_thread(host.observe_media, probe_program_audio=moved_while_observing)
        assert client._command(["get_property", "mute"])["data"] is True
        pactl("move-sink-input", str(stream["index"]), "rt5616")
        await asyncio.to_thread(observe)
        assert client._command(["get_property", "mute"])["data"] is False
        print(f"PA_SUBSCRIPTION and CONCURRENT_OBSERVATION_PASS targeted_pcm={rms:.2f}")
    finally:
        router._runner = runner
        router._observe_event = observe_event
        await router.stop_monitor()
        if unrelated is not None:
            unrelated.terminate()
            unrelated.wait(timeout=5)


async def exercise_phone_switch(router):
    linux = LinuxBluezBackend(bus=object(), router=router, sink="rt5616")

    async def noop():
        pass

    linux._started = True
    linux._read_objects = noop
    linux._ensure_pairing_guard = noop

    class VirtualPhones:
        reject_b = True

        async def start(self, _callback):
            pass

        async def close(self):
            await linux.close_speaker_route()

        async def snapshot(self):
            return {
                **await linux.snapshot(),
                "available": True,
                "devices": [{"id": device, "connected": True, "transport_state": "active", "source_available": True}
                            for device in ("A", "B")],
            }

        async def preflight_speaker_route(self, device):
            if device == "B" and self.reject_b:
                raise BackendUnavailable("injected B preflight failure")
            await linux.preflight_speaker_route(device)

        def __getattr__(self, name):
            return getattr(linux, name)

    feeds = []
    for device in ("A", "B"):
        name = f"bluez_source.INTEGRATION_{device}"
        pactl("load-module", "module-null-sink", f"sink_name={name}")
        linux._sources[device] = f"{name}.monitor"
        feeds.append(subprocess.Popen(["pacat", "--playback", "--raw", f"--device={name}",
                                       "--format=s16le", "--rate=48000", "--channels=2", "/tmp/known-tone.wav"]))

    phones = VirtualPhones()
    system = AudioSystem(phones, gate_mpv=lambda value: asyncio.to_thread(host.gate_program, value))
    real_runner = router._runner
    router._runner = pactl_with_installed_bt_policy
    try:
        await system.start()
        initial = system.snapshot()["speaker"]
        assert initial["device"] == "A" and initial["status"] == "routed", initial
        index = initial["route"]["sink_input_index"]
        try:
            await system.set_speaker("B")
        except BackendUnavailable as exc:
            assert "injected B preflight failure" in str(exc), exc
        else:
            raise AssertionError("B switch did not report its preflight failure")
        actual = system.snapshot()
        assert actual["speaker"]["device"] == "A"
        assert actual["digital_target"]["monitor_stream"] == index
        inputs = json.loads(pactl("--format=json", "list", "sink-inputs"))
        assert any(row["index"] == index and row["properties"].get("light_belt.route_owner") == "A"
                   for row in inputs)
        rms = await asyncio.to_thread(read_pcm, "rt5616.monitor", index=index)
        assert rms > 50, rms
        phones.reject_b = False
        switched = await system.set_speaker("B")
        assert switched["device"] == "B" and switched["status"] == "routed", switched
        print(f"PHONE_SWITCH_FAILURE_PRESERVES_A_PCM={rms:.2f}; RETRY_SWITCHED_TO_B")
        competing = pactl("load-module", "module-loopback", f"source={linux._sources['A']}", "sink=decoy")
        try:
            await system._on_backend_event()
            assert system.snapshot()["speaker"]["device"] == "B"
            assert system.snapshot()["speaker"]["status"] == "routed"
            competing_input = next(row["index"] for row in json.loads(pactl("--format=json", "list", "sink-inputs"))
                                   if row["owner_module"] == competing)
            pactl("move-sink-input", str(competing_input), "rt5616")
            await system._on_backend_event()
            assert system.snapshot()["speaker"]["status"] == "fault"
            assert linux._route is None and system._gate is True
        finally:
            pactl("unload-module", competing)
        await system._on_backend_event()
        assert system.snapshot()["speaker"]["status"] == "routed"
        print("PHONE_ACTIVE_ROUTE_OTHER_SINK_PRESERVED_TARGET_CONFLICT_CLOSED_AND_RECOVERED")
        await exercise_route_recovery(system, router)
    finally:
        try:
            await system.close()
        finally:
            router._runner = real_runner
        for feed in feeds:
            feed.terminate()
            feed.wait(timeout=5)


async def exercise_route_recovery(system, router):
    target = "B" if system.snapshot()["speaker"]["device"] == "A" else "A"
    attempts = []
    suppress_recovery = os.environ.get("LIGHT_BELT_SUPPRESS_ROUTE_RECOVERY") == "1"

    async def lose_load_reply(*args):
        if args[:2] == ("load-module", "module-loopback"):
            if not attempts:
                attempts.append(await pactl_with_installed_bt_policy(*args))
                raise TimeoutError("injected loss of successful PulseAudio load reply")
            attempts.append(None)
            if suppress_recovery:
                return "4294967294"
        return await pactl_with_installed_bt_policy(*args)

    router._runner = lose_load_reply
    try:
        try:
            await system.set_speaker(target)
        except BackendUnavailable as exc:
            assert "loss of successful PulseAudio load reply" in str(exc), exc
        else:
            raise AssertionError("lost load reply was accepted as a verified route")
        assert system.snapshot()["speaker"]["status"] == "fault"
        assert "light_belt.route_owner=" not in pactl("list", "short", "modules")
        await system._on_backend_event()
        assert len(attempts) == 1, attempts

        # Advance the retry deadline without replacing real PA or its observations.
        system._failed_route_retry_at = asyncio.get_running_loop().time()
        try:
            await system._on_backend_event()
        except BackendUnavailable as exc:
            raise AssertionError("F02 recovery failed real PulseAudio route readback") from exc
        speaker = system.snapshot()["speaker"]
        assert speaker["device"] == target and speaker["status"] == "routed", speaker
        route = speaker["route"]
        assert route["module_id"] != attempts[0]
        assert pactl("list", "short", "modules").count("light_belt.route_owner=") == 1
        rms = await asyncio.to_thread(read_pcm, route["monitor_source"], index=route["sink_input_index"])
        assert rms > 50, rms
        print(f"F02_LOST_LOAD_REPLY_CLEANED_AND_RETRIED directed_pcm={rms:.2f} attempts={len(attempts)}")
    finally:
        router._runner = pactl_with_installed_bt_policy


if __name__ == "__main__":
    exercise()
