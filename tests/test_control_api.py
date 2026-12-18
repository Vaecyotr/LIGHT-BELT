from fastapi.testclient import TestClient
import pytest

from host_services.main import app


@pytest.fixture
def wled_management(monkeypatch):
    from host_services import engine_adapter as host
    from host_services.wled_brightness import WledManagement

    management = WledManagement(0.1)
    management.start()
    monkeypatch.setattr(host, "_wled_management", management)
    yield management
    management.close()


def wait_for_wled(management):
    with management._changed:
        assert management._changed.wait_for(lambda: not management._inflight, timeout=3)


def test_production_idle_confirms_black_before_any_sender(
    tmp_path, monkeypatch, wled_management,
):
    import io
    from types import SimpleNamespace
    from unittest.mock import Mock
    from host_services import engine_adapter as host
    from host_services.control_preferences import ControlPreferences

    adapter = SimpleNamespace(sender=None, seek_generation=0, configure=Mock())
    for name, value in {
        "ENGINE_ADAPTER": "real", "_preferences": ControlPreferences(tmp_path),
        "_real_adapter": adapter, "_session_show": None, "_audio_system": None,
        "_devices": [{"device_id": "node_1", "host": "192.0.2.2",
                      "device_type": host.WLED_DEVICE_TYPE}],
    }.items():
        monkeypatch.setattr(host, name, value)
    fetch = Mock(side_effect=lambda request, **kwargs: io.BytesIO(
        b'{"state":{"on":false},"info":{"live":false}}'
    ))
    monkeypatch.setattr(host.urllib.request, "urlopen", fetch)
    host._reconcile_lighting()
    host._reconcile_lighting()
    wait_for_wled(wled_management)
    assert sum(not isinstance(call.args[0], str) for call in fetch.call_args_list) == 1
    assert wled_management.status()[1]
    assert all(call.args[0]["role"] == "none" for call in adapter.configure.call_args_list)


def test_managed_render_failure_does_not_undo_or_mask_a_successful_video_pause(
    tmp_path, monkeypatch
):
    from host_services import engine_adapter as host
    from host_services.control_preferences import ControlPreferences
    from types import SimpleNamespace
    from unittest.mock import Mock

    player = Mock()
    renderer = SimpleNamespace(
        seek_generation=0,
        sender=None,
        status={},
        configure=Mock(side_effect=BrokenPipeError("lost lighting sender")),
    )
    monkeypatch.setattr(host, "_preferences", ControlPreferences(tmp_path))
    monkeypatch.setattr(host, "_real_adapter", renderer)
    monkeypatch.setattr(host, "_session_show", {"show_yaml": "show.yaml", "media_path": "program.mp4"})
    monkeypatch.setattr(host, "_active_mpv", lambda: player)
    monkeypatch.setattr(host, "_state", dict(host._state, playback_state="playing"))
    monkeypatch.setattr(host, "_lighting_error", None)
    result, error = host.playback_pause()
    assert error is None and result["playback_state"] == "paused"
    player.pause.assert_called_once()
    player.stop.assert_not_called()
    assert host.control_snapshot()["lighting"]["phase"] == "fault"
    assert "lost lighting sender" in host.control_snapshot()["lighting"]["reason"]
    renderer.configure.side_effect = None
    host._reconcile_lighting()
    assert host.control_snapshot()["lighting"]["phase"] != "fault"


def test_persisted_off_is_retried_when_host_starts_without_a_renderer(
    tmp_path, monkeypatch, wled_management,
):
    import io
    from types import SimpleNamespace
    from unittest.mock import Mock
    from host_services import engine_adapter as host
    from host_services.control_preferences import ControlPreferences

    ControlPreferences(tmp_path).set_intent("off", None)
    monkeypatch.setattr(host, "_preferences", ControlPreferences(tmp_path))
    monkeypatch.setattr(host, "ENGINE_ADAPTER", "real")
    monkeypatch.setattr(host, "_real_adapter",
                        SimpleNamespace(sender=None, seek_generation=0, configure=Mock(), status={}))
    monkeypatch.setattr(host, "_devices", [
        {"device_id": "node_1", "host": "192.0.2.2", "device_type": host.WLED_DEVICE_TYPE},
    ])
    fetch = Mock(side_effect=[OSError("unreachable light"), io.BytesIO(b'{"ver":"test"}'),
                             io.BytesIO(b'{}'),
                             io.BytesIO(b'{"state":{"on":false},"info":{"live":false}}')])
    monkeypatch.setattr(host.urllib.request, "urlopen", fetch)
    host._reconcile_lighting()
    wait_for_wled(wled_management)
    assert host.control_snapshot()["lighting"]["off_status"] == "unknown"
    host._probe_devices()
    wait_for_wled(wled_management)
    assert host.control_snapshot()["lighting"]["off_status"] == "confirmed"
    host._reconcile_lighting()
    assert fetch.call_count == 4


