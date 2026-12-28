"""Exercise Auto from the APP playback route through the managed DDP sender."""

import json
import socket
import subprocess
import time
from pathlib import Path
from threading import Event, Thread
from types import SimpleNamespace
from unittest.mock import Mock

import numpy as np
import pytest
import yaml
from fastapi import FastAPI
from fastapi.testclient import TestClient

from host_services import engine_adapter as host, managed_adapter
from host_services.control_preferences import ControlPreferences
from host_services.routers.playback import router
from light_engine.config import Config


PROFILE = Path(__file__).resolve().parents[1] / "config/profiles/rk3588-host-service.yaml"
TRACKS = [{"type": "video", "selected": True, "id": 1, "ff-index": 0}]


def _write_movie(av, path, *, swap):
    colors = [(235, 0, 0), (0, 0, 235)]
    if swap:
        colors.reverse()
    pixels = np.empty((64, 96, 3), dtype=np.uint8)
    pixels[:, :48], pixels[:, 48:] = colors
    with av.open(str(path), "w") as container:
        stream = container.add_stream("ffv1", rate=10)
        stream.width, stream.height, stream.pix_fmt = 96, 64, "bgr0"
        for _ in range(20):
            video = av.VideoFrame.from_ndarray(pixels, format="rgb24")
            container.mux(stream.encode(video))
        container.mux(stream.encode())


def _serve_player_observations(listener, stopped):
    properties = {"playlist": [{"id": 1, "playing": True}], "pause": True,
                  "playback-time": 0.5, "idle-active": False, "eof-reached": False, "seeking": False}
    while not stopped.is_set():
        try:
            peer, _ = listener.accept()
        except TimeoutError:
            continue
        with peer, peer.makefile("rb") as requests:
            peer.settimeout(1.0)
            try:
                for line in requests:
                    query = json.loads(line)
                    command = query["command"]
                    if command == ["observe_property", 6, "track-list"]:
                        peer.sendall(json.dumps({"event": "property-change", "name": "track-list",
                                                 "data": TRACKS}).encode() + b"\n")
                    response = {"request_id": query["request_id"], "error": "success"}
                    if command[0] == "get_property":
                        response["data"] = properties[command[1]]
                    peer.sendall(json.dumps(response).encode() + b"\n")
            except OSError:
                pass


def _expect_edge(receiver, channel, adapter, count):
    deadline = time.monotonic() + 8
    last = None
    while time.monotonic() < deadline:
        try:
            packet = receiver.recv(65535)
        except TimeoutError:
            continue
        assert len(packet) == 10 + 3 * count and int.from_bytes(packet[8:10], "big") == 3 * count
        last = np.frombuffer(packet[10:], dtype=np.uint8).reshape(count, 3)
        competing = 2 - channel
        if np.all(last[:, channel] > last[:, competing].astype(int) + 30):
            return
    pytest.fail(f"Expected RGB channel {channel} to dominate edge. Last pixels={last}; {adapter.status=}")


