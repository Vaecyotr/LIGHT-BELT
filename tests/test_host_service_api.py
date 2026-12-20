import os

import pytest
from unittest.mock import MagicMock
from fastapi.testclient import TestClient

from host_services.main import app
from host_services import engine_adapter


@pytest.fixture(autouse=True)
def reset_engine_state(monkeypatch):
    """Reset shared module-level state before each test."""
    monkeypatch.setattr(engine_adapter, "_shows", [
        {
            "show_id": "test-show",
            "name": "Test Show",
            "duration_ms": 60000,
            "description": "Smoke-test fixture show",
            "media_path": "/dev/null",
        }
    ])
    monkeypatch.setattr(engine_adapter, "_scenes", {})
    monkeypatch.setattr(engine_adapter, "_save_scenes", lambda _scenes: None)
    monkeypatch.setitem(engine_adapter._state, "playback_state", "idle")
    monkeypatch.setitem(engine_adapter._state, "show_id", None)
    monkeypatch.setitem(engine_adapter._state, "position_ms", 0)
    monkeypatch.setitem(engine_adapter._state, "duration_ms", 0)
    monkeypatch.setitem(engine_adapter._state, "scene_id", None)
    monkeypatch.setitem(engine_adapter._state, "volume", 0.5)
    monkeypatch.setitem(engine_adapter._state, "muted", False)
    monkeypatch.setitem(engine_adapter._state, "brightness", 1.0)
    monkeypatch.setitem(engine_adapter._state, "brightness_scale", 0.5)


@pytest.fixture()
def client():
    with TestClient(app) as c:
        yield c


def test_status(client):
    r = client.get("/api/v1/status")
    assert r.status_code == 200
    d = r.json()
    assert d["ok"] is True
    assert d["data"]["service"] == "light-belt-host"
    assert "api_version" in d["data"]


def test_state(client):
    r = client.get("/api/v1/state")
    assert r.status_code == 200
    d = r.json()["data"]
    assert "playback_state" in d
    assert "devices" in d


def test_shows_listed(client):
    r = client.get("/api/v1/shows")
    assert r.status_code == 200
    shows = r.json()["data"]["shows"]
    assert len(shows) == 1
    assert shows[0]["show_id"] == "test-show"


def test_shows_no_media_path(client):
    r = client.get("/api/v1/shows")
    shows = r.json()["data"]["shows"]
    for s in shows:
        assert "media_path" not in s


def test_capabilities(client):
    r = client.get("/api/v1/capabilities")
    assert r.status_code == 200
    d = r.json()["data"]
    assert "targets" in d
    assert "effects" in d
    assert "websocket" in d
    assert "supports" in d


def test_playback_play_unknown_show(client):
    r = client.post(
        "/api/v1/playback/play",
        json={"show_id": "no-such-show"},
    )
    assert r.status_code == 404


def test_lights_set_brightness(client):
    r = client.post(
        "/api/v1/lights/set",
        json={"target_id": "all", "brightness": 0.5},
    )
    assert r.status_code == 200
    assert r.json()["data"]["brightness"] == 0.5


def test_lights_set_unknown_target(client):
    r = client.post(
        "/api/v1/lights/set",
        json={"target_id": "nonexistent", "brightness": 0.5},
    )
    assert r.status_code == 404


def test_lights_set_missing_params(client):
    r = client.post(
        "/api/v1/lights/set",
        json={"target_id": "all"},
    )
    assert r.status_code == 400


def test_audio_get(client):
    r = client.get("/api/v1/audio")
    assert r.status_code == 200
    d = r.json()["data"]
    assert "volume" in d
    assert "muted" in d


def test_audio_set_volume(client):
    r = client.post(
        "/api/v1/audio/set",
        json={"volume": 0.8},
    )
    assert r.status_code == 200
    assert r.json()["data"]["volume"] == pytest.approx(0.8)


def test_audio_set_muted(client):
    r = client.post(
        "/api/v1/audio/set",
        json={"muted": True},
    )
    assert r.status_code == 200
    assert r.json()["data"]["muted"] is True


