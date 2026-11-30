from __future__ import annotations

import asyncio
import json

import pytest

from host_services.bluetooth import AudioPolicyConflict, AudioSystem, BackendUnavailable
from host_services.audio_routing import PulseAudioRouter


class Backend:
    def __init__(self):
        self.devices = [
            {"id": "a", "name": "A", "paired": True, "connected": True},
            {"id": "b", "name": "B", "paired": True, "connected": True},
        ]
        self.speaker_active = {"a": True, "b": False}
        self.calls = []
        self.fail_open = False

    async def start(self, callbacks):
        self.callbacks = callbacks

    async def close(self):
        pass

    async def snapshot(self):
        return {
            "available": True,
            "devices": [
                dict(
                    item,
                    activity="transmitting"
                    if self.speaker_active[item["id"]]
                    else "idle",
                    source_available=True,
                )
                for item in self.devices
            ],
            "challenges": [],
        }

    async def pair(self, device_id, operation_id):
        pass

    async def connect(self, device_id):
        pass

    async def disconnect(self, device_id):
        pass

    async def remove(self, device_id):
        pass

    async def answer_challenge(self, *args):
        pass

    async def set_speaker_route(self, device_id):
        self.calls.append(("open", device_id))
        if self.fail_open:
            raise RuntimeError("open failed")
        return {"device": device_id, "source": f"bluez:{device_id}", "verified": True}

    async def close_speaker_route(self):
        self.calls.append(("close",))


def test_manual_speaker_choice_of_idle_connected_phone_waits_without_route():
    asyncio.run(_manual_speaker_choice_of_idle_connected_phone_waits_without_route())


def test_streaming_reconnected_phone_waits_for_rt5616_port_to_open():
    async def run():
        class UnpluggedBackend(Backend):
            port = "no"

            async def snapshot(self):
                return {
                    **await super().snapshot(),
                    "audio_output_available": self.port == "yes",
                    "audio_output": {
                        "available": self.port == "yes",
                        "sink": "alsa_output.platform-rt5616-sound.stereo-fallback",
                        "state": "IDLE", "active_port": "headphones", "port_availability": self.port,
                    },
                }

        backend = UnpluggedBackend()
        gates = []
        system = AudioSystem(backend, gate_mpv=lambda muted: _record(gates, muted))
        try:
            await system.start()
            assert system.snapshot()["speaker"] == {"device": "a", "status": "waiting", "route": None}
            await backend.callbacks()
            assert backend.calls == []
            assert gates == [True]
            assert system.snapshot()["digital_target"] is None

            backend.port = "yes"
            await backend.callbacks()
            assert backend.calls == [("open", "a")]
            assert system.snapshot()["speaker"]["status"] == "routed"
            assert system.snapshot()["audio_output_available"] is True

            backend.port = "no"
            await backend.callbacks()
            assert system.snapshot()["speaker"]["status"] == "routed"
            assert system.snapshot()["audio_output_available"] is False
            backend.port = "yes"
            await backend.callbacks()
            assert system.snapshot()["audio_output_available"] is True
            assert backend.calls == [("open", "a")]
        finally:
            await system.close()

    asyncio.run(run())


async def _manual_speaker_choice_of_idle_connected_phone_waits_without_route():
    backend = Backend()
    backend.speaker_active = {"a": False, "b": False}
    system = AudioSystem(backend, gate_mpv=_noop)
    await system.start()

    result = await system.set_speaker("b")

    assert result["status"] == "waiting"
    assert system.snapshot()["speaker"]["device"] == "b"
    assert not any(call[0] == "open" for call in backend.calls)


def test_route_switch_gates_program_then_closes_old_before_opening_new():
    asyncio.run(_route_switch_gates_program_then_closes_old_before_opening_new())


def test_competing_route_releases_owned_output_and_recovers_after_conflict_clears():
    class CompetingBackend(Backend):
        conflict = None

        async def snapshot(self):
            return {**await super().snapshot(), "bluetooth_policy_error": self.conflict}

        async def assert_no_phone_route(self):
            if self.conflict:
                raise AudioPolicyConflict(self.conflict)

        async def preflight_speaker_route(self, _device):
            await self.assert_no_phone_route()

    async def run():
        backend = CompetingBackend()
        gates = []
        system = AudioSystem(backend, gate_mpv=lambda muted: _record(gates, muted))
        try:
            await system.start()
            assert system.snapshot()["speaker"]["status"] == "routed"
            backend.conflict = "a Bluetooth capture is connected to a playback stream"
            await backend.callbacks()
            assert backend.calls == [("open", "a"), ("close",)]
            assert system.snapshot()["speaker"]["status"] == "fault"
            assert gates[-1] is True
            await backend.callbacks()
            assert backend.calls == [("open", "a"), ("close",)]
            backend.conflict = None
            await backend.callbacks()
            assert backend.calls == [("open", "a"), ("close",), ("open", "a")]
            assert system.snapshot()["speaker"]["status"] == "routed"
        finally:
            await system.close()

    asyncio.run(run())


