"""
Engine Adapter —— 唯一和「下层」打交道的地方。

Mock 模式（ENGINE_ADAPTER=mock，默认）：所有状态存在内存里，不依赖 mpv /
light_engine / 硬件。

生产模式（ENGINE_ADAPTER=real）：同样的内存状态 + 真实 light_engine 子进程
（通过 _real_adapter）。测试永远跑 mock 模式，不受影响。
"""

import time
import json
import logging
import math
import os
import sys
import uuid
import socket
import stat
import struct
import subprocess
import threading
from pathlib import Path
from functools import wraps
from typing import Any, Callable
from light_engine.effects import get_effect_registration, list_effect_registrations
from .runtime_health import WAYLAND_WINDOW_PROPERTIES, fullscreen_wayland_size
from .config import (
    SCENE_MAX_COUNT, SCENE_FILE_PATH, SHOWS_MANIFEST_PATH,
    ENGINE_PROFILE_PATH, ENGINE_ADAPTER, VIDEO_DETECT_ENABLED, MANAGED_PULSE_AUDIO,
    WLED_RUNTIME_PROFILE, WLED_TEMPLATE_PROFILE,
    BRIGHTNESS_SCALE_DEFAULT, WLED_HTTP_TIMEOUT_S,
)

_log = logging.getLogger(__name__)

WLED_DEVICE_TYPE = "wled_board"
CUSTOM_UDP_V3_DEVICE_TYPE = "custom_esp32_udp_v3"


class MpvUnavailableError(RuntimeError):
    """Raised when mpv cannot be started or an IPC command cannot be confirmed."""


def _device_type_from_outputs(enabled_outputs: list[str]) -> str:
    selected = set(enabled_outputs) & {"ddp", "udp_v3"}
    if selected == {"ddp"}:
        return WLED_DEVICE_TYPE
    if selected == {"udp_v3"}:
        return CUSTOM_UDP_V3_DEVICE_TYPE
    raise ValueError(
        "outputs.enabled must select exactly one of ddp or udp_v3 for Host device typing"
    )


# ══════════════════════════════════════════════
# Layout vocabulary (derived at import time)
# ══════════════════════════════════════════════

def _load_layout_vocab():
    """Return (valid_target_ids, capability_targets, devices) from ENGINE_PROFILE_PATH."""
    try:
        from pathlib import Path as _Path
        from light_engine.config import Config as _Config
        from light_engine.mapping import Layout
        from .layout_vocab import derive_target_ids, derive_capabilities_targets, derive_device_list
        profile_path = _Path(ENGINE_PROFILE_PATH)
        if not profile_path.exists() and profile_path.resolve() == WLED_RUNTIME_PROFILE.resolve():
            profile_path = WLED_TEMPLATE_PROFILE
        config = _Config.get_instance(profile_path)
        layout = Layout.from_config(config)
        device_type = _device_type_from_outputs(config.get("outputs.enabled", []))
        return (
            derive_target_ids(layout),
            derive_capabilities_targets(layout),
            derive_device_list(layout, device_type=device_type),
        )
    except Exception as exc:
        _log.warning(
            "engine_adapter: failed to load layout vocab from %s: %s; using empty vocab",
            ENGINE_PROFILE_PATH, exc,
        )
        return frozenset({"all"}), [{"target_id": "all", "name": "all"}], []


def _run_resolve_nodes(*, discover=True) -> None:
    """在进程内跑 resolve_nodes.py，确保 profile 里的 IP 是最新的。"""
    if ENGINE_ADAPTER != "real":
        return
    from pathlib import Path as _P
    if _P(ENGINE_PROFILE_PATH).resolve() != WLED_RUNTIME_PROFILE.resolve():
        return
    script = _P(__file__).resolve().parent.parent / "scripts" / "runtime" / "resolve_nodes.py"
    if not script.exists():
        raise RuntimeError(f"resolve_nodes.py not found at {script}")
    args = [sys.executable, str(script), "--template", str(WLED_TEMPLATE_PROFILE), "--out", ENGINE_PROFILE_PATH]
    if not discover:
        args.append("--no-discovery")
    try:
        result = subprocess.run(
            args,
            timeout=30,
            capture_output=True,
            text=True,
        )
        for line in (result.stderr or "").splitlines():
            _log.info("[resolve_nodes] %s", line)
        if result.returncode:
            raise RuntimeError(
                f"resolve_nodes.py exited with {result.returncode}: {result.stderr or ''}".strip()
            )
    except Exception as exc:
        raise RuntimeError(f"resolve_nodes.py failed: {exc}") from exc


_valid_target_ids: frozenset[str]
_capability_targets: list[dict]
_devices: list[dict]
_profile_refresh_lock = threading.RLock()
_wled_profile_revision = 0
_valid_target_ids, _capability_targets, _devices = _load_layout_vocab()


def _refresh_wled_profile(*, reason: str, discover=True) -> set[str]:
    """Refresh endpoint facts while preserving the stable logical layout."""
    global _valid_target_ids, _capability_targets, _devices
    global _wled_profile_revision, _confirmed_off_hosts
    if ENGINE_ADAPTER != "real":
        return set()
    if discover:
        _run_resolve_nodes()
    else:
        _run_resolve_nodes(discover=False)
    with _session_lock, _profile_refresh_lock:
        old_devices = {d["device_id"]: d for d in _devices}
        old_hosts = {d["device_id"]: d.get("host") for d in _devices}
        from light_engine.config import Config as _Cfg
        _Cfg.reset()
        new_ids, new_caps, new_devs = _load_layout_vocab()
        new_hosts = {d["device_id"]: d.get("host") for d in new_devs}
        new_enabled = {d["device_id"]: d.get("enabled", True) for d in new_devs}
        for device in new_devs:
            previous = old_devices.get(device["device_id"], {})
            if (previous.get("host") == device.get("host")
                    and previous.get("enabled", True) == device.get("enabled", True)):
                for key in ("status", "connection_confirmed", "last_seen_ms", "last_output_ms", "error_code"):
                    if key in previous:
                        device[key] = previous[key]
        changed = {
            device_id
            for device_id in old_hosts.keys() | new_hosts.keys()
            if old_hosts.get(device_id) != new_hosts.get(device_id)
            or old_devices.get(device_id, {}).get("enabled", True) != new_enabled.get(device_id)
        }
        _valid_target_ids = new_ids
        _capability_targets = new_caps
        _devices = new_devs
        if changed:
            _wled_profile_revision += 1
            _confirmed_off_hosts = None
            _log.info(
                "%s: updated %d device IPs: %s",
                reason,
                len(changed),
                ", ".join(
                    f"{device_id}: {old_hosts.get(device_id)} -> {new_hosts.get(device_id)}"
                    for device_id in sorted(changed)
                ),
            )
    if changed and _real_adapter is not None:
        with _session_lock:
            _prepare_wled_destinations(allow_additions=False)
    return changed


# ══════════════════════════════════════════════
# mpv IPC 客户端
# ══════════════════════════════════════════════

def _require_owned_mpv_peer(sock, expected_pid: int | None) -> None:
    if not hasattr(socket, "SO_PEERCRED"):
        raise MpvUnavailableError("cannot verify mpv socket peer ownership")
    peer_pid, peer_uid, _ = struct.unpack("iII", sock.getsockopt(
        socket.SOL_SOCKET, socket.SO_PEERCRED, 12,
    ))
    if peer_pid != expected_pid or peer_uid != os.getuid():
        raise MpvUnavailableError(
            f"mpv socket is served by an unowned process (pid={peer_pid}, uid={peer_uid})"
        )


class MpvClient:
    def __init__(
        self,
        sock_path: str,
        *,
        socket_factory: Callable[[], Any] | None = None,
    ):
        self._sock_path = sock_path
        self._socket_factory = socket_factory
        self.peer_pid = None
        self.display_session_id = None

    _SEND_TIMEOUT_S = 2.0

    def _send(self, cmd: list) -> dict:
        s = None
        try:
            s = (
                self._socket_factory()
                if self._socket_factory is not None
                else socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
            )
            s.settimeout(self._SEND_TIMEOUT_S)
            s.connect(self._sock_path)
            if self.peer_pid is not None and sys.platform.startswith("linux"):
                _require_owned_mpv_peer(s, self.peer_pid)
            # Each request uses a fresh connection, so its ID is unique there.
            request_id = 1
            msg = json.dumps({"command": cmd, "request_id": request_id}) + "\n"
            s.sendall(msg.encode())
            resp = b""
            deadline = time.monotonic() + self._SEND_TIMEOUT_S
            while True:
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    raise socket.timeout()
                s.settimeout(remaining)
                chunk = s.recv(4096)
                if not chunk:
                    return {"error": "mpv IPC connection closed before reply"}
                resp += chunk
                while b"\n" in resp:
                    line, resp = resp.split(b"\n", 1)
                    response = json.loads(line)
                    if isinstance(response, dict) and response.get("request_id") == request_id:
                        return response
        except socket.timeout:
            _log.warning("mpv IPC timeout (%.1fs) for command: %s", self._SEND_TIMEOUT_S, cmd)
            return {"error": "timeout"}
        except Exception as e:
            return {"error": str(e)}
        finally:
            if s is not None:
                try:
                    s.close()
                except Exception:
                    pass

    def _command(self, cmd: list) -> dict:
        response = self._send(cmd)
        if response.get("error") != "success":
            raise MpvUnavailableError(f"mpv command {cmd[0]} failed: {response.get('error')}")
        return response

    def play_file(self, path: str):
        # mpv can retain the previous program's explicit track selection across files.
        try:
            self._command(["set_property", "aid", "auto"])
        except MpvUnavailableError as exc:
            _log.warning("Unable to reset mpv audio track selection: %s", exc)
        self._command(["loadfile", path, "replace"])

    def pause(self):
        self._command(["set_property", "pause", True])

    def resume(self):
        self._command(["set_property", "pause", False])

    def stop(self):
        self._command(["stop"])

    def seek(self, position_sec: float):
        self._command(["seek", position_sec, "absolute+exact"])

    def get_duration(self) -> float:
        r = self._send(["get_property", "duration"])
        return r.get("data") or 0.0

    def get_position(self) -> float:
        r = self._send(["get_property", "time-pos"])
        return r.get("data") or 0.0

    def set_volume(self, volume_0_1: float):
        self._command(["set_property", "volume", volume_0_1 * 100])

    def set_mute(self, muted: bool):
        self._command(["set_property", "mute", muted])

    def add_audio_track(self, path: str):
        """Add an external audio file as the selected audio track."""
        self._command(["audio-add", path, "select"])

    def select_external_audio(self, path: str) -> str | None:
        try:
            previous = _mpv_audio_property(self, "current-tracks/audio/id")
        except MpvUnavailableError as exc:
            return f"external audio {path}: {exc}"
        try:
            self.add_audio_track(path)
            selected = _mpv_audio_property(self, "current-tracks/audio/external-filename")
            if isinstance(selected, str) and Path(selected).resolve() == Path(path).resolve():
                return None
            reason = "mpv did not select the requested track"
        except MpvUnavailableError as exc:
            reason = str(exc)
        try:
            self._command(["set_property", "aid", previous if type(previous) is int else "no"])
        except MpvUnavailableError as exc:
            reason = f"{reason}; embedded track restoration failed: {exc}"
        return f"external audio {path}: {reason}"

    def get_idle_active(self) -> bool:
        """Return True when mpv is idle (no file loaded / playback finished)."""
        r = self._send(["get_property", "idle-active"])
        return bool(r.get("data", False))


# ══════════════════════════════════════════════
# 内存状态 —— Postman 测试时状态会随操作变化
# ══════════════════════════════════════════════

_state = {
    "system_state": "running",
    "playback_state": "idle",
    "show_id": None,
    "position_ms": 0,
    "duration_ms": 0,
    "brightness": 1.0,
    "color_temperature": 4200,
    "audio_available": True,
    "video_available": True,
    "audio_link_enabled": True,
    "video_link_enabled": True,
    # V1.1
    "volume": 0.5,
    "muted": False,
    "scene_id": None,
    # V1.2
    "brightness_scale": BRIGHTNESS_SCALE_DEFAULT,
}

# Internal fields hidden from the /shows API response.
_SHOW_INTERNAL_FIELDS = {"media_path", "show_yaml", "aux_triggers", "audio_path"}

# Overridable in tests via monkeypatch; None means use shows_loader discovery.
_shows: list[dict] | None = None


def _load_shows() -> list[dict]:
    if _shows is not None:
        return _shows
    from . import shows_loader
    return shows_loader.load_shows()

def _filter_show_fields(show: dict) -> dict:
    return {k: v for k, v in show.items() if k not in _SHOW_INTERNAL_FIELDS}


_scenes: dict[str, dict] = {}  # 启动时由下方 _scenes.update(_load_scenes()) 从 SCENE_FILE_PATH 恢复


def _now_ms() -> int:
    return int(time.time() * 1000)


def _live_position_ms() -> int:
    """Return live mpv position in ms; falls back to stored position if mpv unavailable or idle."""
    if _mpv is None:
        return _state["position_ms"]
    try:
        if _mpv.get_idle_active():
            return _state["position_ms"]
        pos = _mpv.get_position()
        if pos <= 0:
            return _state["position_ms"]
        return int(pos * 1000)
    except Exception:
        return _state["position_ms"]


def _write_wled(scale: float | None, *, keep_off: bool = False, devices=None) -> None:
    from . import wled_brightness

    global _wled_writes
    if devices is None:
        devices = _enabled_wled_devices()
    try:
        attempts = wled_brightness.apply_managed(devices, scale, WLED_HTTP_TIMEOUT_S, keep_off=keep_off)
    except wled_brightness.ManagedStateError as exc:
        _wled_writes = exc.attempts
        raise
    else:
        _wled_writes = attempts or []


