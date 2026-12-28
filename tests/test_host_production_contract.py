import pytest
from fastapi.testclient import TestClient

from host_services.main import app


def test_retired_client_enrollment_has_no_route():
    assert TestClient(app).post("/control/enroll", json={}).status_code == 404


def test_control_works_on_the_anonymous_host(tmp_path, monkeypatch):
    monkeypatch.delenv("LIGHT_BELT_CONTROL_ORIGIN", raising=False)
    monkeypatch.setenv("LIGHT_BELT_CONTROL_DIR", str(tmp_path))
    with TestClient(app) as client:
        assert client.get("/control/state").status_code == 200
        assert client.get("/api/v1/state", headers={"Authorization": "Bearer stale"}).status_code == 200
        assert client.get("/").status_code == 404


def test_only_recovery_from_off_requires_the_current_intent_version(tmp_path, monkeypatch):
    monkeypatch.setenv("LIGHT_BELT_CONTROL_DIR", str(tmp_path))
    with TestClient(app) as client:
        def set_intent(intent, **extra):
            return client.put("/control/lighting", json={"intent": intent, **extra})

        assert set_intent("music").status_code == 200
        old_off = set_intent("off").json()["data"]["lighting"]["intent_token"]
        current_off = set_intent("off").json()["data"]["lighting"]["intent_token"]
        assert current_off != old_off
        assert set_intent("follow").status_code == 409
        assert set_intent("follow", if_intent=old_off).status_code == 409
        assert set_intent("follow", if_intent=current_off).status_code == 200
        assert set_intent("music", if_intent=current_off).status_code == 409


def test_real_engine_selection_is_independent_of_preferences(monkeypatch):
    from host_services import engine_adapter
    from host_services.managed_adapter import ManagedAdapter

    monkeypatch.setattr(engine_adapter, "ENGINE_ADAPTER", "real")
    monkeypatch.setattr(engine_adapter, "ENGINE_PROFILE_PATH", str(engine_adapter.WLED_TEMPLATE_PROFILE))
    monkeypatch.setattr(engine_adapter, "_preferences", None)
    monkeypatch.setattr(engine_adapter, "_real_adapter", None)
    engine_adapter._init_real_adapter()
    assert type(engine_adapter._real_adapter) is ManagedAdapter


def test_standalone_show_without_managed_adapter_reports_engine_unavailable(monkeypatch):
    from host_services import engine_adapter

    monkeypatch.setattr(engine_adapter, "ENGINE_ADAPTER", "real")
    monkeypatch.setattr(engine_adapter, "_real_adapter", None)
    monkeypatch.setattr(engine_adapter, "ENGINE_PROFILE_PATH", str(engine_adapter.WLED_TEMPLATE_PROFILE))
    monkeypatch.setattr(engine_adapter, "_shows", [
        {"show_id": "independent", "show_yaml": "assets/altitude-adapt/altitude-adapt.yaml"}
    ])
    response = TestClient(app).post("/api/v1/playback/play", json={"show_id": "independent"})
    assert response.status_code == 503
    assert response.json()["error"]["code"] == "ENGINE_UNAVAILABLE"


def test_starry_sky_socket_failure_returns_failed_submission(monkeypatch):
    from host_services import engine_adapter, starry_sky

    monkeypatch.setattr(starry_sky, "_assumed_on", False)
    monkeypatch.setattr(engine_adapter, "ENGINE_ADAPTER", "real")
    monkeypatch.setattr(starry_sky, "HOST", "::1")
    response = TestClient(app).post("/api/v1/effects/set", json={
        "target_id": "starry_sky", "effect_type": "twinkle",
    })
    assert response.status_code == 503
    assert response.json()["error"]["code"] == "DEVICE_OFFLINE"


def test_manual_broadcast_and_single_target_share_persistent_state(tmp_path, monkeypatch):
    from host_services import engine_adapter
    from host_services.control_preferences import ControlPreferences

    monkeypatch.setenv("LIGHT_BELT_CONTROL_DIR", str(tmp_path))
    monkeypatch.setattr(engine_adapter, "_valid_target_ids", frozenset({"all", "strip_11", "strip_12"}))
    with TestClient(app) as client:
        assert client.post("/api/v1/lights/set", json={"target_id": "all", "brightness": 0.5}).status_code == 200
        assert client.post("/api/v1/lights/set", json={"target_id": "strip_11", "brightness": 0.25}).status_code == 200
    restored = ControlPreferences(tmp_path).data
    assert restored["intent"] == "manual"
    assert set(restored["targets"]) == {"strip_11", "strip_12"}
    assert restored["targets"]["strip_11"]["color"] == [0.25] * 3
    assert restored["targets"]["strip_12"]["color"] == [0.5] * 3


