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
from contextvars import ContextVar
from dataclasses import dataclass
from itertools import count
from pathlib import Path
from functools import wraps
from typing import Any, Callable

from yaml import YAMLError

from light_engine.config import Config, ConfigError
from light_engine.effects import get_effect_registration, list_effect_registrations
from light_engine.mapping import Layout

from .layout_vocab import (
    CUSTOM_UDP_V3_DEVICE_TYPE, WLED_DEVICE_TYPE, derive_capabilities_targets,
    derive_device_list, derive_target_ids,
)
from .runtime_health import WAYLAND_WINDOW_PROPERTIES, fullscreen_wayland_size
from .wled_brightness import WledManagement
from .config import (
    SCENE_MAX_COUNT, SCENE_FILE_PATH, SHOWS_MANIFEST_PATH,
    ENGINE_PROFILE_PATH, ENGINE_ADAPTER, VIDEO_DETECT_ENABLED, MANAGED_PULSE_AUDIO,
    WLED_RUNTIME_PROFILE, WLED_TEMPLATE_PROFILE,
    BRIGHTNESS_SCALE_DEFAULT, WLED_HTTP_TIMEOUT_S,
)

_log = logging.getLogger(__name__)

# 并发播放请求各自持有错误提示。
play_failure_hint = ContextVar("play_failure_hint", default=None)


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


def _load_layout_vocab(profile_path=None):
    config = Config(Path(profile_path or ENGINE_PROFILE_PATH))
    layout = Layout.from_config(config)
    device_type = _device_type_from_outputs(config.get("outputs.enabled", []))
    return (
        derive_target_ids(layout),
        derive_capabilities_targets(layout),
        derive_device_list(layout, device_type=device_type),
    )


def _run_resolve_nodes(*, discover=True) -> None:
    if ENGINE_ADAPTER != "real":
        return
    if Path(ENGINE_PROFILE_PATH).resolve() != WLED_RUNTIME_PROFILE.resolve():
        return
    script = Path(__file__).resolve().parent.parent / "scripts" / "runtime" / "resolve_nodes.py"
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
    except (OSError, subprocess.SubprocessError) as exc:
        raise RuntimeError(f"resolve_nodes.py failed: {exc}") from exc


_valid_target_ids: frozenset[str]
_capability_targets: list[dict]
_devices: list[dict]
_profile_refresh_lock = threading.RLock()
_wled_profile_revision = 0
# 启动时才生成运行配置，导入模块时只需要稳定的逻辑布局。
_valid_target_ids, _capability_targets, _devices = _load_layout_vocab(
    WLED_TEMPLATE_PROFILE if Path(ENGINE_PROFILE_PATH).resolve() == WLED_RUNTIME_PROFILE.resolve()
    else ENGINE_PROFILE_PATH
)


def _refresh_wled_profile(*, reason: str, discover=True) -> set[str]:
    """Refresh endpoint facts while preserving the stable logical layout."""
    global _valid_target_ids, _capability_targets, _devices
    global _wled_profile_revision
    if ENGINE_ADAPTER != "real":
        return set()
    if discover:
        _run_resolve_nodes()
    else:
        _run_resolve_nodes(discover=False)
    with _session_lock:
        with _profile_refresh_lock:
            old_devices = {d["device_id"]: d for d in _devices}
            old_hosts = {d["device_id"]: d.get("host") for d in _devices}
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
                _log.info(
                    "%s: updated %d device IPs: %s",
                    reason,
                    len(changed),
                    ", ".join(
                        f"{device_id}: {old_hosts.get(device_id)} -> {new_hosts.get(device_id)}"
                        for device_id in sorted(changed)
                    ),
                )
            if changed:
                devices = _enabled_wled_devices()
                _wled_management.set_devices(devices)
        if changed and getattr(_real_adapter, "command", None):
            _publish_wled_destinations(devices)
    return changed


# mpv IPC 客户端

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
        self.headless = False

    _SEND_TIMEOUT_S = 2.0

    def _send(self, cmd: list) -> dict:
        try:
            stream = self._socket_factory() if self._socket_factory else socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
            with closing(stream) as s:
                s.settimeout(self._SEND_TIMEOUT_S)
                s.connect(self._sock_path)
                if self.peer_pid is not None and sys.platform.startswith("linux"):
                    _require_owned_mpv_peer(s, self.peer_pid)
                # 每条连接只发一个请求，编号仅在该连接内匹配。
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
        except (OSError, ValueError, MpvUnavailableError) as exc:
            return {"error": str(exc)}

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
    return {k: v for k, v in show.items() if k not in _SHOW_INTERNAL_FIELDS and not k.startswith("_")}


_scenes: dict[str, dict] = {}  # 启动时由下方 _scenes.update(_load_scenes()) 从 SCENE_FILE_PATH 恢复


def _now_ms() -> int:
    return int(time.time() * 1000)


def _publish_wled_destinations(devices) -> None:
    adapter = _real_adapter
    if hasattr(adapter, "set_ddp_destinations"):
        adapter.set_ddp_destinations({
            d["device_id"].removeprefix("node_"): d["host"] for d in devices
        })


def _enabled_wled_devices():
    return [d for d in _devices if d.get("host") and d.get("enabled", True)
            and d.get("device_type") == WLED_DEVICE_TYPE]


import urllib.error
import urllib.request
from contextlib import closing, suppress

def _probe_devices() -> None:
    """Collect one HTTP batch for unchanged endpoints and reconcile local state."""
    from concurrent.futures import ThreadPoolExecutor
    from .wled_brightness import MAX_HTTP_WORKERS

    global _devices
    t = _now_ms()
    with _profile_refresh_lock:
        revision = _wled_profile_revision
        devices = _devices.copy()
    confirmed = _wled_management.confirmed()

    def probe(d):
        if not d.get("enabled", True):
            return d, {"status": "offline", "connection_confirmed": False,
                       "error_code": "MDNS_UNRESOLVED"}, None
        host = d["host"]
        snapshot = None
        try:
            endpoint = "si" if host in confirmed else "info"
            with closing(urllib.request.urlopen(
                f"http://{host}/json/{endpoint}", timeout=WLED_HTTP_TIMEOUT_S,
            )) as response:
                payload = json.load(response)
                if endpoint == "si":
                    info = payload["info"]
                    snapshot = payload
                else:
                    info = payload
                if not isinstance(info, dict) or not isinstance(info.get("ver"), str):
                    raise ValueError("invalid WLED information response")
            result = {"status": "online", "connection_confirmed": True,
                      "last_seen_ms": t, "error_code": None}
        except (urllib.error.HTTPError, ValueError, AttributeError, KeyError, TypeError):
            result = {"status": "fault", "connection_confirmed": False,
                      "error_code": "WLED_READBACK_FAILED"}
        except (OSError, urllib.error.URLError):
            result = {"status": "offline", "connection_confirmed": False,
                      "error_code": "WLED_UNREACHABLE"}
        return d, result, snapshot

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
    _wled_management.observe(confirmed, {
        d["host"]: snapshot for d, result, snapshot in updates
        if snapshot is not None and result["connection_confirmed"]
    })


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
                # 当前发送者的回报按管道顺序到达，校时回拨不能让显示时间滞留在未来。
                device = {**device, "last_output_ms": submitted_ms}
            updated.append(device)
        _devices = updated


# Real adapter (None in mock mode)

