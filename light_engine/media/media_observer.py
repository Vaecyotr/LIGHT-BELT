"""Read-only mpv observations owned by one managed-process thread."""

from dataclasses import dataclass, replace
import json
from math import isfinite
import os
import socket
import struct
import sys
from threading import Event, Lock, Thread
import time

from .mpv_adapter import MpvIPCError, MpvState


@dataclass(frozen=True)
class MediaObservation:
    timeline: tuple = (None, None)
    connection_generation: int = 0
    state: MpvState | None = None
    received_at: float | None = None
    request_sent_at: float | None = None
    quality: str = "unavailable"
    reason: str | None = None
    video_stream_index: int | None = None


def _selected_video_stream(tracks, *, exclude_art=False):
    if not isinstance(tracks, list):
        return None
    for track in tracks:
        if (isinstance(track, dict) and track.get("type") == "video"
                and track.get("selected") is True and not track.get("external")
                and not (exclude_art and track.get("albumart"))):
            index = track.get("ff-index")
            return index if type(index) is int and index >= 0 else None
    return None


def _media_position(value):
    if type(value) not in (int, float) or not isfinite(value):
        return None
    # mpv 0.34 can expose a negative preroll clock on an already loaded,
    # paused audio track. Show time starts at the media origin.
    return max(0.0, float(value))


