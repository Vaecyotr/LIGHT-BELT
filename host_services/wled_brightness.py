"""Managed WLED brightness and power writes with per-node readback."""

from __future__ import annotations

import json
import urllib.request
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from threading import Condition
from typing import Any, Callable
from urllib.request import Request

MAX_HTTP_WORKERS = 16


class ManagedStateError(RuntimeError):
    """A managed write failed; ``attempts`` records each node's evidence."""

    def __init__(self, message: str, *, attempts: list[dict[str, Any]]):
        super().__init__(message)
        self.attempts = attempts
        self.submitted = any(attempt["submitted"] for attempt in attempts)
        self.confirmed = bool(attempts) and all(
            attempt["confirmed"] for attempt in attempts
        )


def reports_off(snapshot: dict) -> bool:
    return (
        snapshot["state"]["on"] is False
        and snapshot["info"]["live"] is False
    )


def _brightness_byte(scale: float) -> int:
    return max(1, min(255, round(255 * scale)))


def _matches(snapshot: dict, scale: float | None) -> bool:
    if scale is None:
        return reports_off(snapshot)
    state = snapshot["state"]
    return state["on"] is True and state["bri"] == _brightness_byte(scale)


def _write_one(device: dict, scale: float | None, timeout: float, *,
               is_current: Callable[[], bool] | None = None) -> dict[str, Any]:
    host = device["host"]
    attempt: dict[str, Any] = {
        "device_id": device.get("id", device.get("device_id")),
        "host": host,
        "submitted": False,
        "confirmed": False,
        "post_error": None,
        "readback_error": None,
        "mismatch": None,
    }
    if scale is None:
        payload = {"v": False, "on": False, "live": False}
    else:
        # WLED treats bri=0 as a possible power-off command. Managed zero is
        # represented by black logical frames; retain a valid stored level.
        payload = {"v": False, "on": True, "bri": _brightness_byte(scale)}

    url = f"http://{host}/json/state"
    request = Request(url, data=json.dumps(payload).encode(),
                      headers={"Content-Type": "application/json"}, method="POST")
    if is_current is not None and not is_current():
        return attempt
    try:
        with urllib.request.urlopen(request, timeout=timeout):
            pass
        attempt["submitted"] = True
    except Exception as exc:
        attempt["post_error"] = str(exc)
        return attempt

    if is_current is not None and not is_current():
        return attempt
    try:
        readback_url = f"http://{host}/json/si" if scale is None else url
        with urllib.request.urlopen(readback_url, timeout=timeout) as response:
            actual = json.load(response)
        if _matches(actual if scale is None else {"state": actual}, scale):
            attempt["confirmed"] = True
        else:
            attempt["mismatch"] = "WLED readback does not match requested state"
    except Exception as exc:
        attempt["readback_error"] = str(exc)
    return attempt


def apply_managed(devices: list[dict], scale: float | None, timeout: float) -> list[dict[str, Any]]:
    """Apply and confirm managed brightness or power state on each WLED node.

    ``scale=None`` explicitly powers nodes off. Returns per-node submission and
    confirmation evidence, or raises :class:`ManagedStateError` on any failure.
    """
    enabled = [device for device in devices if device.get("host")]
    if not enabled:
        raise ManagedStateError("no enabled WLED output", attempts=[])
    with ThreadPoolExecutor(max_workers=min(MAX_HTTP_WORKERS, len(enabled))) as executor:
        futures = [executor.submit(_write_one, device, scale, timeout)
                   for device in enabled]
        attempts = [future.result() for future in futures]
    failures = []
    for attempt in attempts:
        if attempt["post_error"]:
            failures.append(f"{attempt['host']}: POST failed: {attempt['post_error']}")
        elif attempt["readback_error"]:
            failures.append(f"{attempt['host']}: GET failed: {attempt['readback_error']}")
        elif attempt["mismatch"]:
            failures.append(f"{attempt['host']}: {attempt['mismatch']}")
    if failures:
        raise ManagedStateError("; ".join(failures), attempts=attempts)
    return attempts