def test_failed_target_preflight_preserves_current_speaker_route_and_target():
    class BUnavailableBackend(Backend):
        async def preflight_speaker_route(self, device_id):
            if device_id == "b":
                raise BackendUnavailable("B output is unavailable")

    async def run():
        backend = BUnavailableBackend()
        backend.speaker_active = {"a": True, "b": True}
        backend.set_speaker_route = lambda device_id: _route(backend, device_id)
        gates = []
        system = AudioSystem(backend, gate_mpv=lambda value: _record(gates, value))
        await system.start()
        try:
            assert system.snapshot()["speaker"]["device"] == "a"
            current_route = system._route
            current_target = system.snapshot()["digital_target"]
            with pytest.raises(BackendUnavailable, match="B output is unavailable"):
                await system.set_speaker("b")
            assert system._route is current_route
            assert system.snapshot()["speaker"]["device"] == "a"
            assert system.snapshot()["speaker"]["status"] == "routed"
            assert system.snapshot()["digital_target"] == current_target
            assert not any(call == ("close",) for call in backend.calls)
        finally:
            await system.close()

    asyncio.run(run())


async def _route(backend, device):
    backend.calls.append(("open", device))
    return {"device": device, "verified": True, "digital_target": {"device": "monitor-A"}}


@pytest.mark.parametrize("closed", [False, True])
def test_partial_switch_failure_reports_observed_route_and_preserves_exclusivity(closed):
    class PartialBackend(Backend):
        actual = None

        async def snapshot(self):
            return {**await super().snapshot(), "speaker_route": self.actual}

        async def set_speaker_route(self, device_id):
            self.actual = await _route(self, device_id)
            return self.actual

        async def close_speaker_route(self):
            if closed:
                self.actual = None
            raise BackendUnavailable("lost acknowledgement while closing A")

        async def assert_no_phone_route(self):
            if self.actual:
                raise BackendUnavailable("A still owns the output")

    async def run():
        backend = PartialBackend()
        backend.speaker_active = {"a": True, "b": True}
        gates = []
        system = AudioSystem(backend, gate_mpv=lambda value: _record(gates, value))
        await system.start()
        try:
            with pytest.raises(BackendUnavailable, match="lost acknowledgement"):
                await system.set_speaker("b")
            state = system.snapshot()
            assert backend.calls == [("open", "a")]
            assert gates[-1] is not closed
            if closed:
                assert state["speaker"]["status"] == "fault"
                assert state["digital_target"] is None
            else:
                assert state["speaker"]["device"] == "a"
                assert state["speaker"]["status"] == "routed"
                assert state["digital_target"] == {"device": "monitor-A"}
        finally:
            backend.close_speaker_route = lambda: _noop(None)
            await system.close()

    asyncio.run(run())


def test_open_acknowledgement_failure_does_not_unload_verified_new_route():
    class OpenedBackend(Backend):
        actual = None

        async def snapshot(self):
            return {**await super().snapshot(), "speaker_route": self.actual}

        async def set_speaker_route(self, device_id):
            self.calls.append(("open", device_id))
            self.actual = {"device": device_id, "verified": True,
                           "digital_target": {"device": f"monitor-{device_id}"}}
            if device_id == "b":
                raise BackendUnavailable("lost B open acknowledgement")
            return self.actual

        async def close_speaker_route(self):
            self.actual = None
            await super().close_speaker_route()

    async def run():
        backend = OpenedBackend()
        backend.speaker_active = {"a": True, "b": True}
        system = AudioSystem(backend, gate_mpv=_noop)
        await system.start()
        try:
            with pytest.raises(BackendUnavailable, match="lost B open acknowledgement"):
                await system.set_speaker("b")
            assert system.snapshot()["speaker"]["device"] == "b"
            assert system.snapshot()["digital_target"] == {"device": "monitor-b"}
            assert backend.calls == [("open", "a"), ("close",), ("open", "b")]
        finally:
            await system.close()

    asyncio.run(run())