def _prepare_wled_destinations(*, allow_additions: bool) -> None:
    """Retire obsolete addresses before provisioning newly observed nodes."""
    global _brightness_error
    adapter = _real_adapter
    if not hasattr(adapter, "set_ddp_destinations"):
        return
    confirmed = adapter.ddp_destinations or {}
    candidates = {
        d["device_id"].removeprefix("node_"): d
        for d in _enabled_wled_devices() if d.get("connection_confirmed")
    }
    retained = {
        node: device["host"] for node, device in candidates.items()
        if confirmed.get(node) == device["host"]
    }
    _pending_wled_brightness.intersection_update(
        (candidates[node]["device_id"], host) for node, host in retained.items()
    )
    adapter.set_ddp_destinations(retained)
    additions = [d for node, d in candidates.items() if node not in retained]
    if not additions or not allow_additions:
        return
    try:
        _write_wled(_preference("brightness") or None, keep_off=True, devices=additions)
    except RuntimeError as exc:
        _brightness_error = str(exc)
    else:
        _brightness_error = None
    approved = {attempt["host"] for attempt in _wled_writes if attempt["confirmed"]}
    retained.update({
        node: d["host"] for node, d in candidates.items() if d["host"] in approved
    })
    adapter.set_ddp_destinations(retained)


def _push_brightness_scale(*, keep_off=False, retry_pending=False) -> None:
    """Apply positive brightness to admitted routes or stage it with power off."""
    from .wled_brightness import ManagedStateError

    global _brightness_error, _pending_wled_brightness
    pending = _pending_wled_brightness
    _pending_wled_brightness = set()
    if (ENGINE_ADAPTER != "real" or _real_adapter is None
            or (_preferences and _preferences.data["intent"] == "off")):
        return
    scale = _preference("brightness")
    if not keep_off and getattr(_real_adapter, "sender", None) is None:
        return
    devices = _enabled_wled_devices()
    managed_routes = not keep_off and hasattr(_real_adapter, "set_ddp_destinations")
    if managed_routes:
        if _real_adapter.sender.poll() is not None:
            return
        destinations = _real_adapter.ddp_destinations or {}
        devices = [d for d in devices
                   if destinations.get(d["device_id"].removeprefix("node_")) == d["host"]]
    if retry_pending:
        if not managed_routes:
            return
        devices = [d for d in devices if (d["device_id"], d["host"]) in pending]
    if scale == 0 or not devices:
        return
    try:
        _write_wled(scale, keep_off=keep_off, devices=devices)
    except RuntimeError as exc:
        _brightness_error = str(exc)
        if managed_routes:
            confirmed = ({(d["device_id"], d["host"]) for d in exc.attempts if d["confirmed"]}
                         if isinstance(exc, ManagedStateError) else set())
            _pending_wled_brightness = {(d["device_id"], d["host"]) for d in devices} - confirmed
        _log.warning("WLED brightness write was not fully confirmed: %s", exc)
    else:
        _brightness_error = None


def _push_wled_off() -> None:
    """Prevent WLED returning to lit local state after the sender stops."""
    global _power_error, _confirmed_off_hosts, _off_request_submitted
    if _real_adapter is None:
        return
    from .wled_brightness import ManagedStateError
    devices = _enabled_wled_devices()
    if not devices:
        _off_request_submitted = False
        _confirmed_off_hosts = frozenset()
        _power_error = None
        return
    try:
        _write_wled(None)
    except RuntimeError as exc:
        _off_request_submitted = isinstance(exc, ManagedStateError) and exc.submitted
        _confirmed_off_hosts = None
        _power_error = str(exc)
        raise
    _off_request_submitted = True
    _power_error = None
    _confirmed_off_hosts = frozenset(d["host"] for d in devices)


def _enabled_wled_devices():
    return [d for d in _devices if d.get("host") and d.get("enabled", True)
            and d.get("device_type") == WLED_DEVICE_TYPE]


import urllib.error
import urllib.request
from contextlib import closing, suppress

def _probe_devices() -> None:
    """Collect one batch, then publish it for unchanged device endpoints."""
    from concurrent.futures import ThreadPoolExecutor
    from .wled_brightness import MAX_HTTP_WORKERS, reports_off

    global _devices
    global _confirmed_off_hosts, _power_error
    t = _now_ms()
    with _session_lock:
        prefs = _preferences
        off_token = prefs.token if prefs and prefs.data["intent"] == "off" else None
        confirmed = _confirmed_off_hosts
        with _profile_refresh_lock:
            revision = _wled_profile_revision
            devices = _devices.copy()

    def probe(d):
        off = False
        if not d.get("enabled", True):
            return d, {"status": "offline", "connection_confirmed": False,
                       "error_code": "MDNS_UNRESOLVED"}, off
        host = d.get("host")
        try:
            endpoint = "si" if off_token is not None else "info"
            with closing(urllib.request.urlopen(
                f"http://{host}/json/{endpoint}", timeout=WLED_HTTP_TIMEOUT_S,
            )) as response:
                payload = json.load(response)
                if off_token is not None:
                    off = reports_off(payload)
                elif not isinstance(payload, dict) or not isinstance(payload.get("ver"), str):
                    raise ValueError("invalid WLED information response")
            result = {"status": "online", "connection_confirmed": True,
                      "last_seen_ms": t, "error_code": None}
        except (urllib.error.HTTPError, ValueError, AttributeError, KeyError, TypeError):
            result = {"status": "fault", "connection_confirmed": False,
                      "error_code": "WLED_READBACK_FAILED"}
        except (OSError, urllib.error.URLError):
            result = {"status": "offline", "connection_confirmed": False,
                      "error_code": "WLED_UNREACHABLE"}
        return d, result, off

    candidates = [d for d in devices if not d.get("enabled", True)
                  or (d.get("device_type") == WLED_DEVICE_TYPE and d.get("host"))]
    updates = []
    if candidates:
        with ThreadPoolExecutor(max_workers=min(MAX_HTTP_WORKERS, len(candidates))) as executor:
            updates = list(executor.map(probe, candidates))
    def endpoint_key(d):
        return d.get("device_id"), d.get("host"), d.get("enabled", True)

    by_endpoint = {endpoint_key(d): result for d, result, _ in updates}
    with _profile_refresh_lock:
        if revision != _wled_profile_revision:
            return
        _devices = [{**d, **by_endpoint.get(endpoint_key(d), {})} for d in _devices]
    if off_token is not None:
        with _session_lock:
            if (prefs is _preferences and prefs.token == off_token
                    and prefs.data["intent"] == "off"
                    and revision == _wled_profile_revision
                    and confirmed is _confirmed_off_hosts):
                off_readback = {d.get("host") for d, _, off in updates if off}
                hosts = frozenset(d["host"] for d in _enabled_wled_devices())
                if hosts <= off_readback:
                    _confirmed_off_hosts = hosts
                    _power_error = None
                else:
                    _confirmed_off_hosts = None
                    _power_error = "WLED off state is not confirmed"

def _record_ddp_submissions(report: dict) -> None:
    global _devices
    attempts = report.get("node_submissions", {})
    submitted_ms = report.get("submitted_ms")
    if not attempts or submitted_ms is None:
        return
    by_device = {f"node_{node_id}": attempt for node_id, attempt in attempts.items()}
    with _profile_refresh_lock:
        updated = []
        for device in _devices:
            attempt = by_device.get(device["device_id"])
            if (attempt and attempt["host"] == device.get("host")
                    and attempt["submitted"] and device.get("enabled", True)):
                device = {**device, "last_output_ms": max(device["last_output_ms"], submitted_ms)}
            updated.append(device)
        _devices = updated


# ══════════════════════════════════════════════
# Real adapter (None in mock mode)
# ══════════════════════════════════════════════

_real_adapter = None
_preferences = None
_audio_system = None
_route_gate = False
_power_error = None
_lighting_error = None
_confirmed_off_hosts = None
_off_request_submitted = False
_wled_writes = []
_brightness_error = None
_pending_wled_brightness: set[tuple[str, str]] = set()

def _init_real_adapter():
    global _real_adapter
    if ENGINE_ADAPTER != "real":
        return
    _real_adapter = None
    try:
        from .managed_adapter import ManagedAdapter
        from .config import MPV_SOCKET_PATH
        adapter = ManagedAdapter(
            profile_path=ENGINE_PROFILE_PATH,
            mpv_socket_path=MPV_SOCKET_PATH,
        )
        adapter.validate_software()
        _real_adapter = adapter
        _log.info("engine_adapter: real adapter initialized")
    except Exception as exc:
        _log.error("engine_adapter: failed to init real adapter: %s", exc)



def _detect_video_available() -> bool:
    """Return whether a compositor and connected physical display are observable."""
    global _display_session_id
    if not VIDEO_DETECT_ENABLED:
        return True
    from .config import (WaylandSessionProbeError, uses_wayland, wayland_session_environment,
                         wayland_display_socket, mutter_has_logical_output)
    if not uses_wayland():
        try:
            result = subprocess.run(
                ["xrandr", "--query"], capture_output=True, text=True, timeout=5,
                env={**os.environ, "DISPLAY": os.environ.get("DISPLAY", ":0")},
            )
        except (OSError, subprocess.TimeoutExpired) as exc:
            _log.warning("X11 output probe failed: %s", exc)
            return False
        return result.returncode == 0 and any(
            "HDMI" in line and " connected" in line for line in result.stdout.splitlines()
        )
    drm = _drm_connection_state()
    try:
        session = wayland_session_environment()
    except WaylandSessionProbeError as exc:
        _media_observation.update(graphical_session=None, compositor_output=None,
                                  physical_connection=drm, session_error=str(exc))
        return False
    _media_observation["session_error"] = None
    _display_session_id = session.get("XDG_SESSION_ID") if session else None
    if session is None:
        _media_observation.update(graphical_session=False, compositor_output=False,
                                  physical_connection=drm)
        return False
    if not wayland_display_socket(session):
        _media_observation.update(graphical_session=True, compositor_output=False,
                                  physical_connection=drm)
        return False
    _media_observation["graphical_session"] = True
    env = {**os.environ, **session}
    env["DBUS_SESSION_BUS_ADDRESS"] = f"unix:path={session['XDG_RUNTIME_DIR']}/bus"
    try:
        result = subprocess.run(
            ["gdbus", "call", "--session", "--dest", "org.gnome.Mutter.DisplayConfig",
             "--object-path", "/org/gnome/Mutter/DisplayConfig", "--method",
             "org.gnome.Mutter.DisplayConfig.GetCurrentState"],
            capture_output=True, text=True, timeout=3, env=env,
        )
        active = mutter_has_logical_output(result.stdout) if result.returncode == 0 else None
    except (OSError, subprocess.TimeoutExpired):
        active = None
    _media_observation.update(compositor_output=active, physical_connection=drm)
    return active is True and drm == "connected"


def _drm_connection_state() -> str:
    """Report connected/disconnected only when DRM exposes a definite connector state."""
    from pathlib import Path
    states = []
    for path in Path("/sys/class/drm").glob("card*-*"):
        try:
            status = (path / "status").read_text(encoding="ascii").strip().lower()
        except OSError:
            continue
        if status in {"connected", "disconnected"}:
            states.append(status)
    if "connected" in states:
        return "connected"
    return "disconnected" if states else "unknown"


_media_observation = {"graphical_session": False, "compositor_output": False,
                      "physical_connection": "unknown", "mpv_ipc": False,
                      "mpv_vo": False, "mpv_window": None, "mpv_error": None}
_mpv_retry_at = 0.0
_mpv_retry_delay_s = 1.0
_display_session_id = None
_degenerate_window_session = None
_program_audio_observation: dict[str, Any] = {}
_program_audio_recovery = None
_PROGRAM_AUDIO_SETTLE_SECONDS = 8
_PROGRAM_AUDIO_MAX_RETRY_SECONDS = 32
_PROGRAM_AUDIO_OBSERVATION_SECONDS = 3


def _mpv_wayland_size(media: MpvClient) -> tuple[int, int] | None:
    properties = {}
    for name in WAYLAND_WINDOW_PROPERTIES:
        reply = media._send(["get_property", name])
        if reply.get("error") != "success":
            return None
        properties[name] = reply.get("data")
        if name in ("vo-configured", "fullscreen") and properties[name] is not True:
            return None
        if name == "options/gpu-context" and properties[name] != "wayland":
            return None
    return fullscreen_wayland_size(properties)