def test_scenes_save_apply_delete(client):
    # save
    r = client.post(
        "/api/v1/scenes/save",
        json={
            "name": "Smoke Scene",
            "entries": [{"target_id": "all", "brightness": 0.7}],
        },
    )
    assert r.status_code == 200
    scene_id = r.json()["data"]["scene_id"]
    assert scene_id

    # list
    r = client.get("/api/v1/scenes")
    assert r.status_code == 200
    ids = [s["scene_id"] for s in r.json()["data"]["scenes"]]
    assert scene_id in ids

    # apply
    r = client.post(
        "/api/v1/scenes/apply",
        json={"scene_id": scene_id},
    )
    assert r.status_code == 200
    assert r.json()["data"]["accepted"] is True

    # delete
    r = client.post(
        "/api/v1/scenes/delete",
        json={"scene_id": scene_id},
    )
    assert r.status_code == 200
    assert r.json()["data"]["deleted"] is True


def test_scene_apply_not_found(client):
    r = client.post(
        "/api/v1/scenes/apply",
        json={"scene_id": "no-such-scene"},
    )
    assert r.status_code == 404


def test_scene_delete_not_found(client):
    r = client.post(
        "/api/v1/scenes/delete",
        json={"scene_id": "no-such-scene"},
    )
    assert r.status_code == 404


def test_audio_set_no_mpv_still_succeeds(client, monkeypatch):
    monkeypatch.setattr(engine_adapter, "_mpv", None)

    r = client.post(
        "/api/v1/audio/set",
        json={"volume": 0.3},
    )
    assert r.status_code == 200
    assert r.json()["data"]["volume"] == pytest.approx(0.3)


def test_playback_play_start_beyond_duration(client):
    r = client.post(
        "/api/v1/playback/play",
        json={"show_id": "test-show", "start_position_ms": 999999},
    )
    assert r.status_code == 400
    assert r.json()["error"]["code"] == "INVALID_ARGUMENT"


def test_lights_set_non_all_does_not_change_master_state(client):
    # record the master brightness before
    r = client.get("/api/v1/state")
    before = r.json()["data"]["brightness"]

    # set brightness on a specific (non-all) target
    r = client.post(
        "/api/v1/lights/set",
        json={"target_id": "strip_11", "brightness": 0.1},
    )
    assert r.status_code == 200

    # master brightness in /state must be unchanged
    r = client.get("/api/v1/state")
    assert r.json()["data"]["brightness"] == before


def test_lights_set_all_updates_master_state(client):
    r = client.post(
        "/api/v1/lights/set",
        json={"target_id": "all", "brightness": 0.42},
    )
    assert r.status_code == 200

    r = client.get("/api/v1/state")
    assert r.json()["data"]["brightness"] == pytest.approx(0.42)


def test_scene_apply_non_all_entry_does_not_change_master_state(client):
    # save scene with a non-"all" entry
    r = client.post(
        "/api/v1/scenes/save",
        json={
            "name": "Zone scene",
            "entries": [{"target_id": "strip_11", "brightness": 0.05}],
        },
    )
    scene_id = r.json()["data"]["scene_id"]

    before = client.get("/api/v1/state").json()["data"]["brightness"]

    client.post("/api/v1/scenes/apply", json={"scene_id": scene_id})

    after = client.get("/api/v1/state").json()["data"]["brightness"]
    assert after == before


def test_scene_apply_all_entry_updates_master_state(client):
    r = client.post(
        "/api/v1/scenes/save",
        json={
            "name": "Master scene",
            "entries": [{"target_id": "all", "brightness": 0.33}],
        },
    )
    scene_id = r.json()["data"]["scene_id"]

    client.post("/api/v1/scenes/apply", json={"scene_id": scene_id})

    after = client.get("/api/v1/state").json()["data"]["brightness"]
    assert after == pytest.approx(0.33)