async def _route_switch_gates_program_then_closes_old_before_opening_new():
    backend = Backend()
    backend.speaker_active = {"a": True, "b": True}
    events = []
    published = []

    async def gate(muted):
        events.append(("gate", muted))

    async def notify():
        published.append((system.snapshot()["speaker"]["status"], backend.calls[:]))

    system = AudioSystem(backend, gate_mpv=gate, notify=notify)
    await system.start()
    await system.set_speaker("a")
    backend.calls.clear()
    events.clear()
    published.clear()
    await system.set_speaker("b")

    assert backend.calls == [("close",), ("open", "b")]
    assert events[0] == ("gate", True)
    assert events == [("gate", True)]
    assert published[0] == ("switching", [])
    assert published[-1] == ("routed", [("close",), ("open", "b")])


def test_failed_route_open_keeps_program_gated_and_never_claims_routed():
    asyncio.run(_failed_route_open_keeps_program_gated_and_never_claims_routed())


def test_unhealthy_existing_bluetooth_route_recovers_once_then_releases_program(monkeypatch):
    monkeypatch.setattr("host_services.bluetooth._ROUTE_SETTLE_SECONDS", 0)

    class UnhealthyBackend(Backend):
        healthy = True

        async def speaker_route_healthy(self, _route):
            return self.healthy

        async def assert_no_phone_route(self):
            if self.calls and self.calls[-1][0] == "open":
                raise BackendUnavailable("Bluetooth playback still exists")

    async def exercise():
        backend = UnhealthyBackend()
        backend.speaker_active = {"a": True, "b": False}
        gates = []
        system = AudioSystem(backend, gate_mpv=lambda value: _record(gates, value))
        await system.start()
        try:
            assert system.snapshot()["speaker"]["status"] == "routed"
            backend.healthy = False
            await backend.callbacks()
            assert backend.calls[-2:] == [("close",), ("open", "a")]
            assert gates[-1] is True
            assert system.snapshot()["speaker"]["status"] == "waiting"
            for _ in range(4):
                await backend.callbacks()
            assert backend.calls == [("open", "a"), ("close",), ("open", "a"), ("close",)]
            assert gates[-1] is False
            assert system.snapshot()["speaker"]["status"] == "fault"
        finally:
            await system.close()

    asyncio.run(exercise())


def test_one_shot_manual_choice_releases_to_still_streaming_peer_on_pause():
    async def exercise():
        backend = Backend()
        backend.speaker_active = {"a": True, "b": True}
        system = AudioSystem(backend, gate_mpv=_noop, pause_delay=0)
        await system.start()
        try:
            await system.set_speaker("b")
            backend.devices[1]["player_status"] = "paused"
            await backend.callbacks()
            assert system.snapshot()["speaker"]["device"] == "a"
            backend.devices[1]["player_status"] = "playing"
            await backend.callbacks()
            assert system.snapshot()["speaker"]["device"] == "a"
            backend.speaker_active["b"] = False
            await system.set_speaker("b")
            assert system.snapshot()["speaker"]["status"] == "waiting"
            await system.set_speaker(None)
            assert system.snapshot()["speaker"]["device"] == "a"
        finally:
            await system.close()

    asyncio.run(exercise())


async def _failed_route_open_keeps_program_gated_and_never_claims_routed():
    backend = Backend()
    backend.speaker_active = {"a": False, "b": False}
    backend.fail_open = True
    events = []
    system = AudioSystem(backend, gate_mpv=lambda value: _record(events, value))
    await system.start()
    backend.speaker_active["a"] = True

    with pytest.raises(BackendUnavailable, match="open failed"):
        await system.set_speaker("a")

    assert system.snapshot()["speaker"]["status"] == "fault"
    assert events == [True, False, True]
    await backend.callbacks()
    assert backend.calls == [("open", "a")]
    assert events == [True, False, True]
    backend.devices[0]["source_available"] = False
    await backend.callbacks()
    backend.devices[0]["source_available"] = True
    with pytest.raises(BackendUnavailable, match="open failed"):
        await system.set_speaker("a")
    assert backend.calls == [("open", "a"), ("open", "a")]


def test_pulse_router_requires_exact_module_readback_before_reporting_success():
    asyncio.run(_pulse_router_requires_exact_module_readback_before_reporting_success())