_real_adapter = None
_preferences = None
_audio_system = None
_route_gate = False
_lighting_error = None
_wled_management = WledManagement(WLED_HTTP_TIMEOUT_S)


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
    try:
        socket_ready = wayland_display_socket(session)
    except OSError as exc:
        _media_observation.update(graphical_session=True, compositor_output=None,
                                  physical_connection=drm, session_error=str(exc))
        return False
    if not socket_ready:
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
    # 纯音频期间不轮询桌面会话。登录管理器超时会拖住同一任务里的音路确认。
    audio_only = bool((_session_show or {}).get("_audio_only")) or _standalone()
    graphical = False if audio_only else _detect_video_available()
    media = _mpv
    generation = _session_generation
    media_operation = _playback_operation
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
        if ipc and not audio_only:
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

    if MANAGED_PULSE_AUDIO:
        _observe_program_audio(media if ipc else None, audio, have_audio_track, audio_track,
                               probe=probe_program_audio, ipc_error=ipc_error, generation=generation)
    finalize = None
    retire_idle = restart_idle = False
    with _session_lock, _lighting_lock:
        if generation != _session_generation or media is not _mpv:
            return
        process_alive = _mpv_proc is None or _mpv_proc.poll() is None
        failure = None if ipc and process_alive else (
            "process_exited" if not process_alive else ("ipc_unavailable" if media else "not_started"))
        invalid_window = graphical and window is not None and min(window) == 1
        window_session = (generation, media, _display_session_id) if invalid_window else None
        persistent_window = window_session is not None and window_session == _degenerate_window_session
        _degenerate_window_session = window_session
        if failure is None and graphical and not mpv_vo and not (media.headless is True and not video):
            failure = "degenerate_video_window" if invalid_window else "video_output_unavailable"
        _media_observation.update(mpv_ipc=ipc, mpv_vo=mpv_vo, mpv_window=window, mpv_error=failure)
        _state.update(video_available=video and (not uses_wayland() or (graphical and mpv_vo)),
                      audio_available=digital_available or mic_available)
        if _media_is_stopping():
            return
        active = _state["playback_state"] in {"playing", "paused"}
        if active and _session_show and observer is not None and observer is _mpv_observer:
            if audio_epoch == observer.get("audio_epoch", 0):
                observer["program_analysis"] = (audio_epoch, _program_analysis_target(_session_show, audio_tracks))
            _refresh_lighting_audio()
        if (position_ms is not None and active and not _standalone() and media_operation is _playback_operation
                and _media_output_phase != (generation, "recovering")
                and (media_operation is None or not media_operation.pending)):
            _state["position_ms"] = position_ms
        previous_session = getattr(media, "display_session_id", None)
        session_changed = previous_session is not None and previous_session != _display_session_id
        replaced_session = graphical and _display_session_id is not None and session_changed
        if active and not _standalone() and _mpv_proc is not None and (replaced_session or persistent_window and video):
            if replaced_session:
                code, message, failure = ("MPV_DISPLAY_SESSION_CHANGED", "mpv belongs to a previous Wayland session",
                                          "session_changed")
            else:
                code, message, failure = ("MPV_VIDEO_WINDOW_INVALID", f"Fullscreen Wayland window is {window[0]}x{window[1]}",
                                          "degenerate_video_window")
            _media_observation.update(mpv_ipc=ipc and _mpv is media, mpv_vo=False, mpv_error=failure)
            _state["video_available"] = False
            finalize = code, message
        elif not active and (media_operation is None or not media_operation.pending):
            retire_idle = _mpv_proc is not None and session_changed
            restart_idle = graphical and (failure or retire_idle or media.headless is True) and time.monotonic() >= _mpv_retry_at
    if finalize is not None:
        _finalize_playback_error(generation, *finalize)
    elif retire_idle or restart_idle:
        with _media_command_lock:
            with _session_lock:
                if generation != _session_generation or _playback_operation is not media_operation:
                    return
            if retire_idle:
                from .config import MPV_SOCKET_PATH
                with _program_audio_lock:
                    _discard_mpv(MPV_SOCKET_PATH)
                _media_observation.update(mpv_ipc=False, mpv_vo=False, mpv_window=None,
                                          mpv_error="session_changed")
            if restart_idle:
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
    with _lighting_lock:
        if _preferences is None or not targets:
            return
        if _preferences.data["intent"] == "off":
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


# Status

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


# State

def get_state() -> dict:
    devices = _devices
    safe_devices = [
        {k: v for k, v in d.items() if k != "host" and not k.startswith("_")}
        for d in devices
    ]
    return {**get_runtime_state_snapshot(),
            "position_ms": _show_position_ms(), "duration_ms": _state["duration_ms"],
            "devices": safe_devices}


# Brightness scale (V1.2)

def get_brightness_scale() -> dict:
    return {"brightness_scale": _preference("brightness")}


def brightness_scale_set(brightness_scale: float, transition_ms: float) -> tuple[dict, None]:
    with _session_lock, _lighting_lock:
        if _preferences:
            _preferences.apply_controls(brightness=brightness_scale)
        else:
            _state["brightness_scale"] = brightness_scale
        _reconcile_lighting()
        scale, _, error, _ = _wled_management.status()
        return {
            "brightness_scale": _preference("brightness"),
            "transition_ms": transition_ms,
            "accepted": True,
            "output_error": error if scale else None,
            **({"preferences_saved": False, "persistence_error": _preferences.persistence_error}
               if _preferences and _preferences.persistence_error else {}),
        }, None


# Shows

def get_shows() -> list[dict]:
    return [_filter_show_fields(s) for s in _load_shows()]

# Capabilities

def get_capabilities() -> dict:
    # Targets remain the existing layout-derived V1 discovery surface. Effects
    # and event vocabulary are an APP compatibility projection and must not
    # reveal the engine's effect-registration metadata.
    from .app_v1 import capabilities

    return capabilities(_capability_targets)


# Playback

_mpv: MpvClient | None = None
_mpv_proc: subprocess.Popen | None = None
_audio_pending = True
_audio_application_error = None
# Playback may wait for Engine readiness while PA arbitrates the speaker.
_program_audio_lock = threading.Lock()
_session_lock = threading.RLock()
_lighting_lock = threading.RLock()
_media_command_lock = threading.RLock()
_session_generation = 0
_mpv_observer = None
_media_loading_generation = None
_session_show: dict | None = None
_media_output_phase = None
_playback_numbers = count(1)
_last_user_operation = 0
_playback_operation = None


@dataclass(eq=False)
class _PlaybackOperation:
    number: int
    generation: int
    kind: str
    resume: bool
    pending: bool = True


class _PlaybackSuperseded(Exception):
    """The operation no longer owns the current media session."""


def _begin_playback_operation(kind, *, replace_media=False, resume=False, number=None):
    global _playback_operation, _session_generation, _last_user_operation
    if replace_media:
        _session_generation += 1
    _playback_operation = _PlaybackOperation(next(_playback_numbers) if number is None else number,
                                             _session_generation, kind, resume)
    # 后台恢复或旧片到尾不能否决用户正在加载的新节目。
    if kind in ("play", "pause", "resume", "stop", "seek"):
        _last_user_operation = _playback_operation.number
    return _playback_operation


def _require_playback_operation(operation):
    if operation is not _playback_operation or operation.generation != _session_generation:
        raise _PlaybackSuperseded


def _will_resume_playback():
    current = _playback_operation
    return (current is not None and current.generation == _session_generation
            and current.pending and current.resume)


def _media_is_stopping():
    current = _playback_operation
    return (current is not None and current.generation == _session_generation
            and current.pending and current.kind == "stop")


def _media_is_seeking():
    return _media_output_phase == (_session_generation, "seeking")


def _playback_call(operation, function, *args, **kwargs):
    # The mpv owner orders side effects, while stop/replacement may revoke the
    # current operation immediately without waiting for this lock.
    with _media_command_lock:
        with _session_lock:
            _require_playback_operation(operation)
        result = function(*args, **kwargs)
        with _session_lock:
            _require_playback_operation(operation)
        return result


def _finish_playback_operation(operation):
    with _session_lock:
        if operation is _playback_operation:
            operation.pending = False


def _serialized_session(fn):
    @wraps(fn)
    def wrapped(*args, **kwargs):
        with _session_lock:
            result = fn(*args, **kwargs)
            _reconcile_lighting()
            return result
    return wrapped


def _reconcile_lighting(*, playing=False, start_ms=None, wait=False):
    global _lighting_error
    if _preferences is None:
        return
    from .managed_adapter import EnginePreparationError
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


def _standalone():
    return "_show_clock" in (_session_show or {})


def _show_position_ms():
    show = _session_show
    if not show or "_show_clock" not in show:
        return _state["position_ms"]
    position, started = show["_show_clock"]
    if started is not None:
        position += (time.monotonic() - started) * 1000
    return min(int(position), show["duration_ms"])