def test_app_playback_without_show_reaches_real_managed_ddp(monkeypatch, tmp_path):
    import av
    shows = []
    for index in range(2):
        path = tmp_path / f"contrast-{index}.mkv"
        _write_movie(av, path, swap=bool(index))
        shows.append({"show_id": f"contrast-{index}", "duration_ms": 2000, "media_path": str(path)})
    app = FastAPI()
    app.include_router(router)
    with (socket.socket() as listener, socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as left,
          socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as right):
        listener.bind(("127.0.0.1", 0))
        listener.listen()
        listener.settimeout(0.1)
        config = Config(PROFILE).to_dict()
        layout = config["layout"]
        counts = {item["id"]: item["pixel_count"] for item in layout["strips"]}
        routes = {item["strip_id"]: item["node_id"] for item in layout["digital_outputs"]}
        hosts = {routes["strip_31"]: "127.0.0.1", routes["strip_41"]: "127.0.0.2"}
        left.bind((hosts[routes["strip_31"]], 0))
        port = left.getsockname()[1]
        right.bind((hosts[routes["strip_41"]], port))
        for receiver in (left, right):
            receiver.settimeout(0.1)
        config["outputs"]["ddp"]["port"] = port
        profile = tmp_path / "profile.yaml"
        profile.write_text(yaml.safe_dump(config), encoding="utf-8")
        adapter = managed_adapter.ManagedAdapter(str(profile), "loopback-test")

        # Inject only the socket connection inside the real managed subprocess.
        bootstrap = (
            "import runpy, socket, sys; "
            "from light_engine.media.media_observer import MediaObserver; "
            f"MediaObserver._open_owned_socket = staticmethod(lambda _: socket.create_connection({listener.getsockname()!r})); "
            "sys.argv[0] = 'light_engine.managed'; "
            "runpy.run_module('light_engine.managed', run_name='__main__')"
        )

        def spawn(argv, **kwargs):
            assert argv[1:3] == ["-m", "light_engine.managed"]
            return subprocess.Popen([argv[0], "-c", bootstrap, *argv[3:]], **kwargs)

        monkeypatch.setattr(managed_adapter, "subprocess", SimpleNamespace(
            Popen=spawn, PIPE=subprocess.PIPE, TimeoutExpired=subprocess.TimeoutExpired,
        ))
        loaded = Event()
        loaded.set()
        player = Mock(_sock_path="loopback-test")
        player._send.return_value = {"error": "success", "data": TRACKS}

        def file_loaded(*_):
            host._mpv_observer = {"loaded": loaded, "load_error": None, "entry_id": 1,
                                  "stop": Event(), "socket": Mock()}
            return host._mpv_observer

        devices = [
            {"device_id": f"node_{node_id}", "host": address, "device_type": host.WLED_DEVICE_TYPE,
             "last_output_ms": 0}
            for node_id, address in hosts.items()
        ]
        for attr, value in {
            "ENGINE_ADAPTER": "real",
            "MANAGED_PULSE_AUDIO": False,
            "_real_adapter": adapter,
            "_ensure_mpv": lambda: player,
            "_start_mpv_observer": file_loaded,
            "_state": dict(host._state, playback_state="stopped"),
            "_preferences": ControlPreferences(None),
            "_shows": shows,
            "_devices": devices,
            "_wled_management": Mock(),
            "_audio_system": None,
            "_mpv_observer": None,
            "_mpv_proc": None,
            "_session_show": None,
            "_playback_operation": None,
            "_session_generation": 0,
            "_media_output_phase": None,
            "_media_loading_generation": None,
            "_lighting_error": None,
        }.items():
            monkeypatch.setattr(host, attr, value)
        stopped = Event()
        observer = Thread(target=_serve_player_observations, args=(listener, stopped), daemon=True)
        observer.start()
        try:
            with TestClient(app) as client:
                generations = []
                for index, (left_channel, right_channel) in enumerate(((0, 2), (2, 0))):
                    response = client.post("/api/v1/playback/play", json={"show_id": f"contrast-{index}"})
                    assert response.status_code == 200, response.json()
                    _expect_edge(left, left_channel, adapter, counts["strip_31"])
                    _expect_edge(right, right_channel, adapter, counts["strip_41"])
                    # UDP delivery and the sender's status pipe are independent.
                    with adapter.changed:
                        assert adapter.changed.wait_for(
                            lambda: adapter.status.get("n") == adapter.number and (
                                adapter.status.get("role_phase") == "fault" or (
                                    adapter.status.get("role_phase") == "applied"
                                    and adapter.status.get("effective_role") == "auto"
                                )
                            ),
                            timeout=8,
                        ), adapter.status
                        status = adapter.status
                        assert status["role_phase"] == "applied", status
                        assert status["effective_role"] == "auto"
                        generation = status["runtime"]["video_generation"]
                        assert generation == adapter.command["video_generation"]
                        generations.append(generation)
                assert generations[1] > generations[0]
            assert player.play_file.call_count == 2
        finally:
            try:
                adapter.shutdown()
            finally:
                host._close_mpv_observer()
                stopped.set()
                observer.join(2)
        assert not observer.is_alive()