def test_lights_set_color_only(client):
    """lights/set with only color (no brightness/CT) must return 200."""
    r = client.post(
        "/api/v1/lights/set",
        json={"target_id": "all", "color": {"r": 255, "g": 0, "b": 128}},
    )
    assert r.status_code == 200
    data = r.json()["data"]
    assert data["color"] == {"r": 255, "g": 0, "b": 128}


def test_effects_set_with_color(client):
    r = client.post(
        "/api/v1/effects/set",
        json={
            "target_id": "all",
            "effect_type": "static",
            "params": {"color": {"r": 255, "g": 128, "b": 0}},
        },
    )
    assert r.status_code == 200
    data = r.json()["data"]
    assert data["effect_type"] == "static"
    assert data["params"]["color"] == {"r": 255, "g": 128, "b": 0}


def test_lights_set_with_color(client):
    r = client.post(
        "/api/v1/lights/set",
        json={
            "target_id": "all",
            "brightness": 0.8,
            "color": {"r": 100, "g": 200, "b": 50},
        },
    )
    assert r.status_code == 200
    data = r.json()["data"]
    assert data["brightness"] == pytest.approx(0.8)
    assert data["color"] == {"r": 100, "g": 200, "b": 50}


def test_v1_play_start_and_stop_clear_scene_and_reset_brightness(client, monkeypatch):
    monkeypatch.setitem(engine_adapter._state, "scene_id", "previous")
    engine_adapter._preferences.save(brightness=0.1)
    monkeypatch.setattr(engine_adapter, "_shows", [{
        "show_id": "no-media-show",
        "name": "No Media Show",
        "duration_ms": 30000,
        "description": None,
        "media_path": None,
    }])
    r = client.post(
        "/api/v1/playback/play",
        json={"show_id": "no-media-show"},
    )
    assert r.status_code == 200
    assert r.json()["data"]["playback_state"] == "playing"
    state = client.get("/api/v1/state").json()["data"]
    assert state["scene_id"] is None
    assert state["brightness_scale"] == pytest.approx(0.5)
    stopped = client.post("/api/v1/playback/stop")
    assert stopped.status_code == 200
    assert stopped.json()["data"]["playback_state"] == "stopped"


def test_global_exception_handler_returns_structured_error(monkeypatch):
    """Problem 2: unhandled exceptions must return ok=false JSON (not bare 500)."""
    def _boom(*_a, **_kw):
        raise RuntimeError("simulated crash")
    monkeypatch.setattr(engine_adapter, "get_state", _boom)

    # raise_server_exceptions=False lets the FastAPI exception handler respond
    # instead of propagating the exception to the test process.
    with TestClient(app, raise_server_exceptions=False) as c:
        r = c.get("/api/v1/state")

    assert r.status_code == 500
    body = r.json()
    assert body["ok"] is False
    assert body["error"]["code"] == "INTERNAL_ERROR"
    assert "RuntimeError" in body["error"]["message"]
    assert "request_id" in body


def test_playback_play_mpv_unavailable_returns_503(client, monkeypatch):
    """Problem 3: MpvUnavailableError must surface as 503 MPV_UNAVAILABLE."""
    from host_services.engine_adapter import MpvUnavailableError

    def _raise(*_a, **_kw):
        raise MpvUnavailableError("mpv not found")
    monkeypatch.setattr(engine_adapter, "_ensure_mpv", _raise)

    r = client.post(
        "/api/v1/playback/play",
        json={"show_id": "test-show"},
    )

    assert r.status_code == 503
    body = r.json()
    assert body["ok"] is False
    assert body["error"]["code"] == "MPV_UNAVAILABLE"


def test_validation_error_missing_field_returns_envelope(client):
    """Missing required field must return ok=false INVALID_ARGUMENT at 400, not 422."""
    r = client.post("/api/v1/playback/play", json={})
    assert r.status_code == 400
    body = r.json()
    assert body["ok"] is False
    assert body["error"]["code"] == "INVALID_ARGUMENT"
    assert "validation_errors" in body["error"].get("details", {})