async def _pulse_router_requires_exact_module_readback_before_reporting_success():
    calls = []

    async def pactl(*args):
        calls.append(args)
        if args == ("--format=json", "list", "sources"):
            return "[]"
        if args == ("--format=json", "list", "source-outputs"):
            return "[]"
        if args == ("--format=json", "list", "sinks"):
            return '[{"name":"rt5616","index":4}]'
        if args == ("--format=json", "list", "sink-inputs"):
            return "[]"
        if args[:1] == ("load-module",):
            return "42\n"
        if args[:3] == ("list", "short", "modules"):
            return "3\tmodule-bluetooth-policy\ta2dp_source=false\n42\tmodule-loopback\tsource=bt_A sink=rt5616 source_dont_move=true sink_dont_move=true sink_input_properties=light_belt.route_owner=A\n"
        raise AssertionError(args)

    router = PulseAudioRouter(runner=pactl)
    route = await router.open("bt_A", "rt5616", device_id="A")
    assert route["verified"] is True
    assert ("load-module", "module-loopback") in [call[:2] for call in calls]


def test_pulse_router_rejects_wrong_readback_and_unloads_partial_module():
    asyncio.run(_pulse_router_rejects_wrong_readback_and_unloads_partial_module())


def test_pulse_subscribe_events_trigger_reconciliation_and_monitor_closes_cleanly():
    asyncio.run(_pulse_subscribe_events_trigger_reconciliation_and_monitor_closes_cleanly())


async def _pulse_subscribe_events_trigger_reconciliation_and_monitor_closes_cleanly():
    events = asyncio.Queue()
    seen = asyncio.Event()

    async def subscription():
        while True:
            yield await events.get()

    def changed():
        seen.set()

    router = PulseAudioRouter(subscriber=subscription)
    await router.start_monitor(changed)
    await events.put("Event 'change' on sink-input #21")
    await asyncio.wait_for(seen.wait(), 0.5)
    await router.stop_monitor()
    assert router._watch_task is None


def test_pulse_subscription_termination_advances_server_generation():
    async def run():
        first_subscription = asyncio.Event()

        async def subscription():
            if not first_subscription.is_set():
                first_subscription.set()
                yield "server restarted"

        router = PulseAudioRouter(subscriber=subscription)
        await router.start_monitor(lambda: None)
        await asyncio.wait_for(first_subscription.wait(), 0.5)
        for _ in range(20):
            if router.generation:
                break
            await asyncio.sleep(0.01)
        assert router.generation == 1
        await router.stop_monitor()

    asyncio.run(run())


def test_pulse_observer_exception_invalidates_flows_and_notifies_reconciliation():
    async def run():
        disconnected = asyncio.Event()
        callbacks = []
        calls = 0

        async def subscription():
            nonlocal calls
            calls += 1
            if calls == 1:
                raise OSError("PulseAudio observer disconnected")
            await asyncio.Event().wait()
            yield "unreachable"

        async def changed():
            callbacks.append(True)
            disconnected.set()

        router = PulseAudioRouter(subscriber=subscription)
        router._flow_generations[("sink-input", 19)] = 7
        await router.start_monitor(changed)
        await asyncio.wait_for(disconnected.wait(), 0.5)

        assert router.generation == 1
        assert router.flow_generation("sink-input", 19) == 0
        assert callbacks == [True]
        await router.stop_monitor()

    asyncio.run(run())


async def _pulse_router_rejects_wrong_readback_and_unloads_partial_module():
    calls = []

    async def pactl(*args):
        calls.append(args)
        if args == ("--format=json", "list", "sources"):
            return "[]"
        if args == ("--format=json", "list", "source-outputs"):
            return "[]"
        if args == ("--format=json", "list", "sinks"):
            return '[{"name":"rt5616","index":4}]'
        if args == ("--format=json", "list", "sink-inputs"):
            return "[]"
        if args[:1] == ("load-module",):
            return "42\n"
        if args[:3] == ("list", "short", "modules"):
            policy = "3\tmodule-bluetooth-policy\ta2dp_source=false\n"
            return (
                policy
                if calls.count(args) == 1
                else policy + "42\tmodule-loopback\tsource=wrong sink=rt5616\n"
            )
        if args[:1] == ("unload-module",):
            return ""
        raise AssertionError(args)

    router = PulseAudioRouter(runner=pactl)
    with pytest.raises(BackendUnavailable, match="readback"):
        await router.open("bt_A", "rt5616", device_id="A")
    # A reused PA index must not unload another application's module.
    assert ("unload-module", "42") not in calls