def observe_media(*, probe_program_audio=None) -> None:
    """Collect media and graphical facts outside REST and WS request paths."""
    from .config import uses_wayland

    global _degenerate_window_session
    graphical = _detect_video_available()
    media = _mpv
    generation = _session_generation
    observer = _mpv_observer
    audio_epoch = observer.get("audio_epoch", 0) if observer is not None else None
    audio_system = _audio_system
    audio = audio_system.snapshot() if audio_system is not None else {}
    digital = audio.get("digital_target") or {}
    digital_available = digital.get("kind") in {"phone_pcm", "program_pcm"}
    renderer_audio = getattr(_real_adapter, "status", {}).get("audio") or {}
    mic_available = (_preferences is not None and _preferences.data["mode"] == "mic"
                     and renderer_audio.get("effective") == "wled"
                     and renderer_audio.get("phase") == "applied")
    ipc = False
    ipc_error = None
    mpv_vo = False
    window = None
    video = False
    position_ms = None
    have_audio_track = None
    audio_track = None
    audio_tracks = []
    if media is not None:
        reply = media._send(["get_property", "idle-active"])
        ipc = reply.get("error") == "success"
        if not ipc:
            ipc_error = f"unable to observe mpv IPC: {reply.get('error')}"
        if ipc:
            window = _mpv_wayland_size(media)
            mpv_vo = window is not None and min(window) > 1
        if ipc and reply.get("data") is False:
            tracks = media._send(["get_property", "track-list"])
            if tracks.get("error") == "success" and isinstance(tracks.get("data"), list):
                valid_tracks = [track for track in tracks["data"] if isinstance(track, dict)]
                selected = [track for track in valid_tracks if track.get("selected")]
                audio_tracks = [track for track in valid_tracks if track.get("type") == "audio"]
                video = any(track.get("type") == "video" and not track.get("albumart")
                            for track in selected)
                audio_track = next((track for track in selected if track.get("type") == "audio"), None)
                have_audio_track = audio_track is not None
                digital_available |= have_audio_track
            position = media._send(["get_property", "time-pos"])
            value = position.get("data")
            if (position.get("error") == "success" and type(value) in (int, float)
                    and math.isfinite(value) and value >= 0):
                position_ms = int(value * 1000)

    with _session_lock:
        if generation != _session_generation or media is not _mpv:
            return
        if MANAGED_PULSE_AUDIO:
            _observe_program_audio(
                media if ipc else None, audio, have_audio_track, audio_track,
                probe=probe_program_audio, ipc_error=ipc_error,
            )
        process_alive = _mpv_proc is None or _mpv_proc.poll() is None
        failure = None if ipc and process_alive else (
            "process_exited" if not process_alive else ("ipc_unavailable" if media else "not_started"))
        invalid_window = graphical and window is not None and min(window) == 1
        window_session = (generation, media, _display_session_id) if invalid_window else None
        persistent_window = window_session is not None and window_session == _degenerate_window_session
        _degenerate_window_session = window_session
        if failure is None and graphical and not mpv_vo:
            failure = "degenerate_video_window" if invalid_window else "video_output_unavailable"
        _media_observation.update(mpv_ipc=ipc, mpv_vo=mpv_vo, mpv_window=window, mpv_error=failure)
        _state.update(video_available=video and (not uses_wayland() or (graphical and mpv_vo)),
                      audio_available=digital_available or mic_available)
        active = _state["playback_state"] in {"playing", "paused"}
        if active and _session_show and observer is not None and observer is _mpv_observer:
            if audio_epoch == observer.get("audio_epoch", 0):
                observer["program_analysis"] = (audio_epoch, _program_analysis_target(_session_show, audio_tracks))
            _refresh_lighting_audio()
        if position_ms is not None and active:
            _state["position_ms"] = position_ms
        previous_session = getattr(media, "display_session_id", None)
        session_changed = previous_session is not None and previous_session != _display_session_id
        replaced_session = graphical and _display_session_id is not None and session_changed
        if active and _mpv_proc is not None and (replaced_session or persistent_window and video):
            if replaced_session:
                code, message, failure = ("MPV_DISPLAY_SESSION_CHANGED", "mpv belongs to a previous Wayland session",
                                          "session_changed")
            else:
                code, message, failure = ("MPV_VIDEO_WINDOW_INVALID", f"Fullscreen Wayland window is {window[0]}x{window[1]}",
                                          "degenerate_video_window")
            _finalize_playback_error(generation, code, message)
            _media_observation.update(mpv_ipc=ipc and _mpv is media, mpv_vo=False, mpv_error=failure)
            _state["video_available"] = False
            return
        if not active and _mpv_proc is not None and session_changed:
            from .config import MPV_SOCKET_PATH
            with _program_audio_lock:
                _discard_mpv(MPV_SOCKET_PATH)
            _media_observation.update(mpv_ipc=False, mpv_vo=False, mpv_window=None,
                                      mpv_error="session_changed")
            failure = "session_changed"
        if _state["playback_state"] == "paused" and failure in {"process_exited", "ipc_unavailable", "not_started"}:
            _finalize_playback_error(generation, "MPV_UNAVAILABLE",
                                     f"paused playback lost its mpv {failure}")
        elif graphical and failure and _state["playback_state"] == "playing":
            # The active-playback watchdog owns termination so a transient IPC
            # timeout does not reset the media clock.
            pass
        elif graphical and failure and _state["playback_state"] != "paused" and time.monotonic() >= _mpv_retry_at:
            _ensure_mpv_at_startup()



def _merge_manual_target(
    targets: dict[str, dict],
    tid: str,
    effect_type: str,
    hw_color: list,
    *,
    speed: float = 1.0,
    intensity: float = 1.0,
    effect_params: dict[str, Any] | None = None,
) -> None:
    """Expand broadcasts before persisting the updated target set."""
    strip_ids = _valid_target_ids - {"all", "starry_sky"}
    entry = {
        "target_id": tid,
        "effect_type": effect_type,
        "color": hw_color,
        "speed": speed,
        "intensity": intensity,
        "effect_params": dict(effect_params or {}),
    }
    if tid == "all":
        for sid in strip_ids:
            targets[sid] = {**entry, "target_id": sid}
    else:
        targets[tid] = entry


def _save_manual_targets(targets: dict[str, dict]) -> None:
    if _preferences is None or not targets:
        return
    intent = _preferences.data["intent"]
    if intent == "off":
        _preferences.save(targets=targets)
    else:
        _preferences.set_intent("manual", _preferences.token, targets=targets)


def _set_manual_target(target_id, effect_type, color, **parameters):
    if _preferences is None:
        return
    targets = dict(_preferences.data["targets"])
    _merge_manual_target(targets, target_id, effect_type, color, **parameters)
    _save_manual_targets(targets)


def _preference(key: str):
    prefs = _preferences
    if prefs is not None:
        return prefs.data[key]
    return _state["brightness_scale" if key == "brightness" else key]


# ══════════════════════════════════════════════
# Status
# ══════════════════════════════════════════════

def get_status() -> dict:
    from .config import SERVICE_NAME, HOST_ID, API_VERSION, SERVICE_VERSION
    return {
        "service": SERVICE_NAME,
        "host_id": HOST_ID,
        "api_version": API_VERSION,
        "version": SERVICE_VERSION,
        "time_ms": _now_ms(),
        "display": dict(_media_observation),
    }


# ══════════════════════════════════════════════
# State
# ══════════════════════════════════════════════

def get_state() -> dict:
    devices = _devices
    safe_devices = [
        {k: v for k, v in d.items() if k != "host" and not k.startswith("_")}
        for d in devices
    ]
    return {**get_runtime_state_snapshot(),
            "position_ms": _state["position_ms"], "duration_ms": _state["duration_ms"],
            "devices": safe_devices}


# ══════════════════════════════════════════════
# Brightness scale (V1.2)
# ══════════════════════════════════════════════

def get_brightness_scale() -> dict:
    return {"brightness_scale": _preference("brightness")}


def brightness_scale_set(brightness_scale: float, transition_ms: float) -> tuple[dict, None]:
    if _preferences:
        _preferences.save(brightness=brightness_scale)
    else:
        _state["brightness_scale"] = brightness_scale
    _push_brightness_scale()
    return {
        "brightness_scale": _preference("brightness"),
        "transition_ms": transition_ms,
        "accepted": True,
        "output_error": _brightness_error,
    }, None


# ══════════════════════════════════════════════
# Shows
# ══════════════════════════════════════════════

def get_shows() -> list[dict]:
    return [_filter_show_fields(s) for s in _load_shows()]

# ══════════════════════════════════════════════
# Capabilities
# ══════════════════════════════════════════════

def get_capabilities() -> dict:
    # Targets remain the existing layout-derived V1 discovery surface. Effects
    # and event vocabulary are an APP compatibility projection and must not
    # reveal the engine's effect-registration metadata.
    from .app_v1 import capabilities

    return capabilities(_capability_targets)


# ══════════════════════════════════════════════
# Playback
# ══════════════════════════════════════════════

_mpv: MpvClient | None = None
_mpv_proc: subprocess.Popen | None = None
_audio_pending = True
_audio_application_error = None
# Playback may wait for Engine readiness while PA arbitrates the speaker.
_program_audio_lock = threading.Lock()
_session_lock = threading.RLock()
_session_generation = 0
_mpv_observer = None
_media_loading_generation = None
_session_show: dict | None = None


def _serialized_session(fn):
    @wraps(fn)
    def wrapped(*args, **kwargs):
        with _session_lock:
            result = fn(*args, **kwargs)
            _reconcile_lighting()
            return result
    return wrapped


brightness_scale_set = _serialized_session(brightness_scale_set)


def _reconcile_lighting(*, playing=False, start_ms=None, wait=False):
    global _lighting_error
    if _preferences is None or _real_adapter is None:
        return
    from .managed_adapter import EnginePreparationError
    with _session_lock:
        try:
            _sync_lighting(playing=playing, start_ms=start_ms, wait=wait)
        except EnginePreparationError as exc:
            _log.warning("Managed lighting preparation failed: %s", exc)
            _lighting_error = None
            return str(exc)
        except (OSError, RuntimeError) as exc:
            if _lighting_error != str(exc):
                _log.warning("Managed lighting could not reconcile: %s", exc)
            _lighting_error = str(exc)
            return _lighting_error
        else:
            _lighting_error = None


def _reconcile_lighting_after_device_probe():
    global _brightness_error, _wled_writes

    with _session_lock:
        previous_writes = _wled_writes
        error = _reconcile_lighting()
        if error is None and _pending_wled_brightness:
            admission_writes = _wled_writes if _wled_writes is not previous_writes else []
            admission_error = _brightness_error if admission_writes else None
            _push_brightness_scale(retry_pending=True)
            if admission_writes and _wled_writes is not admission_writes:
                _wled_writes = admission_writes + _wled_writes
                _brightness_error = "; ".join(filter(None, (admission_error, _brightness_error))) or None


def _sync_lighting(*, playing=False, start_ms=None, wait=False):
    global _confirmed_off_hosts
    if _preferences is None or _real_adapter is None:
        return
    with _session_lock:
        adapter = _real_adapter
        show = _session_show
        facts = _audio_system.snapshot() if _audio_system else {}
        speaker = facts.get("speaker", {})
        phone = speaker.get("status") == "routed" or (
            speaker.get("status") == "switching"
            and getattr(adapter, "command", None)
            and adapter.command["role"] == "music"
        )
        playback = "playing" if playing else _state["playback_state"]
        intent = _preferences.data["intent"]
        after_end = "music" if phone else "none"
        role = intent
        if intent == "follow":
            role = after_end
            position = start_ms if start_ms is not None else _state["position_ms"]
            within_show = show and position < show.get("_engine_duration_ms",float("inf"))
            if within_show and show.get("show_yaml") and (
                playback == "playing" or (playback == "paused" and not phone)
            ):
                role = "show"
        elif intent == "off":
            role = "none"
        if role == "none":
            _pending_wled_brightness.clear()
        spec = {"role":role,"role_on_video_end":after_end,"show":show,
                "video_generation":_session_generation,"seek_generation":adapter.seek_generation,
                "targets":list(_preferences.data["targets"].values()) if role=="manual" else [],
                "mode":_preferences.data["mode"],"program_playing":bool(show and playback == "playing"),
                "mic_sender":os.environ.get("LIGHT_BELT_MIC_SENDER")}
        spec["target"] = _lighting_audio_target(spec)
        if _preference("brightness") == 0:
            spec["brightness_zero"] = True
        had_sender = adapter.sender is not None
        hosts = frozenset(d["host"] for d in _enabled_wled_devices())
        if intent == "off":
            try:
                adapter.configure(spec)
            finally:
                if hasattr(adapter, "set_ddp_destinations"):
                    adapter.set_ddp_destinations({})
                if had_sender or hosts != _confirmed_off_hosts:
                    _push_wled_off()
        else:
            if role != "none":
                if hasattr(adapter, "set_ddp_destinations"):
                    _prepare_wled_destinations(allow_additions=True)
                elif not had_sender:
                    _push_brightness_scale(keep_off=True)
            adapter.configure(spec, wait=wait and role != "none")
            if role == "none" and hasattr(adapter, "set_ddp_destinations"):
                adapter.set_ddp_destinations({})
            if role == "none" and (had_sender or (
                ENGINE_ADAPTER == "real" and hosts and hosts != _confirmed_off_hosts
            )):
                _push_wled_off()
            elif role != "none":
                _confirmed_off_hosts = None


def _program_analysis_target(show, audio_tracks):
    track = next((track for track in audio_tracks if track.get("selected")), None)
    if not track or type(track.get("id")) is not int:
        return None
    external = track.get("external") is True
    path = show.get("audio_path" if external else "media_path")
    if path:
        suffix = Path(path).suffix.lower()
        codec = track.get("codec") or ""
        file_codec = ((suffix == ".flac" and codec == "flac")
                      or (suffix == ".mp3" and codec == "mp3")
                      or (suffix == ".wav" and codec.startswith("pcm_")))
        if file_codec:
            file_tracks = [candidate for candidate in audio_tracks if
                           (candidate.get("external") is True) == external and
                           candidate.get("external-filename") == track.get("external-filename")]
            filename = track.get("external-filename")
            if len(file_tracks) == 1 and (not external or isinstance(filename, str)
                                          and Path(filename).resolve() == Path(path).resolve()):
                return {"kind": "file", "path": path, "track_id": track["id"]}
    return {"kind": "program_pcm", "track_id": track["id"]}


def _lighting_audio_target(spec):
    facts = _audio_system.snapshot() if _audio_system else {}
    speaker = facts.get("speaker", {}).get("status")
    digital = facts.get("digital_target") or {}
    if spec["mode"] == "auto":
        if speaker == "routed" and digital.get("kind") == "phone_pcm":
            return digital
        if (speaker not in ("routed", "switching") and not _route_gate and spec["program_playing"]
                and spec["video_generation"] == _session_generation):
            observer = _mpv_observer or {}
            epoch, program = observer.get("program_analysis", (None, None))
            if program is None or epoch != observer.get("audio_epoch", 0):
                return {"kind": "none"}
            if program.get("kind") == "file":
                return program
            proof = _program_audio_observation
            target = proof.get("program_pcm")
            if (target and (proof.get("track") or {}).get("id") == program["track_id"]
                    and _program_observation_age() is not None):
                return target
    return {"kind": "none"}


def _refresh_lighting_audio():
    adapter = _real_adapter
    if adapter is not None and hasattr(adapter, "refresh_audio"):
        adapter.refresh_audio()


def gate_program(muted):
    global _route_gate, _audio_pending, _audio_application_error
    with _program_audio_lock:
        _route_gate = muted
        _audio_pending = True
        client = _mpv
        if client is None or (_mpv_proc is not None and _mpv_proc.poll() is not None):
            _audio_pending = True
            return
        try:
            _apply_program_gate(client)
        except MpvUnavailableError as exc:
            _audio_application_error = str(exc)
            raise


def _apply_program_gate(client):
    effective = _route_gate or _preference("muted")
    if MANAGED_PULSE_AUDIO:
        # Release uses fresh stream identity from the audio observer.
        if effective:
            _set_managed_mute(client, True, _mpv_audio_property(client, "current-ao"))
        return
    client.set_mute(effective)
    if client._command(["get_property", "mute"]).get("data") is not effective:
        raise MpvUnavailableError("mpv mute did not match the requested output gate")


def _mpv_audio_property(client, name):
    reply = client._send(["get_property", name])
    error = reply.get("error")
    if error == "success":
        return reply.get("data")
    if error == "property unavailable":
        return None
    raise MpvUnavailableError(f"unable to read mpv {name}: {error}")


