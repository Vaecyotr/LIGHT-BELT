"""The render loop consumes media facts without performing media I/O."""

import json
import socket
from threading import Event, Thread
import time

import pytest

from light_engine.media.media_observer import MediaObserver


def wait_for(predicate, timeout=2):
    until = time.monotonic() + timeout
    while time.monotonic() < until:
        value = predicate()
        if value:
            return value
        time.sleep(0.005)
    raise AssertionError("observation did not arrive")


@pytest.fixture
def player():
    listener = socket.socket()
    listener.bind(("127.0.0.1", 0))
    listener.listen()
    listener.settimeout(0.05)
    stop = Event()
    peers = []
    model = {"playback-time": 1.0, "pause": True, "idle-active": False,
             "eof-reached": False, "seeking": False,
             "playlist": [{"id": 7, "playing": True}], "delay": 0.024,
             "track-list": []}

    def serve(peer):
        with peer, peer.makefile("rb") as source:
            tracks = None
            while True:
                try:
                    line = source.readline()
                except (ConnectionAbortedError, ConnectionResetError):
                    break
                if not line:
                    break
                request = json.loads(line)
                command = request["command"]
                if command[0] == "observe_property":
                    reply = {"error": "success", "request_id": request["request_id"]}
                else:
                    time.sleep(model["delay"])
                    reply = {"error": "success", "request_id": request["request_id"],
                             "data": model[command[1]]}
                try:
                    payload = json.dumps(reply).encode() + b"\n"
                    if command == ["observe_property", 6, "track-list"] or (
                        tracks is not None and tracks != model["track-list"]
                    ):
                        tracks = model["track-list"]
                        payload += json.dumps(dict(event="property-change", name="track-list",
                                                   data=tracks)).encode() + b"\n"
                    if command == ["get_property", "playlist"] and model.pop("replace_after_playlist", False):
                        model["playlist"] = [{"id": 8, "playing": True}]
                        model["playback-time"] = 99.0
                        payload += b'{"event":"start-file","playlist_entry_id":8}\n'
                    peer.sendall(payload)
                except OSError:
                    break

    def accept():
        while not stop.is_set():
            try:
                peer, _ = listener.accept()
            except TimeoutError:
                continue
            peers.append(peer)
            Thread(target=serve, args=(peer,), daemon=True).start()

    thread = Thread(target=accept)
    thread.start()
    def connect(_):
        return socket.create_connection(listener.getsockname(), timeout=0.5)
    model["connect"] = connect
    model["peers"] = peers
    try:
        yield model
    finally:
        stop.set()
        thread.join(1)
        listener.close()


def config(**overrides):
    return dict(role="show", mpv_socket="fixture", video_generation=1, seek_generation=0,
                media_phase="ready", media_entry_id=7, **overrides)


def test_auto_observes_movie_without_file_audio_and_ignores_cover_art(player):
    observer = MediaObserver(connect=player["connect"])
    command = dict(config(), role="auto", target={"kind": "phone_pcm"})
    try:
        observer.configure(dict(command, auto_media=False))
        assert not player["peers"]
        player["track-list"] = [{"type": "video", "selected": True, "ff-index": 3}]
        observer.configure(dict(command, auto_media=True))
        wait_for(lambda: observer.snapshot().video_stream_index == 3)
        player["track-list"] = [dict(player["track-list"][0], albumart=True)]
        wait_for(lambda: observer.snapshot().video_stream_index is None)
        assert observer.snapshot().state.paused
    finally:
        assert observer.close()


def test_delayed_initial_properties_produce_one_valid_snapshot_without_render_ticks(player):
    observer = MediaObserver(connect=player["connect"])
    try:
        observer.configure(config())
        value = wait_for(lambda: observer.snapshot().state)
        assert value.position == 1 and value.paused
        assert observer.snapshot().quality == "fresh"
        first = observer.snapshot().received_at
        wait_for(lambda: observer.snapshot().received_at > first)
        assert observer.snapshot().state.position == 1
    finally:
        assert observer.close()