def test_selected_monitor_index_is_integer_and_actual_sink_is_verified():
    async def run():
        stream_sink = [2]
        loaded = False

        async def pactl(*args):
            nonlocal loaded
            if args == ("--format=json", "list", "sources"):
                return '[{"name":"bt_A","index":3}]'
            if args == ("--format=json", "list", "source-outputs"):
                return "[]"
            if args[0] == "load-module":
                loaded = True
                return "42"
            if args == ("list", "short", "modules"):
                return (
                    "3\tmodule-bluetooth-policy\ta2dp_source=false\n"
                    "42\tmodule-loopback\tsource=bt_A sink=rt5616 source_dont_move=true "
                    "sink_dont_move=true sink_input_properties=light_belt.route_owner=A\n"
                )
            if args == ("--format=json", "list", "sinks"):
                return '[{"name":"rt5616","index":2,"monitor_source":"rt5616.monitor"}]'
            if args == ("--format=json", "list", "sink-inputs"):
                return json.dumps(
                    [{"owner_module": 42, "index": 7, "sink": stream_sink[0]}] if loaded else []
                )
            raise AssertionError(args)

        router = PulseAudioRouter(runner=pactl)
        await router.open("bt_A", "rt5616", device_id="A")
        assert (await router.route_details("42"))["sink_input_index"] == 7
        stream_sink[0] = 9
        with pytest.raises(BackendUnavailable, match="selected sink"):
            await router.route_details("42")

    asyncio.run(run())


async def _record(events, value):
    events.append(value)


async def _noop(_value):
    return None


def test_route_failure_with_confirmed_clear_output_restores_program():
    class ClearBackend(Backend):
        async def assert_no_phone_route(self):
            return None

    async def exercise():
        backend = ClearBackend()
        backend.speaker_active["a"] = False
        gates = []
        system = AudioSystem(backend, gate_mpv=lambda value: _record(gates, value))
        try:
            await system.start()
            backend.fail_open = True
            backend.speaker_active["a"] = True
            with pytest.raises(BackendUnavailable, match="open failed"):
                await system.set_speaker("a")
            assert gates[-1] is False
            assert system.snapshot()["speaker"]["status"] == "fault"
            await backend.callbacks()
            assert backend.calls == [("open", "a")]
            assert gates[-1] is False
        finally:
            await system.close()

    asyncio.run(exercise())


def test_same_signature_route_failure_is_retried_after_cooldown(monkeypatch):
    monkeypatch.setattr("host_services.bluetooth._ROUTE_FAILURE_RETRY_SECONDS", 0)

    async def exercise():
        backend = Backend()
        backend.speaker_active = {"a": False, "b": False}
        gates = []
        system = AudioSystem(backend, gate_mpv=lambda value: _record(gates, value))
        try:
            await system.start()
            backend.fail_open = True
            backend.speaker_active["a"] = True
            with pytest.raises(BackendUnavailable, match="open failed"):
                await system.set_speaker("a")
            assert backend.calls == [("open", "a")]

            backend.fail_open = False
            await backend.callbacks()
            assert backend.calls == [("open", "a"), ("open", "a")]
            assert system.snapshot()["speaker"]["status"] == "routed"
            assert gates[-1] is True
        finally:
            await system.close()

    asyncio.run(exercise())


def test_active_phone_open_failure_during_boot_preserves_bluetooth_service(monkeypatch):
    monkeypatch.setattr("host_services.bluetooth._ROUTE_FAILURE_RETRY_SECONDS", 0)

    async def exercise():
        backend = Backend()
        backend.fail_open = True
        system = AudioSystem(backend, gate_mpv=_noop)
        try:
            await system.start()
            assert system.software_status()["ready"]
            assert system.snapshot()["speaker"]["status"] == "fault"
            backend.fail_open = False
            await backend.callbacks()
            assert system.snapshot()["speaker"]["status"] == "routed"
            assert backend.calls == [("open", "a"), ("open", "a")]
        finally:
            await system.close()

    asyncio.run(exercise())


def test_stale_avrcp_playing_status_does_not_keep_an_idle_transport_routed():
    async def exercise():
        backend = Backend()
        gates = []
        system = AudioSystem(backend, gate_mpv=lambda value: _record(gates, value))
        try:
            await system.start()
            backend.devices[0].update(transport_state="idle", player_status="playing")
            backend.speaker_active["a"] = False
            await backend.callbacks()
            assert system.snapshot()["speaker"]["status"] == "routed"
            system._release_deadline = asyncio.get_running_loop().time() - 1
            await backend.callbacks()
            assert system.snapshot()["speaker"]["status"] == "idle"
            assert gates[-1] is False
        finally:
            await system.close()

    asyncio.run(exercise())