def _audio_property_matches(name, actual, wanted):
    if name in {"volume", "ao-volume"}:
        # mpv stores float32 values. PulseAudio also quantizes AO volume in
        # units of PA_VOLUME_NORM (65536), or about 0.00153 on mpv's scale.
        return type(actual) in (int, float) and math.isclose(
            actual, wanted, rel_tol=1e-7, abs_tol=0.002 if name == "ao-volume" else 1e-12,
        )
    return type(actual) is type(wanted) and actual == wanted


def _verify_audio_property(client, name, wanted):
    actual = _mpv_audio_property(client, name)
    if not _audio_property_matches(name, actual, wanted):
        client._command(["set_property", name, wanted])
        actual = _mpv_audio_property(client, name)
    if not _audio_property_matches(name, actual, wanted):
        raise MpvUnavailableError(f"mpv {name} did not match the requested audio state")
    return actual


def _set_managed_mute(client, muted, backend):
    if muted:
        _verify_audio_property(client, "mute", True)
    if backend == "pulse":
        _verify_audio_property(client, "ao-mute", muted)
    if not muted:
        _verify_audio_property(client, "mute", False)


def _fresh_program_audio(audio):
    if not isinstance(audio, dict):
        return None
    at = audio.get("program_observed_at")
    if (type(at) not in (int, float) or not 0 <= time.monotonic() - at <= _PROGRAM_AUDIO_OBSERVATION_SECONDS
            or type(audio.get("program_pa_generation")) is not int
            or not audio.get("program_pa_cookie") or audio.get("program_stream_error")):
        return None
    return audio


def _program_route_identity(audio, pid):
    output = audio.get("audio_output", {})
    stream = audio.get("program_stream") or {}
    if (pid is None or not output.get("available") or not output.get("sink")
            or type(output.get("index")) is not int or stream.get("sink_index") != output["index"]
            or stream.get("pid") != pid or type(stream.get("index")) is not int
            or stream.get("pa_generation") != audio.get("program_pa_generation")
            or type(stream.get("flow_generation")) is not int):
        return None
    return (audio["program_pa_cookie"], stream["pa_generation"], stream["flow_generation"], pid, stream["index"],
            stream.get("client_index"), output["sink"], output["index"])


def _mpv_program_identity(client):
    return (_mpv_audio_property(client, "path"), _mpv_audio_property(client, "aid"),
            (_mpv_observer or {}).get("audio_epoch", 0))


def _recover_program_output(client, requested, configured, backend, audio):
    global _program_audio_recovery
    output = audio.get("audio_output", {})
    key = (client, _session_generation, requested, output.get("index"),
           audio["program_pa_cookie"], audio["program_pa_generation"])
    now = time.monotonic()
    recovery = _program_audio_recovery
    if recovery is None or recovery["key"] != key:
        recovery = {"key": key, "retry_at": now + _PROGRAM_AUDIO_SETTLE_SECONDS,
                    "delay": _PROGRAM_AUDIO_SETTLE_SECONDS}
        _program_audio_recovery = recovery
        if configured != requested:
            client._command(["set_property", "audio-device", requested])
        return False
    if now < recovery["retry_at"]:
        return False
    # ao-mute reads the connection already held by mpv. That connection can
    # still answer after Host has switched to a different PulseAudio server.
    recovery["delay"] = min(recovery["delay"] * 2,
                            _PROGRAM_AUDIO_MAX_RETRY_SECONDS)
    recovery["retry_at"] = now + recovery["delay"]
    if configured != requested:
        client._command(["set_property", "audio-device", requested])
    elif requested != "null/" and backend is not None:
        client._command(["ao-reload"])
    return True


def _observe_program_audio(client, audio, has_audio_track, track, *, probe=None, ipc_error=None):
    global _program_audio_observation, _program_audio_recovery, _audio_pending, _audio_application_error
    with _program_audio_lock:
        output = audio.get("audio_output", {})
        pid = client.peer_pid if client is not None else None
        sink = output.get("sink") if output.get("available") else None
        observed = {
            "pid": pid, "has_audio_track": has_audio_track, "requested_sink": sink,
            "playback_generation": _session_generation,
            "track": {key: track[key] for key in ("id", "codec", "external", "external-filename")
                      if key in track} if track else None,
            "route_verified": False, "gate_requested": _route_gate,
            "pulse_stream": None, "route_identity": None,
            "track_error": (_session_show or {}).get("audio_selection_error"),
        }
        try:
            if client is None:
                _audio_pending = True
                if ipc_error:
                    _audio_application_error = ipc_error
                observed["reason"] = ipc_error or "mpv audio is not observable"
                return
            backend = _mpv_audio_property(client, "current-ao")
            configured = _mpv_audio_property(client, "audio-device")
            observed.update(mpv_backend=backend, mpv_audio_device=configured)
            _audio_pending = True
            if not has_audio_track or _state["playback_state"] not in {"playing", "paused"}:
                _set_managed_mute(client, True, backend)
                observed["reason"] = "program has no selected audio track"
                return
            media_identity = _mpv_program_identity(client)
            sample = probe() if probe else {}
            fresh = _fresh_program_audio(sample)
            if fresh is None:
                observed["reason"] = ((sample.get("program_stream_error") if isinstance(sample, dict) else None)
                                      or "waiting for a current PulseAudio observation")
                previous = _program_audio_observation
                identity = previous.get("route_identity")
                # A failed read cannot issue a new release. Keep an already
                # open output only for the remaining life of its prior proof.
                if (identity and isinstance(sample, dict) and not sample.get("program_route_changed")
                        and _program_observation_age() is not None
                        and identity[2] == media_identity
                        and backend == "pulse" and configured == previous.get("mpv_audio_device")
                        and not _route_gate and not _preference("muted")
                        and previous.get("mpv_muted") is False
                        and _mpv_audio_property(client, "mute") is False):
                    reason = observed["reason"]
                    observed.update(previous, observation_error=reason)
                    return
                _set_managed_mute(client, True, backend)
                return
            output = fresh.get("audio_output", {})
            sink = output.get("sink") if output.get("available") else None
            observed["requested_sink"] = sink
            requested = f"pulse/{sink}" if sink else "null/"
            route = _program_route_identity(fresh, pid)
            if not media_identity[0] or media_identity[1] != (track or {}).get("id"):
                _set_managed_mute(client, True, backend)
                observed["reason"] = "mpv audio track changed during observation"
                return
            if route is None or backend != "pulse" or configured != requested:
                _verify_audio_property(client, "mute", True)
                if backend == "pulse":
                    try:
                        _verify_audio_property(client, "ao-mute", True)
                    except MpvUnavailableError as exc:
                        observed["pulse_mute_error"] = str(exc)
                retrying = _recover_program_output(client, requested, configured, backend, fresh)
                observed["reason"] = output.get("reason") or (
                    "PulseAudio did not establish the program output; recovery will retry" if retrying else
                    "no PulseAudio sink-input matches the current mpv process" if backend == "pulse" and not fresh.get("program_stream") else
                    "waiting for mpv on the requested PulseAudio sink"
                )
                return
            active_route = (client, _session_generation, media_identity, route)
            effective = _route_gate or _preference("muted")
            pulse_muted = _mpv_audio_property(client, "ao-mute")
            mpv_muted = _mpv_audio_property(client, "mute")
            same_route = _program_audio_observation.get("route_identity") == active_route
            opening = not effective and (not same_route or mpv_muted is not False or pulse_muted is not False)
            closing = effective and (mpv_muted is not True or pulse_muted is not True)
            if opening:
                _verify_audio_property(client, "mute", True)
            elif closing:
                _set_managed_mute(client, True, backend)
            mpv_volume = _mpv_audio_property(client, "volume")
            pulse_volume = _mpv_audio_property(client, "ao-volume")
            wanted = _preference("volume") * 100
            volume_changed = not _audio_property_matches("volume", mpv_volume, wanted)
            pulse_volume_changed = not _audio_property_matches("ao-volume", pulse_volume, 100)
            if volume_changed:
                mpv_volume = _verify_audio_property(client, "volume", wanted)
            if pulse_volume_changed:
                pulse_volume = _verify_audio_property(client, "ao-volume", 100)
            observed.update(mpv_volume=mpv_volume / 100, pulse_volume=pulse_volume)
            if opening:
                confirmed = _fresh_program_audio(probe())
                if (not confirmed or _program_route_identity(confirmed, pid) != route
                        or _mpv_audio_property(client, "current-ao") != "pulse"
                        or _mpv_audio_property(client, "audio-device") != requested
                        or _mpv_program_identity(client) != media_identity):
                    observed["reason"] = "mpv or PulseAudio route changed before mute release"
                    return
                _verify_audio_property(client, "ao-mute", False)
                fresh = _fresh_program_audio(probe())
                if (not fresh or _program_route_identity(fresh, pid) != route
                        or fresh["program_stream"].get("muted") is not False
                        or _mpv_program_identity(client) != media_identity):
                    observed["reason"] = "mpv or PulseAudio route changed during mute release"
                    return
                _verify_audio_property(client, "mute", False)
                fresh = _fresh_program_audio(probe())
                if (not fresh or _program_route_identity(fresh, pid) != route
                        or fresh["program_stream"].get("muted") is not False
                        or _mpv_program_identity(client) != media_identity):
                    _verify_audio_property(client, "mute", True)
                    observed["reason"] = "mpv audio changed during mute release"
                    return
            else:
                if closing or volume_changed or pulse_volume_changed:
                    fresh = _fresh_program_audio(probe())
                if (not fresh or _program_route_identity(fresh, pid) != route
                        or _mpv_program_identity(client) != media_identity):
                    _verify_audio_property(client, "mute", True)
                    observed["reason"] = "mpv or PulseAudio route changed during state reconciliation"
                    return
            if fresh["program_stream"].get("muted") is not effective:
                observed["reason"] = "PulseAudio stream mute disagrees with mpv audio controls"
                return
            observed["pulse_stream"] = fresh["program_stream"]
            observed["route_identity"] = active_route
            observed["confirmed_at"] = fresh["program_observed_at"]
            observed["mpv_paused"] = _mpv_audio_property(client, "pause")
            observed["pulse_output"] = fresh["audio_output"]
            if (pcm := fresh.get("program_pcm")) is not None:
                observed["program_pcm"] = dict(pcm, pa_cookie=fresh["program_pa_cookie"],
                                               audio_epoch=media_identity[2], track_id=media_identity[1])
            observed["route_verified"] = True
            observed["mpv_muted"] = effective
            observed["pulse_muted"] = effective
            _program_audio_recovery = None
            _audio_application_error = None
            _audio_pending = effective is not _preference("muted")
        except MpvUnavailableError as exc:
            observed["reason"] = str(exc)
            observed["route_verified"] = False
            _audio_pending = True
            _audio_application_error = str(exc)
            if client is not None:
                try:
                    _verify_audio_property(client, "mute", True)
                except MpvUnavailableError:
                    _log.warning("Failed to confirm mpv mute after audio reconciliation error")
        finally:
            _program_audio_observation = observed


def control_mode(mode):
    with _session_lock:
        _preferences.set_mode(mode)
        _sync_lighting()


def control_intent(intent, token):
    global _confirmed_off_hosts, _off_request_submitted
    with _session_lock:
        try:
            _preferences.set_intent(intent, token)
        except OSError:
            if intent=="off":
                _confirmed_off_hosts = None
                _off_request_submitted = False
                _preferences.emergency_off()
                _reconcile_lighting()
            raise
        if intent == "off":
            _confirmed_off_hosts = None
            _off_request_submitted = False
        _sync_lighting()


def control_snapshot():
    with _session_lock:
        prefs = _preferences
        playback = _state["playback_state"]
        facts = _audio_system.snapshot() if _audio_system else {}
        status = dict(_real_adapter.status) if prefs and _real_adapter else {}
        speaker = dict(facts.get("speaker", {}))
        program_audio = {}
        if MANAGED_PULSE_AUDIO:
            program_audio = (
                {key: value for key, value in _program_audio_observation.items()
                 if key not in {"route_identity", "program_pcm"}}
                if _program_audio_observation.get("playback_generation") == _session_generation
                else {"route_verified": False, "reason": "current program audio has not been observed"}
            )
            age = _program_observation_age()
            program_audio["observation_age_ms"] = None if age is None else age * 1000
            if age is None or program_audio.get("observation_error"):
                program_audio["route_verified"] = False
        output = facts.get("audio_output", {})
        if program_audio.get("route_verified"):
            output = program_audio.get("pulse_output", output)
        output_open = (
            output.get("available") and output.get("muted") is False and output.get("volume_positive")
        )
        program_stream = program_audio.get("pulse_stream") or {}
        phone_route = speaker.get("route") or {}
        program_audible = (
            playback == "playing" and not _route_gate and not _preference("muted")
            and _preference("volume") > 0
            and (not MANAGED_PULSE_AUDIO or (
                output_open and program_audio.get("route_verified")
                and program_audio.get("pid") == program_mpv_pid()
                and program_audio.get("mpv_paused") is False
                and program_audio.get("mpv_muted") is False
                and program_audio.get("pulse_muted") is False
                and bool(program_audio.get("mpv_volume"))
                and program_stream.get("corked") is False
                and program_stream.get("muted") is False
                and program_stream.get("volume_positive")
            ))
        )
        if speaker.get("status") == "routed" and (not MANAGED_PULSE_AUDIO or (
            output_open and phone_route.get("verified") and phone_route.get("corked") is False
            and phone_route.get("muted") is False and phone_route.get("volume_positive")
        )):
            speaker["kind"] = "phone"
        else:
            speaker["kind"] = "program" if program_audible else "none"
        off_status = None
        if prefs.data["intent"] == "off":
            hosts = frozenset(d["host"] for d in _enabled_wled_devices())
            if hosts and _confirmed_off_hosts == hosts and not _power_error:
                off_status = "confirmed"
            else:
                off_status = "unknown" if _power_error else "requested"
        return {"video":{"state":playback,"volume":_preference("volume"),
                         "user_muted":_preference("muted")}, "speaker":speaker,
                "bluetooth":facts.get("bluetooth",{"available":False,"devices":[]}),
                "audio_output_available": bool(output.get("available", facts.get("audio_output_available"))),
                "audio_output": output or {"available": False},
                **({"program_audio": program_audio} if MANAGED_PULSE_AUDIO else {}),
                "lighting":{"intent":prefs.data["intent"],"intent_token":prefs.token,
                            "off_status":off_status,
                            "off_submitted":bool(off_status and _off_request_submitted),
                            "effective_role":status.get("effective_role","none"),
                            "phase":"fault" if (_power_error or _lighting_error) else status.get("role_phase","idle"),
                            "brightness":_preference("brightness"),
                            "reason":_power_error or _lighting_error or status.get("reason"),
                            "brightness_error": _brightness_error,
                            "node_submissions": {
                                f"node_{node_id}": {k: v for k, v in result.items() if k != "host"}
                                for node_id, result in status.get("node_submissions", {}).items()
                            },
                            "wled_writes": [
                                {k: v for k, v in result.items() if k != "host"}
                                for result in _wled_writes
                            ],
                            "auxiliary_reason": getattr(_real_adapter, "_aux_error", None)},
                "analysis":dict(status.get("audio") or {"phase":"waiting","effective":None},
                                mode=prefs.data["mode"]),
                "preferences":{"recovery_error":prefs.recovery_error,
                              "audio_recovery_required":prefs.audio_recovery_required,
                              "persistence_error":prefs.persistence_error,
                              "saved":prefs.saved}}


