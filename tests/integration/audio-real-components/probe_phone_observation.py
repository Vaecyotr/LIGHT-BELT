import asyncio
import os
from contextlib import contextmanager

from dbus_next.errors import DBusError

from host_services.bluetooth import AudioSystem
from host_services.bluez_backend import ADAPTER_IFACE, DEVICE_IFACE, LinuxBluezBackend


@contextmanager
def unavailable_queries():
    # 已建立的订阅和音频流继续用原连接，只有新启动的 pactl 进程无法查询。
    original = os.environ["PULSE_SERVER"]
    os.environ["PULSE_SERVER"] = "unix:/tmp/light-belt-no-such-server.sock"
    try:
        yield
    finally:
        os.environ["PULSE_SERVER"] = original


async def check_admission():
    backend = LinuxBluezBackend(phone_pairing=True)
    backend._dbus = (None, None, DBusError)
    backend._agent_registered = True
    adapter = "/org/bluez/hci0"
    target = adapter + "/dev_00_11_22_33_44_55"
    peer = adapter + "/dev_AA_BB_CC_DD_EE_FF"
    backend._objects = {
        adapter: {ADAPTER_IFACE: {"Powered": True, "Pairable": True, "Discoverable": True}},
        target: {DEVICE_IFACE: {"Address": "00:11:22:33:44:55", "Paired": True}},
        peer: {DEVICE_IFACE: {"Address": "AA:BB:CC:DD:EE:FF", "Paired": True, "Connected": True}},
    }

    async def rejected(path):
        try:
            await backend._challenge(path, "authorize", None)
        except DBusError as exc:
            assert exc.type == "org.bluez.Error.Rejected"
        else:
            raise AssertionError("unexpected pairing admission")

    await rejected(target)
    backend._pair_window_active = True
    backend._phone_deadline = asyncio.get_running_loop().time() + 60
    await backend._challenge(target, "authorize", None)
    assert set(backend._incoming_reservations) == {"00:11:22:33:44:55"}
    await rejected(adapter + "/dev_BB_BB_CC_DD_EE_FF")
    assert backend._objects[peer][DEVICE_IFACE]["Connected"]
    await backend._owner_changed(False)
    assert not backend._incoming_reservations
    await rejected(target)
    print("Agent admission inputs: closed, paired inbound, capacity, owner loss passed")


async def check_audio():
    backend = LinuxBluezBackend(sink="rt5616")
    router = backend.router
    gates = asyncio.Queue()
    system = AudioSystem(backend, gate_mpv=gates.put)
    await router.start_monitor(asyncio.Event().set)
    device = "00:11:22:33:44:55"
    backend._sources[device] = "decoy.monitor"
    facts = {"devices": [{"id": device, "connected": True, "transport_state": "active",
                          "source_available": True}], "available": True}
    try:
        system._route = await backend.set_speaker_route(device)
        await asyncio.sleep(0.5)
        await system._reconcile_locked(facts)
        assert gates.get_nowait() is True
        initial = system.snapshot()
        assert initial["speaker"]["status"] == "routed", initial
        route = initial["speaker"]["route"]
        target = initial["digital_target"]
        assert target and target["monitor_stream"] == route["sink_input_index"]
        assert router.output_revision is not None
        with unavailable_queries():
            await system._reconcile_locked(facts)
            assert system.snapshot()["digital_target"] == target
            await system._reconcile_locked(facts)
            assert system.snapshot()["digital_target"] is None
        await system._reconcile_locked(facts)
        assert system.snapshot()["digital_target"] == target
        await router._run("unload-module", route["module_id"])
        await asyncio.sleep(0.2)
        with unavailable_queries():
            await system._reconcile_locked(facts)
            assert system.snapshot()["digital_target"] is None
        assert not await router.loopback_capture(route)
        print("PA phone: verified stream retained on isolated read error, revoked on repeated error or unload")
        await backend.close_speaker_route()
        system._route = None
        idle = {"devices": []}
        await system._reconcile_locked(idle)
        assert gates.get_nowait() is False
        with unavailable_queries():
            await system._reconcile_locked(idle)
            assert gates.empty()
            await system._reconcile_locked(idle)
            assert gates.get_nowait() is True
        await system._reconcile_locked(idle)
        assert gates.get_nowait() is False
        await router.stop_monitor()
        with unavailable_queries():
            await system._reconcile_locked(idle)
            assert gates.get_nowait() is True
        print("PA program: unchanged, repeated failure, recovery, subscription loss passed")
    finally:
        await backend.close_speaker_route()
        await router.stop_monitor()


async def main():
    await check_admission()
    await check_audio()


if __name__ == "__main__":
    asyncio.run(main())
