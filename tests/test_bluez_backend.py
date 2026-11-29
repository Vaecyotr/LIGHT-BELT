import asyncio
import json

import pytest

from host_services.bluez_backend import LinuxBluezBackend
from host_services.audio_routing import PulseAudioRouter
from light_engine.analysis.managed_audio_input import ManagedAudioInput
from light_engine.config import Config


RT5616 = "alsa_output.platform-rt5616-sound.stereo-fallback"


@pytest.mark.parametrize("operation", ["sources", "legacy"])
@pytest.mark.parametrize("cancel", [False, True])
def test_audio_probe_reaps_process_on_timeout_or_cancellation(monkeypatch, operation, cancel):
    import sys
    from host_services.bluetooth import BackendUnavailable

    async def scenario():
        original = asyncio.create_subprocess_exec
        started = asyncio.Event()
        processes = []

        async def spawn(*args, **kwargs):
            process = await original(sys.executable, "-c", "import time; time.sleep(30)", **kwargs)
            processes.append(process)
            started.set()
            return process

        monkeypatch.setattr(asyncio, "create_subprocess_exec", spawn)
        backend = LinuxBluezBackend(bus=object())
        task = asyncio.create_task(backend._refresh_sources() if operation == "sources" else backend._check_legacy_services())
        await started.wait()
        if cancel:
            task.cancel()
            with pytest.raises(asyncio.CancelledError):
                await task
        else:
            with pytest.raises(BackendUnavailable):
                await task
        try:
            assert processes[0].returncode is not None
        finally:
            if processes[0].returncode is None:
                processes[0].kill()
                await processes[0].wait()

    asyncio.run(scenario())


@pytest.mark.parametrize("failure", ["cards", "select"])
def test_audio_facility_failure_and_recovery_with_no_card(failure):
    from host_services.bluetooth import BackendUnavailable

    async def scenario():
        broken = True
        async def pactl(*args):
            if args == ("get-default-sink",):
                return "auto_null"
            if args == ("--format=json", "list", "sinks"):
                return json.dumps([{"name": RT5616, "index": 1, "state": "IDLE"}] if failure == "select" and broken else [])
            if args == ("--format=json", "list", "cards"):
                if broken and failure == "cards":
                    raise BackendUnavailable("PulseAudio unavailable")
                return "[]"
            if args == ("set-default-sink", RT5616):
                raise BackendUnavailable("PulseAudio unavailable")
            raise AssertionError(args)

        backend = LinuxBluezBackend(bus=object(), router=PulseAudioRouter(runner=pactl))
        backend._owner = backend._agent_registered = True
        await backend._audio_output_observation()
        assert not backend.software_status()["ready"]
        broken = False
        result = await backend._audio_output_observation()
        assert not result["available"]
        assert backend.software_status()["ready"]

    asyncio.run(scenario())


def test_source_query_failure_marks_facility_unready_until_success(monkeypatch):
    from host_services.bluetooth import BackendUnavailable

    class Process:
        returncode = 1
        async def communicate(self):
            return b"", b"PulseAudio unavailable"

    async def scenario():
        process = Process()
        async def spawn(*args, **kwargs):
            return process
        monkeypatch.setattr(asyncio, "create_subprocess_exec", spawn)
        backend = LinuxBluezBackend(bus=object())
        backend._owner = backend._agent_registered = True
        with pytest.raises(BackendUnavailable):
            await backend._refresh_sources()
        assert not backend.software_status()["ready"]
        process.returncode = 0
        await backend._refresh_sources()
        assert backend.software_status()["ready"]

    asyncio.run(scenario())


def test_pairing_guard_waits_for_adapter_then_initializes_it_once(monkeypatch):
    from host_services.bluez_backend import ADAPTER_IFACE
    backend = LinuxBluezBackend(bus=object())
    changes = []

    async def close_window(enabled):
        changes.append(enabled)

    monkeypatch.setattr(backend, "set_pairing_window", close_window)

    async def scenario():
        await backend._ensure_pairing_guard()
        assert changes == []
        backend._objects["/org/bluez/hci1"] = {ADAPTER_IFACE: {"Powered": True}}
        await backend._ensure_pairing_guard()
        await backend._ensure_pairing_guard()
        assert changes == [False]
        backend._objects.clear()
        await backend._ensure_pairing_guard()
        backend._objects["/org/bluez/hci1"] = {ADAPTER_IFACE: {"Powered": True}}
        await backend._ensure_pairing_guard()
        assert changes == [False, False]

    asyncio.run(scenario())