def test_same_wled_address_is_rechecked_after_reboot(tmp_path, monkeypatch, wled_management):
    import io
    import json
    from types import SimpleNamespace
    from unittest.mock import Mock
    from host_services import engine_adapter as host
    from host_services.control_preferences import ControlPreferences

    prefs = ControlPreferences(tmp_path)
    prefs.set_intent("off", None)
    adapter = SimpleNamespace(
        seek_generation=0, sender=None, configure=Mock(),
        status={"role_phase": "idle", "effective_role": "none"},
    )
    device = {"device_id": "node_1", "host": "192.0.2.1", "device_type": host.WLED_DEVICE_TYPE}
    for name, value in {
        "_preferences": prefs, "_real_adapter": adapter, "_audio_system": None,
        "_devices": [device], "ENGINE_ADAPTER": "real", "_lighting_error": None,
    }.items():
        monkeypatch.setattr(host, name, value)
    state = {"on": True, "uptime": 200, "live": True}
    writes = []

    def fetch(request, **kwargs):
        if not isinstance(request, str):
            payload = json.loads(request.data)
            writes.append(payload)
            state.update(on=payload["on"])
            return io.BytesIO(b'{"success":true}')
        return io.BytesIO(json.dumps({
            "on": state["on"], "state": {"on": state["on"]},
            "info": {"ver": "test", "uptime": state["uptime"], "live": state["live"]},
        }).encode())

    monkeypatch.setattr(host.urllib.request, "urlopen", fetch)
    host._reconcile_lighting()
    wait_for_wled(wled_management)
    lighting = host.control_snapshot()["lighting"]
    assert lighting["off_submitted"] is True
    assert lighting["off_status"] == "unknown"
    state["live"] = False
    host._probe_devices()
    wait_for_wled(wled_management)
    assert host.control_snapshot()["lighting"]["off_status"] == "confirmed"
    off = {"on": False, "live": False, "v": False}
    assert writes == [off, off]
    state.update(on=True, uptime=1)
    host._probe_devices()
    wait_for_wled(wled_management)
    assert state["on"] is False
    assert writes == [off, off, off]


def test_swapped_wled_addresses_do_not_inherit_in_flight_off_readback(
    monkeypatch, wled_management,
):
    import io
    from types import SimpleNamespace
    from unittest.mock import Mock
    from host_services import engine_adapter as host
    from host_services.control_preferences import ControlPreferences

    prefs = ControlPreferences(None)
    prefs.set_intent("off", None)
    first = {"device_id": "node_1", "host": "192.0.2.1", "device_type": host.WLED_DEVICE_TYPE}
    second = dict(first, device_id="node_2", host="192.0.2.2")
    swapped = [dict(d, host=other["host"]) for d, other in ((first, second), (second, first))]
    adapter = SimpleNamespace(sender=None, seek_generation=0, configure=Mock())
    for name, value in {
        "_preferences": prefs, "_real_adapter": adapter, "_devices": [first, second],
        "ENGINE_ADAPTER": "real", "_wled_profile_revision": 0,
        "_valid_target_ids": frozenset(), "_capability_targets": [],
        "_run_resolve_nodes": lambda: None, "_load_layout_vocab": lambda: (frozenset(), [], swapped),
    }.items():
        monkeypatch.setattr(host, name, value)

    posts = []
    probing = False
    def fetch(request, **kwargs):
        if not isinstance(request, str):
            posts.append(request.full_url)
        elif probing and request.endswith(".1/json/si"):
            host._refresh_wled_profile(reason="addresses reassigned during probe")
        return io.BytesIO(b'{"state":{"on":false},"info":{"live":false,"ver":"test"}}')

    monkeypatch.setattr(host.urllib.request, "urlopen", fetch)
    host._sync_lighting()
    wait_for_wled(wled_management)
    assert len(posts) == 2
    probing = True
    host._probe_devices()
    probing = False
    wait_for_wled(wled_management)
    assert sorted(posts[2:]) == ["http://192.0.2.1/json/state", "http://192.0.2.2/json/state"]
    assert wled_management.status()[1]