def _sync_lighting(*, playing=False, start_ms=None, wait=False, reassert_off=False,
                   operation=None, timeout=None):
    if _preferences is None:
        return
    if _real_adapter is None:
        if ENGINE_ADAPTER == "real" and _preferences.data["intent"] == "off":
            _wled_management.request(_enabled_wled_devices(), None, reassert=reassert_off)
        return
    with _lighting_lock:
        if operation is not None:
            _require_playback_operation(operation)
        adapter = _real_adapter
        show = _session_show
        media_phase = (_media_output_phase[1] if _media_output_phase is not None
                       and _media_output_phase[0] == _session_generation else "ready")
        facts = _audio_system.snapshot() if _audio_system else {}
        speaker = facts.get("speaker", {})
        previous = getattr(adapter, "command", None) or {}
        phone = speaker.get("status") == "routed"
        playback = ("playing" if playing or media_phase == "loading" or _will_resume_playback()
                    else _state["playback_state"])
        current_operation = _playback_operation
        intent = _preferences.data["intent"]
        role = intent
        auto_media = False
        auto_release = None
        phone_device = speaker.get("device") or previous.get("auto_phone_device")
        phone_paused = _phone_playback_paused(facts, phone_device)
        phone = phone and not phone_paused
        after_end = "auto" if phone else "none"
        if intent == "follow":
            position = start_ms if start_ms is not None else _show_position_ms()
            if (show and show.get("show_yaml") and playback in ("playing", "paused")
                    and position < show.get("_engine_duration_ms", float("inf"))):
                role = "show"
            else:
                auto_media = bool(show and show.get("media_path") and playback in ("playing", "paused")
                                  and not _media_is_stopping())
                role = "auto" if auto_media or phone else "none"
                if role == "none" and previous.get("role") == "auto" and not _media_is_stopping():
                    auto_release = previous.get("auto_release")
                    same_phone_paused = (previous.get("auto_phone") and phone_paused
                                         and previous.get("auto_phone_device") == phone_device)
                    if auto_release is None and (same_phone_paused or (
                        previous.get("auto_media") and _playback_operation is not None
                        and _playback_operation.kind == "eof"
                    )):
                        auto_release = adapter.number
                    status = getattr(adapter, "status", {})
                    if (auto_release is not None and status.get("auto_release_completed") != auto_release
                            and status.get("role_phase") != "fault"):
                        role = "auto"
        elif intent == "off":
            role = "none"
        spec = {"role":role,"role_on_video_end":after_end,"show":dict(show) if show else None,
                "video_generation":_session_generation,"seek_generation":adapter.seek_generation,
                "targets":list(_preferences.data["targets"].values()) if role=="manual" else [],
                "mode":_preferences.data["mode"], "media_phase":media_phase,
                "program_playing":bool(show and playback == "playing" and media_phase == "ready"),
                "mic_sender":os.environ.get("LIGHT_BELT_MIC_SENDER")}
        if role == "show" and after_end == "auto":
            spec.update(auto_media=False, auto_phone=True, auto_phone_device=phone_device)
        if role == "auto":
            spec.update(auto_media=auto_media, auto_paused=auto_media and playback == "paused",
                        auto_phone=phone, auto_phone_device=phone_device)
            if not auto_media:
                spec.update(show=None, program_playing=False)
            if auto_release is not None:
                spec["auto_release"] = auto_release
                spec["auto_phone_device"] = previous.get("auto_phone_device")
        if current_operation is not None and current_operation.generation == _session_generation:
            spec["operation_id"] = current_operation.number
        pid = getattr(_mpv_proc, "pid", None)
        entry = (_mpv_observer or {}).get("entry_id")
        if type(pid) is int and (role != "auto" or auto_media):
            spec["media_pid"] = pid
        if type(entry) is int and (role != "auto" or auto_media):
            spec["media_entry_id"] = entry
        if role == "show" and hasattr(adapter, "seek_hold_until"):
            deadline = adapter.seek_hold_until(_session_generation)
            if type(deadline) in (int, float):
                spec["seek_hold_until"] = deadline
        spec["target"] = _lighting_audio_target(spec)
        scale = _preference("brightness")
        if scale == 0:
            spec["brightness_zero"] = True
        devices = _enabled_wled_devices()
        if role == "none":
            try:
                request = adapter.configure(spec)
            finally:
                if ENGINE_ADAPTER == "real":
                    _wled_management.request(devices, None, reassert=reassert_off)
        else:
            if ENGINE_ADAPTER == "real":
                _wled_management.request(devices, scale)
            _publish_wled_destinations(devices)
            request = adapter.configure(spec, wait=False)
    wait_role = "none" if operation is not None and operation.kind == "stop" else "show"
    if wait and (role not in ("none", "auto") if operation is None else role == wait_role):
        if timeout is None:
            return adapter.wait_applied(request)
        return adapter.wait_applied(request, timeout=timeout)


def _wait_for_show(operation, position_ms):
    from .managed_adapter import EnginePreparationError, PREPARATION_TIMEOUT

    deadline = time.monotonic() + PREPARATION_TIMEOUT
    while True:
        remaining = deadline - time.monotonic()
        try:
            if remaining <= 0:
                raise EnginePreparationError("lighting content did not become ready")
            applied = _sync_lighting(playing=operation.resume, start_ms=position_ms, wait=True,
                                     operation=operation, timeout=remaining)
        except EnginePreparationError as exc:
            _require_playback_operation(operation)
            if not (_session_show or {}).get("media_path"):
                raise
            _log.warning("灯光发送进程暂不可用，媒体继续播放: %s", exc)
            return
        if applied is not False:
            return
        # off or an independent role can release this wait. A replacement
        # media operation cannot acquire this operation's permission to resume.
        _require_playback_operation(operation)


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


def _phone_playback_paused(facts, device):
    return device is not None and any(
        entry.get("id") == device and entry.get("connected", True)
        and entry.get("player_status") in ("paused", "stopped")
        for entry in facts.get("bluetooth", {}).get("devices", ())
    )


def _lighting_audio_target(spec):
    if spec.get("auto_release") is not None:
        return {"kind": "none"}
    facts = _audio_system.snapshot() if _audio_system else {}
    selected = facts.get("speaker", {})
    speaker = selected.get("status")
    digital = facts.get("digital_target") or {}
    if spec["mode"] == "auto":
        if speaker == "routed" and digital.get("kind") == "phone_pcm":
            if spec["role"] == "auto" and _phone_playback_paused(facts, selected.get("device")):
                return {"kind": "none"}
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
    with _lighting_lock:
        adapter = _real_adapter
        if adapter is None or not hasattr(adapter, "refresh_audio"):
            return
        spec = getattr(adapter, "command", None) or {}
        if spec.get("role") == "auto" and spec.get("auto_phone") and not spec.get("auto_media"):
            facts = _audio_system.snapshot() if _audio_system else {}
            if _phone_playback_paused(facts, spec.get("auto_phone_device")):
                _reconcile_lighting()
                return
        adapter.refresh_audio(_lighting_audio_target)


def _reconcile_auto_release(adapter, number):
    with _lighting_lock:
        if adapter is _real_adapter and adapter.number == number:
            _reconcile_lighting()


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