@pytest.mark.parametrize("default_sink", [RT5616, "auto_null", "alsa_output.hdmi"])
def test_unplugged_rt5616_is_observed_even_with_a_temporary_default_sink(default_sink):
    async def run():
        selected = {"name": default_sink}
        async def pactl(*args):
            if args == ("get-default-sink",):
                return selected["name"]
            if args == ("set-default-sink", RT5616):
                selected["name"] = RT5616
                return ""
            assert args == ("--format=json", "list", "sinks")
            rows = [{"name": RT5616, "index": 8, "state": "IDLE", "active_port": "headphones",
                     "ports": [{"name": "headphones", "availability": "not available"}]}]
            if default_sink != RT5616:
                rows.append({"name": default_sink, "index": 9, "state": "IDLE"})
            return json.dumps(rows)

        backend = LinuxBluezBackend(bus=object(), router=PulseAudioRouter(runner=pactl))
        result = await backend._audio_output_observation()
        assert result["available"] is False
        assert result["sink"] == RT5616
        assert result["port_availability"] == "not available"

    asyncio.run(run())


@pytest.mark.parametrize("rt5616_count", [0, 1, 2])
def test_temporary_default_never_confirms_audio_when_rt5616_is_unselected(rt5616_count):
    async def run():
        selected = {"name": "auto_null"}
        async def pactl(*args):
            if args == ("get-default-sink",):
                return selected["name"]
            if args == ("set-default-sink", RT5616):
                selected["name"] = RT5616
                return ""
            assert args == ("--format=json", "list", "sinks")
            return json.dumps([{"name": "auto_null", "index": 1, "state": "IDLE"}] + [
                {"name": RT5616 if i == 0 else "alsa_output.platform-rt5616-sound.secondary",
                 "index": 8 + i,
                 "state": "IDLE", "active_port": "speaker",
                 "ports": [{"name": "speaker", "availability": "no" if rt5616_count > 1 else "yes"}]}
                for i in range(rt5616_count)
            ])

        backend = LinuxBluezBackend(bus=object(), router=PulseAudioRouter(runner=pactl))
        result = await backend._audio_output_observation()
        if rt5616_count == 1:
            assert result["sink"] == RT5616
        else:
            assert result["available"] is False
            assert result["reason"]
            assert result["sink"] is None

    asyncio.run(run())


def test_program_pcm_target_is_bound_to_current_mpv_process():
    async def run():
        async def pactl(*args):
            if args == ("--format=json", "list", "sinks"):
                return json.dumps([{"name": "rt5616", "index": 2}])
            if args == ("--format=json", "list", "sink-inputs"):
                return json.dumps([
                    {"index": 19, "sink": 2, "properties": {
                        "application.name": "LIGHT-BELT-LocalMedia",
                        "application.process.id": "100",
                    }},
                    {"index": 20, "sink": 2, "properties": {
                        "application.name": "LIGHT-BELT-LocalMedia",
                        "application.process.id": "200",
                    }},
                ])
            raise AssertionError(args)

        router = PulseAudioRouter(runner=pactl)
        router._generation = 4
        backend = LinuxBluezBackend(
            bus=object(), router=router, program_pid=lambda: 200,
            require_program_pid=True,
        )
        output = {"available": True, "sink": "rt5616", "index": 2, "monitor_source": "rt5616.monitor"}
        stream = await backend._program_stream()
        target = backend._program_pcm_target(output, stream)

        assert target == {
            "kind": "program_pcm",
            "source_id": "LIGHT-BELT-LocalMedia",
            "device": "rt5616.monitor",
            "monitor_stream": 20,
            "pa_generation": 4,
            "flow_generation": 0,
            "flow_identity": "mpv:200:20",
            "pa_sink": "rt5616",
            "pa_sink_index": 2,
            "pa_monitor_source": "rt5616.monitor",
            "pa_owner_pid": 200,
        }

    asyncio.run(run())


def test_audio_output_observation_reports_missing_sink_without_bluez_failure():
    async def run():
        async def pactl(*args):
            if args == ("get-default-sink",):
                return RT5616
            if args == ("--format=json", "list", "sinks"):
                return json.dumps([])
            raise AssertionError(args)

        backend = LinuxBluezBackend(bus=object(), router=PulseAudioRouter(runner=pactl))
        result = await backend._audio_output_observation()
        assert result == {
            "available": False,
            "sink": RT5616,
            "reason": "audio output sink is absent",
        }

    asyncio.run(run())