@pytest.mark.parametrize(("scale", "playing"), [(0.25, True), (0.25, False), (0.0, True)])
def test_restore_reapplies_brightness_saved_while_off_when_starting_ddp(
    tmp_path, monkeypatch, scale, playing, wled_management,
):
    import io
    import json
    from types import SimpleNamespace
    from unittest.mock import Mock
    from host_services import engine_adapter as host
    from host_services.control_preferences import ControlPreferences

    prefs = ControlPreferences(tmp_path)
    prefs.set_intent("off", None)
    device = {"device_id": "node_1", "host": "192.0.2.1", "device_type": host.WLED_DEVICE_TYPE}
    player = Mock()
    calls = []
    renderer = SimpleNamespace(
        seek_generation=0, sender=None,
        configure=lambda spec, **kwargs: calls.append(
            ("configure", spec["role"], spec.get("brightness_zero", False))
        ),
    )
    for name, value in {
        "_preferences": prefs, "_real_adapter": renderer, "_audio_system": None,
        "_session_show": {"show_yaml": "show.yaml", "media_path": "program.mp4"},
        "_devices": [device], "_mpv": player, "_route_gate": False,
        "_state": dict(host._state, playback_state="playing" if playing else "stopped",
                       position_ms=3200, volume=0.2),
    }.items():
        monkeypatch.setattr(host, name, value)
    state = {"on": False, "bri": 127}

    def fetch(request, **kwargs):
        if not isinstance(request, str):
            payload = json.loads(request.data)
            state.update(payload)
            calls.append(("post", payload))
        return io.BytesIO(json.dumps({
            **state, "state": state, "info": {"live": False, "ver": "test"}
        }).encode())

    monkeypatch.setattr(host.urllib.request, "urlopen", fetch)
    monkeypatch.setattr(host, "ENGINE_ADAPTER", "real")
    assert host.brightness_scale_set(scale, 0)[1] is None
    wait_for_wled(wled_management)
    assert calls[0] == ("configure", "none", scale == 0)
    assert calls[1:] == [("post", {"on": False, "live": False, "v": False})]
    calls.clear()
    host.control_intent("follow", prefs.token)
    if not playing:
        assert calls == [("configure", "none", False)]
        calls.clear()
        host._state["playback_state"] = "playing"
        host._reconcile_lighting()
    wait_for_wled(wled_management)
    expected = [("post", {"on": True, "bri": 64, "v": False})] if scale else []
    assert [c for c in calls if c[0] == "configure"] == [("configure", "show", scale == 0)]
    assert [c for c in calls if c[0] == "post"] == expected
    assert prefs.data["brightness"] == scale
    assert host._state["position_ms"] == 3200 and host._state["volume"] == 0.2
    assert prefs.data["mode"] == "auto"
    assert not player.mock_calls


def test_follow_auto_handoff_preserves_phone_and_defers_power_off(monkeypatch):
    from types import SimpleNamespace
    from host_services import engine_adapter as host
    from host_services.control_preferences import ControlPreferences

    commands, power, waits = [], [], []
    adapter = SimpleNamespace(seek_generation=0, command=None, number=0, status={})

    def configure(spec, **kwargs):
        if spec != adapter.command:
            adapter.number += 1
            adapter.command = spec
            commands.append(spec)

    adapter.configure = configure
    adapter.wait_applied = waits.append
    adapter.on_playback_stop = lambda: None
    adapter.refresh_audio = lambda select: configure(dict(adapter.command, target=select(adapter.command)))
    phone_target = {"kind": "phone_pcm", "device": "phone"}
    facts = {}
    for name, value in {
        "_preferences": ControlPreferences(None), "ENGINE_ADAPTER": "real",
        "_real_adapter": adapter, "_audio_system": SimpleNamespace(snapshot=lambda: facts),
        "_session_show": {"media_path": "movie.mp4"}, "_playback_operation": None,
        "_state": dict(host._state, playback_state="playing", position_ms=0),
        "_media_output_phase": None, "_publish_wled_destinations": lambda devices: None,
        "_wled_management": SimpleNamespace(request=lambda devices, scale, **kwargs: power.append(scale)),
    }.items():
        monkeypatch.setattr(host, name, value)

    host._sync_lighting(wait=True)
    assert commands[-1]["role"] == "auto" and commands[-1]["auto_media"]
    assert not waits
    host._state["playback_state"] = "paused"
    host._sync_lighting()
    assert commands[-1]["auto_paused"]

    facts.update(speaker={"status": "routed", "device": "phone"}, digital_target=phone_target,
                 bluetooth={"devices": [{"id": "phone", "player_status": "playing"}]})
    host._sync_lighting()
    assert commands[-1]["target"] == phone_target
    monkeypatch.setattr(host, "_session_show", None)
    host._state["playback_state"] = "error"
    host._sync_lighting()
    assert commands[-1]["role"] == "auto" and not commands[-1]["auto_media"]
    assert commands[-1]["target"] == phone_target
    # A paused replacement cannot claim the outgoing phone's light frame.
    facts["speaker"]["device"] = "second"
    facts["bluetooth"]["devices"].append({"id": "second", "player_status": "paused"})
    host._sync_lighting()
    assert commands[-1]["role"] == "none" and "auto_release" not in commands[-1]
    facts["speaker"]["device"] = "phone"
    host._sync_lighting()
    phone_command = adapter.number
    power.clear()

    facts["bluetooth"]["devices"][0]["player_status"] = "paused"
    host._refresh_lighting_audio()
    assert commands[-1]["auto_release"] == phone_command
    assert adapter.number == phone_command + 1
    assert commands[-1]["target"] == {"kind": "none"}
    assert None not in power

    facts["bluetooth"]["devices"][0]["player_status"] = "playing"
    adapter.status = {"auto_release_completed": phone_command}
    host._sync_lighting()
    assert commands[-1]["target"] == phone_target
    assert None not in power

    facts["bluetooth"]["devices"][0]["player_status"] = "paused"
    phone_command = adapter.number
    host._sync_lighting()
    adapter.status = {"auto_release_completed": phone_command}
    host._sync_lighting()
    assert commands[-1]["role"] == "none" and power[-1] is None

    facts["bluetooth"]["devices"][0]["player_status"] = "playing"
    host._sync_lighting()
    facts.clear()
    host._sync_lighting()
    assert commands[-1]["role"] == "none" and "auto_release" not in commands[-1]

    for verified_eof in (False, True):
        monkeypatch.setattr(host, "_session_show", {"media_path": "first.wav"})
        monkeypatch.setattr(host, "_mpv_observer", None)
        monkeypatch.setattr(host, "_session_generation", host._session_generation)
        monkeypatch.setattr(host, "_media_loading_generation", None)
        monkeypatch.setattr(host, "_mpv_proc", None)
        host._state["playback_state"] = "playing"
        host._sync_lighting()
        media_command = adapter.number
        host._finalize_natural_end(verified_eof=verified_eof)
        spec = commands[-1]
        if verified_eof:
            assert spec["role"] == "auto" and spec["auto_release"] == media_command
            assert spec["show"] is None and "media_pid" not in spec
        else:
            assert spec["role"] == "none" and "auto_release" not in spec


