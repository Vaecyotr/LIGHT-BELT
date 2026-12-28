import struct

import pytest

from host_services import engine_adapter as host


class MpvAudio:
    headless = True
    peer_pid = 42

    def __init__(self):
        self.properties = {
            "idle-active": False, "current-ao": "pulse", "audio-device": "pulse/target",
            "mute": True, "ao-mute": True, "volume": 0, "ao-volume": 0,
            "path": "program.wav", "aid": 1, "pause": False,
        }
        self.commands = []
        self.on_command = lambda: None
        self.fail = None

    def _send(self, command):
        return {"error": "success", "data": self.properties.get(command[1])}

    def _command(self, command):
        self.commands.append(command)
        if self.fail and command[1:] == self.fail:
            raise host.MpvUnavailableError("injected IPC failure")
        if command[0] == "set_property":
            _, name, value = command
            if name in {"volume", "ao-volume"}:
                value = struct.unpack("<f", struct.pack("<f", value))[0]
            self.properties[name] = value
        self.on_command()

    def set_volume(self, value):
        self._command(["set_property", "volume", value * 100])


@pytest.fixture
def audio_runtime(monkeypatch):
    player = MpvAudio()
    monkeypatch.setattr(host, "MANAGED_PULSE_AUDIO", True, raising=False)
    monkeypatch.setattr(host, "_mpv", player)
    monkeypatch.setattr(host, "_mpv_proc", None)
    monkeypatch.setattr(host, "_audio_system", None)
    monkeypatch.setattr(host, "_preferences", None)
    monkeypatch.setattr(host, "_route_gate", False)
    monkeypatch.setattr(host, "_audio_pending", True)
    monkeypatch.setattr(host, "_audio_application_error", None)
    monkeypatch.setattr(host, "_program_audio_observation", {})
    monkeypatch.setattr(host, "_program_audio_recovery", None, raising=False)
    monkeypatch.setattr(host, "_mpv_observer", None)
    monkeypatch.setattr(host, "_state", {
        **host._state, "playback_state": "playing", "muted": False, "volume": 0.57,
    })
    facts = {
        "audio_output": {"available": True, "sink": "target", "index": 7},
        "program_pa_generation": 1,
        "program_pa_cookie": "beef:1234",
        "program_stream": {
            "pid": 42, "index": 20, "sink_index": 7, "pa_generation": 1,
            "flow_generation": 1, "client_index": 13, "muted": True,
        },
    }

    def probe():
        stream = facts["program_stream"]
        return {**facts, "program_observed_at": host.time.monotonic(), "program_stream":
                dict(stream, muted=player.properties["ao-mute"]) if stream else None}

    def observe(current=player, *, read=probe):
        host._observe_program_audio(current, facts, True, {"id": 1}, probe=read)

    return player, facts, observe, probe


@pytest.mark.parametrize("value", [0, 0.29, 0.57, 0.333, 0.501, 0.7251, 1])
def test_mpv_verifies_legal_float32_volume(value):
    player = MpvAudio()
    assert host._verify_audio_property(player, "volume", value * 100) == pytest.approx(value * 100)


def test_ao_volume_tolerates_pulseaudio_integer_quantization():
    player = MpvAudio()
    wanted = 57.12345
    encoded = round(wanted * 65536 / 100)
    player.properties["ao-volume"] = struct.unpack("<f", struct.pack("<f", encoded * 100 / 65536))[0]
    assert host._verify_audio_property(player, "ao-volume", wanted) == player.properties["ao-volume"]
    assert player.commands == []


def test_mpv_keeps_exact_boolean_device_and_rejects_large_volume_error():
    player = MpvAudio()
    player._command = lambda command: None
    player.properties.update({"mute": 1, "audio-device": "pulse/other", "volume": 58})
    for name, wanted in (("mute", True), ("audio-device", "pulse/target"), ("volume", 57)):
        with pytest.raises(host.MpvUnavailableError):
            host._verify_audio_property(player, name, wanted)


def test_preferences_apply_across_startup_user_control_gate_and_new_player(audio_runtime, monkeypatch):
    player, facts, observe, _probe = audio_runtime
    observe()
    assert player.properties["mute"] is False
    data, error = host.audio_set(0.333, None, 0)
    assert error is None and data["accepted"]
    observe()
    assert player.properties["volume"] == pytest.approx(33.3)
    assert host.get_audio()["application_status"] == "applied"
    host.gate_program(True)
    assert player.properties["mute"] is player.properties["ao-mute"] is True
    host.audio_set(0.501, None, 0)
    host.gate_program(False)
    assert player.properties["mute"] is True
    observe()
    assert player.properties["mute"] is False
    assert player.properties["ao-mute"] is False
    assert player.properties["volume"] == pytest.approx(50.1)

    replacement = MpvAudio()
    replacement.peer_pid = 43
    monkeypatch.setattr(host, "_mpv", replacement)
    observe(replacement)
    assert replacement.properties["mute"] is True
    facts["program_stream"].update(pid=43, flow_generation=2)
    observe(replacement, read=lambda: {
        **facts, "program_observed_at": host.time.monotonic(),
        "program_stream": dict(facts["program_stream"], muted=replacement.properties["ao-mute"]),
    })
    assert replacement.properties["mute"] is False
    assert replacement.properties["volume"] == pytest.approx(50.1)