class MediaObserver:
    """Socket, parsing, initialization and reconnection never run in rendering."""

    def __init__(self, *, connect=None):
        self._connect = connect or self._open_owned_socket
        self._lock = Lock()
        self._wake = Event()
        self._stop = Event()
        self._command = None
        self._identity = None
        self._revision = 0
        self._observation = MediaObservation()
        self._socket = None
        self._thread = None
        self._generation = 0

    @staticmethod
    def _open_owned_socket(command):
        family = getattr(socket, "AF_UNIX", None)
        if family is None:
            raise MpvIPCError("mpv Unix IPC is unavailable")
        path = command["mpv_socket"]
        if not os.path.isabs(path):
            raise MpvIPCError("mpv IPC requires an absolute local socket path")
        peer = socket.socket(family, socket.SOCK_STREAM)
        try:
            peer.settimeout(0.5)
            peer.connect(path)
            if sys.platform.startswith("linux"):
                pid, uid, _ = struct.unpack("iII", peer.getsockopt(socket.SOL_SOCKET, socket.SO_PEERCRED, 12))
                if pid != command.get("media_pid") or uid != os.getuid():
                    raise MpvIPCError("mpv observation socket belongs to an unowned process")
                if type(command.get("media_entry_id")) is not int:
                    raise MpvIPCError("mpv observation requires a confirmed playlist entry")
            return peer
        except BaseException:
            peer.close()
            raise

    def configure(self, command):
        video = (command["role"] == "show" and not (command.get("show") or {}).get("_show_clock")) or (
            command["role"] == "auto" and command.get("auto_media", False)
        )
        wanted = video or command.get("target", {}).get("kind") == "file"
        identity = (command.get("mpv_socket"), command.get("media_pid"), command.get("media_entry_id"),
                    command.get("video_generation"), command.get("seek_generation"),
                    command.get("media_phase", "ready"), wanted, video)
        with self._lock:
            if identity == self._identity:
                return
            self._identity = identity
            self._command = dict(command) if wanted else None
            self._revision += 1
            self._observation = MediaObservation(
                timeline=(command.get("video_generation"), command.get("seek_generation")),
                connection_generation=self._generation,
                quality=command.get("media_phase", "unavailable"),
            )
            peer = self._socket
            if self._thread is None and wanted:
                self._thread = Thread(target=self._run, name="managed-media-observer", daemon=True)
                self._thread.start()
        if peer is not None:
            try:
                peer.shutdown(socket.SHUT_RDWR)
            except OSError:
                pass
        self._wake.set()

    def snapshot(self):
        with self._lock:
            return self._observation

    def close(self):
        self._stop.set()
        self._wake.set()
        with self._lock:
            peer, thread = self._socket, self._thread
        if peer is not None:
            try:
                peer.shutdown(socket.SHUT_RDWR)
            except OSError:
                pass
        if thread is not None:
            thread.join(timeout=1)
        return thread is None or not thread.is_alive()

    def _publish(self, revision, **fields):
        with self._lock:
            if revision == self._revision:
                self._observation = replace(self._observation, **fields)

    def _run(self):
        while not self._stop.is_set():
            self._wake.clear()
            with self._lock:
                command, revision = self._command, self._revision
            if command is None or command.get("media_phase", "ready") != "ready":
                self._wake.wait(0.1)
                continue
            peer = None
            try:
                peer = self._connect(command)
                with self._lock:
                    if revision != self._revision:
                        continue
                    self._socket = peer
                    self._generation += 1
                    generation = self._generation
                self._observe(peer, command, revision, generation)
            except (OSError, ValueError, MpvIPCError) as exc:
                self._publish(revision, state=None, quality="unavailable", reason=str(exc))
            finally:
                if peer is not None:
                    peer.close()
                with self._lock:
                    if self._socket is peer:
                        self._socket = None
            self._wake.wait(0.05)

    def _observe(self, peer, command, revision, generation):
        buffer = bytearray()
        number = 0
        properties = {}
        position = None
        position_at = None
        video_stream_index = None
        initialized = False
        expected = command.get("media_entry_id")

        def current():
            with self._lock:
                return not self._stop.is_set() and revision == self._revision

        def send(parts):
            nonlocal number
            number += 1
            peer.sendall(json.dumps({"command": parts, "request_id": number}).encode() + b"\n")
            return number

        def install(sent_at=None):
            if not initialized or position is None or properties.get("seeking"):
                return
            state = MpvState(position, properties.get("pause", False),
                             bool(properties.get("idle-active") or properties.get("eof-reached")), position_at)
            self._publish(revision, state=state, connection_generation=generation,
                          received_at=position_at, request_sent_at=sent_at,
                          quality="fresh", reason=None, video_stream_index=video_stream_index)

        def event(value):
            nonlocal position, position_at, video_stream_index
            name = value.get("name")
            if value.get("event") == "start-file":
                if initialized or (expected is not None and value.get("playlist_entry_id") != expected):
                    raise MpvIPCError("mpv media entry changed outside the observation fence")
                return
            if value.get("event") == "property-change":
                data = value.get("data")
                if name == "playback-time":
                    observed = _media_position(data)
                    if observed is not None:
                        position, position_at = observed, time.monotonic()
                elif name == "track-list":
                    video_stream_index = _selected_video_stream(data, exclude_art=command["role"] == "auto")
                elif name in ("pause", "idle-active", "eof-reached", "seeking") and type(data) is bool:
                    properties[name] = data
                    if name == "seeking" and data:
                        position = None
                        self._publish(revision, state=None, quality="seeking")
                install()
            elif value.get("event") == "end-file":
                if expected is None or value.get("playlist_entry_id") == expected:
                    if not initialized:
                        raise MpvIPCError("mpv media entry ended during observation setup")
                    properties["eof-reached"] = True
                    install()

        def line(deadline):
            while current():
                if time.monotonic() >= deadline:
                    raise TimeoutError("mpv observation request deadline expired")
                end = buffer.find(b"\n")
                if end >= 0:
                    value = bytes(buffer[:end])
                    del buffer[:end + 1]
                    result = json.loads(value)
                    if not isinstance(result, dict):
                        raise MpvIPCError("mpv message is not an object")
                    return result
                remaining = deadline-time.monotonic()
                if remaining <= 0:
                    raise TimeoutError("mpv observation request deadline expired")
                peer.settimeout(min(0.1, remaining))
                try:
                    data = peer.recv(8192)
                except socket.timeout:
                    continue
                if not data:
                    raise MpvIPCError("mpv observation connection closed")
                buffer.extend(data)
                if len(buffer) > 262144:
                    raise MpvIPCError("mpv observation message exceeds limit")
            raise MpvIPCError("media observation superseded")

        def request(name):
            sent_at = time.monotonic()
            request_id = send(["get_property", name])
            while current():
                value = line(sent_at+0.5)
                if value.get("request_id") == request_id:
                    if value.get("error") != "success":
                        raise MpvIPCError("mpv observation property unavailable: " + name)
                    return value.get("data"), sent_at
                event(value)
            raise MpvIPCError("media observation superseded")

        for index, name in enumerate(("playback-time", "pause", "idle-active", "eof-reached", "seeking"), 1):
            send(["observe_property", index, name])
        if command["role"] == "show" or command.get("auto_media"):
            send(["observe_property", 6, "track-list"])
        playlist, _ = request("playlist")
        if not isinstance(playlist, list) or any(not isinstance(entry, dict) for entry in playlist):
            raise MpvIPCError("invalid mpv playlist observation")
        if expected is not None and not any(
            entry.get("id") == expected and entry.get("playing") for entry in playlist or []
        ):
            raise MpvIPCError("mpv observation belongs to another playlist entry")
        for name in ("pause", "idle-active", "eof-reached", "seeking"):
            value, _ = request(name)
            if type(value) is not bool:
                raise MpvIPCError("invalid mpv observation flag: " + name)
            properties[name] = value
        value, sent_at = request("playback-time")
        position = _media_position(value)
        if position is None:
            raise MpvIPCError("invalid mpv observation position")
        position_at = time.monotonic()
        initialized = True
        install(sent_at)
        while current():
            # No-event periods include legitimate pause and a stalled clock.
            if position is None or time.monotonic() - position_at >= 0.2:
                value, sent_at = request("playback-time")
                observed = _media_position(value)
                if observed is not None:
                    position, position_at = observed, time.monotonic()
                # Heartbeat readback also recognizes EOF if a peer suppresses events.
                ended, _ = request("eof-reached")
                properties["eof-reached"] = bool(ended)
                install(sent_at)
            try:
                event(line(time.monotonic()+0.1))
            except TimeoutError:
                continue