def test_audio_output_observation_accepts_idle_suspended_sink_with_available_port():
    async def run():
        async def pactl(*args):
            if args == ("get-default-sink",):
                return RT5616
            if args == ("--format=json", "list", "sinks"):
                return json.dumps([{"name": RT5616, "index": 8, "state": "SUSPENDED",
                                    "active_port": "speaker", "ports": [
                                        {"name": "speaker", "availability": "yes"}
                                    ]}])
            raise AssertionError(args)

        backend = LinuxBluezBackend(bus=object(), router=PulseAudioRouter(runner=pactl))
        result = await backend._audio_output_observation()
        assert result["available"] is True
        assert result["state"] == "SUSPENDED"

    asyncio.run(run())


def test_audio_output_observation_rejects_explicitly_unavailable_port_only():
    async def run():
        for availability, expected in (("no", False), ("not available", False), ("unknown", True)):
            async def pactl(*args):
                if args == ("get-default-sink",):
                    return RT5616
                if args == ("--format=json", "list", "sinks"):
                    return json.dumps([{"name": RT5616, "index": 8, "state": "IDLE",
                                        "active_port": "speaker", "ports": [
                                            {"name": "speaker", "availability": availability}
                                        ]}])
                raise AssertionError(args)

            backend = LinuxBluezBackend(bus=object(), router=PulseAudioRouter(runner=pactl))
            observation = await backend._audio_output_observation()
            assert observation["available"] is expected
            assert observation["port_availability"] == availability

    asyncio.run(run())


def test_audio_output_observation_preserves_pactl_error_as_readiness_reason():
    async def run():
        async def pactl(*args):
            raise RuntimeError("pactl server unavailable")

        backend = LinuxBluezBackend(bus=object(), router=PulseAudioRouter(runner=pactl))
        result = await backend._audio_output_observation()
        assert result["available"] is False
        assert result["reason"] == "pactl server unavailable"

    asyncio.run(run())


def test_missing_rt5616_sink_retries_profile_on_card_return_or_pulse_restart():
    async def run():
        calls = []
        connected = True
        async def pactl(*args):
            calls.append(args)
            if args == ("get-default-sink",):
                return "auto_null"
            if args == ("--format=json", "list", "sinks"):
                return json.dumps([{"name": "auto_null", "index": 1, "state": "IDLE"}])
            if args == ("--format=json", "list", "cards"):
                if not connected:
                    return "[]"
                return json.dumps([{
                    "name": "alsa_card.platform-rt5616", "properties": {"alsa.card_name": "rt5616"},
                    "active_profile": "input", "profiles": {
                        "input": {"available": True, "sinks": 0, "sources": 1, "priority": 10},
                        "output": {"available": True, "sinks": 1, "sources": 0, "priority": 5},
                    },
                }])
            if args == ("set-card-profile", "alsa_card.platform-rt5616", "output"):
                return ""
            raise AssertionError(args)
        router = PulseAudioRouter(runner=pactl)
        backend = LinuxBluezBackend(bus=object(), router=router)
        select_profile = ("set-card-profile", "alsa_card.platform-rt5616", "output")
        await backend._audio_output_observation()
        await backend._audio_output_observation()
        assert calls.count(select_profile) == 1
        connected = False
        await backend._audio_output_observation()
        connected = True
        await backend._audio_output_observation()
        assert calls.count(select_profile) == 2
        await router._invalidate_observation()
        await backend._audio_output_observation()
        assert calls.count(select_profile) == 3

    asyncio.run(run())


def test_bluez_owner_return_retries_agent_registration_and_refreshes_objects():
    async def run():
        backend = LinuxBluezBackend(bus=object())
        backend._started = True
        calls = {"register": 0, "read": 0}
        async def register():
            calls["register"] += 1
            if calls["register"] == 1:
                raise RuntimeError("BlueZ still starting")
            backend._owner = backend._agent_registered = True
        async def read():
            calls["read"] += 1
        async def emit():
            return None
        backend._register_default_agent = register
        backend._read_objects = read
        backend._emit = emit
        await backend._owner_changed(False)
        await backend._owner_changed(True)
        for _ in range(40):
            if backend._agent_registered:
                break
            await asyncio.sleep(0.05)
        assert calls == {"register": 2, "read": 1}
        assert backend._owner and backend._agent_registered
        backend._started = False

    asyncio.run(run())