@pytest.mark.parametrize("mutation", ["flow", "server", "cookie", "sink", "audio-reconfig", "track"])
def test_audio_change_between_volume_and_release_preserves_mute(audio_runtime, monkeypatch, mutation):
    player, facts, observe, _probe = audio_runtime
    observer = {"audio_epoch": 0}
    monkeypatch.setattr(host, "_mpv_observer", observer)

    def invalidate():
        if player.commands[-1][1:] != ["ao-volume", 100]:
            return
        stream = facts["program_stream"]
        if mutation == "flow":
            stream["flow_generation"] += 1
        elif mutation == "server":
            facts["program_pa_generation"] += 1
            stream["pa_generation"] += 1
        elif mutation == "cookie":
            facts["program_pa_cookie"] = "dead:1234"
        elif mutation == "sink":
            stream["sink_index"] = 8
        elif mutation == "track":
            player.properties["aid"] = 2
        else:
            observer["audio_epoch"] += 1

    player.on_command = invalidate
    observe()
    assert ["set_property", "mute", False] not in player.commands
    assert player.properties["mute"] is True
    assert host._program_audio_observation["route_verified"] is False


def test_stale_observation_and_short_missing_stream_wait_without_rebuilding(audio_runtime, monkeypatch):
    player, facts, observe, probe = audio_runtime
    now = [10]
    monkeypatch.setattr(host.time, "monotonic", lambda: now[0])
    observe(read=lambda: {**probe(), "program_observed_at": 1})
    assert player.properties["mute"] is True
    facts["program_stream"] = None
    for now[0] in (11, 14, 18):
        observe()
    assert ["ao-reload"] not in player.commands
    assert not any(command[1:] == ["audio-device", "null/"] for command in player.commands)
    facts["program_stream"] = {
        "pid": 42, "index": 21, "sink_index": 7, "pa_generation": 1,
        "flow_generation": 2, "client_index": 14,
    }
    observe()
    assert player.properties["mute"] is False


def test_current_server_without_program_stream_recovers_even_if_old_ao_answers(audio_runtime, monkeypatch):
    player, facts, observe, _probe = audio_runtime
    now = [10]
    monkeypatch.setattr(host.time, "monotonic", lambda: now[0])
    observe()
    assert player.properties["mute"] is False
    replacement_stream = dict(facts["program_stream"], flow_generation=2)
    facts.update(program_pa_cookie="1234:beef", program_stream=None)
    observe()
    assert player.properties["mute"] is player.properties["ao-mute"] is True

    def new_ao():
        if player.commands[-1] == ["ao-reload"]:
            facts["program_stream"] = replacement_stream

    player.on_command = new_ao
    now[0] = 19
    observe()
    observe()
    assert player.properties["mute"] is False
    assert player.commands.count(["ao-reload"]) == 1
    assert host.get_audio()["mpv_applied"] is True


def test_delayed_device_activation_then_confirmed_failure_limits_reload_frequency(audio_runtime, monkeypatch):
    player, facts, observe, _probe = audio_runtime
    now = [10]
    monkeypatch.setattr(host.time, "monotonic", lambda: now[0])
    player.properties.update({"audio-device": "null/", "current-ao": "null", "ao-mute": None})
    facts["program_stream"] = None
    for now[0] in (10, 13, 16):
        observe()
    assert player.commands.count(["set_property", "audio-device", "pulse/target"]) == 1
    assert ["ao-reload"] not in player.commands
    for now[0] in (20, 33, 50, 80, 100):
        observe()
    assert player.commands.count(["ao-reload"]) == 3
    assert not any(command[1:] == ["audio-device", "null/"] for command in player.commands)


def test_missing_pulse_stream_does_not_block_recovery_when_ao_mute_fails(audio_runtime, monkeypatch):
    player, facts, observe, _probe = audio_runtime
    now = [10]
    monkeypatch.setattr(host.time, "monotonic", lambda: now[0])
    player.properties["ao-mute"] = None
    player.fail = ["ao-mute", True]
    facts["program_stream"] = None
    observe()
    now[0] = 22
    observe()
    assert player.properties["mute"] is True
    assert player.commands.count(["ao-reload"]) == 1


def test_recover_after_transient_ao_failure_outlasts_initial_attempts(audio_runtime, monkeypatch):
    player, facts, observe, _probe = audio_runtime
    now = [10]
    monkeypatch.setattr(host.time, "monotonic", lambda: now[0])
    player.properties.update({"current-ao": "null", "ao-mute": None})
    good_stream = facts["program_stream"]
    facts["program_stream"] = None

    def recover_ao():
        if now[0] == 100 and player.commands[-1] == ["ao-reload"]:
            player.properties.update({"current-ao": "pulse", "ao-mute": True})
            facts["program_stream"] = good_stream

    player.on_command = recover_ao
    for now[0] in (10, 20, 40, 45, 100, 101):
        observe()
    assert player.properties["mute"] is False
    assert player.commands.count(["ao-reload"]) == 3