def _close_mpv_observer() -> None:
    global _mpv_observer
    observer, _mpv_observer = _mpv_observer, None
    if observer is not None:
        observer["stop"].set()
        peer = observer["socket"]
        with suppress(OSError):
            peer.shutdown(socket.SHUT_RDWR)
        peer.close()


def _set_playback_error(code: str, message: str) -> None:
    global _session_generation
    _session_generation += 1
    _close_mpv_observer()
    _state["playback_state"] = "error"
    from . import ws
    ws.publish_error({"code": code, "message": message})


@_serialized_session
def _handle_mpv_event(event: dict, generation: int, observer: dict) -> None:
    global _media_loading_generation
    stop = observer.get("stop")
    if generation != _session_generation or (stop is not None and stop.is_set()):
        return
    kind = event.get("event")
    if kind == "property-change" and event.get("name") == "pause" and _preferences:
        if _mpv and _state["playback_state"] in ("playing","paused"):
            result = _mpv._send(["get_property","pause"])
            if result.get("error") == "success" and type(result.get("data")) is bool:
                _state["playback_state"] = "paused" if result["data"] else "playing"
    elif kind == "start-file":
        observer["entry_id"] = event.get("playlist_entry_id")
    elif kind == "file-loaded" and observer.get("entry_id") is not None:
        _media_loading_generation = None
    elif kind == "end-file" and observer.get("entry_id") is not None:
        if event.get("playlist_entry_id") != observer["entry_id"]:
            return
        reason = event.get("reason")
        if reason not in ("error", "eof"):
            return
        _media_loading_generation = None
        if reason == "error":
            _finalize_playback_error(generation, "MEDIA_ERROR", str(event.get("file_error", "media playback failed")))
        else:
            _finalize_natural_end(generation)


def _start_mpv_observer(sock_path: str, generation: int) -> dict:
    global _mpv_observer, _media_loading_generation
    _close_mpv_observer()
    sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    try:
        sock.settimeout(1.0)
        sock.connect(sock_path)
        if ENGINE_ADAPTER == "real":
            _require_owned_mpv_peer(sock, _mpv_proc.pid if _mpv_proc is not None else None)
    except (OSError, MpvUnavailableError) as exc:
        sock.close()
        raise MpvUnavailableError(f"cannot observe mpv events: {exc}") from exc
    observer = {"socket": sock, "stop": threading.Event(), "entry_id": None, "audio_epoch": 0,
                "loaded": threading.Event(), "load_error": None}
    _mpv_observer = observer
    _media_loading_generation = generation

    def consume_events():
        pending = b""
        disconnected = False
        while not observer["stop"].is_set():
            try:
                chunk = sock.recv(4096)
                if observer["stop"].is_set():
                    break
                if not chunk:
                    disconnected = True
                    break
                pending += chunk
                while b"\n" in pending:
                    line, pending = pending.split(b"\n", 1)
                    event = json.loads(line)
                    if isinstance(event, dict):
                        kind = event.get("event")
                        if kind == "audio-reconfig":
                            observer["audio_epoch"] += 1
                            continue
                        if kind == "start-file":
                            observer["entry_id"] = event.get("playlist_entry_id")
                            continue
                        if kind == "file-loaded" and observer["entry_id"] is not None:
                            observer["loaded"].set()
                            if _preferences:
                                sock.sendall(b'{"command":["observe_property",1,"pause"]}\n')
                            continue
                        # Playback waits for this reader while holding the session lock.
                        if (kind == "end-file" and observer["entry_id"] is not None
                                and event.get("playlist_entry_id") == observer["entry_id"]
                                and event.get("reason") in ("error", "eof")):
                            if not observer["loaded"].is_set():
                                observer["load_error"] = event.get("file_error", "media ended before loading")
                                observer["loaded"].set()
                            else:
                                _handle_mpv_event(event, generation, observer)
                        elif (kind == "property-change" and event.get("name") == "pause"
                              and observer["loaded"].is_set()):
                            _handle_mpv_event(event, generation, observer)
            except socket.timeout:
                continue
            except (OSError, ValueError) as exc:
                if not observer["stop"].is_set():
                    _log.error("mpv event observer stopped: %s", exc)
                    disconnected = True
                break
        if disconnected and not observer["stop"].is_set():
            observer["load_error"] = "mpv event connection closed"
            observer["loaded"].set()
            with _session_lock:
                if (not observer["stop"].is_set() and generation == _session_generation
                        and _state["playback_state"] in ("playing", "paused")):
                    _finalize_playback_error(generation, "MPV_EVENTS_LOST", observer["load_error"])

    def consume():
        try:
            consume_events()
        finally:
            sock.close()

    observer["thread"] = threading.Thread(target=consume, name="mpv-events", daemon=True)
    observer["thread"].start()
    return observer


def _find_show(show_id: str) -> dict | None:
    for s in _load_shows():
        if s["show_id"] == show_id:
            return s
    return None


def _media_probe_error(path: str, label: str) -> str | None:
    from pathlib import Path
    from .shows_loader import MediaProbeError, _probe_duration_ms

    if not Path(path).is_file():
        return f"missing {label}: {path}"
    try:
        _probe_duration_ms(path)
    except MediaProbeError as exc:
        return f"{label}: {exc}: {path}"
    return None


def _validate_playback_content(show: dict) -> str | None:
    media = show.get("media_path")
    show_yaml = show.get("show_yaml")
    if not media and not show_yaml:
        return "no media or show YAML"
    if not media:
        return "YAML-only playback mode is not configured"
    if error := _media_probe_error(media, "media"):
        return error
    external = show.get("audio_path")
    if external and (error := _media_probe_error(external, "external audio")):
        show.update(audio_path=None, audio_selection_error=error)
    if show_yaml:
        try:
            from light_engine.config import Config
            from light_engine.cli import _load_show_for_config
            definition, _ = _load_show_for_config(show_yaml, Config.get_instance(Path(ENGINE_PROFILE_PATH)))
            show["_engine_duration_ms"] = int(definition.duration * 1000)
        except Exception as exc:
            return f"invalid show or target configuration: {exc}"
    return None


def _playback_data() -> dict:
    return {
        "playback_state": _state["playback_state"],
        "show_id": _state["show_id"],
        "position_ms": _state["position_ms"],
        "duration_ms": _state["duration_ms"],
    }


def _wait_until(cond, timeout_s: float = 3.0, interval_s: float = 0.05) -> bool:
    """轮询直到 cond() 为真或超时。返回是否成功。"""
    deadline = time.monotonic() + timeout_s
    while time.monotonic() < deadline:
        if cond():
            return True
        time.sleep(interval_s)
    return cond()


def _mpv_position_matches(mpv: MpvClient, position_ms: float) -> bool:
    reply = mpv._send(["get_property", "time-pos"])
    value = reply.get("data")
    matches = (reply.get("error") == "success" and isinstance(value, (int, float))
               and abs(value * 1000 - position_ms) <= 250)
    if not matches or _preferences is None:
        return matches
    seeking = mpv._send(["get_property", "seeking"])
    return seeking.get("error") == "success" and seeking.get("data") is False


def _drain_stderr(proc: subprocess.Popen, name: str) -> None:
    import threading
    def _reader():
        try:
            for raw in proc.stderr:
                _log.warning("[%s] %s", name, raw.decode(errors="replace").rstrip())
        finally:
            if hasattr(proc.stderr, "close"):
                proc.stderr.close()
    threading.Thread(target=_reader, daemon=True).start()


def _stop_owned_mpv() -> None:
    if _mpv_proc is None or _mpv_proc.poll() is not None:
        return
    try:
        _mpv_proc.terminate()
        try:
            _mpv_proc.wait(3)
        except subprocess.TimeoutExpired:
            _mpv_proc.kill()
            _mpv_proc.wait(timeout=3)
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise MpvUnavailableError(f"cannot stop stale mpv: {exc}") from exc


def _unlink_unserved_socket(sock_path: str) -> bool:
    """Remove a socket only after a connection proves that no listener owns it."""
    try:
        endpoint = os.lstat(sock_path)
    except FileNotFoundError:
        return True
    except OSError:
        return False
    if not stat.S_ISSOCK(endpoint.st_mode):
        return False
    try:
        with closing(socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)) as probe:
            probe.settimeout(0.5)
            probe.connect(sock_path)
    except (ConnectionRefusedError, FileNotFoundError):
        try:
            current = os.lstat(sock_path)
            if not os.path.samestat(endpoint, current):
                return False
            os.unlink(sock_path)
            return True
        except FileNotFoundError:
            return True
        except OSError:
            _log.warning("could not remove stale mpv socket %s", sock_path, exc_info=True)
    except OSError:
        _log.warning("cannot establish mpv socket ownership for %s; preserving it", sock_path,
                     exc_info=True)
    else:
        _log.warning("mpv socket %s has a live listener; preserving it", sock_path)
    return False


def _discard_mpv(sock: str) -> None:
    global _mpv, _mpv_proc, _audio_pending
    _close_mpv_observer()
    _stop_owned_mpv()
    _mpv_proc = _mpv = None
    _audio_pending = True
    _unlink_unserved_socket(sock)


def _ensure_mpv() -> MpvClient:
    global _mpv, _mpv_proc, _audio_pending
    from .config import (MPV_SOCKET_PATH, MPV_DISPLAY, MPV_XAUTHORITY, WaylandSessionProbeError, uses_wayland,
                         wayland_display_socket, wayland_session_environment)
    sock = MPV_SOCKET_PATH
    peer_pid = None
    wayland = uses_wayland()
    session_env = None

    previous_session = getattr(_mpv, "display_session_id", None)
    if wayland and ENGINE_ADAPTER == "real" and previous_session is not None:
        try:
            session_env = wayland_session_environment()
        except WaylandSessionProbeError as exc:
            raise MpvUnavailableError(f"Cannot establish the pi GNOME Wayland session: {exc}") from exc
        if session_env and session_env.get("XDG_SESSION_ID") != previous_session:
            with _program_audio_lock:
                _discard_mpv(sock)

    if os.path.exists(sock):
        # Probe whether mpv is actually alive behind the socket.
        try:
            with closing(socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)) as probe:
                probe.settimeout(1.0)
                probe.connect(sock)
                if ENGINE_ADAPTER == "real":
                    peer_pid = _mpv_proc.pid if _mpv_proc is not None else None
                    _require_owned_mpv_peer(probe, peer_pid)
        except MpvUnavailableError:
            raise
        except (ConnectionRefusedError, FileNotFoundError):
            _log.warning("mpv socket %s is stale; removing and restarting mpv", sock)
            _stop_owned_mpv()
            if not _unlink_unserved_socket(sock):
                raise MpvUnavailableError("Cannot establish ownership of the stale mpv socket")
            _mpv_proc = None
            with _program_audio_lock:
                _mpv = None
        except OSError as exc:
            raise MpvUnavailableError(f"Cannot verify mpv socket ownership: {exc}") from exc
        # Probe succeeded — mpv is alive; skip restart.

    if not os.path.exists(sock):
        try:
            session_env = wayland_session_environment()
        except WaylandSessionProbeError as exc:
            raise MpvUnavailableError(f"Cannot establish the pi GNOME Wayland session: {exc}") from exc
        wayland = session_env is not None
        if uses_wayland() and not wayland:
            raise MpvUnavailableError("Waiting for the pi GNOME Wayland session environment")
        if wayland and not wayland_display_socket(session_env):
            raise MpvUnavailableError("Waiting for the pi GNOME Wayland session environment")
        if ENGINE_ADAPTER == "real" and wayland and not _detect_video_available():
            raise MpvUnavailableError("Waiting for a connected, configured display")
        _stop_owned_mpv()
        _mpv_proc = None
        with _program_audio_lock:
            _mpv = None
        try:
            os.makedirs(os.path.dirname(sock), exist_ok=True)
        except Exception as exc:
            _log.error(
                "mpv: cannot create socket directory %s: %s — "
                "ensure /run/light-belt exists or set RuntimeDirectory=light-belt in the systemd unit",
                os.path.dirname(sock), exc,
            )
            raise MpvUnavailableError(f"Cannot create mpv socket directory: {exc}") from exc
        env = os.environ.copy()
        if session_env:
            env.update(session_env)
        if not wayland:
            env.setdefault("DISPLAY", MPV_DISPLAY)
            env.setdefault("XAUTHORITY", MPV_XAUTHORITY)
        video_options = ["--vo=gpu", "--gpu-context=wayland"] if wayland else []
        from pathlib import Path as _Path
        _input_conf = str(
            _Path(__file__).resolve().parent.parent / "config" / "mpv-kiosk-input.conf"
        )
        try:
            _mpv_proc = subprocess.Popen(
                ["mpv", f"--input-ipc-server={sock}", "--idle=yes",
                 "--keep-open=no", "--no-terminal",
                 "--no-config",
                 "--audio-client-name=LIGHT-BELT-LocalMedia",
                 *(["--audio-device=null/", "--audio-fallback-to-null=yes",
                    "--pulse-allow-suspended=yes"] if MANAGED_PULSE_AUDIO else []),
                 *(["--mute=yes"] if _preferences or MANAGED_PULSE_AUDIO else []), "--fullscreen",
                 "--ontop",
                 "--cursor-autohide=always",
                 "--input-default-bindings=no",
                 "--no-border", "--force-window=immediate", "--no-osc",
                 f"--input-conf={_input_conf}", *video_options],
                stdout=subprocess.DEVNULL, stderr=subprocess.PIPE,
                env=env,
            )
        except Exception as exc:
            _log.error(
                "mpv: failed to start mpv subprocess: %s — "
                "check that mpv is installed and the socket path %s is writable",
                exc, sock,
            )
            raise MpvUnavailableError(f"Cannot start mpv: {exc}") from exc
        _drain_stderr(_mpv_proc, "mpv")
        proc = _mpv_proc
        started = _wait_until(lambda: proc.poll() is None and os.path.exists(sock))
        if not started:
            with _program_audio_lock:
                _discard_mpv(sock)
            raise MpvUnavailableError("mpv process or IPC socket did not become ready before deadline")
        if ENGINE_ADAPTER == "real":
            peer_pid = proc.pid

    with _program_audio_lock:
        if _mpv is None:
            _mpv = MpvClient(sock)
            _audio_pending = True
            if session_env is not None:
                _mpv.display_session_id = session_env.get("XDG_SESSION_ID")
        _mpv.peer_pid = peer_pid
        handshake = _mpv._send(["get_property", "idle-active"])
        if handshake.get("error") != "success" or type(handshake.get("data")) is not bool:
            _discard_mpv(sock)
            raise MpvUnavailableError(f"mpv IPC did not answer startup probe: {handshake.get('error')}")
        if wayland:
            def window_ready():
                size = _mpv_wayland_size(_mpv)
                return size is not None and min(size) > 1
            if not window_ready() and not _wait_until(window_ready):
                _discard_mpv(sock)
                raise MpvUnavailableError("mpv IPC is live but fullscreen Wayland video output is not ready")
        try:
            if _audio_pending:
                _mpv.set_volume(_preference("volume"))
                if _preferences is not None:
                    _apply_program_gate(_mpv)
                else:
                    _mpv.set_mute(_preference("muted") or _route_gate)
                _audio_pending = False
        except MpvUnavailableError as exc:
            if not MANAGED_PULSE_AUDIO:
                _discard_mpv(sock)
                raise
            _log.warning("Initial program audio state is unconfirmed: %s", exc)
        return _mpv