def test_validation_error_wrong_type_returns_envelope(client):
    """Wrong field type (brightness='abc') must return INVALID_ARGUMENT envelope at 400."""
    r = client.post(
        "/api/v1/lights/set",
        json={"target_id": "all", "brightness": "abc"},
    )
    assert r.status_code == 400
    body = r.json()
    assert body["ok"] is False
    assert body["error"]["code"] == "INVALID_ARGUMENT"


def test_validation_error_no_content_type_returns_envelope(client):
    """POST with body but no Content-Type must return INVALID_ARGUMENT envelope at 400."""
    r = client.post(
        "/api/v1/lights/set",
        content=b'{"target_id": "all", "brightness": 0.5}',
        headers={"Content-Type": "text/plain"},
    )
    assert r.status_code == 400
    body = r.json()
    assert body["ok"] is False
    assert body["error"]["code"] == "INVALID_ARGUMENT"


def test_ws_ticket_url_uses_request_host(client):
    """ws_url must use the Host header from the request, not hardcoded 0.0.0.0."""
    r = client.post(
        "/api/v1/session/ws-ticket",
        json={"subscribe": ["heartbeat"]},
        headers={"host": "cabin.local:8443"},
    )
    assert r.status_code == 200
    ws_url = r.json()["data"]["ws_url"]
    assert "cabin.local" in ws_url
    assert "0.0.0.0" not in ws_url


def test_devices_last_output_ms_zero_on_start(client, monkeypatch):
    """Before any command, last_output_ms and last_seen_ms must be 0."""
    fake_device = {
        "device_id": "node_1", "device_type": "wled_board",
        "status": "online",
        "last_output_ms": 0, "last_seen_ms": 0,
        "connection_confirmed": True, "error_code": None,
    }
    monkeypatch.setattr(engine_adapter, "_devices", [fake_device])

    r = client.get("/api/v1/state")
    assert r.status_code == 200
    devices = r.json()["data"]["devices"]
    assert len(devices) == 1
    assert devices[0]["last_output_ms"] == 0
    assert devices[0]["last_seen_ms"] == 0


def test_devices_last_output_ms_requires_node_submission(client, monkeypatch):
    """A saved light command does not prove local DDP submission."""
    fake_device = {
        "device_id": "node_1", "device_type": "wled_board",
        "status": "online",
        "last_output_ms": 0, "last_seen_ms": 0,
        "connection_confirmed": True, "error_code": None,
    }
    monkeypatch.setattr(engine_adapter, "_devices", [fake_device])

    client.post(
        "/api/v1/lights/set",
        json={"target_id": "all", "brightness": 0.5},
    )

    r = client.get("/api/v1/state")
    assert r.json()["data"]["devices"][0]["last_output_ms"] == 0

    fake_device["host"] = "192.0.2.1"
    engine_adapter._record_ddp_submissions({
        "submitted_ms": 99,
        "node_submissions": {"1": {"host": fake_device["host"], "submitted": True}},
    })
    r = client.get("/api/v1/state")
    assert r.json()["data"]["devices"][0]["last_output_ms"] == 99


def test_cors_header_present(client):
    """Requests with Origin header must get Access-Control-Allow-Origin in response."""
    r = client.get("/api/v1/status", headers={"Origin": "http://cabin.local"})
    assert r.status_code == 200
    assert "access-control-allow-origin" in {k.lower() for k in r.headers}


def test_detect_video_available_requires_a_live_wayland_session(monkeypatch, tmp_path):
    monkeypatch.setenv("MPV_GPU_CONTEXT", "wayland")
    monkeypatch.setenv("XDG_RUNTIME_DIR", str(tmp_path))
    monkeypatch.setattr(engine_adapter, "VIDEO_DETECT_ENABLED", True)
    monkeypatch.setattr(engine_adapter, "_media_observation", {})
    monkeypatch.setattr(engine_adapter, "_display_session_id", None)
    assert not engine_adapter._detect_video_available()
    assert engine_adapter._media_observation["graphical_session"] is False


