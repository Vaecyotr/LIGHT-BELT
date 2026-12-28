import asyncio

import pytest

from host_services.bluez_backend import LinuxBluezBackend, DEVICE_IFACE
from host_services.bluetooth import BackendUnavailable


def test_confirm_is_bound_to_operation_and_shows_leading_zeroes():
    async def run():
        backend = LinuxBluezBackend(bus=object())
        device = "/org/bluez/hci0/dev_00_11_22_33_44_55"
        backend._objects[device] = {
            DEVICE_IFACE: {"Address": "00:11:22:33:44:55", "Paired": True}
        }

        class Rejected(Exception):
            pass

        backend._dbus = (None, None, Rejected)
        backend._pair_devices["op-1"] = "00:11:22:33:44:55"
        pending = asyncio.create_task(backend._challenge(device, "confirm", "004281"))
        await asyncio.sleep(0)
        (challenge,) = backend._challenges.values()
        assert challenge["value"] == "004281"
        backend._pair_devices.clear()
        await backend.answer_challenge(challenge["id"], challenge["device_id"], True, None)
        with pytest.raises(Rejected):
            await pending
        assert not backend._challenges

    asyncio.run(run())


def test_outbound_pair_challenge_survives_add_window_invalidation():
    async def run():
        backend = LinuxBluezBackend(bus=object())
        device = "/org/bluez/hci0/dev_00_11_22_33_44_55"
        address = "00:11:22:33:44:55"
        backend._objects[device] = {DEVICE_IFACE: {"Address": address}}
        backend._dbus = (None, None, RuntimeError)
        backend._pair_devices["out-1"] = address
        pending = asyncio.create_task(backend._challenge(device, "confirm", "004281"))
        await asyncio.sleep(0)
        challenge = next(iter(backend._challenges.values()))
        backend._invalidate_challenges(
            lambda item: item.get("operation_id") is None
        )
        assert challenge["operation_id"] == "out-1"
        await backend.answer_challenge(challenge["id"], address, True, None)
        assert await pending is None

    asyncio.run(run())


def test_stale_challenge_returns_expired_or_unavailable_error():
    async def run():
        backend = LinuxBluezBackend(bus=object())
        with pytest.raises(BackendUnavailable, match="expired or unavailable"):
            await backend.answer_challenge("old", "00:11:22:33:44:55", True, None)

    asyncio.run(run())


def test_active_outbound_pair_does_not_require_pairing_window():
    async def run():
        backend = LinuxBluezBackend(bus=object())
        backend._device_path = lambda _device: "/org/bluez/hci0/dev_00_11_22_33_44_55"
        completed = asyncio.Event()

        async def pair_transaction(_device, _path):
            completed.set()

        backend._pair_transaction = pair_transaction
        await backend.pair("00:11:22:33:44:55", "op-1")
        await asyncio.wait_for(completed.wait(), timeout=1)
        assert backend._pair_window_previous is None
        await asyncio.sleep(0)
        await backend.close()

    asyncio.run(run())


def test_idle_phone_connects_without_an_active_pa_source():
    async def run():
        backend = LinuxBluezBackend(bus=object())
        path = "/org/bluez/hci0/dev_00_11_22_33_44_55"
        device_id = "00:11:22:33:44:55"
        backend._objects[path] = {
            DEVICE_IFACE: {"Address": device_id, "Connected": False}
        }

        async def call(destination, device, interface, command):
            assert device == path and command == "Connect"
            backend._objects[path][DEVICE_IFACE]["Connected"] = True

        async def refresh():
            return None

        backend._call = call
        backend._read_bluez_objects = refresh
        await backend.connect(device_id)
        assert backend._device_props(device_id)["Connected"]
        assert backend._source_for(device_id) is None

    asyncio.run(run())