@pytest.mark.parametrize("initial, expected", [("playing", "stopped"), ("paused", "paused"), ("idle", "idle")])
def test_v1_scene_stops_only_playing_programs(initial, expected, monkeypatch):
    from host_services import engine_adapter

    monkeypatch.setattr(engine_adapter, "_state", dict(engine_adapter._state, playback_state=initial))
    monkeypatch.setattr(engine_adapter, "_scenes", {"test": {"entries": [{"target_id": "all", "brightness": 0.3}]}})
    with TestClient(app) as client:
        result = client.post("/api/v1/scenes/apply", json={"scene_id": "test"}).json()["data"]
        assert result["partial"] is False
        assert len(result["applied_entries"]) == 1
        assert client.get("/api/v1/playback/state").json()["data"]["playback_state"] == expected


def test_scene_partial_does_not_publish_fully_applied_scene(monkeypatch):
    from host_services import engine_adapter

    def failed_send(effect_type):
        raise OSError("packet submission failed")

    monkeypatch.setattr(engine_adapter, "_submit_starry_sky", failed_send)
    monkeypatch.setattr(engine_adapter, "_state", dict(engine_adapter._state, playback_state="idle"))
    first = {"target_id": "all", "brightness": 0.3}
    failed = {"target_id": "starry_sky", "effect_type": "twinkle"}
    monkeypatch.setattr(engine_adapter, "_scenes", {"test": {"entries": [first, failed]}})
    with TestClient(app) as client:
        result = client.post("/api/v1/scenes/apply", json={"scene_id": "test"}).json()["data"]
        assert result["partial"] is True
        assert result["applied_entries"] == [first]
        assert result["failed_targets"] == ["starry_sky"]
        assert client.get("/api/v1/state").json()["data"]["scene_id"] is None


@pytest.mark.parametrize("scale", [0, 0.3])
def test_both_play_entries_keep_brightness_while_off(monkeypatch, tmp_path, scale):
    from host_services import engine_adapter

    monkeypatch.setenv("LIGHT_BELT_CONTROL_DIR", str(tmp_path))
    monkeypatch.setattr(engine_adapter, "_mpv", None)
    monkeypatch.setattr(engine_adapter, "_shows", [{"show_id": "test", "duration_ms": 10000}])
    with TestClient(app) as client:
        assert client.put("/control/lighting", json={"intent": "off"}).status_code == 200
        assert client.post("/api/v1/brightness/set", json={"brightness_scale": scale}).status_code == 200
        for path in ("/control/play", "/api/v1/playback/play"):
            assert client.post(path, json={"show_id": "test"}).status_code == 200
            state = client.get("/control/state").json()["data"]
            assert state["lighting"]["intent"] == "off"
            assert state["lighting"]["brightness"] == scale
            assert state["video"]["state"] == "playing"
        assert client.post("/api/v1/lights/set", json={"target_id": "all", "brightness": 0.4}).status_code == 200
        assert client.get("/control/state").json()["data"]["video"]["state"] == "playing"


def test_audio_output_observation_updates_during_route_ownership_failure(monkeypatch):
    import asyncio
    from host_services import engine_adapter
    from host_services.bluetooth import AudioSystem, BackendUnavailable

    class Backend:
        async def snapshot(self):
            return {"audio_output_available": False, "audio_output": {
                "available": False, "reason": "sink absent",
            }, "route_error": "unverified route"}

    async def gate(_muted):
        return None

    system = AudioSystem(Backend(), gate_mpv=gate)
    system._snapshot["audio_output_available"] = True
    monkeypatch.setattr(engine_adapter, "_audio_system", system)
    with pytest.raises(BackendUnavailable, match="ownership is uncertain"):
        asyncio.run(system._refresh())
    assert engine_adapter.get_audio()["audio_output_available"] is False
    assert system.snapshot()["audio_output"]["reason"] == "sink absent"


def test_playback_stop_reports_failed_auxiliary_toggle(monkeypatch):
    from host_services import engine_adapter, starry_sky
    from host_services.managed_adapter import ManagedAdapter

    adapter = ManagedAdapter(profile_path="", mpv_socket_path="")
    monkeypatch.setattr(starry_sky, "HOST", "::1")
    monkeypatch.setattr(starry_sky, "_assumed_on", True)
    monkeypatch.setattr(engine_adapter, "_mpv", None)
    monkeypatch.setattr(engine_adapter, "_real_adapter", adapter)
    monkeypatch.setattr(engine_adapter, "_state", dict(engine_adapter._state, playback_state="playing"))
    triggers = [{"at_ms": 0, "target": "starry_sky", "action": "on"}]
    try:
        adapter.on_playback_start({"aux_triggers": triggers}, 0)
        response = TestClient(app).post("/api/v1/playback/stop")
        assert response.status_code == 200
        data = response.json()["data"]
        assert data["playback_state"] == "stopped"
        assert data["auxiliary_error"]["code"] == "STARRY_SKY_SUBMISSION_FAILED"
        assert data["auxiliary_error"]["message"]
        assert starry_sky.get_assumed_state()
    finally:
        adapter.shutdown()