def test_playback_resume_from_idle_returns_not_ready(client, monkeypatch):
    """When playback_state is 'idle', resume must still return PLAYBACK_NOT_READY."""
    monkeypatch.setitem(engine_adapter._state, "playback_state", "idle")
    r = client.post("/api/v1/playback/resume")
    assert r.status_code == 409
    assert r.json()["error"]["code"] == "PLAYBACK_NOT_READY"


def test_playback_reset_returns_playback_data(client, monkeypatch):
    """Calling reset while playing must return 200 with playback data."""
    monkeypatch.setitem(engine_adapter._state, "playback_state", "playing")
    monkeypatch.setitem(engine_adapter._state, "show_id", "test-show")
    monkeypatch.setitem(engine_adapter._state, "duration_ms", 60000)

    r = client.post("/api/v1/playback/reset")
    assert r.status_code == 200
    data = r.json()["data"]
    assert data["playback_state"] == "playing"
    assert data["show_id"] == "test-show"


def test_playback_reset_when_idle_returns_409(client):
    """Calling reset while idle must return 409 PLAYBACK_NOT_READY."""
    r = client.post("/api/v1/playback/reset")
    assert r.status_code == 409
    assert r.json()["error"]["code"] == "PLAYBACK_NOT_READY"


def test_playback_reset_when_stopped_returns_409(client, monkeypatch):
    """Calling reset while stopped must return 409 PLAYBACK_NOT_READY."""
    monkeypatch.setitem(engine_adapter._state, "playback_state", "stopped")

    r = client.post("/api/v1/playback/reset")
    assert r.status_code == 409
    assert r.json()["error"]["code"] == "PLAYBACK_NOT_READY"


def test_playback_reset_clears_manual_state(client, monkeypatch):
    assert client.post("/api/v1/lights/set", json={"target_id": "strip_11", "brightness": 0.6}).status_code == 200
    monkeypatch.setitem(engine_adapter._state, "playback_state", "playing")

    assert client.post("/api/v1/playback/reset").status_code == 200
    assert engine_adapter._preferences.data["targets"] == {}


def test_brightness_get_default(client):
    """GET /brightness returns brightness_scale=0.5 (the default)."""
    r = client.get("/api/v1/brightness")
    assert r.status_code == 200
    assert r.json()["data"]["brightness_scale"] == pytest.approx(0.5)


def test_brightness_set(client):
    """POST /brightness/set persists brightness_scale."""
    r = client.post(
        "/api/v1/brightness/set",
        json={"brightness_scale": 0.8},
    )
    assert r.status_code == 200
    assert r.json()["data"]["brightness_scale"] == pytest.approx(0.8)
    assert r.json()["data"]["accepted"] is True

    # Verify the value is stored
    r2 = client.get("/api/v1/brightness")
    assert r2.json()["data"]["brightness_scale"] == pytest.approx(0.8)


def test_brightness_set_out_of_range(client):
    """POST /brightness/set with scale > 1.0 returns 400 INVALID_ARGUMENT."""
    r = client.post(
        "/api/v1/brightness/set",
        json={"brightness_scale": 1.5},
    )
    assert r.status_code == 400
    assert r.json()["error"]["code"] == "INVALID_ARGUMENT"


def test_brightness_scale_in_state(client):
    """GET /state must include brightness_scale."""
    r = client.get("/api/v1/state")
    assert r.status_code == 200
    assert "brightness_scale" in r.json()["data"]


def test_playback_state_idle(client):
    """GET /playback/state returns well-formed dict when idle."""
    r = client.get("/api/v1/playback/state")
    assert r.status_code == 200
    d = r.json()["data"]
    assert d["playback_state"] == "idle"
    assert d["show"] is None
    assert "position_ms" in d
    assert "duration_ms" in d
    assert "brightness_scale" in d
    assert "audio" in d
    assert "volume" in d["audio"]
    assert "muted" in d["audio"]