def test_pending_transport_does_not_claim_the_speaker_even_with_a_source():
    async def exercise():
        backend = Backend()
        backend.devices[0].update(transport_state="pending", player_status="playing")
        system = AudioSystem(backend, gate_mpv=_noop)
        try:
            await system.start()
            assert system.snapshot()["speaker"]["status"] == "idle"
            assert backend.calls == []
        finally:
            await system.close()

    asyncio.run(exercise())


def test_missing_bluez_at_start_can_release_program_with_live_pulse_proof():
    class NoBluez(Backend):
        async def start(self, callbacks):
            raise BackendUnavailable("BlueZ daemon is down")

        async def assert_no_phone_route(self):
            return None

        async def program_audio_facts(self):
            return {"audio_output_available": True, "audio_output": {"available": True}}

    async def exercise():
        gates = []
        system = AudioSystem(NoBluez(), gate_mpv=lambda value: _record(gates, value))
        try:
            await system.start()
            assert gates == [True, False]
            assert system.snapshot()["audio_output_available"] is True
            assert system.software_status()["reason"] == "BlueZ daemon is down"
        finally:
            await system.close()

    asyncio.run(exercise())


@pytest.mark.parametrize(("loopback", "blocked"), [
    ("", False),
    ("3\tmodule-loopback\tsource=alsa_input.mic sink=speakers", False),
    ("3\tmodule-loopback\tsink=speakers", True),
    ("3\tmodule-loopback\tsource=4 sink=speakers", True),
    ("3\tmodule-loopback\tsource=bluez_source.A.a2dp_source sink=speakers", True),
    ("3\tmodule-loopback\tsource=bluez_source.A.a2dp_source "
     "sink_input_properties=light_belt.route_owner=A sink=speakers", True),
])
def test_pulse_requires_absence_of_competing_loopback_to_release_program(loopback, blocked):
    async def runner(*args):
        if args == ("--format=json", "list", "sources"):
            return '[{"name":"alsa_input.mic","index":1},{"name":"bluez_source.A.a2dp_source","index":2}]'
        if args == ("--format=json", "list", "source-outputs"):
            if "source=alsa_input.mic" in loopback:
                return '[{"owner_module":3,"source":1}]'
            if "source=bluez_source." in loopback:
                return '[{"owner_module":3,"source":2}]'
            return '[]'
        if args == ("list", "short", "modules"):
            if not loopback:
                return ""
            return "3\tmodule-loopback\t" + loopback.partition("\tmodule-loopback\t")[2]
        if args == ("--format=json", "list", "sinks"):
            return '[{"name":"speakers","index":4}]'
        if args == ("--format=json", "list", "sink-inputs"):
            return '[{"owner_module":3,"sink":4}]' if loopback else '[]'
        raise AssertionError(args)

    router = PulseAudioRouter(runner=runner)
    if blocked:
        with pytest.raises(BackendUnavailable):
            asyncio.run(router.assert_no_phone_route(target_sink="speakers"))
    else:
        asyncio.run(router.assert_no_phone_route(target_sink="speakers"))


def test_unrelated_playback_sink_does_not_block_program_audio():
    async def runner(*args):
        if args == ("--format=json", "list", "sources"):
            return '[{"name":"bluez_source.A.a2dp_source","index":2}]'
        if args == ("--format=json", "list", "source-outputs"):
            return '[{"owner_module":3,"source":2}]'
        if args == ("list", "short", "modules"):
            return "3\tmodule-loopback\tsource=bluez_source.A.a2dp_source sink=hdmi\n"
        if args == ("--format=json", "list", "sink-inputs"):
            return '[{"owner_module":3,"sink":8}]'
        if args == ("get-default-sink",):
            return "speakers\n"
        if args == ("--format=json", "list", "sinks"):
            return '[{"name":"speakers","index":4},{"name":"hdmi","index":8}]'
        raise AssertionError(args)

    asyncio.run(PulseAudioRouter(runner=runner).assert_no_phone_route())