def _observe_program_audio(client, audio, has_audio_track, track, *, probe=None, ipc_error=None,
                           generation=None):
    global _program_audio_observation, _program_audio_recovery, _audio_pending, _audio_application_error
    with _program_audio_lock:
        generation = _session_generation if generation is None else generation
        if generation != _session_generation or (client is not None and client is not _mpv):
            return
        output = audio.get("audio_output", {})
        pid = client.peer_pid if client is not None else None
        sink = output.get("sink") if output.get("available") else None
        observed = {
            "pid": pid, "has_audio_track": has_audio_track, "requested_sink": sink,
            "playback_generation": generation,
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
            if generation == _session_generation:
                _program_audio_observation = observed


def control_mode(mode):
    if mode == "mic" and ENGINE_ADAPTER == "real":
        from ipaddress import IPv4Address
        try:
            IPv4Address(os.environ.get("LIGHT_BELT_MIC_SENDER", ""))
        except ValueError:
            raise ValueError("请先配置有效的麦克风来源地址") from None
    with _lighting_lock:
        _preferences.set_mode(mode)
        _sync_lighting()


def control_intent(intent, token):
    with _lighting_lock:
        try:
            _preferences.set_intent(intent, token)
        except OSError:
            if intent == "off":
                _preferences.emergency_off()
                _reconcile_lighting()
            raise
        _sync_lighting(reassert_off=intent == "off")


def control_snapshot():
    with _lighting_lock:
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
        management_scale, confirmed, management_error, wled_writes = _wled_management.status()
        power_error = management_error if management_scale is None else None
        off_status = None
        if prefs.data["intent"] == "off":
            expected = {d["device_id"] for d in _devices if d.get("device_type") == WLED_DEVICE_TYPE}
            reachable = {d["device_id"] for d in _enabled_wled_devices()}
            if expected != reachable or power_error:
                off_status = "unknown"
            elif management_scale is None and confirmed and expected == {item["device_id"] for item in wled_writes}:
                off_status = "confirmed"
            else:
                off_status = "requested"
        return {"video":{"state":playback,"volume":_preference("volume"),
                         "user_muted":_preference("muted")}, "speaker":speaker,
                "bluetooth":facts.get("bluetooth",{"available":False,"devices":[]}),
                "audio_output_available": bool(output.get("available", facts.get("audio_output_available"))),
                "audio_output": output or {"available": False},
                **({"program_audio": program_audio} if MANAGED_PULSE_AUDIO else {}),
                "lighting":{"intent":prefs.data["intent"],"intent_token":prefs.token,
                            "off_status":off_status,
                            "off_submitted":bool(off_status and management_scale is None
                                                 and any(result["submitted"] for result in wled_writes)),
                            "effective_role":status.get("effective_role","none"),
                            "phase":"fault" if (power_error or _lighting_error) else status.get("role_phase","idle"),
                            "brightness":_preference("brightness"),
                            "reason":power_error or _lighting_error or status.get("reason"),
                            "runtime":status.get("runtime"),
                            "brightness_error": management_error if management_scale else None,
                            "node_submissions": {
                                f"node_{node_id}": {k: v for k, v in result.items() if k != "host"}
                                for node_id, result in status.get("node_submissions", {}).items()
                            },
                            "wled_writes": [
                                {k: v for k, v in result.items() if k != "host"}
                                for result in wled_writes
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
    with _session_lock:
        observer, _mpv_observer = _mpv_observer, None
    if observer is None:
        return
    observer["stop"].set()
    if "loaded" in observer:
        observer["loaded"].set()
    peer = observer["socket"]
    with suppress(OSError):
        peer.shutdown(socket.SHUT_RDWR)
    peer.close()


def _handle_mpv_event(event: dict, generation: int, observer: dict) -> None:
    global _media_loading_generation
    kind = event.get("event")
    with _session_lock:
        stop = observer.get("stop")
        if generation != _session_generation or (stop is not None and stop.is_set()):
            return
        if kind == "start-file":
            observer["entry_id"] = event.get("playlist_entry_id")
            return
        if kind == "file-loaded" and observer.get("entry_id") is not None:
            _media_loading_generation = None
            return
        operation, player = _playback_operation, _mpv
        if kind == "property-change" and event.get("name") == "pause" and _preferences:
            if player is None or _state["playback_state"] not in ("playing", "paused"):
                return
            if operation is not None and operation.generation == generation and operation.pending:
                return
        elif kind == "end-file" and observer.get("entry_id") is not None:
            if event.get("playlist_entry_id") != observer["entry_id"]:
                return
            if event.get("reason") not in ("error", "eof"):
                return
        else:
            return
    if kind == "property-change":
        result = player._send(["get_property", "pause"])
        if result.get("error") == "success" and type(result.get("data")) is bool:
            with _session_lock, _lighting_lock:
                if generation != _session_generation or operation is not _playback_operation:
                    return
                _state["playback_state"] = "paused" if result["data"] else "playing"
            _reconcile_lighting()
    elif event["reason"] == "error":
        _finalize_playback_error(generation, "MEDIA_ERROR", str(event.get("file_error", "media playback failed")))
    else:
        _finalize_natural_end(generation, verified_eof=True)


def _start_mpv_observer(sock_path: str, generation: int, operation=None, *, reconnect=None) -> dict:
    global _mpv_observer, _media_loading_generation
    sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    try:
        sock.settimeout(1.0)
        sock.connect(sock_path)
        if ENGINE_ADAPTER == "real":
            _require_owned_mpv_peer(sock, _mpv_proc.pid if _mpv_proc is not None else None)
        if reconnect is not None and _preferences:
            sock.sendall(b'{"command":["observe_property",1,"pause"]}\n')
    except (OSError, MpvUnavailableError) as exc:
        sock.close()
        raise MpvUnavailableError(f"cannot observe mpv events: {exc}") from exc
    observer = {"socket": sock, "stop": threading.Event(), "entry_id": None,
                "audio_epoch": 0, "loaded": threading.Event(), "load_error": None,
                "disconnected": False}
    if reconnect is not None:
        observer["entry_id"] = reconnect["entry_id"]
        observer["audio_epoch"] = reconnect["audio_epoch"] + 1
        observer["loaded"].set()
    with _session_lock, _lighting_lock:
        if (generation != _session_generation
                or operation is not None and operation is not _playback_operation
                or reconnect is not None and reconnect is not _mpv_observer):
            sock.close()
            raise _PlaybackSuperseded
        _close_mpv_observer()
        _mpv_observer = observer
        if reconnect is None:
            _media_loading_generation = generation

    def consume_events():
        pending = b""
        try:
            while not observer["stop"].is_set():
                try:
                    chunk = sock.recv(4096)
                except socket.timeout:
                    continue
                if observer["stop"].is_set() or not chunk:
                    break
                pending += chunk
                if len(pending) > 262144:
                    raise ValueError("mpv lifecycle message exceeds limit")
                while b"\n" in pending:
                    line, pending = pending.split(b"\n", 1)
                    event = json.loads(line)
                    if not isinstance(event, dict):
                        continue
                    kind = event.get("event")
                    if kind == "audio-reconfig":
                        observer["audio_epoch"] += 1
                    elif kind == "start-file" and not observer["loaded"].is_set():
                        observer["entry_id"] = event.get("playlist_entry_id")
                    elif kind == "file-loaded" and observer["entry_id"] is not None:
                        observer["loaded"].set()
                        if _preferences:
                            sock.sendall(b'{"command":["observe_property",1,"pause"]}\n')
                    elif (kind == "end-file" and observer["entry_id"] is not None
                          and event.get("playlist_entry_id") == observer["entry_id"]
                          and event.get("reason") in ("error", "eof")):
                        if not observer["loaded"].is_set():
                            observer["load_error"] = event.get("file_error", "media ended before loading")
                            observer["loaded"].set()
                        else:
                            _handle_mpv_event(event, generation, observer)
                    elif kind == "property-change" and event.get("name") == "pause":
                        _handle_mpv_event(event, generation, observer)
        except (OSError, ValueError) as exc:
            if not observer["stop"].is_set():
                _log.warning("mpv event observer stopped: %s", exc)
        finally:
            sock.close()
            if not observer["stop"].is_set():
                if observer["loaded"].is_set():
                    observer["disconnected"] = True
                else:
                    observer["load_error"] = "mpv event connection closed"
                    observer["loaded"].set()

    observer["thread"] = threading.Thread(target=consume_events, name="mpv-events", daemon=True)
    observer["thread"].start()
    return observer


def _reconnect_mpv_events(player, generation, observer):
    """Reopen lifecycle events only for the current owned, playing entry."""
    with _media_command_lock:
        with _session_lock:
            if generation != _session_generation or observer is not _mpv_observer or player is not _mpv:
                return
        playlist = player._send(["get_property", "playlist"])
        entries = playlist.get("data")
        entry = observer["entry_id"]
        if (type(entry) is not int or playlist.get("error") != "success" or not isinstance(entries, list)
                or not any(isinstance(item, dict) and item.get("id") == entry and item.get("playing")
                           for item in entries)):
            return
        try:
            _start_mpv_observer(player._sock_path, generation, reconnect=observer)
        except _PlaybackSuperseded:
            pass
        except MpvUnavailableError as exc:
            _log.warning("Could not reconnect mpv lifecycle events: %s", exc)



def _find_show(show_id: str) -> dict | None:
    from .shows_loader import load_shows
    shows = _shows if _shows is not None else load_shows(only_id=show_id)
    return next((item for item in shows if item["show_id"] == show_id), None)


def _validate_playback_content(show: dict) -> str | None:
    media = show.get("media_path")
    show_yaml = show.get("show_yaml")
    if not media and not show_yaml:
        return "no media or show YAML"
    from .shows_loader import MediaProbeError, probe_media
    if media:
        try:
            duration, show["_audio_only"] = probe_media(media)
            if not show.get("duration_ms"):
                show["duration_ms"] = duration
        except MediaProbeError as exc:
            return f"media: {exc}: {media}"
    external = show.get("audio_path")
    if external:
        try:
            probe_media(external)
        except MediaProbeError as exc:
            show.update(audio_path=None, audio_selection_error=f"external audio: {exc}: {external}")
    if show_yaml:
        try:
            from light_engine.cli import _load_show_for_config
            definition, _ = _load_show_for_config(show_yaml, Config(Path(ENGINE_PROFILE_PATH)))
            show["_engine_duration_ms"] = int(definition.duration * 1000)
        except Exception as exc:
            return f"invalid show or target configuration: {exc}"
        if not media:
            show["duration_ms"] = show["_engine_duration_ms"]
            show["_show_clock"] = (0, None)
    return None


def _playback_data() -> dict:
    return {
        "playback_state": _state["playback_state"],
        "show_id": _state["show_id"],
        "position_ms": _show_position_ms(),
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


def _ensure_mpv(*, audio_only=False) -> MpvClient:
    global _mpv, _mpv_proc, _audio_pending
    from .config import (MPV_SOCKET_PATH, MPV_DISPLAY, MPV_XAUTHORITY, WaylandSessionProbeError, uses_wayland,
                         wayland_display_socket, wayland_session_environment)
    sock = MPV_SOCKET_PATH
    peer_pid = None
    wayland = uses_wayland()
    session_env = None

    # 沿用已在显示黑幕的播放器。没有可复用的实例时，音频直接无窗口启动。
    if not audio_only and _mpv is not None and _mpv.headless:
        with _program_audio_lock:
            _discard_mpv(sock)
    if audio_only:
        wayland = False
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
            session_env = None if audio_only else wayland_session_environment()
        except WaylandSessionProbeError as exc:
            raise MpvUnavailableError(f"Cannot establish the pi GNOME Wayland session: {exc}") from exc
        wayland = session_env is not None
        if uses_wayland() and not wayland and not audio_only:
            raise MpvUnavailableError("Waiting for the pi GNOME Wayland session environment")
        try:
            if wayland and not wayland_display_socket(session_env):
                raise MpvUnavailableError("Waiting for the pi GNOME Wayland session environment")
        except OSError as exc:
            raise MpvUnavailableError(f"Cannot inspect Wayland socket: {exc}") from exc
        if ENGINE_ADAPTER == "real" and wayland and not audio_only and not _detect_video_available():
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
        if not wayland and not audio_only:
            env.setdefault("DISPLAY", MPV_DISPLAY)
            env.setdefault("XAUTHORITY", MPV_XAUTHORITY)
        video_options = ["--no-video", "--force-window=no"] if audio_only else [
            "--fullscreen", "--ontop", "--cursor-autohide=always", "--no-border", "--force-window=immediate",
        ]
        if wayland:
            video_options.extend(["--vo=gpu", "--gpu-context=wayland"])
        from pathlib import Path as _Path
        _input_conf = str(
            _Path(__file__).resolve().parent.parent / "config" / "mpv-kiosk-input.conf"
        )
        try:
            _mpv_proc = subprocess.Popen(
                ["mpv", f"--input-ipc-server={sock}", "--idle=yes",
                 "--keep-open=no", "--no-terminal",
                 "--no-config", "--audio-display=no",
                 # Track-list ff-index identifies the exact stream decoded by the analysis reader.
                 "--demuxer=lavf",
                 "--audio-client-name=LIGHT-BELT-LocalMedia",
                 *(["--audio-device=null/", "--audio-fallback-to-null=yes",
                    "--pulse-allow-suspended=yes"] if MANAGED_PULSE_AUDIO else []),
                 *(["--mute=yes"] if _preferences or MANAGED_PULSE_AUDIO else []),
                 "--input-default-bindings=no", "--no-osc",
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
            _mpv.headless = audio_only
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
        if not (_session_show or {}).get("media_path"):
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


def _set_media_state(operation, *, phase=None, **changes):
    global _media_output_phase
    with _session_lock, _lighting_lock:
        _require_playback_operation(operation)
        _media_output_phase = (operation.generation, phase) if phase is not None else None
        if _standalone() and "playback_state" in changes:
            position = changes.setdefault("position_ms", _show_position_ms())
            started = time.monotonic() if changes["playback_state"] == "playing" else None
            _session_show["_show_clock"] = (position, started)
        _state.update(changes)
        return _playback_data()


def _confirm_current_position(operation, player):
    def read_position():
        seeking = player._send(["get_property", "seeking"])
        if seeking.get("error") != "success" or seeking.get("data") is not False:
            return None
        position = player._send(["get_property", "time-pos"])
        value = position.get("data")
        if position.get("error") == "success" and type(value) in (int, float) and math.isfinite(value) and value >= 0:
            return value * 1000
        return None

    position_ms = None

    def confirmed():
        nonlocal position_ms
        position_ms = _playback_call(operation, read_position)
        return position_ms is not None

    if not _wait_until(confirmed, timeout_s=3.0):
        raise MpvUnavailableError("mpv seek has not settled")
    _set_media_state(operation, position_ms=position_ms)
    return position_ms


def _operation_error(operation, code, reason, *, state=None):
    reconcile = False
    with _session_lock:
        _require_playback_operation(operation)
        if state is not None:
            _set_media_state(operation, playback_state=state)
            operation.pending = False
            reconcile = _session_show is not None
    if reconcile:
        _reconcile_lighting()
    from . import ws
    ws.publish_error({"code": code, "message": str(reason)})
    return None, code


def _prepare_loaded_player(operation, mpv, show, start_ms):
    """Prepare the owned player; the Show receipt uses a separate wait."""
    global _media_loading_generation
    if ENGINE_ADAPTER == "real":
        observer = _playback_call(operation, _start_mpv_observer, mpv._sock_path, operation.generation, operation)
        observer = observer if observer is not None else _mpv_observer
        _playback_call(operation, mpv.pause)
        if MANAGED_PULSE_AUDIO:
            def mute_before_load():
                with _program_audio_lock:
                    _verify_audio_property(mpv, "mute", True)
            _playback_call(operation, mute_before_load)
    _playback_call(operation, mpv.play_file, show["media_path"])
    if ENGINE_ADAPTER == "real":
        loaded = observer["loaded"].wait(5.0)
        with _session_lock:
            _require_playback_operation(operation)
            _media_loading_generation = None
        if not loaded or observer["load_error"]:
            raise _MediaLoadFailed(observer["load_error"] or "file-loaded deadline")
    if show.get("audio_path"):
        if not _wait_until(lambda: _playback_call(operation, mpv.get_duration) > 0, timeout_s=2.0):
            _log.warning("mpv did not report duration in time; adding audio track anyway")
        if ENGINE_ADAPTER == "real":
            track_error = _playback_call(operation, mpv.select_external_audio, show["audio_path"])
            if track_error:
                show.update(audio_path=None, audio_selection_error=track_error)
        else:
            _playback_call(operation, mpv.add_audio_track, show["audio_path"])
    if show.get("audio_selection_error"):
        _log.warning("show %s: %s", show.get("show_id"), show["audio_selection_error"])
    observer = _mpv_observer
    if ENGINE_ADAPTER == "real" and _preferences and observer is not None:
        epoch = observer.get("audio_epoch", 0)
        tracks = _playback_call(operation, mpv._send, ["get_property", "track-list"])
        if tracks.get("error") == "success" and isinstance(tracks.get("data"), list):
            audio_tracks = [track for track in tracks["data"]
                            if isinstance(track, dict) and track.get("type") == "audio"]
            with _session_lock:
                _require_playback_operation(operation)
                if observer is _mpv_observer and epoch == observer.get("audio_epoch", 0):
                    observer["program_analysis"] = (epoch, _program_analysis_target(show, audio_tracks))
    if start_ms and start_ms > 0:
        if not _wait_until(lambda: _playback_call(operation, mpv.get_duration) > 0, timeout_s=2.0):
            _log.warning("mpv did not report duration in time; seeking anyway")
        _playback_call(operation, mpv.seek, start_ms / 1000)
        if ENGINE_ADAPTER == "real" and not _wait_until(
            lambda: _playback_call(operation, _mpv_position_matches, mpv, start_ms), timeout_s=3.0,
        ):
            raise MpvUnavailableError("initial seek position not confirmed")


class _MediaLoadFailed(RuntimeError):
    pass


def _abort_play(operation, code, reason, mpv, *, clean_aux):
    global _session_show, _media_loading_generation
    with _session_lock, _lighting_lock:
        _require_playback_operation(operation)
        _session_show = None
        _media_loading_generation = None
        _close_mpv_observer()
        _set_media_state(operation, playback_state="stopped", show_id=None, position_ms=0, duration_ms=0)
    _reconcile_lighting()
    try:
        if clean_aux and _real_adapter is not None:
            _playback_call(operation, _stop_adapter_playback, _real_adapter)
    except (OSError, RuntimeError):
        _log.exception("could not stop engine after playback start failure")
    try:
        player = _mpv if _mpv is not None else mpv
        if player is not None:
            _playback_call(operation, _stop_program_media, player)
    except MpvUnavailableError:
        _log.exception("cannot stop media after playback start failure")
        return _operation_error(operation, "MPV_UNAVAILABLE", reason, state="error")
    return _operation_error(operation, code, reason)


def playback_play(show_id: str, start_ms: float | None) -> tuple[dict | None, str | None]:
    global _session_show
    play_failure_hint.set(None)
    with _session_lock:
        request = next(_playback_numbers)
    show = _find_show(show_id)
    if show is None:
        return None, "NOT_FOUND"
    if ENGINE_ADAPTER == "real":
        show = dict(show)
        content_error = _validate_playback_content(show)
        if content_error:
            _log.error("playback content not ready: %s", content_error)
            return None, "CONTENT_NOT_READY"
    if ENGINE_ADAPTER == "real" and not show.get("media_path") and _real_adapter is None:
        return None, "ENGINE_UNAVAILABLE"
    if start_ms is not None and (start_ms > show["duration_ms"]
                                 or "_show_clock" in show and start_ms == show["duration_ms"]):
        return None, "INVALID_ARGUMENT"
    if ENGINE_ADAPTER == "real" and _mpv is not None and show.get("media_path") and not show.get("_audio_only"):
        from .config import uses_wayland
        if uses_wayland() and not _detect_video_available():
            play_failure_hint.set("No configured display detected. Connect the display and enable it in GNOME.")
            return None, "MPV_UNAVAILABLE"

    with _session_lock, _lighting_lock:
        if request < _last_user_operation:
            return None, "PLAYBACK_SUPERSEDED"
        operation = _begin_playback_operation("play", replace_media=True, resume=True, number=request)
        _close_mpv_observer()
        _session_show = show
        _set_media_state(operation, phase="loading", playback_state="stopped", show_id=None,
                         position_ms=0, duration_ms=0)
    _reconcile_lighting(playing=True, start_ms=start_ms)
    mpv = None
    clean_aux = False
    auxiliary_error = None
    try:
        try:
            if _real_adapter is not None:
                auxiliary_error = _playback_call(operation, _stop_adapter_playback, _real_adapter)
            if show.get("media_path"):
                mpv = (_playback_call(operation, _ensure_mpv, audio_only=True)
                       if show.get("_audio_only") else _playback_call(operation, _ensure_mpv))
                _prepare_loaded_player(operation, mpv, show, start_ms)
            elif _mpv is not None:
                _playback_call(operation, _stop_program_media, _mpv)
            if mpv is not None and ENGINE_ADAPTER != "real":
                _playback_call(operation, mpv.resume)

            _set_media_state(operation, playback_state="paused", show_id=show_id,
                             position_ms=start_ms or 0, duration_ms=show["duration_ms"], scene_id=None)
            _wait_for_show(operation, start_ms or 0)
            if _real_adapter is not None:
                clean_aux = True
                _playback_call(operation, _real_adapter.on_playback_start, show, start_ms)
            if mpv is not None and ENGINE_ADAPTER == "real":
                _playback_call(operation, mpv.resume)
            with _session_lock, _lighting_lock:
                _require_playback_operation(operation)
                result = _set_media_state(operation, playback_state="playing")
            if _standalone():
                _reconcile_lighting()
            if auxiliary_error:
                result["auxiliary_error"] = auxiliary_error
            return result, None
        except (_MediaLoadFailed, MpvUnavailableError, OSError, RuntimeError) as exc:
            if isinstance(exc, _MediaLoadFailed):
                code = "MEDIA_NOT_READY"
            elif isinstance(exc, MpvUnavailableError):
                code = "MPV_UNAVAILABLE"
                reason = str(exc)
                if reason == "Waiting for a connected, configured display":
                    play_failure_hint.set("No configured display detected. Connect the display and enable it in GNOME.")
                elif "GNOME Wayland session" in reason:
                    play_failure_hint.set("The GNOME Wayland desktop session is not ready.")
                elif "fullscreen Wayland video output" in reason:
                    play_failure_hint.set("mpv started but the fullscreen video output is not ready.")
            else:
                code = "ENGINE_UNAVAILABLE"
            _log.warning("Could not start playback: %s", exc)
            return _abort_play(operation, code, exc, mpv, clean_aux=clean_aux)
    except _PlaybackSuperseded:
        return None, "PLAYBACK_SUPERSEDED"
    finally:
        _finish_playback_operation(operation)


def _advance_show(operation, state, position_ms=None):
    try:
        if position_ms is None:
            position_ms = _show_position_ms()
        result = _set_media_state(operation, playback_state=state, position_ms=position_ms)
        _reconcile_lighting()
        return result, None
    finally:
        _finish_playback_operation(operation)


def _update_recovery(operation, state, **changes):
    global _media_loading_generation
    # 新播放器有进程号时也可能尚未装入文件。撤销旧恢复，按最后一次控制重新定位。
    _media_loading_generation = None
    _close_mpv_observer()
    result = _set_media_state(operation, phase="recovering", playback_state=state, **changes)
    _finish_playback_operation(operation)
    _reconcile_lighting()
    return result, None


def _recovering_media():
    return bool(ENGINE_ADAPTER == "real" and (_session_show or {}).get("media_path") and (
        _media_output_phase == (_session_generation, "recovering")
        or _mpv is None or (_mpv_proc is not None and _mpv_proc.poll() is not None)
    ))


def playback_pause() -> tuple[dict | None, str | None]:
    with _session_lock, _lighting_lock:
        playing = _state["playback_state"] == "playing"
        pending_resume = _state["playback_state"] == "paused" and _will_resume_playback()
        if not (playing or pending_resume) or _media_is_stopping():
            return None, "PLAYBACK_NOT_READY"
        seeking = _media_is_seeking()
        operation = _begin_playback_operation("pause")
        if _standalone():
            return _advance_show(operation, "paused")
        if _recovering_media():
            return _update_recovery(operation, "paused")
    try:
        mpv = _playback_call(operation, _active_mpv)
        _playback_call(operation, mpv.pause)
        if seeking:
            _confirm_current_position(operation, mpv)
        result = _set_media_state(operation, playback_state="paused")
        _reconcile_lighting()
        return result, None
    except _PlaybackSuperseded:
        return None, "PLAYBACK_SUPERSEDED"
    except MpvUnavailableError:
        return None, "MPV_UNAVAILABLE"
    finally:
        _finish_playback_operation(operation)


def playback_resume() -> tuple[dict | None, str | None]:
    with _session_lock, _lighting_lock:
        if _state["playback_state"] not in ("playing", "paused") or _media_is_stopping():
            return None, "PLAYBACK_NOT_READY"
        was_paused = _state["playback_state"] == "paused"
        position = _state["position_ms"]
        seeking = _media_is_seeking()
        operation = _begin_playback_operation("resume", resume=True)
        if _standalone():
            return _advance_show(operation, "playing")
        if _recovering_media():
            return _update_recovery(operation, "playing")
    try:
        mpv = _playback_call(operation, _active_mpv)
        if seeking:
            position = _confirm_current_position(operation, mpv)
        if was_paused:
            _wait_for_show(operation, position)
        _playback_call(operation, mpv.resume)
        result = _set_media_state(operation, playback_state="playing")
        _reconcile_lighting()
        return result, None
    except _PlaybackSuperseded:
        return None, "PLAYBACK_SUPERSEDED"
    except MpvUnavailableError:
        return None, "MPV_UNAVAILABLE"
    except (OSError, RuntimeError) as exc:
        try:
            return _operation_error(operation, "ENGINE_UNAVAILABLE", exc, state="paused")
        except _PlaybackSuperseded:
            return None, "PLAYBACK_SUPERSEDED"
    finally:
        _finish_playback_operation(operation)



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
    global _session_show, _media_loading_generation
    with _session_lock, _lighting_lock:
        operation = _begin_playback_operation("stop", replace_media=True)
        _session_show = None
        _media_loading_generation = None
        _close_mpv_observer()
        _set_media_state(operation)
    try:
        engine_error = _reconcile_lighting()
        media_error = None
        try:
            if _mpv is not None:
                _playback_call(operation, _stop_program_media, _mpv)
            _set_media_state(operation, playback_state="stopped", show_id=None, position_ms=0, duration_ms=0)
        except MpvUnavailableError as exc:
            media_error = str(exc)

        auxiliary_error = None
        if _real_adapter is not None:
            try:
                auxiliary_error = _playback_call(operation, _stop_adapter_playback, _real_adapter)
            except (OSError, RuntimeError) as exc:
                _log.error("cannot stop playback auxiliary triggers: %s", exc)
                if engine_error is None:
                    engine_error = str(exc)
        if media_error is not None:
            return _operation_error(operation, "MPV_UNAVAILABLE", media_error, state="error")
        if engine_error is None:
            try:
                _sync_lighting(operation=operation, wait=True)
            except (OSError, RuntimeError) as exc:
                engine_error = str(exc)
        if engine_error is not None:
            return _operation_error(operation, "ENGINE_UNAVAILABLE", engine_error, state="error")
        with _session_lock:
            _require_playback_operation(operation)
            result = _playback_data()
        if auxiliary_error:
            result["auxiliary_error"] = auxiliary_error
        return result, None
    except _PlaybackSuperseded:
        return None, "PLAYBACK_SUPERSEDED"
    finally:
        _finish_playback_operation(operation)


def playback_seek(position_ms: float) -> tuple[dict | None, str | None]:
    with _session_lock, _lighting_lock:
        if _state["playback_state"] not in ("playing", "paused") or _media_is_stopping():
            return None, "SHOW_NOT_LOADED"
        playing = _state["playback_state"] == "playing" or _will_resume_playback()
        if _standalone() and position_ms >= _session_show["duration_ms"]:
            return None, "INVALID_ARGUMENT"
        operation = _begin_playback_operation("seek", resume=playing)
        if _recovering_media():
            return _update_recovery(operation, "playing" if playing else "paused", position_ms=position_ms)
        if _real_adapter is not None:
            _real_adapter.begin_seek(operation.generation)
        if _standalone():
            return _advance_show(operation, "playing" if playing else "paused", position_ms)
        _set_media_state(operation, phase="seeking")
    try:
        try:
            mpv = _playback_call(operation, _active_mpv)
            if _real_adapter is not None:
                if playing:
                    _playback_call(operation, mpv.pause)
                    _set_media_state(operation, phase="seeking", playback_state="paused")
                _reconcile_lighting(playing=playing)
                _playback_call(operation, _real_adapter.on_playback_seek_prepare)
            _playback_call(operation, mpv.seek, position_ms / 1000)
            if _real_adapter is not None and not _wait_until(
                lambda: _playback_call(operation, _mpv_position_matches, mpv, position_ms), timeout_s=3.0,
            ):
                _log.error("mpv did not confirm seek position %s ms", position_ms)
                return _operation_error(operation, "SEEK_NOT_READY", "mpv did not confirm the requested position",
                                        state="error")
            _set_media_state(operation, position_ms=position_ms)
            if _real_adapter is not None:
                if not _playback_call(operation, _real_adapter.resume_aux, _session_show):
                    return _operation_error(operation, "NO_ACTIVE_SHOW", "no active show after seek", state="paused")
                _wait_for_show(operation, position_ms)
                if playing:
                    _playback_call(operation, mpv.resume)
            result = _set_media_state(operation, playback_state="playing" if playing else "paused")
            _reconcile_lighting()
            return result, None
        except MpvUnavailableError as exc:
            _log.error("seek failed: %s", exc)
            return _operation_error(operation, "MPV_UNAVAILABLE", exc)
        except (OSError, RuntimeError) as exc:
            _log.error("seek engine restart failed: %s", exc)
            return _operation_error(operation, "ENGINE_UNAVAILABLE", exc, state="paused")
    except _PlaybackSuperseded:
        return None, "PLAYBACK_SUPERSEDED"
    finally:
        _finish_playback_operation(operation)


def playback_reset() -> tuple[dict | None, str | None]:
    """Restore the Show role after a manual override and resume the existing player."""
    with _session_lock, _lighting_lock:
        if _media_is_stopping():
            return None, "PLAYBACK_NOT_READY"
        if _state["playback_state"] not in ("playing", "paused"):
            if not _preferences or _preferences.data["intent"] != "manual":
                return None, "PLAYBACK_NOT_READY"
            _preferences.set_intent("follow", _preferences.token, targets={})
            if _reconcile_lighting():
                return None, "ENGINE_UNAVAILABLE"
            return _playback_data(), None
        operation = _begin_playback_operation("resume", resume=True)
        if _preferences and _preferences.data["intent"] != "off":
            _preferences.set_intent("follow", _preferences.token, targets={})
        if _standalone():
            return _advance_show(operation, "playing")
        paused = _state["playback_state"] == "paused"
        position = _state["position_ms"]
        seeking = _media_is_seeking()
    try:
        try:
            if _real_adapter is not None:
                if not _playback_call(operation, _real_adapter.resume_aux, _session_show):
                    return None, "NO_ACTIVE_SHOW"
            if seeking and _mpv is not None:
                position = _confirm_current_position(operation, _mpv)
            _wait_for_show(operation, position)
            if paused and _mpv is not None:
                _playback_call(operation, _mpv.resume)
            return _set_media_state(operation, playback_state="playing"), None
        except MpvUnavailableError:
            return None, "MPV_UNAVAILABLE"
        except (OSError, RuntimeError) as exc:
            return _operation_error(operation, "ENGINE_UNAVAILABLE", exc)
    except _PlaybackSuperseded:
        return None, "PLAYBACK_SUPERSEDED"
    finally:
        _finish_playback_operation(operation)



# Lights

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


# Effects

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


# Audio (V1.1)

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
            _preferences.apply_controls(**changes)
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


# Scenes (V1.1)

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


# WebSocket 状态快照（供 ws.py 推送）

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
        "position_ms": _show_position_ms(),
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


# 播放事件连接丢失时，空闲或 IPC 超时可能是暂态。已退出的子进程则无法自行恢复。
_WATCHDOG_INTERVAL_S = 1.0
_WATCHDOG_IDLE_STREAK = 3
_WATCHDOG_IPC_FAILURES = 5
_watchdog_thread: threading.Thread | None = None
_watchdog_stop = threading.Event()


def _end_playback_session(expected_generation, kind):
    global _session_show, _media_loading_generation
    with _session_lock, _lighting_lock:
        if expected_generation is not None and expected_generation != _session_generation:
            return None
        operation = _begin_playback_operation(kind, replace_media=True)
        _media_loading_generation = None
        _close_mpv_observer()
        _session_show = None
        _set_media_state(operation, playback_state="error" if kind == "error" else "stopped",
                         show_id=None, position_ms=0, duration_ms=0)
        return operation


def _finalize_natural_end(expected_generation: int | None = None, *, verified_eof=False) -> None:
    operation = _end_playback_session(expected_generation, "eof" if verified_eof else "end")
    if operation is None:
        return
    _reconcile_lighting()
    try:
        try:
            if _real_adapter is not None:
                _playback_call(operation, _stop_adapter_playback, _real_adapter)
        except (OSError, RuntimeError) as exc:
            _operation_error(operation, "ENGINE_UNAVAILABLE", exc, state="error")
            return

        def discard_exited_player():
            global _mpv, _mpv_proc
            if _mpv_proc is None or _mpv_proc.poll() is None:
                return
            _log.warning("mpv has already exited (code %s); clearing owned references", _mpv_proc.returncode)
            with _program_audio_lock:
                sock = _mpv._sock_path if _mpv is not None else None
                if sock:
                    _unlink_unserved_socket(sock)
                _mpv = _mpv_proc = None

        _playback_call(operation, discard_exited_player)
    except _PlaybackSuperseded:
        pass
    finally:
        _finish_playback_operation(operation)


def _finalize_playback_error(generation: int, code: str, message: str) -> None:
    operation = _end_playback_session(generation, "error")
    if operation is None:
        return
    _reconcile_lighting()
    try:
        _operation_error(operation, code, message)
        try:
            if _mpv_proc is not None and code in {
                "MPV_EXITED", "MPV_UNAVAILABLE", "MPV_VIDEO_WINDOW_INVALID", "MPV_DISPLAY_SESSION_CHANGED",
            }:
                from .config import MPV_SOCKET_PATH

                def discard_owned_player():
                    with _program_audio_lock:
                        _discard_mpv(MPV_SOCKET_PATH)

                _playback_call(operation, discard_owned_player)
            elif _mpv is not None:
                _playback_call(operation, _stop_program_media, _mpv)
        except MpvUnavailableError:
            _log.exception("could not reclaim mpv after playback failure")
        if _real_adapter is not None:
            try:
                _playback_call(operation, _stop_adapter_playback, _real_adapter)
            except (OSError, RuntimeError):
                _log.exception("could not stop engine after playback failure")
    except _PlaybackSuperseded:
        pass
    finally:
        _finish_playback_operation(operation)



def _recover_player(generation, previous):
    global _media_loading_generation
    from .config import MPV_SOCKET_PATH

    with _session_lock, _lighting_lock:
        if (generation != _session_generation or previous is not _playback_operation
                or (previous and previous.pending) or _watchdog_stop.is_set()):
            return
        show = _session_show
        if not show or not show.get("media_path") or _state["playback_state"] not in ("playing", "paused"):
            return
        position = _state["position_ms"]
        resume = _state["playback_state"] == "playing"
        operation = _begin_playback_operation("recover", replace_media=True, resume=resume)
        _close_mpv_observer()
        _set_media_state(operation, phase="recovering")
    _reconcile_lighting()

    def restart():
        with _program_audio_lock:
            _discard_mpv(MPV_SOCKET_PATH)
        return _ensure_mpv(audio_only=show.get("_audio_only", False))

    try:
        try:
            player = _playback_call(operation, restart)
            _prepare_loaded_player(operation, player, show, position)
            # 完成定位后，新的暂停可直接操作播放器，不再走装载中的恢复路径。
            _set_media_state(operation, phase="ready")
            if resume:
                _playback_call(operation, player.resume)
            _reconcile_lighting()
        except (MpvUnavailableError, _MediaLoadFailed, OSError) as exc:
            with _session_lock:
                _require_playback_operation(operation)
                _media_loading_generation = None
                _close_mpv_observer()
                _set_media_state(operation, phase="recovering")
            _log.warning("播放器恢复未完成，保留当前进度: %s", exc)
            _reconcile_lighting()
    except _PlaybackSuperseded:
        return
    finally:
        _finish_playback_operation(operation)


def _natural_end_watchdog() -> None:
    streak = 0
    ipc_streak = 0
    last_generation = None
    while not _watchdog_stop.wait(_WATCHDOG_INTERVAL_S):
        try:
            with _session_lock:
                generation = _session_generation
                mpv = _mpv
                proc = _mpv_proc
                adapter = _real_adapter
                observer = _mpv_observer
                previous = _playback_operation
                recovering = _media_output_phase == (generation, "recovering")
                standalone = _standalone()
                has_media = bool((_session_show or {}).get("media_path"))
                disconnected = observer is not None and observer.get("disconnected")
                state = _state["playback_state"]
                active = (state in {"playing", "paused"} and _media_loading_generation != generation
                          and not _media_is_stopping())
            if adapter is None and ENGINE_ADAPTER == "real" and not _watchdog_stop.is_set():
                _init_real_adapter()
                if _real_adapter is not None:
                    _reconcile_lighting()
            elif adapter is not None:
                try:
                    adapter.recover_sender()
                except (OSError, RuntimeError) as exc:
                    _log.warning("Lighting sender recovery failed: %s", exc)
            if generation != last_generation:
                streak = ipc_streak = 0
                last_generation = generation
            if not active:
                streak = 0
                ipc_streak = 0
                continue

            if standalone:
                if state == "playing" and _show_position_ms() >= _state["duration_ms"]:
                    _finalize_natural_end(generation, verified_eof=True)
                continue
            if recovering or (proc is not None and proc.poll() is not None):
                if has_media:
                    _recover_player(generation, previous)
                else:
                    _finalize_playback_error(generation, "MPV_EXITED", "mpv exited without a resumable program")
                continue

            if mpv is None:
                streak = 0
                continue

            # IPC 失败不等于播放器空闲。
            r = mpv._send(["get_property", "idle-active"])
            if r.get("error") != "success":
                ipc_streak += 1
                if ipc_streak >= _WATCHDOG_IPC_FAILURES:
                    _log.error(
                        "watchdog: mpv IPC unreachable %d times (%s); recovering",
                        ipc_streak, r.get("error"),
                    )
                    ipc_streak = 0
                    if has_media:
                        _recover_player(generation, previous)
                    else:
                        _finalize_playback_error(generation, "MPV_UNAVAILABLE", "mpv IPC is unreachable")
                streak = 0
                continue
            ipc_streak = 0

            if not bool(r.get("data", False)):
                if disconnected:
                    _reconnect_mpv_events(mpv, generation, observer)
                streak = 0
                continue
            streak += 1
            if streak < _WATCHDOG_IDLE_STREAK:
                continue
            streak = 0
            _log.info("watchdog: reclaiming idle mpv session")
            _finalize_natural_end(generation)
        except Exception:
            _log.exception("Playback watchdog observation failed")
            streak = 0
            ipc_streak = 0

def _start_natural_end_watchdog() -> None:
    global _watchdog_thread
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
    errors = []
    with _session_lock, _lighting_lock:
        operation = _begin_playback_operation("stop", replace_media=True)
        _session_show = None
    if _real_adapter is not None:
        try:
            _real_adapter.shutdown()
        except (RuntimeError, OSError) as exc:
            errors.append(str(exc))
        if ENGINE_ADAPTER == "real":
            _wled_management.request(_enabled_wled_devices(), None, reassert=True)
    with _media_command_lock:
        with _program_audio_lock:
            if _mpv_proc is not None:
                from .config import MPV_SOCKET_PATH
                try:
                    _discard_mpv(MPV_SOCKET_PATH)
                except MpvUnavailableError as exc:
                    errors.append(str(exc))
            else:
                _mpv = None
    _finish_playback_operation(operation)
    management_error = _wled_management.close()
    if management_error:
        _log.warning("WLED shutdown safety state unconfirmed: %s", management_error)
    if errors:
        raise RuntimeError("shutdown cleanup failed: " + "; ".join(errors))


def _ensure_mpv_at_startup() -> None:
    """在 real 模式下，服务启动时立即拉起 mpv 全屏黑窗口（遮住桌面）。"""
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


# 延迟重新 resolve —— 补开机时节点还没 ready 的时序缝隙

def _deferred_re_resolve() -> None:
    """Keep discovering address changes for the complete Host lifetime."""
    if ENGINE_ADAPTER != "real":
        return
    delay = 5
    while not _watchdog_stop.wait(delay):
        try:
            _refresh_wled_profile(reason="WLED discovery")
        except (OSError, RuntimeError, ValueError, ConfigError, YAMLError) as exc:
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
    _init_real_adapter()
    _media_observation.update(graphical_session=False, mpv_ipc=False)
    _state.update(video_available=False, audio_available=False)
    _wled_management.start()
    _start_natural_end_watchdog()
    _start_deferred_re_resolve()