def program_mpv_pid():
    proc = _mpv_proc
    client = _mpv
    if proc is not None:
        return proc.pid if proc.poll() is None else None
    return client.peer_pid if client is not None else None


def _active_mpv() -> MpvClient:
    if ENGINE_ADAPTER != "real":
        return _ensure_mpv()
    if _mpv is None or (_mpv_proc is not None and _mpv_proc.poll() is not None):
        _finalize_playback_error(_session_generation, "MPV_UNAVAILABLE", "active playback has lost its mpv process")
        raise MpvUnavailableError("active playback has lost its mpv process")
    return _mpv


def _stop_adapter_playback(adapter) -> dict | None:
    reason = adapter.on_playback_stop()
    if not isinstance(reason, str):
        return None
    from . import ws

    issue = {"code": "STARRY_SKY_SUBMISSION_FAILED", "message": reason}
    ws.publish_error(issue)
    return issue


@_serialized_session
def playback_play(show_id: str, start_ms: float | None, *, preserve_controls=False) -> tuple[dict | None, str | None]:
    global _session_generation, _session_show, _media_loading_generation
    show = _find_show(show_id)
    if show is None:
        return None, "NOT_FOUND"
    if ENGINE_ADAPTER == "real":
        if _real_adapter is None:
            return None, "ENGINE_UNAVAILABLE"
        show = dict(show)
        content_error = _validate_playback_content(show)
        if content_error:
            _log.error("playback content not ready: %s", content_error)
            return None, "CONTENT_NOT_READY"
    if start_ms is not None and start_ms > show["duration_ms"]:
        return None, "INVALID_ARGUMENT"
    if _preferences and _real_adapter is not None:
        try:
            _real_adapter.hold_show_for_media_change()
        except (RuntimeError, OSError) as exc:
            _log.warning("Could not hold managed lighting before media replacement: %s", exc)
    # Tear down current lighting playback before starting the new show.
    # When the new show has media, loadfile(..., "replace") replaces the
    # current media directly; stopping mpv first is unnecessary.
    if _mpv and not show.get("media_path"):
        try:
            _stop_program_media(_mpv)
        except MpvUnavailableError:
            return None, "MPV_UNAVAILABLE"
    auxiliary_error = None
    if _real_adapter is not None:
        try:
            auxiliary_error = _stop_adapter_playback(_real_adapter)
        except RuntimeError as exc:
            _log.error("cannot stop previous engine: %s", exc)
            return None, "ENGINE_UNAVAILABLE"
    if not preserve_controls and _preferences and _preferences.data["intent"] == "manual":
        _preferences.set_intent("follow", _preferences.token, targets={})
    _session_generation += 1
    _close_mpv_observer()
    _session_show = None
    _state.update(playback_state="stopped", show_id=None, position_ms=0, duration_ms=0)
    if show.get("media_path"):
        mpv = _mpv
        try:
            mpv = _ensure_mpv()
            if ENGINE_ADAPTER == "real":
                _start_mpv_observer(mpv._sock_path, _session_generation)
                mpv.pause()
                if MANAGED_PULSE_AUDIO:
                    with _program_audio_lock:
                        _verify_audio_property(mpv, "mute", True)
            mpv.play_file(show["media_path"])
            if ENGINE_ADAPTER == "real":
                observer = _mpv_observer
                loaded = observer["loaded"].wait(5.0)
                _media_loading_generation = None
                if not loaded or observer["load_error"]:
                    _log.error("media failed to load: %s", observer["load_error"] or "timeout")
                    _session_generation += 1
                    _close_mpv_observer()
                    try:
                        _stop_program_media(mpv)
                    except MpvUnavailableError:
                        _log.exception("cannot stop media after loading failure")
                        _set_playback_error("MPV_UNAVAILABLE", "media cleanup failed after loading timeout")
                    return None, "MEDIA_NOT_READY"
            if show.get("audio_path"):
                if not _wait_until(lambda: mpv.get_duration() > 0, timeout_s=2.0):
                    _log.warning("mpv did not report duration in time; adding audio track anyway")
                if ENGINE_ADAPTER == "real":
                    track_error = mpv.select_external_audio(show["audio_path"])
                    if track_error:
                        show.update(audio_path=None, audio_selection_error=track_error)
                else:
                    mpv.add_audio_track(show["audio_path"])
            if show.get("audio_selection_error"):
                _log.warning("show %s: %s", show_id, show["audio_selection_error"])
            if ENGINE_ADAPTER == "real" and _preferences and _mpv_observer is not None:
                observer = _mpv_observer
                epoch = observer.get("audio_epoch", 0)
                tracks = mpv._send(["get_property", "track-list"])
                if tracks.get("error") == "success" and isinstance(tracks.get("data"), list):
                    audio_tracks = [track for track in tracks["data"]
                                    if isinstance(track, dict) and track.get("type") == "audio"]
                    observer["program_analysis"] = (epoch, _program_analysis_target(show, audio_tracks))
            if start_ms and start_ms > 0:
                if not _wait_until(lambda: mpv.get_duration() > 0, timeout_s=2.0):
                    _log.warning("mpv did not report duration in time; seeking anyway")
                mpv.seek(start_ms / 1000)
                if ENGINE_ADAPTER == "real" and not _wait_until(
                    lambda: _mpv_position_matches(mpv, start_ms), timeout_s=3.0
                ):
                    raise MpvUnavailableError("initial seek position not confirmed")
            if ENGINE_ADAPTER != "real":
                mpv.resume()
        except MpvUnavailableError as exc:
            _session_generation += 1
            _close_mpv_observer()
            cleanup_mpv = _mpv if _mpv is not None else mpv
            if cleanup_mpv is not None:
                try:
                    _stop_program_media(cleanup_mpv)
                except MpvUnavailableError:
                    _log.exception("cannot stop media after start failure")
                    _set_playback_error("MPV_UNAVAILABLE", "media cleanup failed after playback start")
            _log.error("playback start failed: %s", exc)
            return None, "MPV_UNAVAILABLE"
    _session_show = show
    if _real_adapter is not None:
        try:
            _real_adapter.on_playback_start(show, start_ms)
            if show.get("media_path") and ENGINE_ADAPTER == "real":
                mpv.resume()
        except (RuntimeError, OSError) as exc:
            error_code = "MPV_UNAVAILABLE" if isinstance(exc, MpvUnavailableError) else "ENGINE_UNAVAILABLE"
            _session_generation += 1
            _close_mpv_observer()
            _session_show = None
            _log.error("cannot start playback engine: %s", exc)
            if show.get("media_path"):
                try:
                    _stop_adapter_playback(_real_adapter)
                except RuntimeError:
                    _log.exception("cannot stop engine after playback start failure")
                    _set_playback_error("ENGINE_UNAVAILABLE", "engine cleanup failed after playback start")
                try:
                    _stop_program_media(mpv)
                except MpvUnavailableError:
                    _log.exception("cannot stop media after engine start failure")
                    _set_playback_error("MPV_UNAVAILABLE", "media cleanup failed after engine start")
            return None, error_code
    _state["playback_state"] = "playing"
    _state["show_id"] = show_id
    _state["position_ms"] = start_ms or 0
    _state["duration_ms"] = show["duration_ms"]
    _state["scene_id"] = None
    if not preserve_controls and _preference("brightness") != BRIGHTNESS_SCALE_DEFAULT:
        if _preferences:
            _preferences.save(brightness=BRIGHTNESS_SCALE_DEFAULT)
        else:
            _state["brightness_scale"] = BRIGHTNESS_SCALE_DEFAULT
        _push_brightness_scale()
    result = _playback_data()
    if auxiliary_error:
        result["auxiliary_error"] = auxiliary_error
    return result, None


@_serialized_session
def playback_pause() -> tuple[dict | None, str | None]:
    if _state["playback_state"] != "playing":
        return None, "PLAYBACK_NOT_READY"
    try:
        _active_mpv().pause()
    except MpvUnavailableError:
        return None, "MPV_UNAVAILABLE"
    _state["playback_state"] = "paused"
    return _playback_data(), None


@_serialized_session
def playback_resume() -> tuple[dict | None, str | None]:
    if _state["playback_state"] not in ("playing", "paused"):
        return None, "PLAYBACK_NOT_READY"
    if _preferences and _state["playback_state"] == "paused":
        _reconcile_lighting(playing=True, start_ms=_live_position_ms(), wait=True)
    try:
        _active_mpv().resume()
    except MpvUnavailableError:
        return None, "MPV_UNAVAILABLE"
    _state["playback_state"] = "playing"
    return _playback_data(), None


def _stop_program_media(mpv: MpvClient) -> None:
    if _mpv_proc is None:
        mpv.stop()
        return
    try:
        if _mpv_proc.poll() is None:
            mpv.stop()

            def idle():
                reply = mpv._send(["get_property", "idle-active"])
                if reply.get("error") != "success":
                    raise MpvUnavailableError(f"mpv stop readback failed: {reply.get('error')}")
                return reply.get("data") is True
            if _wait_until(idle):
                return
            raise MpvUnavailableError("mpv did not enter idle after stop")
    except MpvUnavailableError as exc:
        _log.warning("Stopping owned mpv process %s: %s", _mpv_proc.pid, exc)
    with _program_audio_lock:
        _discard_mpv(mpv._sock_path)


def playback_stop() -> tuple[dict | None, str | None]:
    global _session_generation, _session_show, _media_loading_generation
    with _session_lock:
        _session_generation += 1
        _media_loading_generation = None
        _close_mpv_observer()
        _session_show = None
        media_error = None
        try:
            if _mpv is not None:
                _stop_program_media(_mpv)
        except MpvUnavailableError as exc:
            media_error = str(exc)
            _set_playback_error("MPV_UNAVAILABLE", media_error)
        else:
            _state.update(playback_state="stopped", show_id=None, position_ms=0, duration_ms=0)

        engine_error = _reconcile_lighting()
        auxiliary_error = None
        if _real_adapter is not None:
            try:
                auxiliary_error = _stop_adapter_playback(_real_adapter)
            except (OSError, RuntimeError) as exc:
                _log.error("cannot stop playback auxiliary triggers: %s", exc)
                engine_error = str(exc) if engine_error is None else f"{engine_error}; {exc}"
        if engine_error is not None:
            _set_playback_error("ENGINE_UNAVAILABLE", engine_error)
        if media_error is not None:
            return None, "MPV_UNAVAILABLE"
        if engine_error is not None:
            return None, "ENGINE_UNAVAILABLE"
        result = _playback_data()
        if auxiliary_error:
            result["auxiliary_error"] = auxiliary_error
        return result, None


@_serialized_session
def playback_seek(position_ms: float) -> tuple[dict | None, str | None]:
    if _state["playback_state"] not in ("playing", "paused"):
        return None, "SHOW_NOT_LOADED"
    was_playing = _state["playback_state"] == "playing"
    engine_stopped = False
    try:
        mpv = _active_mpv()
        if _real_adapter is not None:
            if was_playing:
                mpv.pause()
                _state["playback_state"] = "paused"
            _real_adapter.on_playback_seek_prepare()
            engine_stopped = True
        mpv.seek(position_ms / 1000)
        if _real_adapter is not None and not _wait_until(
            lambda: _mpv_position_matches(mpv, position_ms),
            timeout_s=3.0,
        ):
            _log.error("mpv did not confirm seek position %s ms", position_ms)
            _set_playback_error("SEEK_NOT_READY", "mpv did not confirm the requested position")
            return None, "SEEK_NOT_READY"
        _state["position_ms"] = position_ms
        if _real_adapter is not None:
            if not _real_adapter.resume_aux(_session_show):
                _set_playback_error("NO_ACTIVE_SHOW", "could not restart the active show after seek")
                return None, "NO_ACTIVE_SHOW"
            if _preferences:
                _reconcile_lighting(playing=was_playing, start_ms=position_ms, wait=True)
            if was_playing:
                mpv.resume()
                _state["playback_state"] = "playing"
    except MpvUnavailableError as exc:
        _log.error("seek failed: %s", exc)
        if engine_stopped:
            try:
                _real_adapter.resume_aux(_session_show)
            except (OSError, RuntimeError):
                _log.exception("could not restore engine after failed seek")
                _set_playback_error("ENGINE_UNAVAILABLE", "engine restore failed after seek")
        return None, "MPV_UNAVAILABLE"
    except (OSError, RuntimeError) as exc:
        _log.error("seek engine restart failed: %s", exc)
        _set_playback_error("ENGINE_UNAVAILABLE", str(exc))
        return None, "ENGINE_UNAVAILABLE"
    _state["position_ms"] = position_ms
    return _playback_data(), None


