"""Linux BlueZ D-Bus Agent and PulseAudio backend.

The module imports dbus-next only when started so non-Linux Host tests can
inject a backend without installing or importing Linux system bindings.
"""

from __future__ import annotations

import asyncio
import json
import logging
import os
import re
import secrets
import sys
import time
from typing import Any, Callable

from .audio_routing import PulseAudioRouter, pulse_volume_positive
from .bluetooth import (
    AUDIO_SINK_STATES,
    AudioObservationUnavailable,
    AudioPolicyConflict,
    RT5616_SINK_PREFIX,
    UNAVAILABLE_PORT_STATES,
    BackendUnavailable,
)


BLUEZ = "org.bluez"
ADAPTER_IFACE = "org.bluez.Adapter1"
DEVICE_IFACE = "org.bluez.Device1"
TRANSPORT_IFACE = "org.bluez.MediaTransport1"
PLAYER_IFACE = "org.bluez.MediaPlayer1"
MEDIA_CONTROL_IFACE = "org.bluez.MediaControl1"
AGENT_MANAGER_IFACE = "org.bluez.AgentManager1"
AGENT_PATH = "/org/light_belt/agent"


class LinuxBluezBackend:
    def __init__(
        self,
        *,
        bus=None,
        router: PulseAudioRouter | None = None,
        sink: str | None = None,
        challenge_timeout: float = 60.0,
        pair_timeout: float = 90.0,
        max_connections: int = 2,
        program_pid: Callable[[], int | None] | None = None,
        require_program_pid: bool = False,
        phone_pairing: bool = False,
    ) -> None:
        if not sys.platform.startswith("linux") and bus is None:
            raise BackendUnavailable("real Bluetooth backend requires Linux")
        self.bus = bus
        self._owns_bus = bus is None
        self.router = router or PulseAudioRouter()
        self.sink = sink or os.environ.get("LIGHT_BELT_AUDIO_SINK")
        self.phone_controls = None
        self.phone_pairing = phone_pairing
        self._phone_deadline = 0.0
        self.challenge_timeout = challenge_timeout
        self.pair_timeout = pair_timeout
        self.max_connections = max_connections
        self.program_pid = program_pid
        self.require_program_pid = require_program_pid
        self._callbacks = None
        self._objects: dict[str, dict[str, dict[str, Any]]] = {}
        self._challenges: dict[str, dict[str, Any]] = {}
        self._challenge_waiters: dict[str, asyncio.Future] = {}
        self._add_window_generation = 0
        self._pair_tasks: dict[str, asyncio.Task] = {}
        self._pair_devices: dict[str, str] = {}
        self._pair_results: dict[str, dict[str, Any]] = {}
        self._agent_interface = None
        self._agent_manager = None
        self._agent_error: str | None = None
        self._agent_registration_lock = asyncio.Lock()
        self._agent_retry_task: asyncio.Task | None = None
        self._owner = True
        self._owner_generation = 0
        self._bluez_owner_name: str | None = None
        self._agent_registered = False
        self._started = False
        self._closing = False
        self._route_device: str | None = None
        self._route: dict[str, Any] | None = None
        self._route_error: str | None = None
        self._policy_error: str | None = None
        self._event_task = None
        self._dirty = False
        self._last_discovery = False
        self._sources: dict[str, str] = {}
        self._source_identities: dict[str, tuple[str, int, int]] = {}
        self._incoming_reservations: dict[str, dict[str, Any]] = {}
        self._pair_window_previous: tuple[bool, bool] | None = None
        self._pair_window_active = False
        self._pairing_window_lock = asyncio.Lock()
        self._guarded_adapter: str | None = None
        self._pairing_guard_error: str | None = None
        self._profile_lock = asyncio.Lock()
        self._profile_attempted: tuple[tuple, int, float] | None = None
        self._audio_infrastructure_error: str | None = None
        self._source_infrastructure_error: str | None = None
        self._verified_output = None

    async def start(self, callbacks) -> None:
        if self._started:
            return
        self._closing = False
        from dbus_next import BusType, Message, Variant
        from dbus_next.aio import MessageBus
        from dbus_next.errors import DBusError
        from dbus_next.service import ServiceInterface, method

        if self.bus is None:
            self.bus = await asyncio.wait_for(
                MessageBus(bus_type=BusType.SYSTEM).connect(), timeout=4,
            )
        self._dbus = (Message, Variant, DBusError)
        self._callbacks = callbacks
        backend = self

        class Agent(ServiceInterface):
            def __init__(self):
                super().__init__("org.bluez.Agent1")

            @method()
            def Release(self):
                backend._agent_released()

            @method()
            async def RequestConfirmation(self, device: "o", passkey: "u"):
                await backend._challenge(device, "confirm", f"{int(passkey):06d}")

            @method()
            async def RequestAuthorization(self, device: "o"):
                await backend._challenge(device, "authorize", None)

            @method()
            async def AuthorizeService(self, device: "o", uuid: "s"):
                if not backend._service_allowed(uuid):
                    raise DBusError(
                        "org.bluez.Error.Rejected", "Service is not allowed"
                    )
                if backend._objects.get(device, {}).get(DEVICE_IFACE, {}).get("Paired"):
                    return
                await backend._challenge(device, "authorize_service", uuid)

            @method()
            async def RequestPinCode(self, device: "o") -> "s":
                answer = await backend._challenge(device, "pin", None)
                return str(answer)

            @method()
            async def RequestPasskey(self, device: "o") -> "u":
                answer = await backend._challenge(device, "passkey", None)
                return int(answer)

            @method()
            def DisplayPinCode(self, device: "o", pincode: "s"):
                backend._display_challenge(device, "display_pin", pincode)

            @method()
            def DisplayPasskey(self, device: "o", passkey: "u", entered: "q"):
                backend._display_challenge(
                    device, "display_passkey", f"{int(passkey):06d}"
                )

            @method()
            def Cancel(self):
                backend._cancel_challenges()

        self._agent_interface = Agent()
        self.bus.export(AGENT_PATH, self._agent_interface)
        await self._call(
            "org.freedesktop.DBus",
            "/org/freedesktop/DBus",
            "org.freedesktop.DBus",
            "AddMatch",
            "s",
            [
                "type='signal',sender='org.bluez',interface='org.freedesktop.DBus.ObjectManager'"
            ],
        )
        await self._call(
            "org.freedesktop.DBus",
            "/org/freedesktop/DBus",
            "org.freedesktop.DBus",
            "AddMatch",
            "s",
            [
                "type='signal',sender='org.bluez',interface='org.freedesktop.DBus.Properties'"
            ],
        )
        await self._call(
            "org.freedesktop.DBus",
            "/org/freedesktop/DBus",
            "org.freedesktop.DBus",
            "AddMatch",
            "s",
            [
                "type='signal',sender='org.freedesktop.DBus',interface='org.freedesktop.DBus',member='NameOwnerChanged'"
            ],
        )
        self.bus.add_message_handler(self._message_handler)
        # Subscribe before taking the initial snapshot; subsequent signals are
        # merged by re-enumeration so startup changes cannot disappear.
        await self.router.assert_exclusive_policy()
        await self._check_legacy_services()
        await self._register_default_agent()
        self._started = True
        await self.router.start_monitor(self._schedule_emit)
        await self._read_objects()
        await self._ensure_pairing_guard()
        output = await self._audio_output_observation()
        self._route = await self.router.recover_owned(
            set(self._sources.values()), {output["sink"]} if output.get("available") else set()
        )
        if self._route:
            self._route_device = self._route["device"]
        await self._emit()

    async def close(self) -> None:
        self._closing = True
        self._callbacks = None
        self._cancel_challenges()
        tasks = [task for task in (
            self._agent_retry_task, self._event_task, *self._pair_tasks.values()
        ) if task is not None and not task.done() and task is not asyncio.current_task()]
        for task in tasks:
            task.cancel()
        try:
            await asyncio.gather(*tasks, return_exceptions=True)
            await self.router.stop_monitor()
            for label, cleanup in (
                ("speaker route", self.close_speaker_route if self._route is not None else None),
                ("pairing window", lambda: self.set_pairing_window(False)
                 if self._owner and (self._pair_window_active or self._adapter_bool("Pairable")
                                     or self._adapter_bool("Discoverable")) else None),
                ("default Agent", lambda: self._agent_manager.call_unregister_agent(AGENT_PATH)
                 if self._agent_manager is not None and self._agent_registered and self._owner else None),
            ):
                if cleanup is not None:
                    try:
                        operation = cleanup()
                        if operation is not None:
                            await asyncio.wait_for(operation, timeout=4)
                    except Exception as exc:
                        logging.getLogger(__name__).warning("BlueZ shutdown %s unconfirmed: %s", label, exc)
        finally:
            self._started = self._owner = self._agent_registered = False
            self._route = self._route_device = self._agent_manager = None
            self._pair_window_previous = self._guarded_adapter = None
            self._pair_window_active = self._last_discovery = False
            self._incoming_reservations.clear()
            self._objects.clear()
            if self.bus is not None:
                if self._agent_interface is not None and hasattr(self.bus, "unexport"):
                    self.bus.unexport(AGENT_PATH, self._agent_interface)
                if hasattr(self.bus, "remove_message_handler"):
                    self.bus.remove_message_handler(self._message_handler)
                if self._owns_bus:
                    bus, self.bus = self.bus, None
                    bus.disconnect()
            self._agent_interface = None

    async def snapshot(self) -> dict[str, Any]:
        if not self._started:
            return {
                "available": False,
                "devices": [],
                "challenges": [],
                "reason": "BlueZ backend is not started",
            }
        try:
            await self._read_objects()
        except AudioObservationUnavailable:
            # 枚举失败时不凭旧地址新建路由。已有路由仍会核实真实采集端。
            self._sources.clear()
            self._source_identities.clear()
        await self._ensure_pairing_guard()
        devices = self._device_snapshot()
        audio_facts = await self.program_audio_facts()
        audio_output = audio_facts["audio_output"]
        try:
            await self.router.assert_exclusive_policy()
            if self._route is not None:
                await self.router.assert_no_phone_route(ignore_owned=True, target_sink=self._route["sink"])
        except AudioPolicyConflict as exc:
            self._policy_error = str(exc)
        except (OSError, BackendUnavailable, asyncio.TimeoutError) as exc:
            self._audio_infrastructure_error = str(exc)
        else:
            self._policy_error = None
        digital_target = None
        digital_error = None
        if self._route_error and not self._source_infrastructure_error:
            try:
                recovered = await self.router.recover_owned(
                    set(self._sources.values()),
                    {audio_output["sink"]} if audio_output.get("available") else set()
                )
                self._route = recovered
                self._route_device = recovered.get("device") if recovered else None
                self._route_error = None
            except BackendUnavailable as exc:
                self._route_error = str(exc)
        if self._route and self._route_device:
            try:
                details = await self.router.route_details(self._route["module_id"])
            except (AudioObservationUnavailable, OSError, TimeoutError) as exc:
                # 读失败不等于模块被替换。仲裁时仍须核对完整播放和采集端。
                digital_error = str(exc)
            except BackendUnavailable as exc:
                # The module index may have been reused by another owner. Do
                # not unload an unverified module or release the mpv gate.
                self._route_error = str(exc)
                self._route = None
                self._route_device = None
            else:
                self._route = dict(self._route, **details)
                if audio_output["available"] and self._route["sink"] != audio_output["sink"]:
                    await self.close_speaker_route()
                else:
                    digital_target = self._phone_pcm_target(self._route, self._route_device)
        else:
            digital_target = audio_facts.get("program_pcm")
            digital_error = audio_facts.get("program_stream_error")
        return {
            "available": bool(self._owner and self._agent_registered
                              and ADAPTER_IFACE in self._objects.get(self._adapter_path(), {})),
            "admission_generation": [self._owner_generation, self._adapter_path()],
            **audio_facts,
            "audio_error": audio_output.get("reason"),
            "digital_audio_error": digital_error or self._source_infrastructure_error,
            "name": self._adapter_name(),
            "powered": self._adapter_bool("Powered"),
            "discovering": self._adapter_bool("Discovering"),
            "pairable": self._adapter_bool("Pairable"),
            "discoverable": self._adapter_bool("Discoverable"),
            "devices": devices,
            "challenges": list(self._challenges.values()),
            "operations": dict(self._pair_results),
            "digital_target": digital_target,
            "reserved_slots": len(self._incoming_reservations),
            "reserved_devices": sorted(self._incoming_reservations),
            "speaker_route": dict(self._route) if self._route else None,
            "route_generation": self.router.generation,
            "route_error": self._route_error,
            "bluetooth_policy_error": self._policy_error,
            "pairing_guard_error": self._pairing_guard_error,
            "controller_state": "fault" if self._pairing_guard_error else (
                "available" if self._adapter_bool("Powered") else "waiting"
            ),
        }

    def software_status(self) -> dict[str, Any]:
        if self._agent_error:
            return {"ready": False, "state": "fault", "reason": self._agent_error}
        if self._policy_error:
            return {"ready": False, "state": "fault", "reason": self._policy_error}
        if self._audio_infrastructure_error:
            return {"ready": False, "state": "initializing", "reason": self._audio_infrastructure_error}
        if self._source_infrastructure_error:
            return {"ready": False, "state": "initializing", "reason": self._source_infrastructure_error}
        if not self._owner or not self._agent_registered:
            return {"ready": False, "state": "initializing", "reason": "BlueZ owner or default Agent is unavailable"}
        return {"ready": True, "state": "ready", "reason": None}

    def bus_disconnected(self) -> bool:
        return self._owns_bus and self.bus is not None and not self.bus.connected

    async def program_audio_facts(self, *, converge: bool = True) -> dict[str, Any]:
        started = time.monotonic()
        generation = self.router.generation
        facts = {"audio_output": {"available": False}, "audio_output_available": False,
                 "program_observed_at": started, "program_pa_generation": generation,
                 "program_stream": None, "program_stream_error": None}
        try:
            server = await self._program_pulse_server() if not converge else None
            output = (await self._audio_output_observation() if converge
                      else await self._audio_output_observation(converge=False))
            sink_index = output.get("index")
            sink_generation = self.router.flow_generation("sink", sink_index)
            facts.update(audio_output=output, audio_output_available=output["available"])
            if self.program_pid is None:
                return facts
            stream = await self._program_stream()
            if not converge:
                if output.get("observation_error"):
                    raise BackendUnavailable(output.get("reason") or "unable to inspect the program sink")
                if await self._program_pulse_server() != server:
                    facts["program_route_changed"] = True
                    raise BackendUnavailable("PulseAudio server or default sink changed during program observation")
                facts["program_pa_cookie"] = server[0]
            if (self.router.generation != generation
                    or self.router.flow_generation("sink", sink_index) != sink_generation
                    or stream is not None and self.router.flow_generation(
                        "sink-input", stream["index"]) != stream["flow_generation"]):
                facts["program_route_changed"] = True
                raise BackendUnavailable("PulseAudio program endpoint changed during observation")
            facts["program_stream"] = stream
            facts["program_pcm"] = self._program_pcm_target(output, stream)
        except (BackendUnavailable, OSError, TimeoutError, ValueError, TypeError, KeyError, AttributeError) as exc:
            facts["program_stream_error"] = str(exc)
        return facts

    async def _program_pulse_server(self):
        info = json.loads(await self.router._runner("--format=json", "info"))
        cookie = info.get("cookie") if isinstance(info, dict) else None
        if not isinstance(cookie, str) or not cookie:
            raise BackendUnavailable("PulseAudio server cookie is unavailable")
        return (cookie, info.get("default_sink_name") if not self.sink else None)

    async def _audio_output_observation(self, *, converge: bool = True) -> dict[str, Any]:
        """Observe the configured/default sink without making BlueZ unavailable."""
        try:
            sink = self.sink or (await self.router._runner("get-default-sink")).strip()
            rows = json.loads(await self.router._runner("--format=json", "list", "sinks"))
            if converge:
                self._audio_infrastructure_error = None
            using_temporary_default = not self.sink and not sink.startswith(RT5616_SINK_PREFIX)
            if using_temporary_default:
                candidates = [
                    row["name"] for row in rows if row.get("name", "").startswith(RT5616_SINK_PREFIX)
                ]
                if not candidates:
                    reason = "RT5616 audio output sink is absent"
                    if converge:
                        try:
                            reason = await self._converge_rt5616_profile() or reason
                        except (BackendUnavailable, OSError, asyncio.TimeoutError) as exc:
                            self._audio_infrastructure_error = str(exc)
                            return {"available": False, "sink": None, "reason": f"RT5616 profile: {exc}"}
                    return {"available": False, "sink": None, "reason": reason}
                if len(candidates) > 1:
                    return {"available": False, "sink": None, "reason": "multiple RT5616 audio output sinks"}
                sink = candidates[0]
                if converge:
                    try:
                        await self.router._runner("set-default-sink", sink)
                        selected_default = (await self.router._runner("get-default-sink")).strip()
                    except (BackendUnavailable, OSError, asyncio.TimeoutError) as exc:
                        self._audio_infrastructure_error = str(exc)
                        return {"available": False, "sink": sink, "reason": f"RT5616 selection: {exc}"}
                    if selected_default != sink:
                        return {"available": False, "sink": sink, "reason": "RT5616 default sink did not settle"}
                    using_temporary_default = False
            selected = next((row for row in rows if row.get("name") == sink), None)
            if selected is None:
                reason = "audio output sink is absent"
                if converge and sink.startswith(RT5616_SINK_PREFIX):
                    try:
                        reason = await self._converge_rt5616_profile() or reason
                    except (BackendUnavailable, OSError, asyncio.TimeoutError) as exc:
                        self._audio_infrastructure_error = str(exc)
                        return {"available": False, "sink": sink, "reason": f"RT5616 profile: {exc}"}
                return {"available": False, "sink": sink, "reason": reason}
            state = str(selected.get("state", "")).upper()
            active_port = selected.get("active_port")
            port = next(
                (item for item in selected.get("ports", []) if item.get("name") == active_port),
                None,
            )
            port_availability = str((port or {}).get("availability", "unknown")).lower()
            valid_state = state in AUDIO_SINK_STATES
            port_unavailable = port_availability in UNAVAILABLE_PORT_STATES
            available = valid_state and not port_unavailable and not using_temporary_default
            if converge and available and sink.startswith(RT5616_SINK_PREFIX):
                self._profile_attempted = None
            if not valid_state:
                reason = f"audio output sink state is {state or 'unknown'}"
            elif port_unavailable:
                reason = "active audio output port is unavailable"
            elif using_temporary_default:
                reason = "default sink is not the RT5616 output"
            else:
                reason = None
            return {
                "available": available,
                "sink": sink,
                "index": int(selected["index"]),
                "state": state or None,
                "active_port": active_port,
                "port_availability": port_availability,
                "monitor_source": selected.get("monitor_source"),
                "muted": selected.get("mute"),
                "volume_positive": pulse_volume_positive(selected),
                "reason": reason,
            }
        except Exception as exc:
            if converge:
                self._audio_infrastructure_error = str(exc)
            return {"available": False, "sink": None, "state": None,
                    "reason": str(exc), "observation_error": True}

    async def _converge_rt5616_profile(self) -> str | None:
        """Recover a missing sink while preserving attached capture streams."""
        async with self._profile_lock:
            generation = self.router.generation
            cards = json.loads(await self.router._runner("--format=json", "list", "cards"))
            matches = []
            for card in cards:
                props = card.get("properties") or {}
                identity = " ".join(str(props.get(key, "")) for key in (
                    "device.product.name", "alsa.card_name", "alsa.long_card_name", "device.bus_path"
                ))
                if "rt5616" in (identity + " " + card.get("name", "")).lower() and card.get("name", "").startswith("alsa_card."):
                    matches.append(card)
            if len(matches) != 1:
                self._profile_attempted = None
                return
            card = matches[0]
            active = card.get("active_profile")
            profiles = card.get("profiles") or {}
            choices = [
                (name, profile) for name, profile in profiles.items()
                if profile.get("available") is True and int(profile.get("sinks", 0)) > 0
                and not any(kind in name.lower() for kind in ("hdmi", "iec958"))
            ]
            choices.sort(key=lambda item: (int(item[1].get("sources", 0)) > 0,
                                           int(item[1].get("priority", 0)), item[0]), reverse=True)
            if not choices:
                self._profile_attempted = None
                return
            target = choices[0][0]
            index = card.get("index")
            key = (generation, card["name"], index,
                   self.router.flow_generation("card", index), target)
            previous = self._profile_attempted
            now = time.monotonic()
            if previous is not None and previous[0] == key:
                _, attempts, retry_at = previous
                if now < retry_at:
                    if attempts >= 3:
                        return "RT5616 sink still absent after profile recovery; waiting to retry"
                    return
            else:
                if active == target:
                    self._profile_attempted = (key, 0, now + 2.0)
                    return
                attempts = 0
            if int(profiles.get(active, {}).get("sources", 0)) > 0 and await self._rt5616_capture_attached(card):
                return "RT5616 profile recovery deferred while capture is attached or unverified"
            sinks = json.loads(await self.router._runner("--format=json", "list", "sinks"))
            if any(row.get("name", "").startswith(RT5616_SINK_PREFIX) for row in sinks):
                return
            if (generation != self.router.generation
                    or key[3] != self.router.flow_generation("card", index)):
                return "RT5616 card changed during profile observation"
            # ALSA resource recovery need not emit a PA event. Keep the initial
            # settling cadence, then space out further profile changes.
            attempts = min(attempts + 1, 3)
            self._profile_attempted = (key, attempts, now + (30.0 if attempts >= 3 else 2.0))
            if active == target:
                alternative = next((name for name, _ in choices if name != active), None)
                off_profile = next((name for name, profile in profiles.items()
                                    if name.lower() == "off" and profile.get("available") is True), None)
                if off_profile is None and alternative is None:
                    return "RT5616 active profile has no available reinitialization path"
                if off_profile is None:
                    await self.router._runner("set-card-profile", card["name"], alternative)
                    return
                await self.router._runner("set-card-profile", card["name"], off_profile)
            await self.router._runner("set-card-profile", card["name"], target)

    async def _rt5616_capture_attached(self, card: dict[str, Any]) -> bool:
        outputs = json.loads(await self.router._runner("--format=json", "list", "source-outputs"))
        if not outputs:
            return False
        sources = json.loads(await self.router._runner("--format=json", "list", "sources"))
        # Jammy pactl reports card owner_module as a string and source owner_module as an integer.
        owner = card.get("owner_module")
        owners = {row["index"]: row.get("owner_module") for row in sources}
        return owner is None or any(
            row.get("source") not in owners or str(owners[row["source"]]) == str(owner)
            for row in outputs
        )

    async def pair(self, device_id: str, operation_id: str) -> None:
        path = self._device_path(device_id)
        if path is None:
            raise BackendUnavailable("unknown BlueZ device")
        if (
            operation_id in self._pair_tasks
            and not self._pair_tasks[operation_id].done()
        ):
            return
        task = asyncio.create_task(self._pair_transaction(device_id, path))
        self._pair_tasks[operation_id] = task
        self._pair_devices[operation_id] = device_id
        self._pair_results[operation_id] = {"state": "running", "device_id": device_id}
        task.add_done_callback(
            lambda completed, op=operation_id: self._pair_done(op, completed)
        )

    async def cancel_pair(self, operation_id: str) -> None:
        task = self._pair_tasks.get(operation_id)
        if task is None:
            raise BackendUnavailable("pairing operation is not pending")
        self._invalidate_challenges(
            lambda challenge: challenge.get("operation_id") == operation_id
        )
        path = self._device_path(self._pair_devices.get(operation_id, ""))
        if path:
            try:
                await self._call(BLUEZ, path, DEVICE_IFACE, "CancelPairing")
            except BackendUnavailable:
                task.cancel()
        if not task.done():
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)
        self._pair_devices.pop(operation_id, None)
        await self._emit()

    async def _pair_transaction(self, device_id: str, path: str) -> None:
        try:
            await asyncio.wait_for(
                self._call(BLUEZ, path, DEVICE_IFACE, "Pair"), self.pair_timeout
            )
        except asyncio.TimeoutError as exc:
            try:
                await self._call(BLUEZ, path, DEVICE_IFACE, "CancelPairing")
            except Exception:
                pass
            raise BackendUnavailable("BlueZ pairing operation timed out") from exc
        await self._read_bluez_objects()
        if not self._device_props(device_id).get("Paired", False):
            raise BackendUnavailable("BlueZ Pair returned without Paired=true")

    async def connect(self, device_id: str) -> None:
        path = self._require_device_path(device_id)
        await self._call(BLUEZ, path, DEVICE_IFACE, "Connect")
        await self._read_bluez_objects()
        if not self._device_props(device_id).get("Connected", False):
            raise BackendUnavailable("BlueZ Connect returned without Connected=true")
        await self._emit()

    async def disconnect(self, device_id: str) -> None:
        path = self._require_device_path(device_id)
        await self._call(BLUEZ, path, DEVICE_IFACE, "Disconnect")
        await self._read_bluez_objects()
        if self._device_props(device_id).get("Connected", False):
            raise BackendUnavailable(
                "BlueZ Disconnect returned while device remains connected"
            )
        await self._emit()

    async def remove(self, device_id: str) -> None:
        path = self._require_device_path(device_id)
        self._invalidate_challenges(lambda challenge: challenge.get("device_id") == device_id)
        for operation_id, target in list(self._pair_devices.items()):
            if target == device_id:
                task = self._pair_tasks.get(operation_id)
                if task is not None and not task.done():
                    task.cancel()
        adapter = self._adapter_path()
        await self._call(BLUEZ, adapter, ADAPTER_IFACE, "RemoveDevice", "o", [path])
        await self._read_bluez_objects()
        if self._device_path(device_id) is not None:
            raise BackendUnavailable("BlueZ device remained after RemoveDevice")
        await self._emit()

    async def answer_challenge(
        self, challenge_id: str, device_id: str, accept: bool, value: str | None
    ) -> None:
        challenge = self._challenges.get(challenge_id)
        if challenge is None or challenge.get("device_id") != device_id:
            raise BackendUnavailable("pairing challenge expired or unavailable")
        if challenge.get("expires_at", 0) <= time.monotonic():
            self._resolve_challenge(challenge_id, False, None)
            raise BackendUnavailable("pairing challenge expired")
        self._resolve_challenge(challenge_id, accept, value)

    async def scan(self, enabled: bool) -> None:
        if self._last_discovery == enabled:
            return
        adapter = await self._interface(BLUEZ, self._adapter_path(), ADAPTER_IFACE)
        if enabled:
            await adapter.call_start_discovery()
        else:
            await adapter.call_stop_discovery()
        self._last_discovery = enabled
        await self._read_bluez_objects()
        await self._emit()

    async def set_pairing_window(self, enabled: bool) -> None:
        async with self._pairing_window_lock:
            try:
                await asyncio.wait_for(self._set_pairing_window(enabled), timeout=8)
            except (BackendUnavailable, TimeoutError):
                raise
            except Exception as exc:
                # D-Bus proxy property setters raise DBusError directly.
                if hasattr(self, "_dbus") and isinstance(exc, self._dbus[2]):
                    raise BackendUnavailable(str(exc)) from exc
                raise

    async def _set_pairing_window(self, enabled: bool) -> None:
        if enabled and self._pairing_guard_error:
            raise BackendUnavailable(self._pairing_guard_error)
        if not enabled:
            self._end_inbound_pairing()
        _, Variant, _ = self._dbus
        adapter = await self._interface(
            BLUEZ, self._adapter_path(), "org.freedesktop.DBus.Properties"
        )
        if enabled and self._pair_window_previous is None:
            self._add_window_generation += 1
            await self._read_bluez_objects()
            # Never restore an externally opened pairing window on timeout.
            self._pair_window_previous = (False, False) if self.phone_pairing else (
                self._adapter_bool("Pairable"),
                self._adapter_bool("Discoverable"),
            )
        desired = (
            (True, True) if enabled else self._pair_window_previous or (False, False)
        )
        await adapter.call_set(
            "org.bluez.Adapter1", "Pairable", Variant("b", desired[0])
        )
        await adapter.call_set(
            "org.bluez.Adapter1", "Discoverable", Variant("b", desired[1])
        )
        await self._read_bluez_objects()
        if (
            self._adapter_bool("Pairable") != desired[0]
            or self._adapter_bool("Discoverable") != desired[1]
        ):
            raise BackendUnavailable("BlueZ pairing-window properties did not settle")
        if not enabled:
            self._pair_window_previous = None
        if enabled and self.phone_pairing:
            self._phone_deadline = time.monotonic() + 60.0
        self._pair_window_active = enabled
        await self._emit()

    def _end_inbound_pairing(self) -> None:
        self._phone_deadline = 0.0
        self._pair_window_active = False
        self._add_window_generation += 1
        self._incoming_reservations.clear()
        self._invalidate_challenges(
            lambda challenge: challenge.get("operation_id") is None
        )

    async def _ensure_pairing_guard(self) -> None:
        async with self._pairing_window_lock:
            path = self._adapter_path()
            if ADAPTER_IFACE not in self._objects.get(path, {}) or not self._adapter_bool("Powered"):
                if self._pair_window_active or self._incoming_reservations:
                    self._end_inbound_pairing()
                self._last_discovery = False
                self._pair_window_previous = (False, False)
                self._guarded_adapter = self._pairing_guard_error = None
                return
            if self._guarded_adapter is not None and path != self._guarded_adapter:
                self._end_inbound_pairing()
                self._last_discovery = False
                self._pair_window_previous = (False, False)
            if self.phone_pairing and self._pair_window_active and time.monotonic() >= self._phone_deadline:
                self._end_inbound_pairing()
            window_open = self._pair_window_active
            if path == self._guarded_adapter and (
                window_open
                or (not self._adapter_bool("Pairable")
                    and not self._adapter_bool("Discoverable"))
            ):
                self._pairing_guard_error = None
                return
            try:
                await asyncio.wait_for(self._set_pairing_window(False), timeout=4)
                if not window_open:
                    self._pair_window_previous = (False, False)
            except Exception as exc:
                self._pairing_guard_error = str(exc)
            else:
                self._pairing_guard_error = None
                self._guarded_adapter = path

    async def set_speaker_route(self, device_id: str) -> dict[str, Any] | None:
        source = self._source_for(device_id)
        if source is None:
            return None
        output = await self._audio_output_observation()
        if not output["available"]:
            raise BackendUnavailable(output["reason"] or "audio output is unavailable")
        sink = output["sink"]
        try:
            route = await self.router.open(source, sink, device_id=device_id)
            route.update(await self.apply_phone_controls(route))
        except BaseException:
            self._route_error = "unable to confirm cleanup of a failed Bluetooth route"
            await self.router.close()
            await self.router.recover_owned(set(), set())
            self._route_error = None
            raise
        route["digital_target"] = self._phone_pcm_target(route, device_id)
        self._route_device = device_id
        self._route = route
        self._route_error = None
        return route

    async def preflight_speaker_route(self, device_id: str) -> None:
        """Confirm independently observable prerequisites before gating mpv."""
        if not self._source_for(device_id):
            raise BackendUnavailable("Bluetooth audio source is unavailable")
        output = await self._audio_output_observation(converge=False)
        if not output.get("available"):
            raise BackendUnavailable(output.get("reason") or "audio output is unavailable")
        await self.router.assert_exclusive_policy()
        await self.router.assert_no_phone_route(ignore_owned=True, target_sink=output["sink"])

    async def apply_phone_controls(self, route):
        # Adjust only the verified loopback, never the shared sink or phone AVRCP.
        module = str(route["module_id"])
        details = await self.router.route_details(module)
        if self.phone_controls is None:
            return details
        volume, muted = self.phone_controls()
        level = round(volume * 65536)  # PA_VOLUME_NORM
        index = str(details["sink_input_index"])
        controls = [("volume", level), ("mute", int(muted))]
        if muted:
            controls.reverse()
        for command, value in controls:
            if command == "volume":
                channels = details["channel_volumes"]
                if channels and all(v == level for v in channels):
                    continue
            elif details["muted"] is muted:
                continue
            try:
                await self.router._runner("set-sink-input-" + command, index, str(value))
            except (OSError, TimeoutError) as exc:
                raise BackendUnavailable("Bluetooth volume or mute write failed") from exc
            details = await self.router.route_details(module)
            if str(details["sink_input_index"]) != index:
                raise BackendUnavailable("Bluetooth stream changed during volume adjustment")
        if (details["muted"] is not muted or not details["channel_volumes"]
                or any(v != level for v in details["channel_volumes"])):
            raise BackendUnavailable("Bluetooth volume did not settle")
        return details

    async def speaker_route_healthy(self, route: dict[str, Any]) -> bool:
        """Use actual loopback endpoints and controls, independent of PCM level."""
        revision = self.router.output_revision
        details = await self.apply_phone_controls(route)
        route.update(details)
        output = await self._audio_output_observation(converge=False)
        if output.get("observation_error"):
            raise AudioObservationUnavailable(output["reason"])
        if (not output.get("available") or output.get("sink") != route.get("sink")
                or details.get("sink_index") != output.get("index") or details.get("corked") is not False):
            return False
        capture = await self.router.loopback_capture(route)
        if capture is None or capture.get("corked") is not False:
            return False
        healthy = (self.phone_controls is not None or self._phone_volume_is_zero(route["device"])
                   or (details.get("muted") is False and details.get("volume_positive") is True))
        if healthy and revision is not None and revision == self.router.output_revision:
            self._verified_output = (revision, route["module_id"])
            route["digital_target"] = self._phone_pcm_target(route, route["device"])
        return healthy

    def _phone_volume_is_zero(self, device_id: str) -> bool:
        device = next((row for row in self._device_snapshot() if row["id"] == device_id), {})
        volume = device.get("transport_volume")
        return type(volume) is int and volume == 0

    async def repair_speaker_route(self, route: dict[str, Any]) -> bool:
        """Clear inherited PulseAudio stream controls on the owned loopback."""
        if self.phone_controls is not None:
            route.update(await self.apply_phone_controls(route))
            return True
        if self._phone_volume_is_zero(route["device"]):
            return False
        details = await self.router.route_details(str(route["module_id"]))
        capture = await self.router.loopback_capture(route)
        if not capture or capture.get("corked") is not False or details.get("corked") is not False:
            return False
        index = str(details["sink_input_index"])
        changed = False
        if details.get("muted") is True:
            await self.router._runner("set-sink-input-mute", index, "0")
            changed = True
        if details.get("volume_positive") is False:
            await self.router._runner("set-sink-input-volume", index, "100%")
            changed = True
        return changed

    def _phone_pcm_target(self, route: dict[str, Any], device_id: str) -> dict[str, Any]:
        return {
            "kind": "phone_pcm",
            "source_id": device_id,
            "device": route["monitor_source"],
            "monitor_stream": route["sink_input_index"],
            "pa_generation": self.router.generation,
            "flow_generation": self.router.flow_generation(
                "sink-input", route["sink_input_index"]
            ),
            "pa_sink": route["sink"],
            "pa_sink_index": route["sink_index"],
            "pa_monitor_source": route["monitor_source"],
            "pa_source": route["source"],
            "pa_owner_module": route["module_id"],
        }

    def retain_output_after_read_error(self, module_id: str | None) -> bool:
        # 只沿用上一次已核实的输出。事件、订阅中断或连续失察都会使依据失效。
        previous, self._verified_output = self._verified_output, None
        return previous is not None and previous == (self.router.output_revision, module_id)

    async def assert_no_phone_route(self) -> None:
        revision = self.router.output_revision
        output = await self._audio_output_observation(converge=False)
        if output.get("observation_error"):
            raise AudioObservationUnavailable(output["reason"])
        if not output["available"]:
            raise BackendUnavailable(output.get("reason") or "audio output is unavailable")
        await self.router.assert_no_phone_route(target_sink=output["sink"])
        if revision is not None and revision == self.router.output_revision:
            self._verified_output = (revision, None)

    async def close_speaker_route(self) -> None:
        await self.router.close()
        self._route = None
        self._route_device = None
        self._route_error = None

    async def _challenge(self, device_path: str, kind: str, value: str | None):
        self._expire_incoming_reservations()
        device_id = self._device_id(device_path)
        operation_id = next((op for op, target in self._pair_devices.items() if target == device_id), None)
        generation = self._add_window_generation
        props = self._objects.get(device_path, {}).get(DEVICE_IFACE, {})
        outgoing = device_id in self._pair_devices.values()
        if not outgoing and (
            not self._pair_window_active
            or not self._adapter_bool("Powered")
            or not self._adapter_bool("Pairable")
        ):
            raise self._dbus[2](
                "org.bluez.Error.Rejected", "Inbound pairing window is closed"
            )
        # BT02 is an operator-authorized phone-initiated window. No tablet
        # endpoint exists to answer a passkey challenge. Never guess a PIN.
        phone = self.phone_pairing and not outgoing
        if phone and (
            not self._owner or not self._agent_registered
            or time.monotonic() >= self._phone_deadline
            or not self._adapter_bool("Discoverable")
            or not device_path.startswith(f"{self._adapter_path()}/dev_")
            or kind not in {"confirm", "authorize", "authorize_service"}
            or (kind == "authorize_service" and not self._service_allowed(value or ""))
        ):
            raise self._dbus[2]("org.bluez.Error.Rejected", "Phone pairing not authorized")
        if (
            operation_id is None
            and device_id not in self._incoming_reservations
        ):
            occupied = {
                self._device_id(path)
                for path, item in self._objects.items()
                if item.get(DEVICE_IFACE, {}).get("Connected")
            }
            occupied.update(self._pair_devices.values())
            occupied.update(self._incoming_reservations)
            if len(occupied | {device_id}) > self.max_connections:
                raise self._dbus[2](
                    "org.bluez.Error.Rejected", "Bluetooth connection capacity is full"
                )
            self._incoming_reservations[device_id] = {
                "path": device_path,
                "owner_generation": self._owner_generation,
                "started": time.monotonic(),
                "paired": bool(props.get("Paired", False)),
            }
        if phone:
            return
        reservation = self._incoming_reservations.get(device_id)
        challenge_id = f"{device_id}:{secrets.token_hex(12)}"
        future = asyncio.get_running_loop().create_future()
        challenge = {
            "id": challenge_id,
            "device_id": device_id,
            "kind": kind,
            "value": value,
            "expires_at": time.monotonic() + self.challenge_timeout,
            "operation_id": operation_id,
            "add_window_generation": generation,
        }
        self._challenges[challenge_id] = challenge
        self._challenge_waiters[challenge_id] = future
        await self._emit()
        try:
            # Dispatch completions through the loop so an already queued
            # replacement request can claim the same device reservation.
            done, _ = await asyncio.wait({future}, timeout=self.challenge_timeout)
            if not done:
                future.cancel()
                raise asyncio.TimeoutError
            accepted, answer = future.result()
        except asyncio.TimeoutError:
            self._challenges.pop(challenge_id, None)
            self._challenge_waiters.pop(challenge_id, None)
            await self._emit()
            self._release_failed_incoming_attempt(device_id, reservation)
            raise self._dbus[2](
                "org.bluez.Error.Rejected", "Pairing confirmation timed out"
            )
        self._challenges.pop(challenge_id, None)
        self._challenge_waiters.pop(challenge_id, None)
        await self._emit()
        current_operation = next((op for op, target in self._pair_devices.items() if target == device_id), None)
        if (not accepted
                or (operation_id is None and generation != self._add_window_generation)
                or current_operation != operation_id
                or self._device_path(device_id) != device_path):
            self._release_failed_incoming_attempt(device_id, reservation)
            raise self._dbus[2](
                "org.bluez.Error.Rejected", "Pairing rejected by local user"
            )
        if kind in {"pin", "passkey"}:
            if answer is None:
                raise self._dbus[2](
                    "org.bluez.Error.Rejected", "Pairing value is required"
                )
            if kind == "passkey" and (
                not str(answer).isdigit() or len(str(answer)) > 6
            ):
                raise self._dbus[2]("org.bluez.Error.Rejected", "Invalid passkey")
            return answer

    def _display_challenge(self, device_path: str, kind: str, value: str) -> None:
        device_id = self._device_id(device_path)
        challenge_id = f"{device_id}:{secrets.token_hex(12)}"
        self._challenges[challenge_id] = {
            "id": challenge_id,
            "device_id": device_id,
            "kind": kind,
            "value": value,
            "display_only": True,
            "expires_at": time.monotonic() + self.challenge_timeout,
        }
        self._schedule_emit()

    def _resolve_challenge(
        self, challenge_id: str, accepted: bool, value: str | None
    ) -> None:
        future = self._challenge_waiters.get(challenge_id)
        if future is None or future.done():
            raise BackendUnavailable("pairing challenge already answered")
        future.set_result((accepted, value))

    def _cancel_challenges(self) -> None:
        self._invalidate_challenges(lambda _challenge: True)

    def _invalidate_challenges(self, predicate) -> None:
        for challenge_id, challenge in list(self._challenges.items()):
            if not predicate(challenge):
                continue
            future = self._challenge_waiters.get(challenge_id)
            if future is not None and not future.done():
                future.set_result((False, None))
            self._challenges.pop(challenge_id, None)
            self._challenge_waiters.pop(challenge_id, None)

    def _agent_released(self) -> None:
        self._end_inbound_pairing()
        self._owner = False
        self._agent_registered = False
        self._cancel_challenges()
        if self._started and not self._closing and (
            self._agent_retry_task is None or self._agent_retry_task.done()
        ):
            self._agent_retry_task = asyncio.create_task(self._retry_agent_registration())
        self._schedule_emit()

    @staticmethod
    def _service_allowed(uuid: str) -> bool:
        return uuid.lower() in {
            "0000110a-0000-1000-8000-00805f9b34fb",
            "0000110b-0000-1000-8000-00805f9b34fb",
            "0000110c-0000-1000-8000-00805f9b34fb",
            "0000110d-0000-1000-8000-00805f9b34fb",
            "0000110e-0000-1000-8000-00805f9b34fb",
        }

    def _pair_done(self, operation_id, task):
        if self._pair_tasks.get(operation_id) is not task:
            return
        self._pair_tasks.pop(operation_id, None)
        self._invalidate_challenges(
            lambda challenge: challenge.get("operation_id") == operation_id
        )
        device = self._pair_devices.pop(operation_id, None)
        if task.cancelled():
            self._pair_results[operation_id] = {"state": "cancelled"}
        elif task.exception() is not None:
            self._pair_results[operation_id] = {
                "state": "failed",
                "reason": str(task.exception()),
            }
        else:
            self._pair_results[operation_id] = {"state": "succeeded"}
        self._pair_results[operation_id]["device_id"] = device
        if len(self._pair_results) > 16:
            for key in list(self._pair_results):
                if key not in self._pair_tasks:
                    del self._pair_results[key]
                    break
        self._schedule_emit()

    async def _interface(self, destination, path, name):
        introspection = await asyncio.wait_for(self.bus.introspect(destination, path), timeout=4)
        proxy = self.bus.get_proxy_object(destination, path, introspection)
        return proxy.get_interface(name)

    async def _call(
        self, destination, path, interface, member, signature="", body=None
    ):
        Message = self._dbus[0] if hasattr(self, "_dbus") else None
        if Message is None:
            from dbus_next import Message
        reply = await asyncio.wait_for(self.bus.call(
            Message(
                destination=destination,
                path=path,
                interface=interface,
                member=member,
                signature=signature,
                body=body or [],
            )
        ), timeout=4)
        if reply.message_type.name == "ERROR":
            raise BackendUnavailable(
                f"{reply.error_name}: {reply.body[0] if reply.body else 'D-Bus call failed'}"
            )
        return reply.body[0] if reply.body else None

    async def _read_objects(self):
        await self._read_bluez_objects()
        await self._refresh_sources()

    async def _read_bluez_objects(self):
        raw = await self._call(
            BLUEZ, "/", "org.freedesktop.DBus.ObjectManager", "GetManagedObjects"
        )
        self._objects = {
            path: {
                iface: {key: _variant_value(value) for key, value in props.items()}
                for iface, props in interfaces.items()
            }
            for path, interfaces in raw.items()
        }
        for device_id, reservation in list(self._incoming_reservations.items()):
            path = reservation["path"]
            props = self._objects.get(path, {}).get(DEVICE_IFACE, {})
            identity_changed = self._device_path(device_id) != path
            generation_changed = reservation["owner_generation"] != self._owner_generation
            pairing_completed = (
                not reservation["paired"] and props.get("Paired", False)
            )
            if identity_changed or generation_changed or props.get("Connected") or pairing_completed:
                self._release_incoming_reservations({device_id})
        self._expire_incoming_reservations()

    def _release_incoming_reservations(self, device_ids):
        for device_id in device_ids:
            self._incoming_reservations.pop(device_id, None)

    def _release_failed_incoming_attempt(self, device_id, reservation):
        if reservation is None or self._incoming_reservations.get(device_id) is not reservation:
            return
        if any(challenge.get("device_id") == device_id for challenge in self._challenges.values()):
            return
        self._incoming_reservations.pop(device_id, None)

    def _expire_incoming_reservations(self):
        cutoff = time.monotonic() - self.pair_timeout
        expired = {
            device_id
            for device_id, reservation in self._incoming_reservations.items()
            if reservation["started"] <= cutoff
        }
        self._release_incoming_reservations(expired)

    def _message_handler(self, message):
        if (
            message.path == "/org/freedesktop/DBus"
            and message.member == "NameOwnerChanged"
        ):
            if len(message.body) == 3 and message.body[0] == BLUEZ:
                asyncio.create_task(
                    self._owner_changed(
                        bool(message.body[2]),
                        str(message.body[2] or message.body[1] or ""),
                    )
                )
        elif message.member in {
            "InterfacesAdded",
            "InterfacesRemoved",
            "PropertiesChanged",
        }:
            self._schedule_emit()
        return False

    async def _owner_changed(self, present: bool, owner_name: str | None = None):
        owner_replaced = (
            present and owner_name is not None and owner_name != self._bluez_owner_name
        )
        if present != self._owner or owner_replaced:
            self._owner_generation += 1
        if owner_name is not None:
            self._bluez_owner_name = owner_name if present else None
        self._owner = present
        self._agent_registered = False
        self._guarded_adapter = None
        self._agent_error = None
        if not present or owner_replaced:
            self._objects.clear()
            self._end_inbound_pairing()
            self._last_discovery = False
            self._pair_window_previous = (False, False)
            self._cancel_challenges()
            for task in self._pair_tasks.values():
                task.cancel()
        if present and self._started and not self._closing:
            if self._agent_retry_task is None or self._agent_retry_task.done():
                self._agent_retry_task = asyncio.create_task(self._retry_agent_registration())
        await self._emit()

    async def _register_default_agent(self):
        async with self._agent_registration_lock:
            manager = await self._interface(BLUEZ, "/org/bluez", AGENT_MANAGER_IFACE)
            try:
                await asyncio.wait_for(
                    manager.call_register_agent(
                        AGENT_PATH, "NoInputNoOutput" if self.phone_pairing else "KeyboardDisplay"
                    ), timeout=4
                )
            except Exception as exc:
                if getattr(exc, "type", None) == "org.bluez.Error.AlreadyExists":
                    raise AudioPolicyConflict("BlueZ Agent is already registered") from exc
                raise
            try:
                await asyncio.wait_for(manager.call_request_default_agent(AGENT_PATH), timeout=4)
            except Exception:
                try:
                    await asyncio.wait_for(manager.call_unregister_agent(AGENT_PATH), timeout=4)
                except Exception as exc:
                    logging.getLogger(__name__).warning("Unable to unwind BlueZ Agent registration: %s", exc)
                raise
            self._agent_manager = manager
            self._owner = True
            self._agent_registered = True
            self._agent_error = None

    async def _retry_agent_registration(self):
        delay = 0.25
        while self._started:
            await asyncio.sleep(delay)
            try:
                if not self._agent_registered:
                    await self._register_default_agent()
                await self._read_objects()
                await self._emit()
                return
            except AudioPolicyConflict as exc:
                self._agent_error = str(exc)
                await self._emit()
                return
            except Exception:
                delay = min(10.0, delay * 2)

    def _schedule_emit(self):
        self._dirty = True
        if self._callbacks and (self._event_task is None or self._event_task.done()):
            self._event_task = asyncio.create_task(self._deliver())

    async def _deliver(self):
        while self._dirty and self._callbacks:
            self._dirty = False
            try:
                await self._callbacks("bluez_changed")
            except Exception:
                logging.getLogger(__name__).exception(
                    "Cannot reconcile Bluetooth state"
                )

    async def _emit(self):
        self._schedule_emit()

    async def _check_legacy_services(self):
        checks = [
            ["systemctl", "is-active", "bluetooth-auto-agent.service"],
            ["systemctl", "is-active", "bluetooth-public-mode.service"],
            ["systemctl", "--user", "is-active", "bluetooth-audio-loopback.service"],
            [
                "systemctl",
                "--user",
                "is-active",
                "light-belt-bluetooth-priority.service",
            ],
        ]
        for command in checks:
            try:
                process = await asyncio.create_subprocess_exec(
                    *command,
                    stdout=asyncio.subprocess.PIPE,
                    stderr=asyncio.subprocess.PIPE,
                )
                try:
                    stdout, _ = await asyncio.wait_for(process.communicate(), timeout=2)
                except (asyncio.TimeoutError, asyncio.CancelledError):
                    if process.returncode is None:
                        process.kill()
                    await process.wait()
                    raise
            except (OSError, asyncio.TimeoutError) as exc:
                raise BackendUnavailable(
                    "cannot verify legacy service ownership"
                ) from exc
            if (
                process.returncode == 0
                and stdout.decode(errors="replace").strip() == "active"
            ):
                raise AudioPolicyConflict(
                    f"legacy Bluetooth owner is active: {' '.join(command)}"
                )
            if process.returncode not in (3, 4):
                raise BackendUnavailable(
                    f"cannot confirm inactive service: {command[-1]}"
                )

    def _adapter_path(self):
        return (
            next(
                (p for p, ifaces in self._objects.items() if ADAPTER_IFACE in ifaces),
                None,
            )
            or "/org/bluez/hci0"
        )

    def _adapter_name(self) -> str:
        props = self._objects.get(self._adapter_path(), {}).get(ADAPTER_IFACE, {})
        # BlueZ advertises Alias when the operator has set a local name.
        return props.get("Alias") or props.get("Name") or ""

    def _adapter_bool(self, key):
        props = self._objects.get(self._adapter_path(), {}).get(ADAPTER_IFACE, {})
        return bool(props.get(key, False))

    def _device_props(self, device_id):
        path = self._device_path(device_id)
        return self._objects.get(path, {}).get(DEVICE_IFACE, {}) if path else {}

    def _device_path(self, device_id):
        return next(
            (
                path
                for path, ifaces in self._objects.items()
                if DEVICE_IFACE in ifaces and self._device_id(path) == device_id
            ),
            None,
        )

    def _require_device_path(self, device_id):
        path = self._device_path(device_id)
        if path is None:
            raise BackendUnavailable("unknown BlueZ device")
        return path

    def _device_id(self, path):
        props = self._objects.get(path, {}).get(DEVICE_IFACE, {})
        address = props.get("Address")
        if address:
            return str(address).upper()
        return path.rsplit("/", 1)[-1].replace("dev_", "").replace("_", ":").upper()

    def _device_snapshot(self):
        transports = []
        players = {}
        for path, interfaces in self._objects.items():
            if TRANSPORT_IFACE in interfaces:
                props = interfaces[TRANSPORT_IFACE]
                transports.append(
                    {
                        "path": path,
                        "device": props.get("Device"),
                        "state": props.get("State"),
                        "uuid": props.get("UUID"),
                        "volume": props.get("Volume"),
                    }
                )
            if PLAYER_IFACE in interfaces:
                players[path] = interfaces[PLAYER_IFACE]
        rows = []
        for path, interfaces in self._objects.items():
            props = interfaces.get(DEVICE_IFACE)
            if props is None:
                continue
            device_id = self._device_id(path)
            owned_transports = [
                t
                for t in transports
                if t["device"] == path and "110b" in str(t["uuid"]).lower()
            ]
            transport_states = {transport["state"] for transport in owned_transports}
            state = next((state for state in ("active", "pending") if state in transport_states), "idle")
            active_transports = [transport for transport in owned_transports if transport["state"] == "active"]
            addressed = interfaces.get(MEDIA_CONTROL_IFACE, {}).get("Player")
            if addressed:
                player = players.get(addressed, {}).get("Status")
            else:
                statuses = {
                    props["Status"] for props in players.values()
                    if (props.get("Device") or props.get("DevicePath")) == path and props.get("Status")
                }
                player = next(iter(statuses)) if len(statuses) == 1 else None
            rows.append(
                {
                    "id": device_id,
                    "name": props.get("Name") or props.get("Alias") or device_id,
                    "paired": bool(props.get("Paired", False)),
                    "connected": bool(props.get("Connected", False)),
                    "services_resolved": bool(props.get("ServicesResolved", False)),
                    "transport_state": state,
                    "transport_identity": tuple(sorted(transport["path"] for transport in active_transports)),
                    "transport_volume": active_transports[0]["volume"] if len(active_transports) == 1 else None,
                    "player_status": player,
                    "activity": "transmitting" if state == "active" else "idle",
                    "source_available": None if self._source_infrastructure_error else device_id in self._sources,
                    "source_identity": self._source_identities.get(device_id),
                }
            )
        return rows

    def _source_for(self, device_id):
        return self._sources.get(device_id)

    async def _refresh_sources(self):
        try:
            process = await asyncio.create_subprocess_exec(
                "pactl",
                "list",
                "short",
                "sources",
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
            )
            try:
                stdout, stderr = await asyncio.wait_for(process.communicate(), timeout=3)
            except (asyncio.TimeoutError, asyncio.CancelledError):
                if process.returncode is None:
                    process.kill()
                await process.wait()
                raise
            if process.returncode:
                raise BackendUnavailable(
                    stderr.decode(errors="replace").strip()
                    or "pactl sources query failed"
                )
        except (OSError, asyncio.TimeoutError, BackendUnavailable) as exc:
            self._source_infrastructure_error = f"unable to inspect PulseAudio sources: {exc}"
            raise AudioObservationUnavailable(self._source_infrastructure_error) from exc
        self._source_infrastructure_error = None
        sources = {}
        identities = {}
        for line in stdout.decode(errors="replace").splitlines():
            fields = line.split("\t")
            if len(fields) < 2:
                continue
            name = fields[1]
            if not name.lower().startswith("bluez_source.") or not name.endswith(
                ".a2dp_source"
            ):
                continue
            match = re.search(r"bluez_source\.([0-9a-f_]+)\.a2dp_source", name, re.I)
            if match:
                device_id = match.group(1).replace("_", ":").upper()
                sources[device_id] = name
                if fields[0].isdigit():
                    index = int(fields[0])
                    identities[device_id] = (name, index, self.router.flow_generation("source", index))
        self._sources = sources
        self._source_identities = identities

    async def _program_stream(self):
        pid = self.program_pid() if self.program_pid is not None else None
        if self.require_program_pid and pid is None:
            return None
        inputs = json.loads(
            await self.router._runner("--format=json", "list", "sink-inputs")
        )
        if pid is None:
            matches = [row for row in inputs
                       if row.get("properties", {}).get("application.name") == "LIGHT-BELT-LocalMedia"]
        else:
            matches = [row for row in inputs
                       if str(row.get("properties", {}).get("application.process.id")) == str(pid)]
        if len(matches) > 1:
            raise BackendUnavailable("multiple PulseAudio inputs belong to the mpv process")
        if not matches or (self.program_pid is not None and self.program_pid() != pid):
            return None
        row = matches[0]
        index = int(row["index"])
        return {
            "pid": pid, "index": index, "sink_index": int(row["sink"]),
            "client_index": row.get("client"),
            "corked": row.get("corked"), "muted": row.get("mute"), "volume": row.get("volume"),
            "volume_positive": pulse_volume_positive(row),
            "pa_generation": self.router.generation,
            "flow_generation": self.router.flow_generation("sink-input", index),
        }

    def _program_pcm_target(self, output, stream):
        if not stream or not output.get("available") or stream["sink_index"] != output.get("index"):
            return None
        sink, index, pid = output["sink"], stream["index"], stream["pid"]
        monitor = output.get("monitor_source")
        if not monitor:
            return None
        return {
            "kind": "program_pcm", "source_id": "LIGHT-BELT-LocalMedia", "device": monitor,
            "monitor_stream": index, "pa_generation": stream["pa_generation"],
            "flow_generation": stream["flow_generation"], "flow_identity": f"mpv:{pid}:{index}",
            "pa_sink": sink, "pa_sink_index": stream["sink_index"], "pa_monitor_source": monitor,
            "pa_owner_pid": pid,
        }


def _variant_value(value):
    if hasattr(value, "value"):
        return _variant_value(value.value)
    if isinstance(value, dict):
        return {key: _variant_value(item) for key, item in value.items()}
    if isinstance(value, (list, tuple)):
        return [_variant_value(item) for item in value]
    return value