def test_latest_brightness_is_managed_when_renderer_preparation_fails(
    monkeypatch, wled_management,
):
    import io
    import threading
    from types import SimpleNamespace
    from host_services import engine_adapter as host
    from host_services.control_preferences import ControlPreferences
    from host_services.managed_adapter import EnginePreparationError

    prefs = ControlPreferences(None)
    prefs.set_intent("music", None)
    prefs.save(brightness=0.25)
    applied = threading.Event()

    def configure(spec, *, wait):
        assert not wait and spec["role"] == "music"
        return (1, None, "music")

    def wait_applied(request):
        assert request == (1, None, "music")
        assert applied.wait(1)
        raise EnginePreparationError("injected preparation failure")

    def fetch(request, **kwargs):
        if not isinstance(request, str):
            applied.set()
        return io.BytesIO(b'{"on":true,"bri":64}')

    for name, value in {
        "_preferences": prefs, "ENGINE_ADAPTER": "real",
        "_real_adapter": SimpleNamespace(seek_generation=0, configure=configure, wait_applied=wait_applied),
        "_devices": [{"device_id": "node_1", "host": "192.0.2.1",
                      "device_type": host.WLED_DEVICE_TYPE}],
    }.items():
        monkeypatch.setattr(host, name, value)
    monkeypatch.setattr(host.urllib.request, "urlopen", fetch)
    assert host._reconcile_lighting(wait=True) == "injected preparation failure"
    wait_for_wled(wled_management)
    assert wled_management.status()[1]


def test_phone_gate_preserves_program_mute_and_volume_when_user_changes_them(
    tmp_path, monkeypatch
):
    from host_services import engine_adapter as host
    from host_services.control_preferences import ControlPreferences

    class Player:
        def set_volume(self, value):
            self.volume = value

        def set_mute(self, value):
            self.muted = value

        def _command(self, command):
            assert command == ["get_property", "mute"]
            return {"data": self.muted}

    mpv = Player()
    monkeypatch.setattr(host, "_preferences", ControlPreferences(tmp_path))
    monkeypatch.setattr(host, "_mpv", mpv)
    monkeypatch.setattr(host, "_route_gate", False)
    monkeypatch.setattr(
        host, "_state", dict(host._state, muted=False, playback_state="playing")
    )
    monkeypatch.setattr(host, "_real_adapter", None)
    host.gate_program(True)
    assert mpv.muted and not host.get_audio()["muted"]
    assert host.audio_set(0.35, True, 0)[1] is None
    host.gate_program(False)
    assert mpv.muted and mpv.volume == 0.35
    host.gate_program(True)
    assert host.audio_set(None, False, 0)[1] is None
    assert mpv.muted
    host.gate_program(False)
    assert not mpv.muted and host._state["playback_state"] == "playing"
    saved = ControlPreferences(tmp_path).data
    assert saved["volume"] == 0.35 and not saved["muted"]
