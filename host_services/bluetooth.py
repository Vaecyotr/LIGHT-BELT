"""Fail-closed Bluetooth and single-speaker coordination for the Host."""

from __future__ import annotations

import asyncio
import logging
import secrets
import sys
from typing import Any, Callable, Protocol

_log = logging.getLogger(__name__)

RT5616_SINK_PREFIX = "alsa_output.platform-rt5616"
AUDIO_SINK_STATES = {"IDLE", "RUNNING", "SUSPENDED"}
UNAVAILABLE_PORT_STATES = {"no", "not available"}
_ROUTE_SETTLE_SECONDS = 2.0
_ROUTE_STABLE_SECONDS = 8.0
_ROUTE_FAILURE_RETRY_SECONDS = 30.0


def audio_output_waiting_for_port(output: dict | None) -> bool:
    """A known RT5616 sink can be ready for use once its jack is connected."""
    output = output or {}
    return (
        output.get("available") is False
        and (output.get("sink") or "").startswith(RT5616_SINK_PREFIX)
        and output.get("state") in AUDIO_SINK_STATES
        and bool(output.get("active_port"))
        and output.get("port_availability") in UNAVAILABLE_PORT_STATES
    )


class BackendUnavailable(RuntimeError):
    """The requested Bluetooth or audio operation cannot be verified."""


class AdapterUnavailable(BackendUnavailable):
    """The controller is not ready to accept a tablet request."""


class AudioPolicyConflict(BackendUnavailable):
    """A competing or invalid system audio policy prevents safe ownership."""


class AudioInfrastructureUnavailable(BackendUnavailable):
    """PulseAudio or BlueZ infrastructure is temporarily unavailable."""


class AudioObservationUnavailable(AudioInfrastructureUnavailable):
    pass


class BluetoothBackend(Protocol):
    async def start(self, callbacks: Any) -> None: ...
    async def close(self) -> None: ...
    async def snapshot(self) -> dict[str, Any]: ...
    async def pair(self, device_id: str, operation_id: str) -> None: ...
    async def cancel_pair(self, operation_id: str) -> None: ...
    async def connect(self, device_id: str) -> None: ...
    async def disconnect(self, device_id: str) -> None: ...
    async def remove(self, device_id: str) -> None: ...
    async def answer_challenge(
        self, challenge_id: str, device_id: str, accept: bool, value: str | None
    ) -> None: ...
    async def scan(self, enabled: bool) -> None: ...
    async def set_pairing_window(self, enabled: bool) -> None: ...
    async def set_speaker_route(self, device_id: str) -> dict[str, Any] | None: ...
    async def close_speaker_route(self) -> None: ...
    def retain_output_after_read_error(self, module_id: str | None) -> bool: ...


class DisabledBackend:
    """Default backend: report unavailable, never pretend a command succeeded."""

    async def start(self, _callbacks: Any) -> None:
        return None

    async def close(self) -> None:
        return None

    def software_status(self) -> dict[str, Any]:
        return {"ready": True, "state": "ready", "reason": None}

    def bus_disconnected(self) -> bool:
        return False

    async def snapshot(self) -> dict[str, Any]:
        return {
            "available": False,
            "devices": [],
            "challenges": [],
            "reason": "Bluetooth backend is disabled",
        }

    def __getattr__(self, name: str):
        if name.startswith("__"):
            raise AttributeError(name)

        async def unavailable(*_args, **_kwargs):
            raise BackendUnavailable("Bluetooth/audio backend is disabled")

        return unavailable


class LinuxBackend:
    """Linux BlueZ/PulseAudio backend; dbus-next is imported on start only."""

    def __new__(cls, *args, **kwargs):
        from .bluez_backend import LinuxBluezBackend

        return LinuxBluezBackend(*args, **kwargs)


def create_backend(
    *,
    allow_real: bool = False,
    program_pid: Callable[[], int | None] | None = None,
) -> BluetoothBackend:
    """Create the production backend when explicitly enabled on Linux."""
    if not allow_real:
        return DisabledBackend()
    if not sys.platform.startswith("linux"):
        raise BackendUnavailable("real Bluetooth backend requires Linux")
    if program_pid is None:
        return LinuxBackend(phone_pairing=True)
    return LinuxBackend(program_pid=program_pid, require_program_pid=True, phone_pairing=True)