def test_selected_ffmpeg_index_changes_at_fixed_playback_time(player):
    tracks = [
        {"type": "audio", "selected": True, "id": 1, "ff-index": 0},
        {"type": "video", "selected": True, "id": 2, "ff-index": 4},
    ]
    player["track-list"] = tracks
    observer = MediaObserver(connect=player["connect"])
    try:
        observer.configure(config())
        wait_for(lambda: observer.snapshot().video_stream_index == 4)
        assert observer.snapshot().state.position == 1
        player["track-list"] = tracks[:1] + [
            {"type": "video", "selected": True, "id": 1, "ff-index": 3},
        ]
        wait_for(lambda: observer.snapshot().video_stream_index == 3)
        player["track-list"] = tracks[:1]
        wait_for(lambda: observer.snapshot().video_stream_index is None)
        assert observer.snapshot().quality == "fresh"
        assert observer.snapshot().state.position == 1
    finally:
        assert observer.close()


def test_audio_preroll_clock_is_held_at_media_origin(player):
    player["playback-time"] = -0.034
    observer = MediaObserver(connect=player["connect"])
    try:
        observer.configure(config())
        initial = wait_for(lambda: observer.snapshot().state)
        assert initial.paused and initial.position == 0
        player["playback-time"] = 0.2
        wait_for(lambda: observer.snapshot().state and observer.snapshot().state.position == 0.2)
    finally:
        assert observer.close()


def test_seek_fence_rejects_old_entry_and_reconnects_for_current_identity(player):
    observer = MediaObserver(connect=player["connect"])
    try:
        observer.configure(config())
        wait_for(lambda: observer.snapshot().state)
        observer.configure(dict(config(), media_phase="seeking", seek_generation=1))
        assert observer.snapshot().state is None
        observer.configure(dict(config(), seek_generation=1, media_entry_id=8))
        time.sleep(0.3)
        assert observer.snapshot().state is None
        player["playlist"] = [{"id": 8, "playing": True}]
        player["playback-time"] = 12.0
        wait_for(lambda: observer.snapshot().state and observer.snapshot().state.position == 12)
        assert observer.snapshot().timeline == (1, 1)
    finally:
        assert observer.close()


def test_disconnect_recovery_and_eof_do_not_require_new_control(player):
    observer = MediaObserver(connect=player["connect"])
    try:
        observer.configure(config())
        wait_for(lambda: observer.snapshot().state)
        generation = observer.snapshot().connection_generation
        player["peers"][-1].shutdown(socket.SHUT_RDWR)
        player["playback-time"] = 2.5
        wait_for(lambda: observer.snapshot().connection_generation > generation and observer.snapshot().state)
        assert observer.snapshot().state.position == 2.5
        player["eof-reached"] = True
        wait_for(lambda: observer.snapshot().state and observer.snapshot().state.ended)
    finally:
        assert observer.close()


def test_superseded_connection_cannot_republish_old_position(player):
    observer = MediaObserver(connect=player["connect"])
    try:
        observer.configure(config())
        wait_for(lambda: observer.snapshot().state)
        old_revision = observer._revision
        observer.configure(dict(config(), seek_generation=1, media_phase="seeking"))
        observer._publish(old_revision, state=object(), quality="fresh")
        assert observer.snapshot().state is None
        assert observer.snapshot().timeline == (1, 1)
    finally:
        assert observer.close()


def test_new_file_during_handshake_cannot_supply_position_for_previous_entry(player):
    player["replace_after_playlist"] = True
    observer = MediaObserver(connect=player["connect"])
    try:
        observer.configure(config())
        wait_for(lambda: observer.snapshot().state is not None or observer.snapshot().reason)
        assert observer.snapshot().state is None
        assert "entry" in observer.snapshot().reason
    finally:
        assert observer.close()


def test_unowned_linux_peer_is_rejected(monkeypatch):
    import struct
    from light_engine.media import media_observer as module

    class Peer:
        closed = False
        def settimeout(self, value): pass
        def connect(self, value): pass
        def getsockopt(self, *args): return struct.pack("iII", 55, 7, 7)
        def close(self): self.closed = True

    peer = Peer()
    monkeypatch.setattr(module.sys, "platform", "linux")
    monkeypatch.setattr(module.socket, "AF_UNIX", 1, raising=False)
    monkeypatch.setattr(module.socket, "SO_PEERCRED", 17, raising=False)
    monkeypatch.setattr(module.socket, "socket", lambda *args: peer)
    monkeypatch.setattr(module.os, "getuid", lambda: 7, raising=False)
    monkeypatch.setattr(module.os.path, "isabs", lambda _: True)
    with pytest.raises(module.MpvIPCError, match="unowned"):
        MediaObserver._open_owned_socket({"mpv_socket": "/tmp/mpv", "media_pid": 99})
    assert peer.closed