def test_agent_recovery_retains_registration_during_pulse_restart(monkeypatch):
    from host_services.bluetooth import AudioPolicyConflict, BackendUnavailable

    async def run():
        backend = LinuxBluezBackend(bus=object())
        backend._started = True
        registrations = 0
        snapshots = 0

        class Manager:
            async def call_register_agent(self, *_args):
                nonlocal registrations
                registrations += 1
                if registrations > 1:
                    raise AudioPolicyConflict("duplicate Agent")

            async def call_request_default_agent(self, *_args):
                pass

        async def interface(*_args):
            return Manager()

        async def read_objects():
            nonlocal snapshots
            snapshots += 1
            if snapshots == 1:
                raise BackendUnavailable("PulseAudio is restarting")

        monkeypatch.setattr(backend, "_interface", interface)
        monkeypatch.setattr(backend, "_read_objects", read_objects)
        await backend._owner_changed(True)
        await asyncio.wait_for(backend._agent_retry_task, timeout=2)
        assert snapshots == 2
        assert registrations == 1
        assert backend.software_status()["ready"] is True

    asyncio.run(run())


def test_program_pcm_target_fails_closed_without_mpv_identity_when_required():
    async def run():
        router = PulseAudioRouter()
        backend = LinuxBluezBackend(
            bus=object(), router=router, require_program_pid=True
        )

        assert await backend._program_stream() is None

    asyncio.run(run())


def test_pa_stream_lifecycle_reuses_index_but_rebinds_engine_capture():
    async def run():
        async def pactl(*args):
            if args == ("--format=json", "list", "sinks"):
                return json.dumps([{"name": "rt5616", "index": 2}])
            if args == ("--format=json", "list", "sink-inputs"):
                return json.dumps([{"index": 19, "sink": 2, "properties": {
                    "application.name": "LIGHT-BELT-LocalMedia",
                    "application.process.id": "200",
                }}])
            raise AssertionError(args)

        captures = []

        class Capture:
            sample_rate = 48000

            def __init__(self, **kwargs):
                captures.append(kwargs)

            def start(self):
                return self

            def close(self):
                pass

            def read_latest(self):
                return None

            def status(self):
                return {"running": True}

        router = PulseAudioRouter(runner=pactl)
        backend = LinuxBluezBackend(
            bus=object(), router=router, program_pid=lambda: 200,
            require_program_pid=True,
        )
        audio = ManagedAudioInput(Config(), capture_factory=Capture)
        output = {"available": True, "sink": "rt5616", "index": 2, "monitor_source": "rt5616.monitor"}
        first = backend._program_pcm_target(output, await backend._program_stream())
        first_epoch = audio.configure("device", first)

        router._observe_event("Event 'change' on sink-input #19")
        changed = backend._program_pcm_target(output, await backend._program_stream())
        assert audio.configure("device", changed) == first_epoch
        assert len(captures) == 1

        router._observe_event("Event 'remove' on sink-input #19")
        router._observe_event("Event 'new' on sink-input #19")
        replacement = backend._program_pcm_target(output, await backend._program_stream())
        replacement_epoch = audio.configure("device", replacement)

        assert replacement["monitor_stream"] == first["monitor_stream"]
        assert replacement["flow_generation"] > first["flow_generation"]
        assert replacement_epoch > first_epoch
        assert len(captures) == 2
        audio.close()

    asyncio.run(run())


def test_avrcp_uses_addressed_player_instead_of_last_discovered_player():
    backend = LinuxBluezBackend(bus=object())
    phone = "/org/bluez/hci0/dev_01_02_03_04_05_06"
    current, previous = f"{phone}/player0", f"{phone}/player1"
    backend._objects = {
        phone: {
            "org.bluez.Device1": {"Address": "01:02:03:04:05:06", "Connected": True},
            "org.bluez.MediaControl1": {"Player": current},
        },
        current: {"org.bluez.MediaPlayer1": {"Device": phone, "Status": "playing"}},
        previous: {"org.bluez.MediaPlayer1": {"Device": phone, "Status": "paused"}},
    }

    device, = backend._device_snapshot()

    assert device["player_status"] == "playing"