@_serialized_session
def playback_reset() -> tuple[dict | None, str | None]:
    """Resume the show's YAML lighting after a manual override.

    Clears accumulated manual targets and restarts the show's light_engine
    subprocess.  mpv is NOT restarted; the engine re-syncs via --clock mpv.
    In mock mode (_real_adapter is None) only clears manual targets.
    """
    if _state["playback_state"] not in ("playing", "paused"):
        return None, "PLAYBACK_NOT_READY"
    if _preferences and _preferences.data["intent"] != "off":
        _preferences.set_intent("follow", _preferences.token, targets={})
    if _real_adapter is not None:
        try:
            ok = _real_adapter.resume_aux(_session_show)
        except (RuntimeError, OSError) as exc:
            _set_playback_error("ENGINE_UNAVAILABLE", str(exc))
            return None, "ENGINE_UNAVAILABLE"
        if not ok:
            return None, "NO_ACTIVE_SHOW"
    if _state["playback_state"] == "paused":
        if _mpv is not None:
            try:
                _mpv.resume()
            except MpvUnavailableError:
                return None, "MPV_UNAVAILABLE"
        _state["playback_state"] = "playing"
    return _playback_data(), None


# ══════════════════════════════════════════════
# Lights
# ══════════════════════════════════════════════

@_serialized_session
def lights_set(target_id: str, brightness: float | None,
               color_temperature: int | None,
               transition_ms: float,
               color=None) -> tuple[dict | None, str | None]:
    if target_id not in _valid_target_ids:
        return None, "NOT_FOUND"
    if target_id == "starry_sky" or (brightness is None and color_temperature is None and color is None):
        return None, "INVALID_ARGUMENT"
    if target_id == "all":
        if brightness is not None:
            _state["brightness"] = brightness
        if color_temperature is not None:
            _state["color_temperature"] = color_temperature
    _state["scene_id"] = None
    data: dict[str, Any] = {
        "target_id": target_id,
        "transition_ms": transition_ms,
        "accepted": True,
    }
    if brightness is not None:
        data["brightness"] = brightness
    if color_temperature is not None:
        data["color_temperature"] = color_temperature
    if color is not None:
        data["color"] = {"r": color.r, "g": color.g, "b": color.b}
    if color is not None or brightness is not None:
        if color is not None:
            scale = 1.0 if brightness is None else brightness
            hw_color = [scale * channel / 255 for channel in (color.r, color.g, color.b)]
        else:
            hw_color = [brightness] * 3
        _set_manual_target(target_id, "static", hw_color)
    return data, None


# ══════════════════════════════════════════════
# Effects
# ══════════════════════════════════════════════

def _validate_effect_request(
    target_id: str,
    effect_type: str,
    effect_params: dict[str, Any] | None,
) -> tuple[dict[str, Any], dict[str, Any] | None]:
    """Validate one Host effect request against the runtime Registry."""
    from .layout_vocab import STARRY_SKY_TARGET_ID

    if target_id == STARRY_SKY_TARGET_ID and effect_type == "off":
        return {}, None
    try:
        registration = get_effect_registration(effect_type)
    except KeyError:
        return {}, {"field": "effect_type", "reason": "unknown registered effect"}
    if target_id == STARRY_SKY_TARGET_ID and effect_type != "twinkle":
        return {}, {
            "field": "effect_type",
            "reason": "starry_sky supports only twinkle or off",
        }
    try:
        return dict(registration.validator(effect_params or {})), None
    except (TypeError, ValueError) as exc:
        return {}, {"field": "effect_params", "reason": str(exc)}


def _submit_starry_sky(effect_type: str) -> bool:
    if ENGINE_ADAPTER != "real":
        return False
    from . import starry_sky

    return starry_sky.ensure_on() if effect_type == "twinkle" else starry_sky.ensure_off()


@_serialized_session
def effects_set(target_id: str, effect_type: str,
                transition_ms: float,
                params=None, effect_params=None) -> tuple[dict | None, str | None]:
    from .layout_vocab import STARRY_SKY_TARGET_ID
    if target_id not in _valid_target_ids:
        return None, "NOT_FOUND"
    validated_effect_params, validation_error = _validate_effect_request(
        target_id,
        effect_type,
        effect_params,
    )
    if validation_error is not None:
        return {"error_detail": validation_error}, "INVALID_ARGUMENT"
    # twinkle is the only registered effect for starry_sky; "off" is an action.
    if target_id == STARRY_SKY_TARGET_ID:
        try:
            submitted = _submit_starry_sky(effect_type)
        except OSError as exc:
            return {"error_detail": {"reason": str(exc)}}, "DEVICE_OFFLINE"
        _state["scene_id"] = None
        return {
            "target_id": target_id,
            "effect_type": effect_type,
            "transition_ms": transition_ms,
            "accepted": True,
            "submitted": submitted,
            "physical_state": "unknown",
        }, None
    _state["scene_id"] = None
    data: dict[str, Any] = {
        "target_id": target_id,
        "effect_type": effect_type,
        "transition_ms": transition_ms,
        "accepted": True,
    }
    if params is not None:
        data["params"] = params.model_dump(exclude_none=True)
    if effect_params is not None:
        data["effect_params"] = validated_effect_params
    if _preferences is not None:
        if params is not None and params.color is not None:
            hw_color = [params.color.r / 255, params.color.g / 255, params.color.b / 255]
        else:
            hw_color = [1.0, 1.0, 1.0]
        common = params.model_dump(exclude_none=True) if params is not None else {}
        _set_manual_target(
            target_id,
            effect_type,
            hw_color,
            speed=common.get("speed", 1.0),
            intensity=common.get("intensity", 1.0),
            effect_params=validated_effect_params,
        )
    return data, None


# ══════════════════════════════════════════════
# Audio (V1.1)
# ══════════════════════════════════════════════

def get_audio() -> dict:
    with _program_audio_lock:
        data = {
            "volume": _preference("volume"),
            "muted": _preference("muted"),
            "audio_output_available": bool(
                _audio_system and _audio_system.snapshot().get("audio_output_available")
            ),
        }
        if MANAGED_PULSE_AUDIO:
            data.update(_managed_audio_application())
        return data


def _program_observation_age():
    route = _program_audio_observation.get("route_identity")
    if (not route or route[0] is not _mpv or route[1] != _session_generation
            or route[2][2] != (_mpv_observer or {}).get("audio_epoch", 0)
            or _program_audio_observation.get("pid") != program_mpv_pid()):
        return None
    router = getattr(getattr(_audio_system, "backend", None), "router", None)
    if router is not None:
        _, pa_generation, flow_generation, _, index, *_ = route[3]
        if (router.generation != pa_generation
                or router.flow_generation("sink-input", index) != flow_generation):
            return None
    age = time.monotonic() - _program_audio_observation["confirmed_at"]
    return age if 0 <= age <= _PROGRAM_AUDIO_OBSERVATION_SECONDS else None


def _managed_audio_application():
    applied = (
        not _audio_pending and _program_observation_age() is not None
        and not _program_audio_observation.get("observation_error")
    )
    return {
        "mpv_applied": applied,
        "application_status": "applied" if applied else "failed" if _audio_application_error else "pending",
        "application_error": None if applied else _audio_application_error,
        "preferences_saved": bool(_preferences and _preferences.path is not None and _preferences.saved),
    }


def audio_set(volume: float | None, muted: bool | None,
              transition_ms: float) -> tuple[dict | None, str | None]:
    global _audio_pending, _audio_application_error
    if volume is None and muted is None:
        return None, "INVALID_ARGUMENT"
    with _program_audio_lock:
        changes = {key: value for key, value in (("volume", volume), ("muted", muted))
                   if value is not None}
        if _preferences:
            _preferences.save(**changes)
        else:
            _state.update(changes)
        _state["scene_id"] = None
        was_pending = _audio_pending
        _audio_pending = True
        if MANAGED_PULSE_AUDIO:
            _audio_application_error = None
        client = _mpv
        error = None
        if client is not None and (_mpv_proc is None or _mpv_proc.poll() is None):
            try:
                if volume is not None:
                    client.set_volume(volume)
                if muted is not None:
                    if MANAGED_PULSE_AUDIO:
                        _apply_program_gate(client)
                    else:
                        client.set_mute(muted or _route_gate)
                if not MANAGED_PULSE_AUDIO:
                    _audio_pending = was_pending
            except Exception as exc:
                _log.warning("audio_set: mpv IPC failed: %s", exc)
                if not MANAGED_PULSE_AUDIO:
                    return None, "MPV_UNAVAILABLE"
                _audio_application_error = str(exc)
                error = "MPV_UNAVAILABLE"
        data = {
            "volume": _preference("volume"),
            "muted": _preference("muted"),
            "transition_ms": transition_ms,
            "accepted": True,
            "mpv_applied": client is not None,
        }
        if MANAGED_PULSE_AUDIO:
            data.update(_managed_audio_application())
        return data, error


# ══════════════════════════════════════════════
# Scenes (V1.1)
# ══════════════════════════════════════════════

def _load_scenes() -> dict[str, dict]:
    try:
        with open(SCENE_FILE_PATH, encoding="utf-8") as f:
            data = json.load(f)
        if isinstance(data, dict):
            return data
        _log.warning("scene file %s has unexpected format; ignoring", SCENE_FILE_PATH)
    except FileNotFoundError:
        pass
    except Exception as exc:
        _log.warning("failed to load scenes from %s: %s", SCENE_FILE_PATH, exc)
    return {}


def _save_scenes(scenes: dict[str, dict]) -> None:
    d = os.path.dirname(SCENE_FILE_PATH)
    if d:
        os.makedirs(d, exist_ok=True)
    tmp = SCENE_FILE_PATH + ".tmp"
    try:
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(scenes, f, ensure_ascii=False, indent=2)
        os.replace(tmp, SCENE_FILE_PATH)
    finally:
        try:
            os.unlink(tmp)
        except FileNotFoundError:
            pass


def _validate_scene_entries(
    entries: list[dict] | None,
) -> tuple[dict[str, Any] | None, str | None]:
    """Validate persisted or incoming scene effects through the Registry."""
    for i, entry in enumerate(entries or []):
        if entry.get("target_id") not in _valid_target_ids:
            return {"entry_index": i, "field": "target_id"}, "INVALID_ARGUMENT"
        if not entry.get("effect_type"):
            if entry["target_id"] == "starry_sky":
                return {"entry_index": i, "field": "effect_type"}, "INVALID_ARGUMENT"
            continue
        validated_params, validation_error = _validate_effect_request(
            entry["target_id"],
            entry["effect_type"],
            entry.get("effect_params"),
        )
        if validation_error is not None:
            return {"entry_index": i, **validation_error}, "INVALID_ARGUMENT"
        if "effect_params" in entry:
            entry["effect_params"] = validated_params
    return None, None


# 服务启动时从磁盘恢复场景（文件不存在则保持空）
_scenes.update(_load_scenes())


def get_scenes() -> list[dict]:
    return [
        {"scene_id": sid, "name": s["name"],
         "created_ms": s["created_ms"], "updated_ms": s["updated_ms"]}
        for sid, s in _scenes.items()
    ]


def scene_save(scene_id: str | None, name: str,
               audio: dict | None,
               entries: list[dict] | None) -> tuple[dict | None, str | None]:
    global _scenes
    if audio is None and entries is None:
        return None, "INVALID_ARGUMENT"
    validation_error, error = _validate_scene_entries(entries)
    if error is not None:
        return {"error_detail": validation_error}, error
    if scene_id is None:
        scene_id = f"scene-{uuid.uuid4().hex[:8]}"
    if scene_id not in _scenes and len(_scenes) >= SCENE_MAX_COUNT:
        return None, "SCENE_LIMIT_EXCEEDED"
    now = _now_ms()
    scenes = dict(_scenes)
    scenes[scene_id] = {
        "name": name, "audio": audio, "entries": entries,
        "created_ms": _scenes.get(scene_id, {}).get("created_ms", now),
        "updated_ms": now,
    }
    try:
        _save_scenes(scenes)
    except (OSError, TypeError, ValueError):
        _log.exception("Unable to persist scene %s", scene_id)
        return None, "INTERNAL_ERROR"
    _scenes = scenes
    return {"scene_id": scene_id, "saved": True}, None


def _scene_target_submitted(target_id: str, lighting_status: dict) -> bool:
    if _preferences and _preferences.data["intent"] == "off":
        return False
    if _real_adapter is None:
        return ENGINE_ADAPTER == "mock"
    nodes = [node for node in _devices
             if target_id == "all" or target_id in node.get("_targets", ())]
    attempts = lighting_status.get("node_submissions", {})
    for node in nodes:
        submission = attempts.get(node["device_id"].removeprefix("node_"), {})
        if (not node.get("enabled", True) or not submission.get("submitted")
                or submission.get("host") != node.get("host")):
            return False
    return bool(nodes)