def test_pair_done_from_old_task_cannot_remove_replacement_operation_owner():
    async def run():
        backend = LinuxBluezBackend(bus=object())
        old_task = asyncio.create_task(asyncio.sleep(0))
        new_task = asyncio.create_task(asyncio.sleep(10))
        await old_task
        backend._pair_tasks["same-id"] = new_task
        backend._pair_devices["same-id"] = "new-device"
        backend._pair_done("same-id", old_task)
        await asyncio.sleep(0)
        assert backend._pair_tasks["same-id"] is new_task
        assert backend._pair_devices["same-id"] == "new-device"
        new_task.cancel()
        await asyncio.gather(new_task, return_exceptions=True)

    asyncio.run(run())


def test_blueZ_owner_reacquisition_registers_the_agent_again():
    async def run():
        backend = LinuxBluezBackend(bus=object())
        backend._started = True
        calls = []

        class Manager:
            async def call_register_agent(self, path, capability):
                calls.append(("register", path, capability))

            async def call_request_default_agent(self, path):
                calls.append(("default", path))

        async def interface(_destination, _path, _name):
            return Manager()

        async def read_objects():
            return None

        backend._interface = interface
        backend._read_objects = read_objects
        await backend._owner_changed(True)
        await asyncio.wait_for(backend._agent_retry_task, timeout=2)

        assert backend._owner is True
        assert backend._agent_registered is True
        assert calls == [
            ("register", "/org/light_belt/agent", "KeyboardDisplay"),
            ("default", "/org/light_belt/agent"),
        ]
        await backend.close()

    asyncio.run(run())


def test_agent_release_retries_registration_without_waiting_for_name_owner_change():
    async def run():
        backend = LinuxBluezBackend(bus=object())
        backend._started = True
        calls = []

        class Manager:
            async def call_register_agent(self, *_args):
                calls.append("register")

            async def call_request_default_agent(self, *_args):
                calls.append("default")

        async def interface(*_args):
            return Manager()

        async def read_objects():
            return None

        backend._interface = interface
        backend._read_objects = read_objects
        backend._agent_released()
        assert backend._agent_registered is False
        await asyncio.wait_for(backend._agent_retry_task, timeout=2)
        assert backend._owner
        assert calls == ["register", "default"]
        await backend.close()

    asyncio.run(run())


def test_cancelled_challenge_cannot_be_answered_late():
    async def run():
        backend = LinuxBluezBackend(bus=object())
        device = "/org/bluez/hci0/dev_00_11_22_33_44_55"
        backend._objects[device] = {
            DEVICE_IFACE: {"Address": "00:11:22:33:44:55", "Paired": True}
        }

        class Rejected(Exception):
            pass

        backend._dbus = (None, None, Rejected)
        backend._pair_window_active = True
        backend._objects["/org/bluez/hci0"] = {
            "org.bluez.Adapter1": {"Powered": True, "Pairable": True}
        }
        pending = asyncio.create_task(backend._challenge(device, "confirm", "000042"))
        await asyncio.sleep(0)
        challenge_id = next(iter(backend._challenges))
        backend._cancel_challenges()
        with pytest.raises(BackendUnavailable, match="unavailable"):
            await backend.answer_challenge(challenge_id, "00:11:22:33:44:55", True, None)
        with pytest.raises(Rejected):
            await pending

    asyncio.run(run())


def test_admission_generation_tracks_bluez_owner_transitions_and_adapter():
    async def run():
        backend = LinuxBluezBackend(bus=object())
        assert backend._owner_generation == 0
        backend._objects["/org/bluez/hci1"] = {
            "org.bluez.Adapter1": {"Powered": True}
        }
        assert backend._adapter_path() == "/org/bluez/hci1"
        await backend._owner_changed(False)
        assert backend._owner_generation == 1
        await backend._owner_changed(False)
        assert backend._owner_generation == 1
        await backend._owner_changed(True)
        assert backend._owner_generation == 2
        await backend.close()

    asyncio.run(run())