def test_explicit_target_sink_is_used_when_system_default_differs():
    async def runner(*args):
        if args == ("--format=json", "list", "sources"):
            return '[{"name":"bluez_source.A.a2dp_source","index":2}]'
        if args == ("--format=json", "list", "source-outputs"):
            return '[{"owner_module":3,"source":2}]'
        if args == ("list", "short", "modules"):
            return "3\tmodule-loopback\tsource=bluez_source.A.a2dp_source sink=default\n"
        if args == ("--format=json", "list", "sink-inputs"):
            return '[{"owner_module":3,"sink":8}]'
        if args == ("--format=json", "list", "sinks"):
            return '[{"name":"default","index":8},{"name":"selected","index":4}]'
        raise AssertionError(args)

    router = PulseAudioRouter(runner=runner)
    asyncio.run(router.assert_no_phone_route(target_sink="selected"))


def test_linked_client_uses_native_pactl_string_id():
    async def runner(*args):
        return {
            ("--format=json", "list", "sinks"): '[{"index": 4, "name": "selected"}]',
            ("--format=json", "list", "sources"): '[{"index": 2, "name": "bluez_source.A"}]',
            ("--format=json", "list", "sink-inputs"): '[{"client": "7", "sink": 4}]',
            ("--format=json", "list", "source-outputs"): '[{"client": "7", "source": 2}]',
            ("list", "short", "modules"): "",
        }[args]

    with pytest.raises(AudioPolicyConflict, match="Bluetooth capture"):
        asyncio.run(PulseAudioRouter(runner=runner).assert_no_phone_route(target_sink="selected"))


def test_bluetooth_audio_reaches_target_through_another_sink_monitor():
    async def runner(*args):
        if args == ("--format=json", "list", "sources"):
            return ('[{"name":"bluez_source.A.a2dp_source","index":2},'
                    '{"name":"unrelated.monitor","index":9}]')
        if args == ("--format=json", "list", "source-outputs"):
            return '[{"owner_module":3,"source":2},{"owner_module":4,"source":9}]'
        if args == ("list", "short", "modules"):
            return ('3\tmodule-loopback\tsource=bluez_source.A.a2dp_source sink=unrelated\n'
                    '4\tmodule-loopback\tsource=unrelated.monitor sink=selected\n')
        if args == ("--format=json", "list", "sink-inputs"):
            return '[{"owner_module":3,"sink":8},{"owner_module":4,"sink":4}]'
        if args == ("--format=json", "list", "sinks"):
            return ('[{"name":"unrelated","index":8,"monitor_source":"unrelated.monitor"},'
                    '{"name":"selected","index":4}]')
        raise AssertionError(args)

    with pytest.raises(BackendUnavailable):
        asyncio.run(PulseAudioRouter(runner=runner).assert_no_phone_route(target_sink="selected"))


def test_bluetooth_audio_reaches_target_through_combined_sink():
    async def runner(*args):
        return {
            ("--format=json", "list", "sinks"): (
                '[{"index":4,"name":"selected"},{"index":8,"name":"combined","owner_module":5}]'
            ),
            ("--format=json", "list", "sources"): '[{"index":2,"name":"bluez_source.A"}]',
            ("--format=json", "list", "sink-inputs"): '[{"owner_module":"5","sink":4},{"owner_module":"3","sink":8}]',
            ("--format=json", "list", "source-outputs"): '[{"owner_module":"3","source":2}]',
            ("list", "short", "modules"): "3\tmodule-loopback\t\n5\tmodule-combine-sink\tslaves=selected\n",
        }[args]

    with pytest.raises(AudioPolicyConflict, match="Bluetooth capture"):
        asyncio.run(PulseAudioRouter(runner=runner).assert_no_phone_route(target_sink="selected"))


@pytest.mark.parametrize("destination", [4, 8])
def test_graph_inspection_rechecks_endpoint_change_without_treating_volume_as_competition(destination):
    observed_sink = 8

    async def runner(*args):
        nonlocal observed_sink
        if args == ("--format=json", "list", "sink-inputs"):
            rows = [{"index": 9, "owner_module": "3", "sink": observed_sink}]
            router._observe_event("Event 'change' on sink-input #9")
            observed_sink = destination
            return json.dumps(rows)
        return {
            ("--format=json", "list", "sinks"): '[{"index":4,"name":"selected"},{"index":8,"name":"other"}]',
            ("--format=json", "list", "sources"): '[{"index":2,"name":"bluez_source.A"}]',
            ("--format=json", "list", "source-outputs"): '[{"owner_module":"3","source":2}]',
            ("list", "short", "modules"): "3\tmodule-loopback\t\n",
        }[args]

    router = PulseAudioRouter(runner=runner)
    if destination == 4:
        with pytest.raises(AudioPolicyConflict, match="Bluetooth capture"):
            asyncio.run(router.assert_no_phone_route(target_sink="selected"))
    else:
        asyncio.run(router.assert_no_phone_route(target_sink="selected"))