@_serialized_session
def scene_apply(scene_id: str,
                transition_ms: float | None) -> tuple[dict | None, str | None]:
    if scene_id not in _scenes:
        return None, "NOT_FOUND"
    scene = _scenes[scene_id]
    entries = scene.get("entries") or []
    validation_error, error = _validate_scene_entries(entries)
    if error is not None:
        return {"error_detail": validation_error}, error
    if _state["playback_state"] == "playing":
        _, stop_error = playback_stop()
        if stop_error:
            return None, stop_error

    _state["scene_id"] = None
    audio = scene.get("audio") or {}
    audio_error = None
    if audio.get("volume") is not None or audio.get("muted") is not None:
        _, audio_error = audio_set(audio.get("volume"), audio.get("muted"), transition_ms or 0)
        if audio_error and not entries:
            return None, audio_error

    target_entries = [entry for entry in entries if entry["target_id"] != "starry_sky"]
    targets = dict(_preferences.data["targets"]) if _preferences is not None else {}
    render_requested = False
    for entry in target_entries:
        target_id = entry["target_id"]
        if target_id == "all":
            for key in ("brightness", "color_temperature"):
                if entry.get(key) is not None:
                    _state[key] = entry[key]
        common = entry.get("params") or {}
        color = common.get("color")
        brightness = entry.get("brightness")
        scale = 1.0 if brightness is None else brightness
        if color or brightness is not None or entry.get("effect_type"):
            render_requested = True
            hw_color = [scale * color[channel] / 255 for channel in ("r", "g", "b")] if color else [scale] * 3
            _merge_manual_target(
                targets, target_id, entry.get("effect_type") or "static", hw_color,
                speed=common.get("speed", 1.0), intensity=common.get("intensity", 1.0),
                effect_params=entry.get("effect_params"),
            )
    lighting_status = {}
    if render_requested:
        _save_manual_targets(targets)
        _reconcile_lighting(wait=True)
        if _real_adapter is not None and _lighting_error is None:
            lighting_status = dict(_real_adapter.status)

    applied = []
    failed = []
    for entry in entries:
        target_id = entry["target_id"]
        if target_id == "starry_sky":
            _, failure = effects_set(target_id, entry["effect_type"], transition_ms or 0)
            success = failure is None
        else:
            success = _scene_target_submitted(target_id, lighting_status)
            if entry.get("color_temperature") is not None and _real_adapter is not None:
                success = False
        if success:
            applied.append(entry)
        elif target_id not in failed:
            failed.append(target_id)
    partial = bool(failed or audio_error)
    if not partial:
        _state["scene_id"] = scene_id
    result = {
        "scene_id": scene_id,
        "accepted": True,
        "partial": partial,
        "failed_targets": failed,
        "applied_entries": applied,
    }
    if audio_error:
        result["audio_error"] = audio_error
    return result, None



def scene_delete(scene_id: str) -> tuple[dict | None, str | None]:
    global _scenes
    if scene_id not in _scenes:
        return None, "NOT_FOUND"
    scenes = dict(_scenes)
    del scenes[scene_id]
    try:
        _save_scenes(scenes)
    except (OSError, TypeError, ValueError):
        _log.exception("Unable to persist deletion of scene %s", scene_id)
        return None, "INTERNAL_ERROR"
    _scenes = scenes
    if _state["scene_id"] == scene_id:
        _state["scene_id"] = None
    return {"scene_id": scene_id, "deleted": True}, None


# ══════════════════════════════════════════════
# WebSocket 状态快照（供 ws.py 推送）
# ══════════════════════════════════════════════

def get_playback_state() -> dict:
    """Return the latest observed media position and user preferences."""
    show_id = _state["show_id"]
    show = None
    if show_id:
        session_show = _session_show
        s = session_show if session_show and session_show.get("show_id") == show_id else _find_show(show_id)
        if s:
            show = _filter_show_fields(s)
    return {
        "playback_state": _state["playback_state"],
        "show": show,
        "position_ms": _state["position_ms"],
        "duration_ms": _state["duration_ms"],
        "brightness_scale": _preference("brightness"),
        "audio": {
            "volume": _preference("volume"),
            "muted": _preference("muted"),
        },
    }


def get_runtime_state_snapshot() -> dict:
    return {
        "system_state": _state["system_state"],
        "playback_state": _state["playback_state"],
        "show_id": _state["show_id"],
        "brightness": _state["brightness"],
        "color_temperature": _state["color_temperature"],
        "audio_available": _state["audio_available"],
        "video_available": _state["video_available"],
        "audio_link_enabled": _state["audio_link_enabled"],
        "video_link_enabled": _state["video_link_enabled"],
        "volume": _preference("volume"),
        "muted": _preference("muted"),
        "scene_id": _state["scene_id"],
        "brightness_scale": _preference("brightness"),
    }


def get_playback_progress_snapshot() -> dict:
    return _playback_data()


# ══════════════════════════════════════════════
# 自然结束看门狗
# ══════════════════════════════════════════════
#
# 节目自己播到结尾时没有人调 /playback/stop：mpv 变 idle、light_engine 停止
# 推 DDP，节点在 if.live.timeout 之后回落到本地状态（默认琥珀色）→ 灯全黄。
# 这个线程负责补上那次收尾。仅在 real 模式启动，mock 模式（测试）不受影响。

_WATCHDOG_INTERVAL_S = 1.0
_WATCHDOG_IDLE_STREAK = 3      # 连续 3 次读到 idle 才认定结束，躲开加载中的空窗
_WATCHDOG_CRASH_STREAK = 5     # 连续 5 次进程已死/IPC 不可达才判定 mpv 崩溃
_watchdog_thread: threading.Thread | None = None
_watchdog_stop = threading.Event()


@_serialized_session
def _finalize_natural_end(expected_generation: int | None = None) -> None:
    """等价于一次 playback_stop。如果 mpv 进程已死，顺带清理引用以便下次重建。"""
    global _mpv, _mpv_proc, _session_show, _session_generation, _media_loading_generation
    if expected_generation is not None and expected_generation != _session_generation:
        return
    _session_generation += 1
    _media_loading_generation = None
    _close_mpv_observer()
    _session_show = None
    if _real_adapter is not None:
        try:
            _stop_adapter_playback(_real_adapter)
        except (OSError, RuntimeError) as exc:
            _set_playback_error("ENGINE_UNAVAILABLE", str(exc))
            return
    _state["playback_state"] = "stopped"
    _state["show_id"] = None
    _state["position_ms"] = 0
    _state["duration_ms"] = 0
    if _mpv_proc is not None and _mpv_proc.poll() is not None:
        _log.warning(
            "_finalize_natural_end: mpv process already dead (exit %s); clearing references",
            _mpv_proc.returncode,
        )
        sock = _mpv._sock_path if _mpv is not None else None
        if sock:
            _unlink_unserved_socket(sock)
        with _program_audio_lock:
            _mpv = None
        _mpv_proc = None


@_serialized_session
def _finalize_playback_error(generation: int, code: str, message: str) -> None:
    global _session_show
    if generation != _session_generation:
        return
    if _mpv_proc is not None and code in {
        "MPV_EXITED", "MPV_UNAVAILABLE", "MPV_EVENTS_LOST", "MPV_VIDEO_WINDOW_INVALID", "MPV_DISPLAY_SESSION_CHANGED",
    }:
        from .config import MPV_SOCKET_PATH
        try:
            with _program_audio_lock:
                _discard_mpv(MPV_SOCKET_PATH)
        except MpvUnavailableError:
            _log.exception("could not reclaim mpv after playback failure")
    elif _mpv is not None:
        try:
            _stop_program_media(_mpv)
        except MpvUnavailableError:
            _log.exception("could not stop mpv after playback failure")
    if _real_adapter is not None:
        try:
            _stop_adapter_playback(_real_adapter)
        except (OSError, RuntimeError):
            _log.exception("could not stop engine after playback failure")
    _session_show = None
    _set_playback_error(code, message)

def _natural_end_watchdog() -> None:
    streak = 0
    dead_streak = 0
    ipc_streak = 0
    last_generation = None
    while not _watchdog_stop.wait(_WATCHDOG_INTERVAL_S):
        try:
            with _session_lock:
                generation = _session_generation
                mpv = _mpv
                proc = _mpv_proc
                adapter = _real_adapter
                active = (_state["playback_state"] == "playing" and bool(_state["duration_ms"])
                          and _media_loading_generation != generation)
                if adapter is not None:
                    try:
                        adapter.recover_sender()
                    except (OSError, RuntimeError) as exc:
                        _log.warning("Lighting sender recovery failed: %s", exc)
            if generation != last_generation:
                streak = dead_streak = ipc_streak = 0
                last_generation = generation
            # 只管「我们以为在播、且确实有媒体」的情况。
            # duration_ms == 0 的占位节目本来就没有 mpv 参与，跳过。
            if not active:
                streak = 0
                dead_streak = 0
                ipc_streak = 0
                continue

            # mpv 子进程已经退出（被 kill / 崩溃）——不用等 IPC 超时，直接判定。
            if proc is not None and proc.poll() is not None:
                dead_streak += 1
                if dead_streak >= _WATCHDOG_CRASH_STREAK:
                    _log.error(
                        "watchdog: mpv process dead (exit %s) while state='playing'; "
                        "finalizing as crash",
                        proc.returncode,
                    )
                    dead_streak = 0
                    ipc_streak = 0
                    _finalize_playback_error(generation, "MPV_EXITED", f"mpv exited with code {proc.returncode}")
                continue
            dead_streak = 0

            if mpv is None:
                streak = 0
                continue

            # 直接调用 _send 而不是 get_idle_active()，因为后者把 IPC 失败
            # 和「IPC 成功但 idle=False」都折叠成同一个 False，无法区分
            # 「mpv 半死不活/超时」和「mpv 正常在播」。
            r = mpv._send(["get_property", "idle-active"])
            if r.get("error") != "success":
                ipc_streak += 1
                if ipc_streak >= _WATCHDOG_CRASH_STREAK:
                    _log.error(
                        "watchdog: mpv IPC unreachable %d times (%s); finalizing as crash",
                        ipc_streak, r.get("error"),
                    )
                    ipc_streak = 0
                    _finalize_playback_error(generation, "MPV_UNAVAILABLE", "mpv IPC is unreachable")
                streak = 0
                continue
            ipc_streak = 0

            if not bool(r.get("data", False)):
                streak = 0
                continue
            streak += 1
            if streak < _WATCHDOG_IDLE_STREAK:
                continue
            streak = 0
            _log.info("watchdog: mpv idle while playing; finalizing natural show end")
            _finalize_natural_end(generation)
        except Exception as exc:                        # noqa: BLE001
            _log.debug("watchdog: %s: %s", type(exc).__name__, exc)
            streak = 0
            dead_streak = 0
            ipc_streak = 0

def _start_natural_end_watchdog() -> None:
    global _watchdog_thread
    if _real_adapter is None:
        return
    if _watchdog_thread is not None and _watchdog_thread.is_alive():
        return
    _watchdog_stop.clear()
    _watchdog_thread = threading.Thread(
        target=_natural_end_watchdog, name="natural-end-watchdog", daemon=True)
    _watchdog_thread.start()
    _log.info("engine_adapter: natural-end watchdog started")


def shutdown() -> None:
    """Stop background observation and owned processes during Host shutdown."""
    global _mpv, _mpv_proc, _session_generation, _session_show
    global _deferred_re_resolve_thread, _watchdog_thread
    _watchdog_stop.set()
    if (_deferred_re_resolve_thread is not None
            and _deferred_re_resolve_thread is not threading.current_thread()):
        _deferred_re_resolve_thread.join()
        _deferred_re_resolve_thread = None
    observer = _mpv_observer
    _close_mpv_observer()
    if observer is not None and observer.get("thread") is not threading.current_thread():
        observer["thread"].join(timeout=2)
    if _watchdog_thread is not None and _watchdog_thread is not threading.current_thread():
        _watchdog_thread.join(timeout=_WATCHDOG_INTERVAL_S + MpvClient._SEND_TIMEOUT_S + 1)
        if not _watchdog_thread.is_alive():
            _watchdog_thread = None
    with _session_lock:
        _session_generation += 1
        _session_show = None
        errors = []
        if _real_adapter is not None:
            try:
                _real_adapter.shutdown()
            except (RuntimeError, OSError) as exc:
                errors.append(str(exc))
            try:
                _push_wled_off()
            except (RuntimeError, OSError) as exc:
                _log.warning("WLED shutdown safety state unconfirmed: %s", exc)
        with _program_audio_lock:
            if _mpv_proc is not None:
                from .config import MPV_SOCKET_PATH
                try:
                    _discard_mpv(MPV_SOCKET_PATH)
                except MpvUnavailableError as exc:
                    errors.append(str(exc))
            else:
                _mpv = None
        if errors:
            raise RuntimeError("shutdown cleanup failed: " + "; ".join(errors))


def _ensure_mpv_at_startup() -> None:
    """在 real 模式下，服务启动时立即拉起 mpv 全屏黑窗口（遮住桌面）。"""
    if _real_adapter is None:
        return
    global _mpv_retry_at, _mpv_retry_delay_s
    try:
        _ensure_mpv()
        _mpv_retry_at = 0.0
        _mpv_retry_delay_s = 1.0
        _log.info("engine_adapter: mpv started at startup (fullscreen idle)")
    except MpvUnavailableError as exc:
        _mpv_retry_at = time.monotonic() + _mpv_retry_delay_s
        _mpv_retry_delay_s = min(_mpv_retry_delay_s * 2, 30.0)
        _media_observation["mpv_error"] = str(exc)
        _log.warning("engine_adapter: mpv not available at startup: %s (will retry on first play)", exc)


# ══════════════════════════════════════════════
# 延迟重新 resolve —— 补开机时节点还没 ready 的时序缝隙
# ══════════════════════════════════════════════

def _deferred_re_resolve() -> None:
    """Keep discovering address changes for the complete Host lifetime."""
    if ENGINE_ADAPTER != "real":
        return
    delay = 5
    while not _watchdog_stop.wait(delay):
        try:
            _refresh_wled_profile(reason="WLED discovery")
        except (OSError, RuntimeError, ValueError) as exc:
            _log.warning("WLED discovery failed: %s", exc)
            delay = min(delay * 2, 30)
        else:
            delay = 15


_deferred_re_resolve_thread: threading.Thread | None = None


def _start_deferred_re_resolve() -> None:
    """Start exactly one deferred node-resolution worker."""
    global _deferred_re_resolve_thread

    if ENGINE_ADAPTER != "real":
        return

    if (
        _deferred_re_resolve_thread is not None
        and _deferred_re_resolve_thread.is_alive()
    ):
        return

    _deferred_re_resolve_thread = threading.Thread(
        target=_deferred_re_resolve,
        name="deferred-re-resolve",
        daemon=True,
    )
    _deferred_re_resolve_thread.start()

    _log.info(
        "engine_adapter: deferred re-resolve thread started"
    )


def startup() -> None:
    """Acquire production runtime resources for one application lifetime."""
    if ENGINE_ADAPTER != "real":
        return
    _watchdog_stop.clear()
    _refresh_wled_profile(reason="Host startup layout", discover=False)
    from light_engine.config import Config
    Config(ENGINE_PROFILE_PATH)
    _init_real_adapter()
    if _real_adapter is None:
        return
    _media_observation.update(graphical_session=False, mpv_ipc=False)
    _state.update(video_available=False, audio_available=False)
    _start_natural_end_watchdog()
    _start_deferred_re_resolve()