def test_successful_idle_pairing_releases_inbound_capacity_reservation():
    async def run():
        backend = LinuxBluezBackend(bus=object())
        device = "/org/bluez/hci0/dev_00_11_22_33_44_55"
        backend._incoming_reservations["00:11:22:33:44:55"] = {
            "path": device,
            "owner_generation": 0,
            "started": 10.0,
            "paired": False,
        }

        async def call(*_args):
            return {
                device: {DEVICE_IFACE: {
                    "Address": "00:11:22:33:44:55",
                    "Paired": True,
                    "Connected": False,
                }}
            }

        backend._call = call
        backend._refresh_sources = lambda: asyncio.sleep(0)
        await backend._read_objects()
        assert not backend._incoming_reservations

    asyncio.run(run())


def test_abandoned_inbound_pair_reservation_expires_after_pair_timeout():
    backend = LinuxBluezBackend(bus=object(), pair_timeout=5)
    backend._incoming_reservations["00:11:22:33:44:55"] = {
        "path": "/org/bluez/hci0/dev_00_11_22_33_44_55",
        "owner_generation": 0,
        "started": 1.0,
        "paired": False,
    }
    backend._expire_incoming_reservations()
    assert not backend._incoming_reservations


def test_same_adapter_pairability_change_is_closed_again_without_overriding_host_window():
    async def run():
        backend = LinuxBluezBackend(bus=object())
        adapter = "/org/bluez/hci0"
        backend._objects[adapter] = {
            "org.bluez.Adapter1": {
                "Powered": True,
                "Pairable": False,
                "Discoverable": False,
            }
        }
        closes = []

        async def close_window(enabled):
            assert enabled is False
            closes.append(adapter)
            props = backend._objects[adapter]["org.bluez.Adapter1"]
            props.update(Pairable=False, Discoverable=False)

        backend._set_pairing_window = close_window
        await backend._ensure_pairing_guard()
        backend._objects[adapter]["org.bluez.Adapter1"].update(
            Pairable=True, Discoverable=True
        )
        await backend._ensure_pairing_guard()
        assert closes == [adapter, adapter]
        assert backend._objects[adapter]["org.bluez.Adapter1"]["Powered"] is True
        assert backend._pair_window_previous == (False, False)

        backend._pair_window_previous = (False, False)
        backend._pair_window_active = True
        backend._objects[adapter]["org.bluez.Adapter1"].update(
            Pairable=True, Discoverable=True
        )
        await backend._ensure_pairing_guard()
        assert closes == [adapter, adapter]

    asyncio.run(run())


def test_previously_paired_device_can_complete_user_confirmed_repair():
    async def run():
        backend = LinuxBluezBackend(bus=object())
        device = "/org/bluez/hci0/dev_00_11_22_33_44_55"
        address = "00:11:22:33:44:55"
        backend._objects[device] = {
            DEVICE_IFACE: {"Address": address, "Paired": True}
        }
        backend._dbus = (None, None, RuntimeError)
        backend._pair_devices["repair-1"] = address
        pending = asyncio.create_task(
            backend._challenge(device, "confirm", "004281")
        )
        await asyncio.sleep(0)
        challenge = next(iter(backend._challenges.values()))
        assert address not in backend._incoming_reservations
        await backend.answer_challenge(challenge["id"], address, True, None)
        assert await pending is None
        assert not backend._incoming_reservations

    asyncio.run(run())