@dataclass
class _Request:
    device_id: str
    scale: float | None
    attempt: dict | None = None


class WledManagement:
    """Apply the latest local-state intent independently of the DDP sender."""

    def __init__(self, timeout: float):
        self._timeout = timeout
        self._changed = Condition()
        self._executor = None
        self._requests: dict[str, _Request] = {}
        self._inflight: set[str] = set()
        self._scale: float | None = 0.0

    def start(self):
        with self._changed:
            if self._executor is None:
                self._executor = ThreadPoolExecutor(
                    max_workers=MAX_HTTP_WORKERS, thread_name_prefix="wled-management",
                )
                self._schedule_locked()

    def close(self):
        with self._changed:
            self._changed.wait_for(lambda: not self._inflight)
            _, _, error, _ = self.status()
            executor, self._executor = self._executor, None
            self._requests.clear()
            self._scale = 0.0
        if executor is not None:
            executor.shutdown()
        return error

    def request(self, devices, scale, *, reassert=False):
        """Replace obsolete intent and queue changes without waiting for I/O."""
        with self._changed:
            self._set_requests_locked(devices, scale, reassert)

    def set_devices(self, devices):
        with self._changed:
            self._set_requests_locked(devices, self._scale, False)

    def _set_requests_locked(self, devices, scale, reassert):
        old = self._requests
        self._scale = scale
        self._requests = {}
        changed = False
        for device in devices if scale != 0 else ():
            host = device["host"]
            device_id = device["device_id"]
            previous = old.get(host)
            if (not reassert and previous is not None
                    and previous.device_id == device_id and previous.scale == scale):
                self._requests[host] = previous
            else:
                self._requests[host] = _Request(device_id, scale)
                changed = True
        if changed:
            self._schedule_locked()

    def _schedule_locked(self):
        if self._executor is None:
            return
        for host, request in self._requests.items():
            if host not in self._inflight and not (request.attempt or {}).get("confirmed"):
                self._inflight.add(host)
                self._executor.submit(self._apply, host, request)

    def _apply(self, host, request):
        def is_current():
            with self._changed:
                return self._requests.get(host) is request

        try:
            attempt = _write_one({"device_id": request.device_id, "host": host},
                                 request.scale, self._timeout, is_current=is_current)
            with self._changed:
                if self._requests.get(host) is request:
                    request.attempt = attempt
        finally:
            with self._changed:
                self._inflight.remove(host)
                current = self._requests.get(host)
                # Serialize writes to this address, including across logical remaps.
                if current is not None and current is not request:
                    self._inflight.add(host)
                    self._executor.submit(self._apply, host, current)
                self._changed.notify_all()

    def confirmed(self):
        with self._changed:
            return {host: (request, request.attempt)
                    for host, request in self._requests.items()
                    if (request.attempt or {}).get("confirmed")}

    def observe(self, confirmed, snapshots):
        """Reconcile current management state from the regular device poll."""
        with self._changed:
            for host, (request, attempt) in confirmed.items():
                if self._requests.get(host) is not request or request.attempt is not attempt:
                    continue
                snapshot = snapshots.get(host)
                if snapshot is None and request.scale is not None:
                    continue
                try:
                    matches = snapshot is not None and _matches(snapshot, request.scale)
                except (KeyError, TypeError):
                    matches = False
                if not matches:
                    request.attempt = dict(
                        attempt, confirmed=False, mismatch="WLED state no longer confirmed",
                    )
            self._schedule_locked()

    def status(self):
        with self._changed:
            attempts = [entry.attempt for entry in self._requests.values() if entry.attempt]
            errors = [
                f"{a['device_id']}: {error}"
                for a in attempts
                if (error := a["post_error"] or a["readback_error"] or a["mismatch"])
            ]
            confirmed = bool(attempts) and len(attempts) == len(self._requests) and all(
                a["confirmed"] for a in attempts
            )
            return self._scale, confirmed, "; ".join(errors) or None, attempts