def test_short_probe_failure_keeps_current_playback_but_not_applied_report(audio_runtime, monkeypatch):
    player, _facts, observe, probe = audio_runtime
    now = [10]
    monkeypatch.setattr(host.time, "monotonic", lambda: now[0])
    observe()
    player.commands.clear()
    now[0] = 11
    observe(read=lambda: {**probe(), "program_stream_error": "temporary pactl timeout"})
    assert host.get_audio()["mpv_applied"] is False
    assert player.properties["mute"] is False
    observe()
    assert player.commands == []
    now[0] = 15
    observe(read=lambda: {})
    assert player.properties["mute"] is True


def test_control_state_reflects_actual_pause_and_expired_route(audio_runtime, monkeypatch):
    from host_services.control_preferences import ControlPreferences

    player, facts, observe, _probe = audio_runtime
    monkeypatch.setattr(host, "_preferences", ControlPreferences(None))
    now = [10]
    monkeypatch.setattr(host.time, "monotonic", lambda: now[0])
    facts["audio_output"].update(muted=False, volume_positive=True)
    facts["program_stream"].update(corked=False, volume_positive=True)
    observe()
    assert host.control_snapshot()["speaker"]["kind"] == "program"
    player.properties["pause"] = True
    observe()
    assert host.get_audio()["mpv_applied"] is True
    assert host.control_snapshot()["speaker"]["kind"] == "none"
    player.properties["pause"] = False
    observe()
    assert host.control_snapshot()["speaker"]["kind"] == "program"
    now[0] = 14
    state = host.control_snapshot()
    assert state["speaker"]["kind"] == "none"
    assert state["program_audio"]["route_verified"] is False
    assert host.get_audio()["mpv_applied"] is False


def test_steady_route_does_not_report_applied_with_conflicting_pulse_mute(audio_runtime):
    player, _facts, observe, probe = audio_runtime
    observe()
    assert host.get_audio()["mpv_applied"] is True

    def conflicting_read():
        sample = probe()
        sample["program_stream"]["muted"] = True
        return sample

    observe(read=conflicting_read)
    assert host.get_audio()["mpv_applied"] is False


def test_existing_output_is_rechecked_after_volume_write(audio_runtime):
    player, facts, observe, _probe = audio_runtime
    observe()
    assert player.properties["mute"] is False
    host._state["volume"] = 0.501

    def move_input():
        if player.commands[-1][1] == "volume":
            facts["program_stream"]["sink_index"] = 9

    player.on_command = move_input
    observe()
    assert player.properties["mute"] is True
    assert host.get_audio()["mpv_applied"] is False


def test_audio_api_reports_pending_failure_and_later_readback(audio_runtime, monkeypatch):
    player, facts, observe, _probe = audio_runtime
    monkeypatch.setattr(host, "_mpv", None)
    data, error = host.audio_set(0.29, False, 0)
    assert error is None and data["mpv_applied"] is False
    assert data["application_status"] == "pending"
    monkeypatch.setattr(host, "_mpv", player)
    data, error = host.audio_set(None, False, 0)
    assert error is None and data["mpv_applied"] is False
    assert host.get_audio()["application_status"] == "pending"

    player.fail = ["volume", 0.501 * 100]
    data, error = host.audio_set(0.501, None, 0)
    assert error == "MPV_UNAVAILABLE"
    assert data["accepted"] and not data["mpv_applied"]
    assert host.get_audio()["application_status"] == "failed"
    assert host.get_audio()["volume"] == 0.501
    player.fail = None
    observe()
    assert host.get_audio()["application_status"] == "applied"


def test_preference_is_durable_before_mpv_application(audio_runtime, monkeypatch, tmp_path):
    from host_services.control_preferences import ControlPreferences

    player, _facts, observe, _probe = audio_runtime
    monkeypatch.setattr(host, "_preferences", ControlPreferences(tmp_path))
    reply, error = host.audio_set(0.333, False, 0)
    assert error is None and reply["preferences_saved"]
    assert reply["application_status"] == "pending"
    assert ControlPreferences(tmp_path).data["volume"] == 0.333
    observe()
    assert host.get_audio()["mpv_applied"] is True
    assert player.properties["volume"] == pytest.approx(33.3)


def test_unmute_with_existing_but_unreachable_player_reports_application_failure(audio_runtime, monkeypatch):
    player, _facts, observe, _probe = audio_runtime
    monkeypatch.setattr(host, "_detect_video_available", lambda: False)
    reply, error = host.audio_set(None, False, 0)
    assert error is None and reply["application_status"] == "pending"
    with monkeypatch.context() as ipc:
        ipc.setattr(player, "_send", lambda _command: {"error": "timeout"})
        host.observe_media()
        assert host.get_audio()["application_status"] == "failed"
        assert "timeout" in host.get_audio()["application_error"]
    observe()
    assert host.get_audio()["application_status"] == "applied"