def test_stale_denial_callback_cannot_release_new_attempt_reservation():
    async def run():
        backend = LinuxBluezBackend(bus=object())
        device = "/org/bluez/hci0/dev_00_11_22_33_44_55"
        address = "00:11:22:33:44:55"
        backend._objects[device] = {
            DEVICE_IFACE: {"Address": address, "Paired": False}
        }

        class Rejected(Exception):
            pass

        backend._dbus = (None, None, Rejected)
        backend._pair_window_previous = (False, False)
        backend._pair_window_active = True
        backend._objects["/org/bluez/hci0"] = {
            "org.bluez.Adapter1": {"Pairable": True, "Powered": True}
        }
        old = asyncio.create_task(backend._challenge(device, "confirm", None))
        await asyncio.sleep(0)
        old_reservation = backend._incoming_reservations[address]
        backend._invalidate_challenges(lambda _challenge: True)
        new = asyncio.create_task(backend._challenge(device, "confirm", None))
        await asyncio.sleep(0)
        assert backend._incoming_reservations[address] is old_reservation
        backend._incoming_reservations[address] = {
            **old_reservation,
            "started": old_reservation["started"] + 1,
        }
        new_reservation = backend._incoming_reservations[address]
        with pytest.raises(Rejected):
            await old
        assert backend._incoming_reservations[address] is new_reservation
        backend._invalidate_challenges(lambda _challenge: True)
        with pytest.raises(Rejected):
            await new

    asyncio.run(run())


def test_power_or_bluez_owner_loss_ends_authorized_pairing_window():
    async def run():
        backend = LinuxBluezBackend(bus=object())
        adapter = "/org/bluez/hci0"
        backend._objects[adapter] = {
            "org.bluez.Adapter1": {"Powered": False}
        }
        backend._pair_window_active = True
        backend._pair_window_previous = (False, False)
        backend._last_discovery = True
        challenge = asyncio.get_running_loop().create_future()
        backend._challenges["inflight"] = {"operation_id": None}
        backend._challenge_waiters["inflight"] = challenge
        calls = []

        async def close_window(enabled):
            calls.append(enabled)
            backend._objects[adapter]["org.bluez.Adapter1"].update(
                Pairable=False, Discoverable=False
            )

        backend._set_pairing_window = close_window
        await backend._ensure_pairing_guard()
        assert not backend._pair_window_active
        assert not backend._last_discovery
        assert "inflight" not in backend._challenges
        assert await challenge == (False, None)
        backend._objects[adapter]["org.bluez.Adapter1"]["Powered"] = True
        await backend._ensure_pairing_guard()
        assert calls == [False]
        assert backend._pair_window_active is False

        backend._pair_window_active = True
        backend._last_discovery = True
        await backend._owner_changed(False)
        assert backend._pair_window_active is False
        assert backend._last_discovery is False
        assert backend._owner_generation == 1

    asyncio.run(run())


def test_paired_inbound_challenge_still_requires_host_window_and_capacity():
    async def run():
        backend = LinuxBluezBackend(bus=object(), max_connections=1)
        device = "/org/bluez/hci0/dev_00_11_22_33_44_55"
        address = "00:11:22:33:44:55"
        backend._objects[device] = {
            DEVICE_IFACE: {"Address": address, "Paired": True}
        }

        class Rejected(Exception):
            pass

        backend._dbus = (None, None, Rejected)
        with pytest.raises(Rejected, match="window is closed"):
            await backend._challenge(device, "confirm", None)

        backend._pair_window_active = True
        backend._objects["/org/bluez/hci0"] = {
            "org.bluez.Adapter1": {"Powered": True, "Pairable": True}
        }
        backend._objects["/org/bluez/hci0/dev_AA_BB_CC_DD_EE_FF"] = {
            DEVICE_IFACE: {"Address": "AA:BB:CC:DD:EE:FF", "Connected": True}
        }
        with pytest.raises(Rejected, match="capacity is full"):
            await backend._challenge(device, "confirm", None)

    asyncio.run(run())


def test_bluez_unique_owner_replacement_advances_admission_generation():
    async def run():
        backend = LinuxBluezBackend(bus=object())
        await backend._owner_changed(True, ":1.42")
        first = backend._owner_generation
        await backend._owner_changed(True, ":1.73")
        assert backend._owner_generation == first + 1

    asyncio.run(run())