def test_playback_state_when_playing(client, monkeypatch):
    """GET /playback/state includes filtered show info when a show is playing."""
    monkeypatch.setitem(engine_adapter._state, "playback_state", "playing")
    monkeypatch.setitem(engine_adapter._state, "show_id", "test-show")
    monkeypatch.setitem(engine_adapter._state, "duration_ms", 60000)

    r = client.get("/api/v1/playback/state")
    assert r.status_code == 200
    d = r.json()["data"]
    assert d["playback_state"] == "playing"
    assert d["show"] is not None
    assert d["show"]["show_id"] == "test-show"
    assert "media_path" not in d["show"]
    assert d["duration_ms"] == 60000
    assert "brightness_scale" in d


@pytest.mark.parametrize("enabled", [True, False])
def test_brightness_set_sends_http_only_to_enabled_wled(client, monkeypatch, tmp_path, enabled):
    import io
    import json
    from types import SimpleNamespace
    from host_services import wled_brightness
    from host_services.control_preferences import ControlPreferences

    monkeypatch.setattr(engine_adapter, "ENGINE_ADAPTER", "real")
    adapter = SimpleNamespace(
        sender=object(), seek_generation=0, configure=lambda _spec, **_options: None,
        shutdown=lambda: None,
    )
    monkeypatch.setattr(engine_adapter, "_real_adapter", adapter)
    preferences = ControlPreferences(tmp_path)
    preferences.set_intent("music", preferences.token)
    monkeypatch.setattr(engine_adapter, "_preferences", preferences)
    management = wled_brightness.WledManagement(timeout=1)
    monkeypatch.setattr(engine_adapter, "_wled_management", management)
    monkeypatch.setattr(engine_adapter, "_devices", [{
        "device_id": "node_1", "host": "192.0.2.1", "enabled": enabled, "device_type": "wled_board",
    }])
    posts = []

    def fetch(request, **kwargs):
        if not isinstance(request, str):
            posts.append((request.full_url, json.loads(request.data)))
        return io.BytesIO(b'{"on":true,"bri":153}')

    monkeypatch.setattr(wled_brightness.urllib.request, "urlopen", fetch)
    management.start()
    try:
        response = client.post("/api/v1/brightness/set", json={"brightness_scale": 0.6})
    finally:
        management.close()
    assert response.status_code == 200
    assert response.json()["data"]["brightness_scale"] == pytest.approx(0.6)
    assert posts == (
        [("http://192.0.2.1/json/state", {"on": True, "bri": 153, "v": False})]
        if enabled else []
    )
    monkeypatch.setattr(engine_adapter, "_real_adapter", None)


@pytest.mark.parametrize("stored_preferences", [False, True])
def test_brightness_scale_in_runtime_snapshot(monkeypatch, tmp_path, stored_preferences):
    """get_runtime_state_snapshot must include brightness_scale."""
    from host_services.control_preferences import ControlPreferences

    preferences = ControlPreferences(tmp_path) if stored_preferences else None
    if preferences:
        preferences.save(brightness=0.7)
    monkeypatch.setattr(engine_adapter, "_preferences", preferences)
    monkeypatch.setitem(engine_adapter._state, "brightness_scale", 0.5 if preferences else 0.7)
    snap = engine_adapter.get_runtime_state_snapshot()
    assert snap["brightness_scale"] == pytest.approx(0.7)


def test_mpv_ipc_timeout_closes_the_connection():
    import socket

    with socket.socket() as listener:
        listener.bind(("127.0.0.1", 0))
        listener.listen()
        listener.settimeout(2)
        client = engine_adapter.MpvClient(listener.getsockname(), socket_factory=socket.socket)
        client._SEND_TIMEOUT_S = 0.2
        assert client._send(["get_property", "time-pos"]) == {"error": "timeout"}
        with listener.accept()[0] as peer:
            peer.settimeout(2)
            request = peer.recv(1024)
            assert b"time-pos" in request
            assert peer.recv(1) == b""


def test_mpv_ipc_refused_connection_reports_failure():
    import socket

    with socket.socket() as bound:
        bound.bind(("127.0.0.1", 0))
        client = engine_adapter.MpvClient(bound.getsockname(), socket_factory=socket.socket)
        with pytest.raises(engine_adapter.MpvUnavailableError, match="stop"):
            client.stop()


