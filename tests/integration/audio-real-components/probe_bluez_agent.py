"""Run Host's exported Agent1 over a private real bus with emulated BlueZ objects."""

import asyncio
import os

from dbus_next import Message, MessageType, PropertyAccess
from dbus_next.aio import MessageBus
from dbus_next.service import ServiceInterface, dbus_property, method

from host_services.bluez_backend import AGENT_PATH, LinuxBluezBackend


ADAPTER = "/org/bluez/hci0"
PHONE = ADAPTER + "/dev_00_00_00_00_00_01"
ADDRESS = "00:00:00:00:00:01"


class Manager(ServiceInterface):
    def __init__(self):
        super().__init__("org.bluez.AgentManager1")
        self.default = None

    @method()
    def RegisterAgent(self, path: "o", capability: "s"):
        assert path == AGENT_PATH and capability == "KeyboardDisplay"

    @method()
    def RequestDefaultAgent(self, path: "o"):
        self.default = path

    @method()
    def UnregisterAgent(self, path: "o"):
        assert path == self.default
        self.default = None


class Adapter(ServiceInterface):
    def __init__(self):
        super().__init__("org.bluez.Adapter1")
        self.pairable = False
        self.discoverable = False

    @dbus_property(access=PropertyAccess.READ)
    def Powered(self) -> "b":
        return True

    @dbus_property()
    def Pairable(self) -> "b":
        return self.pairable

    @Pairable.setter
    def Pairable(self, value: "b"):
        self.pairable = value
        self.emit_properties_changed({"Pairable": value})

    @dbus_property()
    def Discoverable(self) -> "b":
        return self.discoverable

    @Discoverable.setter
    def Discoverable(self, value: "b"):
        self.discoverable = value
        self.emit_properties_changed({"Discoverable": value})


class Device(ServiceInterface):
    def __init__(self):
        super().__init__("org.bluez.Device1")

    @dbus_property(access=PropertyAccess.READ)
    def Address(self) -> "s":
        return ADDRESS

    @dbus_property(access=PropertyAccess.READ)
    def Paired(self) -> "b":
        return True

    @dbus_property(access=PropertyAccess.READ)
    def Connected(self) -> "b":
        return False


async def noop(*_args):
    pass


class UnavailableOutput:
    assert_exclusive_policy = start_monitor = stop_monitor = recover_owned = noop


async def no_sink():
    return {"available": False}


async def exercise():
    os.environ["DBUS_SYSTEM_BUS_ADDRESS"] = os.environ["DBUS_SESSION_BUS_ADDRESS"]
    bus = await MessageBus().connect()
    await bus.request_name("org.bluez")
    manager, adapter = Manager(), Adapter()
    bus.export("/org/bluez", manager)
    bus.export(ADAPTER, adapter)
    bus.export(PHONE, Device())
    backend = LinuxBluezBackend(router=UnavailableOutput())
    backend._check_legacy_services = backend._refresh_sources = noop
    backend._audio_output_observation = no_sink

    def invoke(member, signature, body):
        return bus.call(Message(
            destination=backend.bus.unique_name,
            path=AGENT_PATH,
            interface="org.bluez.Agent1",
            member=member,
            signature=signature,
            body=body,
        ))

    async def challenge():
        call = asyncio.create_task(invoke("RequestConfirmation", "ou", [PHONE, 4271]))
        for _ in range(100):
            if backend._challenges:
                return call, next(iter(backend._challenges))
            if call.done():
                raise AssertionError((await call).body)
            await asyncio.sleep(0.01)
        raise AssertionError("no live Agent1 challenge")

    try:
        await backend.start(noop)
        assert manager.default == AGENT_PATH and not adapter.pairable
        closed = await invoke("RequestConfirmation", "ou", [PHONE, 4271])
        assert closed.message_type == MessageType.ERROR
        assert closed.error_name == "org.bluez.Error.Rejected"
        service = await invoke("AuthorizeService", "os", [PHONE, "0000110b-0000-1000-8000-00805f9b34fb"])
        assert service.message_type == MessageType.METHOD_RETURN

        await backend.set_pairing_window(True)
        assert adapter.pairable and adapter.discoverable
        call, old_id = await challenge()
        assert (await invoke("Cancel", "", [])).message_type == MessageType.METHOD_RETURN
        cancelled = await call
        assert cancelled.message_type == MessageType.ERROR
        assert cancelled.error_name == "org.bluez.Error.Rejected"
        assert old_id not in backend._challenges

        call, new_id = await challenge()
        assert new_id != old_id
        await backend.answer_challenge(new_id, ADDRESS, True, None)
        assert (await call).message_type == MessageType.METHOD_RETURN
        await backend.set_pairing_window(False)
        assert not adapter.pairable and not adapter.discoverable
        assert not backend._incoming_reservations
        print("PRIVATE_DBUS_AGENT1_REPAIR_CANCEL_AND_RETRY_PASS; EMULATED_BLUEZ; NOT HARDWARE VERIFIED")
    finally:
        try:
            await backend.close()
        finally:
            bus.disconnect()


if __name__ == "__main__":
    asyncio.run(exercise())