class AudioSystem:
    """Cached Bluetooth facts plus serialized, fail-closed speaker routing."""

    def __init__(
        self,
        backend: BluetoothBackend | None = None,
        *,
        gate_mpv=None,
        notify=None,
        max_connections: int = 2,
        add_window_seconds: float = 60.0,
        pause_delay: float = 0.25,
    ) -> None:
        self.backend = backend or DisabledBackend()
        self.gate_mpv = gate_mpv or _noop_gate
        self.notify = notify or _noop_notify
        self.max_connections = max_connections
        self.add_window_seconds = add_window_seconds
        self._lock = asyncio.Lock()
        self._snapshot: dict[str, Any] = {
            "bluetooth": {"available": False, "devices": [], "challenges": []},
            "audio_output_available": False,
            "audio_output": {"available": False, "reason": "not observed"},
            "program_stream": None,
            "speaker": {"device": None, "status": "idle", "route": None},
            "digital_target": None,
        }
        self._pending: dict[str, str] = {}
        self._selected: str | None = None
        self._route: dict[str, Any] | None = None
        self._route_recovery_hold = False
        self._route_recovery_device: str | None = None
        self._add_timer: asyncio.Task | None = None
        self._scan_timer: asyncio.Task | None = None
        self._release_timer = None
        self._sweep = None
        self._closed = False
        self._started = False
        self._admitted: set[str] | None = None
        self._admission_generation = None
        self._pause_delay = pause_delay
        self._release_deadline = None
        self._failed_route = None
        self._failed_route_retry_at = None
        self._route_fault_since = None
        self._route_healthy_since = None
        self._route_repair_probes = 0
        self._gate = None
        self._software_state = "initializing"
        self._software_reason: str | None = None
        self._startup_task: asyncio.Task | None = None

    async def _gate_program(self, muted, *, verify=False):
        if verify or self._gate is not muted:
            self._gate = None
            await self.gate_mpv(muted)
            self._gate = muted

    async def _restore_program_if_clear(self) -> None:
        observe = getattr(self.backend, "program_audio_facts", None)
        audio_facts = await observe() if observe is not None else {}
        self._snapshot.update(audio_facts)
        confirm = getattr(self.backend, "assert_no_phone_route", None)
        if confirm is not None:
            try:
                await confirm()
            except (BackendUnavailable, OSError, TimeoutError, ValueError):
                pass
            else:
                await self._gate_program(False)
                self._snapshot["digital_target"] = audio_facts.get("program_pcm")
                return
        self._snapshot["digital_target"] = None
        await self._gate_program(True)

    async def _watch(self):
        while not self._closed:
            await asyncio.sleep(2)
            disconnected = getattr(self.backend, "bus_disconnected", None)
            if disconnected is not None and disconnected():
                async with self._lock:
                    self._software_state = "initializing"
                    self._software_reason = "BlueZ system bus connection lost"
                    self._snapshot["bluetooth"].update(available=False, devices=[], challenges=[])
                    self._snapshot["digital_target"] = None
                    self._route_recovery_device = (self._route or {}).get("device")
                    self._route = None
                    try:
                        await self.backend.close()
                    except (OSError, RuntimeError) as exc:
                        _log.warning("Audio resources during bus reconnect: %s", exc)
                    try:
                        await self._restore_program_if_clear()
                    except (OSError, RuntimeError) as exc:
                        _log.warning("Unable to reconcile program mute during bus reconnect: %s", exc)
                    self._startup_task = asyncio.create_task(self._retry_startup())
                await self.notify()
                return
            try:
                await self._on_backend_event()
            except Exception as exc:
                async with self._lock:
                    self._snapshot["speaker"] = {
                        "status": "fault",
                        "device": self._route_recovery_device or (self._route or {}).get("device"),
                        "reason": str(exc),
                    }
                    self._snapshot["digital_target"] = None
                    try:
                        await self._restore_program_if_clear()
                    except (OSError, RuntimeError) as gate_error:
                        _log.warning("Unable to reconcile program mute during route recovery: %s", gate_error)
                await self.notify()

    async def start(self) -> None:
        # Keep program audio gated while recovering a PA route left by an
        # earlier Host process.
        try:
            await self._gate_program(True)
        except Exception as exc:
            self._software_state = "initializing"
            self._software_reason = f"unable to establish safe program audio gate: {exc}"
            self._started = True
            self._startup_task = asyncio.create_task(self._retry_startup())
            return
        await self._initialize_backend()
        self._started = True
        if self._software_state != "ready":
            self._startup_task = asyncio.create_task(self._retry_startup())
        elif not isinstance(self.backend, DisabledBackend):
            self._sweep = asyncio.create_task(self._watch())
            self._sweep.add_done_callback(self._watch_ended)

    def _watch_ended(self, task: asyncio.Task) -> None:
        if task.cancelled() or self._closed or self._software_state == "initializing":
            return
        error = task.exception()
        self._software_state = "fault"
        self._software_reason = f"audio observer stopped: {error or 'unexpected exit'}"

    async def _initialize_backend(self) -> bool:
        self._admitted = None
        try:
            await self.backend.start(self._on_backend_event)
            facts = await self._refresh()
            recovered = facts.get("speaker_route")
            if recovered and recovered.get("verified"):
                self._route = dict(recovered)
                self._selected = None
                self._snapshot["speaker"] = {
                    "device": recovered.get("device"),
                    "status": "routed",
                    "route": self._route,
                }
                self._snapshot["digital_target"] = facts.get("digital_target")
            await self._reconcile_locked(facts, immediate=True, report_route_failure=False)
        except Exception as exc:
            policy_fault = isinstance(exc, AudioPolicyConflict)
            self._software_state = "fault" if policy_fault else "initializing"
            self._software_reason = str(exc)
            try:
                await self.backend.close()
            except Exception:
                _log.exception("Unable to clean up failed audio startup")
            try:
                await self._restore_program_if_clear()
            except (OSError, RuntimeError) as gate_error:
                _log.warning("Unable to reconcile program mute after audio startup failure: %s", gate_error)
            return False
        self._software_state = "ready"
        self._software_reason = None
        return True

    async def _retry_startup(self) -> None:
        delay = 0.5
        while not self._closed and self._software_state != "ready":
            await asyncio.sleep(delay)
            async with self._lock:
                if self._gate is None:
                    try:
                        await self._gate_program(True, verify=True)
                    except Exception as exc:
                        self._software_reason = f"unable to establish safe program audio gate: {exc}"
                        delay = min(15.0, delay * 2)
                        continue
                if await self._initialize_backend():
                    self._sweep = asyncio.create_task(self._watch())
                    self._sweep.add_done_callback(self._watch_ended)
                    return
            await self.notify()
            delay = min(15.0, delay * 2)

    def software_status(self) -> dict[str, Any]:
        """Report audio policy initialization without requiring hardware presence."""
        backend_status = getattr(self.backend, "software_status", None)
        if self._software_state == "ready" and callable(backend_status):
            status = backend_status()
            if status["state"] != "ready":
                return status
        return {
            "ready": self._software_state == "ready",
            "state": self._software_state,
            "reason": self._software_reason,
        }

    async def close(self) -> None:
        self._closed = True
        timers = [
            t
            for t in (self._sweep, self._startup_task, self._add_timer, self._scan_timer, self._release_timer)
            if t and t is not asyncio.current_task()
        ]
        for task in timers:
            task.cancel()
        if timers:
            await asyncio.gather(*timers, return_exceptions=True)
        try:
            async with self._lock:
                if self._route is not None:
                    try:
                        await self._gate_program(True)
                    except (OSError, RuntimeError) as exc:
                        _log.warning("Program audio shutdown gate unconfirmed: %s", exc)
                    try:
                        await self.backend.close_speaker_route()
                    except (OSError, RuntimeError) as exc:
                        _log.warning("Bluetooth shutdown route state unconfirmed: %s", exc)
                    finally:
                        self._route = None
        finally:
            await self.backend.close()

    def snapshot(self) -> dict[str, Any]:
        import copy

        return copy.deepcopy(self._snapshot)

    async def _refresh(self) -> dict[str, Any]:
        facts = await self.backend.snapshot()
        generation = facts.get("admission_generation")
        if generation != self._admission_generation:
            self._admitted = None
            self._admission_generation = generation
        if not facts.get("available") or facts.get("powered") is False:
            self._admitted = None
        operations = facts.get("operations", {})
        for operation_id, result in operations.items():
            if result.get("state") in {"succeeded", "failed", "cancelled"}:
                self._pending.pop(operation_id, None)
        facts.update(
            connected_count=sum(bool(device.get("connected")) for device in facts.get("devices", [])),
            limit=self.max_connections,
            pending_count=len(self._pending),
        )
        self._snapshot.update(
            bluetooth={
                key: val for key, val in facts.items() if key not in (
                    "devices", "program_stream", "program_stream_error", "program_pcm",
                    "program_observed_at", "program_pa_generation", "program_pa_cookie", "route_generation",
                    "admission_generation",
                )
            } | {"devices": [
                {key: val for key, val in device.items()
                 if key not in {"transport_identity", "transport_volume", "source_identity"}}
                for device in facts.get("devices", [])
            ]},
            audio_output_available=bool(facts.get("audio_output_available")),
            audio_output=facts.get("audio_output", {"available": False}),
            program_stream=facts.get("program_stream"),
            program_stream_error=facts.get("program_stream_error"),
        )
        if facts.get("route_error"):
            if self._route is not None:
                self._route_recovery_device = self._route.get("device")
                self._route_recovery_hold = True
            self._snapshot.update(
                speaker={"status": "fault", "route": None, "device": self._route_recovery_device,
                         "reason": facts["route_error"]},
                digital_target=None,
            )
            await self._restore_program_if_clear()
            await self.notify()
            raise BackendUnavailable(
                f"speaker route ownership is uncertain: {facts['route_error']}"
            )
        if "speaker_route" in facts and self._route is not None:
            actual = facts["speaker_route"]
            if actual is None:
                lost_device = self._route.get("device")
                self._route_recovery_device = lost_device
                self._route_recovery_hold = True
                await self._revoke_lighting_source()
                await self._gate_program(True)
                self._route = None
                self._selected = lost_device
                self._snapshot["speaker"] = {
                    "device": lost_device,
                    "status": "waiting",
                    "route": None,
                }
            elif actual.get("module_id") != self._route.get("module_id"):
                if (
                    self._route_recovery_hold
                    and actual.get("verified")
                    and actual.get("device") == self._route_recovery_device
                ):
                    self._route = dict(actual)
                else:
                    await self._revoke_lighting_source()
                    raise BackendUnavailable("Bluetooth route identity changed")
            else:
                self._route = dict(actual)
        if self._route is None or facts.get("speaker_route"):
            self._snapshot["digital_target"] = facts.get("digital_target")
        return facts

    async def _on_backend_event(self, _event: Any = None) -> None:
        if self._closed or not self._started:
            return
        async with self._lock:
            facts = await self._refresh()
            await self._reconcile_locked(facts)
        await self.notify()

    async def _check_after(self, delay):
        await asyncio.sleep(delay)
        if not self._closed:
            await self._on_backend_event()

    async def _reconcile_locked(
        self, facts: dict[str, Any], *, immediate=False, preflighted=False, report_route_failure=True
    ) -> None:
        devices = facts.get("devices", [])
        connected = {device["id"] for device in devices if device.get("connected")}
        if len(connected) <= self.max_connections:
            if facts.get("available") and facts.get("powered") is not False:
                self._admitted = connected
            eligible = connected
        elif self._admitted is None:
            # A restart loses the admission order. Keep a verified existing
            # route eligible while waiting for the operator or peer to disconnect.
            route = self._route or {}
            eligible = {route.get("device")} if route.get("verified") else set()
        else:
            self._admitted &= connected
            arrivals = sorted(connected - self._admitted)
            for extra in arrivals[self.max_connections - len(self._admitted) :]:
                try:
                    await self.backend.disconnect(extra)
                except (BackendUnavailable, OSError, TimeoutError) as exc:
                    _log.warning("Bluetooth overflow disconnect failed for %s: %s", extra, exc)
            eligible = self._admitted
        active = [
            device for device in devices
            if device["id"] in eligible and device.get("connected") and _device_active(device, facts)
        ]
        policy_error = facts.get("bluetooth_policy_error")
        if self._route is not None and policy_error:
            device = self._route.get("device")
            await self._gate_program(True)
            await self._revoke_lighting_source()
            await self._close_route_locked()
            await self._speaker_fault(device, policy_error)
            return
        if self._route_recovery_hold:
            recovering = next((d for d in devices if d["id"] == self._route_recovery_device), None)
            if (recovering is None or not recovering.get("connected")
                    or recovering.get("player_status") in {"paused", "stopped"}):
                if self._selected == self._route_recovery_device:
                    self._selected = None
                self._route_recovery_hold = False
                self._route_recovery_device = None
        if self._selected not in connected:
            self._selected = None
        winner = (self._route or {}).get("device")
        active_ids = [device["id"] for device in active]
        if self._selected is not None:
            target_id = self._selected if self._selected in active_ids else None
        elif winner in active_ids:
            target_id = winner
        else:
            target_id = next(iter(active_ids), None)
        if (
            winner
            and winner in connected
            and winner not in active_ids
            and not immediate
        ):
            old = next(d for d in devices if d["id"] == winner)
            player = old.get("player_status")
            delay = self._pause_delay if player in ("paused", "stopped", "error") else 1.5
            loop = asyncio.get_running_loop()
            if self._release_deadline is None:
                self._release_deadline = loop.time() + delay
            left = self._release_deadline - loop.time()
            if left > 0:
                if self._release_timer is None or self._release_timer.done():
                    self._release_timer = asyncio.create_task(self._check_after(left))
                return
        self._release_deadline = None
        route_signature = self._route_attempt_signature(facts, target_id) if target_id else None
        if self._route is not None and target_id == self._route.get("device"):
            route_ok = True
            inspect_route = getattr(self.backend, "speaker_route_healthy", None)
            if inspect_route is not None:
                try:
                    route_ok = bool(await inspect_route(self._route))
                except (AudioObservationUnavailable, OSError, TimeoutError) as exc:
                    if (self._snapshot["speaker"].get("status") == "routed"
                            and self.backend.retain_output_after_read_error(self._route["module_id"])):
                        _log.warning("Bluetooth route observation unavailable: %s", exc)
                        self._snapshot["digital_target"] = self._route.get("digital_target")
                        return
                    route_ok = False
                except (BackendUnavailable, ValueError):
                    route_ok = False
            now = asyncio.get_running_loop().time()
            await self._gate_program(True)
            if route_ok:
                self._route_fault_since = None
                if self._route_healthy_since is None:
                    self._route_healthy_since = now
                if now - self._route_healthy_since >= _ROUTE_STABLE_SECONDS:
                    self._route_repair_probes = 0
                self._selected = None
                self._route_recovery_hold = False
                self._route_recovery_device = None
                self._snapshot["speaker"] = {
                    "device": target_id, "status": "routed", "route": self._route,
                }
                self._snapshot["digital_target"] = facts.get("digital_target") or self._route.get("digital_target")
                return
            self._route_healthy_since = None
            self._snapshot.update(
                speaker={"device": target_id, "status": "waiting", "route": None},
                digital_target=None,
            )
            if self._route_fault_since is None:
                self._route_fault_since = now
            if now - self._route_fault_since < _ROUTE_SETTLE_SECONDS:
                return
            if self._route_repair_probes == 0:
                self._route_repair_probes = 1
                repair = getattr(self.backend, "repair_speaker_route", None)
                if repair is not None and await repair(self._route):
                    self._route_fault_since = now
                    return
            await self._close_route_locked()
            self._route_fault_since = None
            if self._route_repair_probes >= 2:
                await self._speaker_fault(target_id, "Bluetooth output remained unhealthy after recovery",
                                          failed_signature=route_signature)
                return
            self._route_repair_probes = 2
            self._selected = target_id
        if target_id is None:
            self._failed_route = None
            self._failed_route_retry_at = None
            self._route_fault_since = self._route_healthy_since = None
            self._route_repair_probes = 0
            self._route_recovery_hold = False
            self._route_recovery_device = None
            if self._route is not None:
                await self._revoke_lighting_source()
                await self._gate_program(True)
                await self._close_route_locked()
            confirm = getattr(self.backend, "assert_no_phone_route", None)
            if confirm is not None:
                try:
                    await confirm()
                except (BackendUnavailable, OSError, TimeoutError, ValueError) as exc:
                    if (self._gate is False and isinstance(exc, (AudioObservationUnavailable, OSError, TimeoutError))
                            and self.backend.retain_output_after_read_error(None)):
                        _log.warning("PulseAudio competition observation unavailable: %s", exc)
                        return
                    await self._gate_program(True)
                    self._snapshot["speaker"] = {
                        "device": self._selected, "status": "fault", "route": None,
                        "reason": "PulseAudio could not confirm an uncontested output",
                    }
                    return
            await self._gate_program(False)
            self._snapshot["speaker"] = {
                "device": self._selected,
                "status": "waiting" if self._selected else "idle",
                "route": None,
            }
            return
        if self._failed_route:
            failed_signature, reason = self._failed_route
            if route_signature == failed_signature:
                now = asyncio.get_running_loop().time()
                if self._failed_route_retry_at is None or now < self._failed_route_retry_at:
                    await self._speaker_fault(target_id, reason)
                    return
            self._failed_route = None
            self._failed_route_retry_at = None
            self._route_repair_probes = 0
        if audio_output_waiting_for_port(facts.get("audio_output")):
            if self._route is not None:
                await self._gate_program(True)
                await self._close_route_locked()
            await self._restore_program_if_clear()
            self._snapshot["speaker"] = {"device": target_id, "status": "waiting", "route": None}
            return
        preflight = getattr(self.backend, "preflight_speaker_route", None)
        if preflight is not None and not preflighted:
            try:
                await preflight(target_id)
            except (BackendUnavailable, OSError, TimeoutError, ValueError) as exc:
                await self._speaker_fault(target_id, str(exc))
                return
        replaced = self._route
        try:
            await self._revoke_lighting_source()
            await self._gate_program(True, verify=True)
            if replaced is not None:
                self._route_repair_probes = 0
            await self._close_route_locked()
            route = await self.backend.set_speaker_route(target_id)
            if not route or not route.get("verified"):
                raise BackendUnavailable("speaker route readback failed")
            route = dict(route)
            route["device"] = target_id
            self._route = route
            self._failed_route = None
            self._failed_route_retry_at = None
            self._route_fault_since = self._route_healthy_since = None
            self._selected = None
            self._route_recovery_hold = False
            self._route_recovery_device = None
            inspect_route = getattr(self.backend, "speaker_route_healthy", None)
            healthy = inspect_route is None or await inspect_route(route)
            self._snapshot["speaker"] = {"device": target_id, "status": "routed" if healthy else "waiting",
                                         "route": route if healthy else None}
            self._snapshot["digital_target"] = route.get("digital_target") if healthy else None
        except Exception as exc:
            reason = str(exc)
            try:
                if not await self._retain_observed_speaker_after_failure():
                    # Preflight can independently observe a cleared conflict
                    # or a stable graph. Failed creation gives no such proof.
                    signature = None if isinstance(exc, (AudioPolicyConflict, AudioInfrastructureUnavailable)) else route_signature
                    await self._speaker_fault(target_id, reason, failed_signature=signature)
            finally:
                await self.notify()
            if report_route_failure:
                raise BackendUnavailable(reason) from exc
            _log.warning("Bluetooth route could not be restored during startup: %s", reason)

    async def _retain_observed_speaker_after_failure(self) -> bool:
        try:
            facts = await self.backend.snapshot()
            actual = facts.get("speaker_route")
            if actual and actual.get("verified") and not facts.get("route_error"):
                await self._gate_program(True)
                self._route = dict(actual)
                self._selected = None
                inspect = getattr(self.backend, "speaker_route_healthy", None)
                healthy = inspect is None or await inspect(self._route)
                self._snapshot.update(
                    speaker={"device": actual["device"], "status": "routed" if healthy else "waiting",
                             "route": self._route if healthy else None},
                    digital_target=(facts.get("digital_target") or actual.get("digital_target")) if healthy else None,
                )
                return True
            if "speaker_route" in facts and not facts.get("route_error"):
                self._route = None
        except (BackendUnavailable, OSError, TimeoutError, ValueError) as exc:
            _log.warning("Unable to re-observe speaker after switch failure: %s", exc)
        return False

    async def _speaker_fault(self, device, reason, *, failed_signature=None):
        if failed_signature is not None:
            self._failed_route = (failed_signature, reason)
            self._failed_route_retry_at = (
                asyncio.get_running_loop().time() + _ROUTE_FAILURE_RETRY_SECONDS
            )
        await self._restore_program_if_clear()
        self._snapshot["speaker"] = {"device": device, "status": "fault", "route": None, "reason": reason}

    @staticmethod
    def _route_attempt_signature(facts: dict[str, Any], target_id: str) -> tuple[Any, ...]:
        device = next((item for item in facts.get("devices", []) if item.get("id") == target_id), {})
        output = facts.get("audio_output") or {}
        return (
            target_id, device.get("connected"), device.get("transport_state"),
            device.get("transport_identity"), device.get("source_available"), device.get("source_identity"),
            output.get("available"),
            output.get("sink"), output.get("index"), output.get("active_port"),
            facts.get("route_generation"),
        )

    def _occupied(self, facts):
        connected = {d["id"] for d in facts["devices"] if d.get("connected")}
        return connected.union(self._pending.values(), facts.get("reserved_devices", ()))

    async def pair(self, device_id: str, *, operation_id: str | None = None) -> str:
        async with self._lock:
            facts = await self._refresh()
            for pending, device in self._pending.items():
                if device == device_id:
                    return pending
            operation_id = operation_id or secrets.token_urlsafe(12)
            if operation_id in self._pending:
                raise BackendUnavailable(
                    "pairing operation already belongs to another device"
                )
            occupied = self._occupied(facts)
            if len(occupied | {device_id}) > self.max_connections:
                raise BackendUnavailable("Bluetooth connection capacity is full")
            if not any(d.get("id") == device_id for d in facts.get("devices", [])):
                raise BackendUnavailable("unknown Bluetooth device")
            self._pending[operation_id] = device_id
            try:
                await self.backend.pair(device_id, operation_id)
            except Exception:
                self._pending.pop(operation_id, None)
                raise
        await self.notify()
        return operation_id

    async def cancel_pair(self, operation_id: str) -> None:
        async with self._lock:
            if operation_id not in self._pending:
                raise BackendUnavailable("pairing operation is not pending")
            await self.backend.cancel_pair(operation_id)
            self._pending.pop(operation_id, None)
        await self.notify()

    async def connect(self, device_id: str) -> None:
        async with self._lock:
            facts = await self._refresh()
            if len(self._occupied(facts) | {device_id}) > self.max_connections:
                raise BackendUnavailable("Bluetooth connection capacity is full")
            await self.backend.connect(device_id)
            await self._refresh()
        await self.notify()

    async def disconnect(self, device_id: str) -> None:
        async with self._lock:
            if getattr(self.backend, "phone_pairing", False) is True:
                facts = await self._refresh()
                if not facts.get("available") or facts.get("powered") is False:
                    raise AdapterUnavailable("Bluetooth adapter is unavailable")
            if self._selected == device_id or (self._route or {}).get("device") == device_id:
                await self._revoke_lighting_source()
                await self._gate_program(True)
                await self._close_route_locked()
                self._selected = None
                if self._route_recovery_device == device_id:
                    self._route_recovery_hold = False
                    self._route_recovery_device = None
            await self.backend.disconnect(device_id)
            facts = await self._refresh()
            await self._reconcile_locked(facts)
        await self.notify()

    async def remove(self, device_id: str) -> None:
        async with self._lock:
            facts = await self._refresh()
            device = next((d for d in facts["devices"] if d["id"] == device_id), None)
            if device is None:
                raise BackendUnavailable("unknown Bluetooth device")
            if (self._route or {}).get("device") == device_id:
                await self._revoke_lighting_source()
                await self._gate_program(True)
                await self._close_route_locked()
            if device.get("connected"):
                await self.backend.disconnect(device_id)
            await self.backend.remove(device_id)
            await self._reconcile_locked(await self._refresh(), immediate=True)
        await self.notify()

    async def answer_challenge(
        self, challenge_id: str, device_id: str, accept: bool, value: str | None = None
    ) -> None:
        facts = await self._refresh()
        challenge = next(
            (
                item
                for item in facts.get("challenges", [])
                if item.get("id") == challenge_id and item.get("device_id") == device_id
            ),
            None,
        )
        if challenge is None or challenge.get("expired"):
            raise BackendUnavailable("pairing challenge is unavailable or expired")
        await self.backend.answer_challenge(challenge_id, device_id, accept, value)
        await self.notify()

    async def scan(self) -> None:
        await self.backend.scan(True)
        if self._scan_timer:
            self._scan_timer.cancel()
        self._scan_timer = asyncio.create_task(self._expire_scan())
        await self.notify()

    async def _expire_scan(self):
        await asyncio.sleep(self.add_window_seconds)
        if self._add_timer is None:
            await self.stop_scan()

    async def stop_scan(self) -> None:
        await self.backend.scan(False)
        await self.notify()

    async def apply_phone_controls(self):
        async with self._lock:
            if self._route is None or not callable(getattr(self.backend, "phone_controls", None)):
                return False
            self._route.update(await self.backend.apply_phone_controls(self._route))
            return True

    async def add(self) -> None:
        async with self._lock:
            facts = await self._refresh()
            if not facts.get("available") or facts.get("powered") is False:
                raise AdapterUnavailable("Bluetooth adapter is unavailable")
            if len(self._occupied(facts)) >= self.max_connections:
                raise BackendUnavailable("Bluetooth connection capacity is full")
            try:
                await self.backend.set_pairing_window(True)
                # The phone discovers the cabin. Starting a competing local
                # discovery session is unnecessary for inbound pairing.
                if not getattr(self.backend, "phone_pairing", False):
                    await self.backend.scan(True)
            except (Exception, asyncio.CancelledError):
                await self.backend.set_pairing_window(False)
                raise
            if self._add_timer is not None:
                self._add_timer.cancel()
            self._add_timer = asyncio.create_task(self._expire_add_window())
            await self._refresh()
        await self.notify()

    async def close_add(self) -> None:
        async with self._lock:
            await self._close_window_locked()
        await self.notify()

    async def _close_window_locked(self) -> None:
        if self._add_timer is not None and self._add_timer is not asyncio.current_task():
            self._add_timer.cancel()
        self._add_timer = None
        try:
            await self.backend.set_pairing_window(False)
        finally:
            await self.backend.scan(False)
        await self._refresh()

    async def _expire_add_window(self) -> None:
        try:
            await asyncio.sleep(self.add_window_seconds)
            async with self._lock:
                if self._add_timer is not asyncio.current_task():
                    return
                await self._close_window_locked()
            await self.notify()
        except asyncio.CancelledError:
            return

    async def set_speaker(self, device_id: str | None) -> dict[str, Any]:
        async with self._lock:
            facts = await self._refresh()
            target = next(
                (d for d in facts.get("devices", []) if d.get("id") == device_id and d.get("connected")),
                None,
            )
            if device_id is not None and target is None:
                raise BackendUnavailable("speaker target must be an accepted connected device")
            preflighted = False
            if (
                device_id is not None
                and device_id != (self._route or {}).get("device")
                and target is not None
                and _device_active(target, facts)
            ):
                preflight = getattr(self.backend, "preflight_speaker_route", None)
                if preflight is not None:
                    try:
                        await preflight(device_id)
                        preflighted = True
                    except (BackendUnavailable, OSError, TimeoutError, ValueError) as exc:
                        if self._route is not None and not await self._retain_observed_speaker_after_failure():
                            if self._route is None:
                                await self._speaker_fault(device_id, str(exc))
                        raise BackendUnavailable(str(exc)) from exc
            self._selected = device_id
            self._failed_route = None
            self._failed_route_retry_at = None
            self._route_repair_probes = 0
            if device_id != self._route_recovery_device:
                self._route_recovery_hold = False
                self._route_recovery_device = None
            await self._reconcile_locked(facts, immediate=True, preflighted=preflighted)
            result = self.snapshot()["speaker"]
        await self.notify()
        return result

    async def _close_route_locked(self) -> None:
        if self._route is not None:
            await self.backend.close_speaker_route()
            self._route = None
            self._snapshot["digital_target"] = None

    async def _revoke_lighting_source(self):
        self._snapshot["speaker"] = {"device": None, "status": "switching", "route": None}
        self._snapshot["digital_target"] = None
        await self.notify()


def _device_active(device: dict[str, Any], facts: dict[str, Any]) -> bool:
    if device.get("player_status") in {"paused", "stopped", "error"}:
        return False
    transport = device.get("transport_state")
    active = transport == "active" if transport is not None else (
        device.get("activity") in {"transmitting", "playing"}
    )
    source = device.get("source_available", facts.get("source_available", True))
    if source is None:
        # 枚举失察只允许复核同一条已建路由，不能据此新建或换到其他手机。
        route = facts.get("speaker_route") or {}
        source = route.get("verified") and route.get("device") == device["id"]
    return bool(active and source)


async def _noop_gate(_muted: bool) -> None:
    raise BackendUnavailable("mpv gate callback is not configured")


async def _noop_notify() -> None:
    return None