@pytest.fixture
def player_process(monkeypatch, tmp_path):
    import subprocess
    import sys
    import threading

    from host_services import config

    endpoint = tmp_path / "mpv.sock"
    endpoint.write_text("keep", encoding="utf-8")
    monkeypatch.setattr(config, "MPV_SOCKET_PATH", str(endpoint))
    host = engine_adapter
    with subprocess.Popen([sys.executable, "-c", "import sys; sys.stdin.read()"],
                          stdin=subprocess.PIPE) as process:
        monkeypatch.setattr(host, "_mpv_proc", process)
        monkeypatch.setattr(host, "_mpv", host.MpvClient(str(endpoint)))
        monkeypatch.setattr(host, "_real_adapter", None)
        monkeypatch.setattr(host, "_mpv_observer", None)
        monkeypatch.setattr(host, "_media_loading_generation", None)
        monkeypatch.setattr(host, "_watchdog_stop", threading.Event())
        monkeypatch.setattr(host, "_state", dict(host._state, playback_state="playing",
                                                duration_ms=60000, show_id="test-show"))
        for field in ("_playback_operation", "_session_generation", "_session_show",
                      "_media_output_phase", "_audio_pending"):
            monkeypatch.setattr(host, field, getattr(host, field))
        try:
            yield process
        finally:
            process.stdin.close()
            process.wait(timeout=5)
    assert endpoint.read_text(encoding="utf-8") == "keep"


@pytest.mark.parametrize("exited", [True, False])
def test_natural_end_releases_only_exited_player(player_process, exited):
    if exited:
        player_process.stdin.close()
        player_process.wait(timeout=5)
    engine_adapter._finalize_natural_end()
    assert engine_adapter._state["playback_state"] == "stopped"
    assert (engine_adapter._mpv is None) == exited
    assert engine_adapter._mpv_proc is (None if exited else player_process)


@pytest.mark.parametrize("exited", [True, False])
@pytest.mark.parametrize("state", ["playing", "paused"])
def test_watchdog_distinguishes_process_exit_from_ipc_loss(player_process, exited, state, monkeypatch):
    import socket
    import threading
    import time

    host = engine_adapter
    if exited:
        player_process.stdin.close()
        player_process.wait(timeout=5)
    with socket.socket() as endpoint:
        endpoint.bind(("127.0.0.1", 0))
        endpoint.listen()
        player = host.MpvClient(endpoint.getsockname(), socket_factory=socket.socket)
        player._SEND_TIMEOUT_S = 0.05
        monkeypatch.setattr(host, "_mpv", player)
        monkeypatch.setattr(host, "_media_observation", {})
        monkeypatch.setattr(host, "_WATCHDOG_INTERVAL_S", 0.1)
        host._state["playback_state"] = state
        if not exited:
            host.observe_media()
            assert host._media_observation["mpv_error"] == "ipc_unavailable"
            assert host._state["playback_state"] == state
            assert player_process.poll() is None
        worker = threading.Thread(target=host._natural_end_watchdog)
        worker.start()
        try:
            deadline = time.monotonic() + (0.4 if exited else 4)
            if not exited:
                time.sleep(0.25)
                assert host._state["playback_state"] == state
            while host._mpv_proc is not None and time.monotonic() < deadline:
                time.sleep(0.01)
            assert host._state["playback_state"] == "error"
            assert host._mpv_proc is None
            assert player_process.poll() is not None
        finally:
            host._watchdog_stop.set()
            worker.join(timeout=5)
            assert not worker.is_alive()


def test_paused_player_exit_observation_does_not_supersede_stop(player_process, monkeypatch):
    host = engine_adapter
    player_process.stdin.close()
    player_process.wait(timeout=5)
    monkeypatch.setattr(host, "_media_observation", {})
    monkeypatch.setattr(host, "_mpv", None)
    host._state["playback_state"] = "paused"
    operation = host._begin_playback_operation("stop", replace_media=True)
    try:
        host.observe_media()
        assert host._media_observation["mpv_error"] == "process_exited"
        assert host._media_is_stopping()
        assert host._playback_operation is operation
    finally:
        host._finish_playback_operation(operation)