def test_preflight_rechecks_prerequisite_without_periodically_gating_program():
    class RecoveringBackend(Backend):
        ready = False

        async def preflight_speaker_route(self, _device):
            if not self.ready:
                raise BackendUnavailable("target output is unavailable")

        async def assert_no_phone_route(self):
            pass

    async def run():
        backend = RecoveringBackend()
        gates = []
        system = AudioSystem(backend, gate_mpv=lambda value: _record(gates, value))
        await system.start()
        try:
            assert gates == [True, False]
            for _ in range(5):
                await backend.callbacks()
            assert not backend.calls
            assert gates == [True, False]
            backend.ready = True
            await backend.callbacks()
            assert backend.calls == [("open", "a")]
            assert gates == [True, False, True]
        finally:
            await system.close()

    asyncio.run(run())


def test_route_conflict_after_preflight_retries_when_fresh_preflight_proves_clear():
    class ConflictBackend(Backend):
        conflict = False
        injected = False

        async def preflight_speaker_route(self, _device):
            if self.conflict:
                raise AudioPolicyConflict("foreign route is still present")

        async def set_speaker_route(self, device_id):
            if not self.injected:
                self.injected = self.conflict = True
                self.calls.append(("race", device_id))
                raise AudioPolicyConflict("foreign route appeared after preflight")
            return await super().set_speaker_route(device_id)

        async def assert_no_phone_route(self):
            if self.conflict:
                raise AudioPolicyConflict("foreign route is still present")

    async def run():
        backend = ConflictBackend()
        backend.speaker_active["a"] = False
        gates = []
        system = AudioSystem(backend, gate_mpv=lambda value: _record(gates, value))
        await system.start()
        try:
            backend.speaker_active["a"] = True
            with pytest.raises(BackendUnavailable, match="appeared after preflight"):
                await system.set_speaker("a")
            for _ in range(3):
                await backend.callbacks()
            assert backend.calls == [("race", "a")]
            backend.conflict = False
            await backend.callbacks()
            assert backend.calls == [("race", "a"), ("open", "a")]
            assert system.snapshot()["speaker"]["device"] == "a"
            assert gates[-1] is True
        finally:
            await system.close()

    asyncio.run(run())


def test_phone_recording_without_playback_is_safe_even_with_invalid_bluetooth_policy():
    async def runner(*args):
        return {
            ("list", "short", "modules"): (
                "3\tmodule-bluetooth-policy\ta2dp_source=true\n1\tmodule-native-protocol-unix\t\n"
            ),
            ("--format=json", "list", "sources"): '[{"name":"bluez_source.A.a2dp_source","index":2}]',
            ("--format=json", "list", "source-outputs"): '[{"owner_module":"1","client":"7","source":2}]',
            ("--format=json", "list", "sink-inputs"): '[{"owner_module":"1","client":"8","sink":4}]',
            ("get-default-sink",): "speakers\n",
            ("--format=json", "list", "sinks"): '[{"name":"speakers","index":4}]',
        }[args]

    router = PulseAudioRouter(runner=runner)
    with pytest.raises(BackendUnavailable):
        asyncio.run(router.assert_exclusive_policy())
    asyncio.run(router.assert_no_phone_route())


def test_failed_bluez_startup_cleanup_does_not_invalidate_unstarted_pulse_monitor():
    async def run():
        router = PulseAudioRouter()
        for _ in range(3):
            await router.stop_monitor()
        assert router.generation == 0

    asyncio.run(run())


def test_subscription_ignores_introspection_clients_but_tracks_streams():
    async def run():
        delivered = asyncio.Event()
        updates = []

        async def subscription():
            for event in ("Event 'new' on client #4", "Event 'remove' on client #4",
                          "Event 'new' on sink-input #21"):
                yield event
            await asyncio.Event().wait()

        async def changed():
            updates.append(True)
            if router.flow_generation("sink-input", 21):
                delivered.set()

        router = PulseAudioRouter(subscriber=subscription)
        await router.start_monitor(changed)
        try:
            await asyncio.wait_for(delivered.wait(), 1)
            assert updates == [True]
        finally:
            await router.stop_monitor()

    asyncio.run(run())