def test_scene_apply_reports_audio_failure(client, monkeypatch):
    monkeypatch.setattr(engine_adapter, 'scene_apply', lambda *_: (None, 'MPV_UNAVAILABLE'))
    response = client.post('/api/v1/scenes/apply', json={'scene_id': 'demo'})
    assert response.status_code == 503
    assert response.json()['error']['code'] == 'MPV_UNAVAILABLE'


def test_tablet_state_paths(client):
    system = client.get("/api/v1/state").json()["data"]
    assert client.get("/state").json()["data"] == system
    assert {"playback_state", "show_id", "devices", "volume"} <= system.keys()
    controls = client.get("/api/v1/control/state").json()["data"]
    assert controls == client.get("/control/state").json()["data"]
    assert {"bluetooth", "speaker", "video"} <= controls.keys()


def test_tablet_play_reports_display_reason_without_leaking_other_errors(client, monkeypatch):
    def fail():
        raise engine_adapter.MpvUnavailableError(reason)

    monkeypatch.setattr(engine_adapter, "_ensure_mpv", fail)
    for reason, expected in [
        ("Waiting for a connected, configured display", "No configured display"),
        ("Waiting for the pi GNOME Wayland session environment", "GNOME Wayland"),
        ("internal /private/path", "Host service log"),
    ]:
        response = client.post("/api/v1/playback/play", json={"show_id": "test-show", "start_position_ms": 0})
        assert response.status_code == 503
        error = response.json()["error"]
        assert error["code"] == "MPV_UNAVAILABLE"
        assert expected in error["message"] and "/private/path" not in error["message"]


@pytest.mark.parametrize("state", ["idle", "stopped"])
def test_exit_manual_white_without_show(client, monkeypatch, state):
    monkeypatch.setitem(engine_adapter._state, "playback_state", state)
    prefs = engine_adapter._preferences
    monkeypatch.setattr(engine_adapter, "_valid_target_ids", {"all", "strip_11"})
    result = client.post("/api/v1/lights/set", json={"target_id": "all", "brightness": 1})
    assert result.status_code == 200 and prefs.data["intent"] == "manual"
    response = client.post("/api/v1/playback/reset", json={})
    assert response.status_code == 200
    assert response.json()["data"]["playback_state"] == state
    assert prefs.data["intent"] == "follow" and prefs.data["targets"] == {}


def test_tablet_volume_on_phone_and_program(client, monkeypatch):
    from host_services.bluez_backend import LinuxBluezBackend
    from unittest.mock import AsyncMock

    backend = LinuxBluezBackend(bus=object())
    prefs = engine_adapter._preferences
    backend.phone_controls = lambda: (prefs.data["volume"], prefs.data["muted"])
    system = engine_adapter._audio_system
    stream = {"channel_volumes": [65536, 65536], "muted": False, "sink_input_index": 17}
    backend.router.route_details = AsyncMock(return_value=stream)

    async def runner(cmd, index, value):
        assert index == "17"
        if cmd == "set-sink-input-volume":
            stream["channel_volumes"] = [int(value)] * 2
        else:
            assert cmd == "set-sink-input-mute"
            stream["muted"] = bool(int(value))

    backend.router._runner = runner
    monkeypatch.setattr(system, "backend", backend)
    monkeypatch.setattr(system, "_route", {"module_id": "3"})
    mpv = MagicMock()
    monkeypatch.setattr(engine_adapter, "_mpv", mpv)
    for slider, muted, expected in [(22, False, .22), (0, False, 0), (.65, True, .65), (.65, False, .65)]:
        res = client.post("/api/v1/audio/set", json={"volume": slider, "muted": muted})
        assert res.status_code == 200 and res.json()["data"]["phone_applied"]
        assert stream["channel_volumes"] == [round(expected * 65536)] * 2
        assert stream["muted"] is muted
        mpv.set_volume.assert_called_with(expected)
    system._route = None
