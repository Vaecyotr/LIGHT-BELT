"""Host-to-Engine pipe integration using only in-memory DDP output."""

import json
from pathlib import Path
from queue import Queue
from shutil import copyfile
from threading import Event, Thread

import pytest
import yaml

from host_services.managed_adapter import ManagedAdapter


class RecordingPipe:
    def __init__(self):
        self.commands = Queue()

    def write(self, value):
        self.commands.put(json.loads(value))
        return len(value)

    def flush(self):
        pass

    def close(self):
        pass

    def read_command(self):
        return self.commands.get(timeout=2)


def test_dead_sender_reconciles_without_wled_power_cycle(monkeypatch):
    from types import SimpleNamespace
    from host_services import engine_adapter as host

    adapter = ManagedAdapter(profile_path="test", mpv_socket_path="test")
    adapter.sender = SimpleNamespace(poll=lambda: 1)
    adapter.command = {"role": "manual"}
    adapter.status["role_phase"] = "fault"
    actions = []

    def reconcile():
        assert adapter.command is None
        actions.append("reconcile")

    monkeypatch.setattr(host, "_reconcile_lighting", reconcile)
    monkeypatch.setattr(host, "_wled_management", object())
    adapter.recover_sender()
    assert actions == ["reconcile"]


def test_lighting_audio_rebind_can_revoke_and_replace_source_during_session_lock(monkeypatch):
    from concurrent.futures import ThreadPoolExecutor
    from types import SimpleNamespace

    from host_services import engine_adapter as host

    adapter = ManagedAdapter(profile_path="test", mpv_socket_path="test")
    pipe = RecordingPipe()
    adapter.sender = SimpleNamespace(stdin=pipe, poll=lambda: None)
    route = {"speaker": {"status": "routed"}, "digital_target": {"kind": "phone_pcm", "source_id": "a"}}
    monkeypatch.setattr(host, "_real_adapter", adapter)
    monkeypatch.setattr(host, "_audio_system", SimpleNamespace(snapshot=lambda: route))
    monkeypatch.setattr(host, "_route_gate", True)
    adapter.configure({"role": "show", "mode": "auto", "target": route["digital_target"],
                       "program_playing": False, "video_generation": 7, "seek_generation": 3,
                       "media_phase": "seeking", "seek_hold_until": 62.5})
    commands = [pipe.read_command()]
    with ThreadPoolExecutor() as workers, host._session_lock:
        route.update(speaker={"status":"switching"}, digital_target=None)
        workers.submit(host._refresh_lighting_audio).result(timeout=2)
        commands.append(pipe.read_command())
        route.update(speaker={"status":"routed"}, digital_target={"kind":"phone_pcm","source_id":"b"})
        workers.submit(host._refresh_lighting_audio).result(timeout=2)
        commands.append(pipe.read_command())
    assert [cmd["target"] for cmd in commands] == [
        {"kind":"phone_pcm","source_id":"a"}, {"kind":"none"}, {"kind":"phone_pcm","source_id":"b"}
    ]
    assert [cmd["n"] for cmd in commands] == [1, 2, 3]
    assert all(cmd["video_generation"] == 7 and cmd["seek_generation"] == 3
               and cmd["media_phase"] == "seeking" and cmd["seek_hold_until"] == 62.5
               for cmd in commands)


def test_program_analysis_uses_the_selected_track_not_the_declared_sidecar(monkeypatch, tmp_path):
    from types import SimpleNamespace

    from host_services import engine_adapter as host

    adapter = ManagedAdapter(profile_path="test", mpv_socket_path="test")
    pipe = RecordingPipe()
    adapter.sender = SimpleNamespace(stdin=pipe, poll=lambda: None)
    media = str(tmp_path / "program.mp4")
    sidecar = str(tmp_path / "program.flac")
    embedded = {"type": "audio", "id": 1, "codec": "aac", "selected": True}
    external = {"type": "audio", "id": 2, "codec": "flac", "selected": True,
                "external": True, "external-filename": sidecar}
    properties = {"idle-active": False, "path": media, "track-list": [external],
                  "time-pos": 2.0, "osd-dimensions": {"w": 800, "h": 600}}
    mpv = SimpleNamespace(_send=lambda command: {"error": "success", "data": properties.get(command[1])})
    old_target = {"kind": "program_pcm", "source_id": "old"}
    monkeypatch.setattr(host, "_audio_system", SimpleNamespace(snapshot=lambda: {"digital_target": old_target}))
    monkeypatch.setattr(host, "_detect_video_available", lambda: True)
    monkeypatch.setattr(host, "_real_adapter", adapter)
    monkeypatch.setattr(host, "_mpv", mpv)
    monkeypatch.setattr(host, "_mpv_proc", None)
    monkeypatch.setattr(host, "_mpv_observer", {"audio_epoch": 0})
    monkeypatch.setattr(host, "_session_generation", 17)
    show = {"media_path": media, "audio_path": sidecar}
    monkeypatch.setattr(host, "_session_show", show)
    monkeypatch.setattr(host, "_route_gate", False)
    monkeypatch.setattr(host, "MANAGED_PULSE_AUDIO", True)
    monkeypatch.setattr(host, "_observe_program_audio", lambda *_args, **_kwargs: None)
    monkeypatch.setattr(host, "_program_audio_observation", {})
    monkeypatch.setitem(host._state, "playback_state", "playing")
    adapter.configure({"role": "show", "mode": "auto", "show": show,
                       "program_playing": True, "video_generation": 17, "target": {"kind": "none"}})
    assert pipe.read_command()["target"] == {"kind": "none"}

    host.observe_media()
    assert adapter.command["target"]["path"] == sidecar
    assert pipe.read_command()["target"]["path"] == sidecar

    # A player that has fallen back to embedded audio cannot keep the old
    # file or adopt an unrelated snapshot from an earlier PA stream.
    properties["track-list"] = [embedded, dict(external, selected=False)]
    host.observe_media()
    assert adapter.command["target"] == {"kind": "none"}
    assert pipe.read_command()["target"] == {"kind": "none"}


def test_prepare_timeout_and_late_result_cannot_apply_a_replacement():
    from types import SimpleNamespace
    import pytest

    adapter = ManagedAdapter(profile_path="test", mpv_socket_path="test")
    process = SimpleNamespace(stdin=RecordingPipe(), poll=lambda: None)
    adapter.sender = process
    command = {"role":"music", "mode":"auto", "target":{"kind":"none"}}
    request = adapter.configure(command)
    assert process.stdin.read_command()["n"] == 1
    with pytest.raises(RuntimeError, match="did not become ready"):
        adapter.wait_applied(request, timeout=0)
    adapter.configure(command)
    assert adapter.status["role_phase"] == "fault"
    assert "did not become ready" in adapter.status["reason"]
    adapter.configure(dict(command, brightness_zero=True))
    assert process.stdin.read_command()["n"] == 2

    def reports():
        yield b'{"n":1,"role_phase":"applied","effective_role":"music"}'
        assert adapter.status["role_phase"] == "preparing"
        yield b'{"n":2,"role_phase":"applied","effective_role":"music"}'
        assert adapter.status["effective_role"] == "music"
        assert "reason" not in adapter.status
    process.stdout = reports()
    adapter._read(process)


def test_only_current_auto_release_report_notifies_host(monkeypatch):
    from types import SimpleNamespace
    from host_services import engine_adapter as host

    notified = []
    monkeypatch.setattr(host, "_reconcile_auto_release", lambda adapter, number: notified.append(number))
    adapter = ManagedAdapter(profile_path="test", mpv_socket_path="test")
    process = SimpleNamespace(stdin=RecordingPipe(), poll=lambda: None)
    adapter.sender = process
    adapter.configure({"role": "auto", "auto_release": 10})
    assert process.stdin.read_command()["n"] == 1
    adapter.configure({"role": "auto", "auto_release": 10, "brightness_zero": True})
    assert process.stdin.read_command()["n"] == 2
    process.stdout = iter([
        b'{"n":1,"role_phase":"applied","effective_role":"auto","auto_release_completed":10}',
        b'{"n":2,"role_phase":"applied","effective_role":"auto","auto_release_completed":9}',
        b'{"n":2,"role_phase":"fault","effective_role":"none","software_fault":true}',
        b'{"n":2,"role_phase":"applied","effective_role":"auto","auto_release_completed":10}',
    ])
    adapter._read(process)
    assert notified == [2, 2, 2]  # Current fault, matching completion, then stdout closure.


def test_program_audio_does_not_wait_for_managed_lighting_ready(tmp_path, monkeypatch):
    from concurrent.futures import ThreadPoolExecutor
    from threading import Event
    from unittest.mock import Mock

    from host_services import engine_adapter as host
    from host_services.control_preferences import ControlPreferences

    adapter = ManagedAdapter(profile_path="test", mpv_socket_path="test")
    monkeypatch.setattr(host, "_session_show", {"show_yaml": "show.yaml"})
    waiting, release = Event(), Event()

    def wait_applied(request, *, timeout):
        assert 0 < timeout <= 10
        waiting.set()
        assert release.wait(5)
        return True

    adapter.configure = lambda spec, *, wait=False: (1, None, spec["role"])
    adapter.wait_applied = wait_applied
    mpv = Mock()
    mpv._command.return_value = {"data": True}
    monkeypatch.setattr(host, "_mpv", mpv)
    monkeypatch.setattr(host, "_active_mpv", lambda: mpv)
    monkeypatch.setattr(host, "_real_adapter", adapter)
    monkeypatch.setattr(host, "_preferences", ControlPreferences(tmp_path))
    monkeypatch.setattr(host, "_audio_system", None)
    monkeypatch.setattr(host, "_lighting_error", None)
    monkeypatch.setattr(host, "_route_gate", False)
    monkeypatch.setattr(host, "_audio_pending", False)
    monkeypatch.setattr(host, "_state", dict(host._state, playback_state="paused", muted=False))
    with ThreadPoolExecutor() as pool:
        resume = pool.submit(host.playback_resume)
        try:
            assert waiting.wait(2)
            pool.submit(host.gate_program, True).result(timeout=1)
            assert pool.submit(host.audio_set, 0.35, None, 0).result(timeout=1)[1] is None
            mpv.resume.assert_not_called()
            mpv.set_mute.assert_called_once_with(True)
            mpv.set_volume.assert_called_once_with(0.35)
        finally:
            release.set()
        assert resume.result(timeout=2)[1] is None


def test_managed_seek_holds_old_frame_and_commits_new_position_before_resume(
    tmp_path, monkeypatch,
):
    from unittest.mock import Mock
    from host_services import engine_adapter as host
    from host_services.control_preferences import ControlPreferences

    adapter = ManagedAdapter(profile_path="test", mpv_socket_path="test")
    monkeypatch.setattr(host, "_session_show", {"show_yaml": "show.yaml"})
    adapter.command = {"role": "show", "seek_generation": 0,
                       "video_generation": host._session_generation}
    calls = []
    def configure(spec, *, wait=False):
        if spec != adapter.command or wait:
            calls.append(
                ("configure", spec["media_phase"], spec["seek_generation"], wait)
            )
        adapter.command = spec
        return spec

    adapter.configure = configure
    adapter.wait_applied = lambda spec, *, timeout: calls.append(("wait", spec["media_phase"])) or True
    mpv = Mock()
    mpv.pause.side_effect = lambda: calls.append("pause")
    mpv.seek.side_effect = lambda _: calls.append("seek")
    mpv.resume.side_effect = lambda: calls.append("resume")
    seeking = iter((True, False))

    def read(command):
        if command[-1] == "seeking":
            active = next(seeking)
            calls.append(("seeking", active))
            return {"error": "success", "data": active}
        return {"error": "success", "data": 1.234}

    mpv._send.side_effect = read
    monkeypatch.setattr(host, "_active_mpv", lambda: mpv)
    monkeypatch.setattr(host, "_real_adapter", adapter)
    monkeypatch.setattr(host, "_preferences", ControlPreferences(tmp_path))
    monkeypatch.setattr(host, "_audio_system", None)
    monkeypatch.setattr(host, "_lighting_error", None)
    monkeypatch.setattr(host, "_state", dict(host._state, playback_state="playing"))

    data, error = host.playback_seek(1234)
    assert error is None and data["position_ms"] == 1234
    assert calls == [
        "pause", ("configure", "seeking", 1, False), "seek",
        ("seeking", True), ("seeking", False),
        ("configure", "ready", 1, False), ("wait", "ready"), "resume",
    ]


def test_same_child_confirms_role_switches_then_shuts_down(tmp_path):
    template = Path("config/profiles/rk3588-host-service.yaml")
    config = yaml.safe_load(template.read_text(encoding="utf-8"))
    config["outputs"]["mode"] = "memory"
    profile = tmp_path / "profiles" / "memory.yaml"
    profile.parent.mkdir()
    for name in ("system.yaml", "layout.yaml", "effects.yaml", "outputs.yaml"):
        copyfile(template.parent.parent / name, tmp_path / name)
    profile.write_text(yaml.safe_dump(config), encoding="utf-8")
    adapter = ManagedAdapter(profile_path=str(profile), mpv_socket_path="unused")
    spec = {
        "role": "music",
        "role_on_video_end": "none",
        "show": None,
        "mode": "auto",
        "target": {"kind": "none"},
        "video_generation": 1,
        "seek_generation": 0,
        "targets": [],
    }
    try:
        adapter.configure(spec, wait=True)
        first = adapter.sender
        assert adapter.status["effective_role"] == "music"
        sequence = adapter.status["frame_seq"]
        adapter.configure(
            dict(
                spec,
                role="manual",
                targets=[
                    {"target_id": "strip_12", "color": [0.4, 0.2, 0.1]},
                ],
            ),
            wait=True,
        )
        assert adapter.sender is first
        assert adapter.status["role_phase"] == "applied"
        assert adapter.status["effective_role"] == "manual"
        assert adapter.status["frame_seq"] > sequence
        adapter.configure(dict(spec, role="none"), wait=True)
        assert first.poll() == 0
        assert adapter.sender is None
        assert adapter.status["role_phase"] == "idle"
    finally:
        adapter.shutdown()
    adapter.shutdown()
    assert adapter.sender is None
    assert adapter.status["role_phase"] == "idle"
    with pytest.raises(RuntimeError, match="adapter is closed"):
        adapter.configure(spec)


def test_zero_nodes_then_address_replacement_keep_sender_and_sequence(tmp_path):
    template = Path("config/profiles/rk3588-host-service.yaml")
    config = yaml.safe_load(template.read_text(encoding="utf-8"))
    config["outputs"]["mode"] = "memory"
    profile = tmp_path / "profiles" / "memory.yaml"
    profile.parent.mkdir()
    for name in ("system.yaml", "layout.yaml", "effects.yaml", "outputs.yaml"):
        copyfile(template.parent.parent / name, tmp_path / name)
    profile.write_text(yaml.safe_dump(config), encoding="utf-8")
    adapter = ManagedAdapter(profile_path=str(profile), mpv_socket_path="unused")
    spec = dict(
        role="music", role_on_video_end="none", show=None, mode="auto",
        target={"kind": "none"}, video_generation=1, seek_generation=0, targets=[],
    )
    try:
        adapter.set_ddp_destinations({})
        adapter.configure(spec, wait=True)
        sender = adapter.sender
        assert adapter.status["node_submissions"] == {}
        baseline = adapter.status["frame_seq"]
        for destinations in ({"1": "127.0.0.1"}, {"1": "127.0.0.2"}, {}):
            adapter.set_ddp_destinations(destinations)
            with adapter.changed:
                assert adapter.changed.wait_for(
                    lambda: adapter.status.get("frame_seq", 0) > baseline and
                    {node: attempt["host"] for node, attempt in
                     adapter.status["node_submissions"].items()} == destinations,
                    timeout=5,
                ), adapter.status
                baseline = adapter.status["frame_seq"]
                assert adapter.sender is sender
                assert adapter.status["effective_role"] == "music"
    finally:
        adapter.shutdown()


def test_terminal_sender_report_replaces_previous_runtime_and_node_facts(monkeypatch):
    import json
    from types import SimpleNamespace
    from host_services import engine_adapter as host

    monkeypatch.setattr(host, "_record_ddp_submissions", lambda message: None)
    adapter = ManagedAdapter("unused", "unused")
    adapter.number = 1
    process = SimpleNamespace(stdout=iter(map(json.dumps, (
        {"n": 1, "role_phase": "applied", "effective_role": "show",
         "runtime": {"media_phase": "playing"}, "audio": {"effective": "file"},
         "node_submissions": {"1": {"submitted": True}}},
        {"n": 1, "role_phase": "idle", "effective_role": "none"},
    ))))
    adapter.sender = process
    adapter._read(process)

    assert adapter.status["effective_role"] == "none"
    assert "runtime" not in adapter.status
    assert "audio" not in adapter.status
    assert "node_submissions" not in adapter.status


def test_route_changes_do_not_present_old_node_success_as_current(monkeypatch):
    from types import SimpleNamespace
    from host_services import engine_adapter as host

    monkeypatch.setattr(host, "_record_ddp_submissions", lambda message: None)
    adapter = ManagedAdapter("unused", "unused")
    process = SimpleNamespace(stdin=RecordingPipe(), poll=lambda: None)
    adapter.sender = process
    adapter.set_ddp_destinations({"1": "127.0.0.1"})
    adapter.configure({"role": "music"})
    assert process.stdin.read_command()["ddp_destinations"] == {"1": "127.0.0.1"}
    record = {"n": 1, "role_phase": "applied", "effective_role": "music",
              "runtime": {"ddp_submitted_at": 1.0}, "node_submissions": {
                  "1": {"host": "127.0.0.1", "submitted": True},
              }}

    def reports():
        yield json.dumps(record)
        assert adapter.status["node_submissions"]["1"]["submitted"]
        adapter.set_ddp_destinations({"1": "127.0.0.2"})
        assert not adapter.status.get("node_submissions")
        assert adapter.status["runtime"]["ddp_submitted_at"] is None
        yield json.dumps(record)
        assert not adapter.status.get("node_submissions")
        assert adapter.status["runtime"]["ddp_submitted_at"] is None

    process.stdout = reports()
    adapter._read(process)


def test_off_can_enter_while_media_session_lock_is_occupied(monkeypatch):
    from types import SimpleNamespace
    from fastapi import FastAPI
    from fastapi.testclient import TestClient
    from host_services import engine_adapter as host
    from host_services.control_preferences import ControlPreferences
    from host_services.routers.control import router

    specs = []
    replied = Event()
    replies = []
    app = FastAPI()
    app.include_router(router)
    client = TestClient(app)

    def request_off():
        replies.append(client.put("/control/lighting", json={"intent": "off"}))
        replied.set()

    monkeypatch.setattr(host, "ENGINE_ADAPTER", "mock")
    monkeypatch.setattr(host, "_preferences", ControlPreferences(None))
    monkeypatch.setattr(host, "_real_adapter", SimpleNamespace(seek_generation=0, configure=specs.append, status={}))
    monkeypatch.setattr(host, "_audio_system", None)
    worker = Thread(target=request_off)
    with host._session_lock:
        worker.start()
        accepted_before_release = replied.wait(0.5)
    worker.join(2)
    assert not worker.is_alive()
    assert accepted_before_release
    assert replies[0].status_code == 200
    assert replies[0].json()["data"]["lighting"]["intent"] == "off"
    assert specs[0]["role"] == "none"


def test_off_can_be_recorded_before_a_slow_sender_pipe_drains(monkeypatch):
    import json
    from types import SimpleNamespace

    writing = Event()
    release = Event()
    off_returned = Event()
    off_written = Event()
    closed = Event()

    class Pipe:
        def write(self, payload):
            if json.loads(payload).get("role") == "none":
                off_written.set()
            else:
                writing.set()
                assert release.wait(3)
            return len(payload)

        def flush(self):
            pass

        def close(self):
            closed.set()

    def reap(*, timeout):
        assert off_written.is_set() or closed.is_set()
        closed.set()
        return 0

    adapter = ManagedAdapter("unused", "unused")
    adapter.sender = SimpleNamespace(stdin=Pipe(), wait=reap, poll=lambda: 0 if closed.is_set() else None)

    def submit_off():
        adapter.configure({"role": "none"})
        off_returned.set()

    on = Thread(target=adapter.configure, args=({"role": "manual"},))
    off = Thread(target=submit_off)
    on.start()
    assert writing.wait(2)
    off.start()
    try:
        accepted_before_release = off_returned.wait(0.35)
    finally:
        release.set()
        on.join(3)
        off.join(3)
    assert accepted_before_release
    assert off_written.wait(2)
    assert closed.wait(2)
    adapter.shutdown()


def test_expected_eof_of_retiring_sender_does_not_fail_a_queued_enable(monkeypatch):
    from types import SimpleNamespace

    release = Event()
    old_pipe, new_pipe = RecordingPipe(), RecordingPipe()

    def old_wait(*, timeout):
        assert release.wait(3)
        return 0

    old = SimpleNamespace(stdin=old_pipe, stdout=iter(()), poll=lambda: None, wait=old_wait)
    new = SimpleNamespace(stdin=new_pipe, poll=lambda: None, wait=lambda **kwargs: 0)
    adapter = ManagedAdapter("unused", "unused")
    adapter.sender = old

    def spawn():
        with adapter.changed:
            adapter.sender = new
        return new

    monkeypatch.setattr(adapter, "_spawn", spawn)
    try:
        adapter.configure({"role": "manual"})
        assert old_pipe.read_command()["n"] == 1
        adapter.configure({"role": "none"})
        assert old_pipe.read_command()["role"] == "none"
        adapter.configure({"role": "music"})

        adapter._read(old)

        assert adapter.status["role_phase"] == "preparing"
        assert adapter.status["n"] == 3
    finally:
        release.set()
        assert new_pipe.read_command()["role"] == "music"
        adapter.shutdown()


def test_concurrent_target_edit_cannot_reenable_explicit_off(monkeypatch):
    from threading import current_thread
    from host_services import engine_adapter as host
    from host_services.control_preferences import ControlPreferences

    read_intent, release_read, off_accepted = Event(), Event(), Event()

    class PausedRead(dict):
        def __getitem__(self, key):
            value = super().__getitem__(key)
            if key == "intent" and current_thread().name == "target-edit" and not read_intent.is_set():
                read_intent.set()
                assert release_read.wait(2)
            return value

    preferences = ControlPreferences(None)
    preferences.data = PausedRead(preferences.data)
    monkeypatch.setattr(host, "_preferences", preferences)
    monkeypatch.setattr(host, "_real_adapter", None)
    target = "strip_12"
    monkeypatch.setattr(host, "_valid_target_ids", {target})

    def off():
        host.control_intent("off", None)
        off_accepted.set()

    edit = Thread(name="target-edit", target=host._save_manual_targets,
                  args=({target: {"target_id": target, "color": [0, 0, 1]}},))
    turn_off = Thread(target=off)
    edit.start()
    try:
        assert read_intent.wait(1)
        turn_off.start()
        off_accepted.wait(0.2)
    finally:
        release_read.set()
        edit.join(2)
        turn_off.join(2)
    assert off_accepted.is_set()
    assert preferences.data["intent"] == "off"
    assert preferences.data["targets"][target]["color"] == [0, 0, 1]


def test_operation_application_survives_an_unrelated_source_refresh(monkeypatch):
    from types import SimpleNamespace

    adapter = ManagedAdapter("unused", "unused")
    pipe = RecordingPipe()
    process = SimpleNamespace(stdin=pipe, poll=lambda: None)
    adapter.sender = process
    spec = {"role": "show", "operation_id": 15, "target": {"kind": "none"}}
    request = adapter.configure(spec)
    assert pipe.read_command()["n"] == 1
    adapter.configure(dict(spec, target={"kind": "phone_pcm"}))
    assert pipe.read_command()["n"] == 2

    def reports():
        yield b'{"n":1,"operation_id":15,"role_phase":"applied","effective_role":"show"}'
        assert adapter.wait_applied(request, timeout=0)
        assert adapter.status["role_phase"] == "preparing"

    process.stdout = reports()
    adapter._read(process)


def _playback_with_show_wait(monkeypatch, wait):
    from unittest.mock import Mock
    from host_services import engine_adapter as host
    from host_services.control_preferences import ControlPreferences

    adapter = ManagedAdapter("unused", "unused")
    adapter.configure = lambda spec, *, wait=False: spec
    adapter.wait_applied = wait
    player = Mock()

    def property_read(command):
        return {"error": "success", "data": False if command[-1] == "seeking" else 1.25}

    player._send.side_effect = property_read
    monkeypatch.setattr(host, "_state", dict(host._state, playback_state="playing", show_id="p",
                                            position_ms=400, duration_ms=4000))
    monkeypatch.setattr(host, "_session_show", {"show_id": "p", "show_yaml": "p.yaml"})
    monkeypatch.setattr(host, "_mpv", player)
    monkeypatch.setattr(host, "_mpv_proc", None)
    monkeypatch.setattr(host, "_mpv_observer", None)
    monkeypatch.setattr(host, "_real_adapter", adapter)
    monkeypatch.setattr(host, "_active_mpv", lambda: player)
    monkeypatch.setattr(host, "_preferences", ControlPreferences(None))
    monkeypatch.setattr(host, "_audio_system", None)
    return host, player


def test_confirmed_seek_with_failed_show_stays_paused_and_returns_error(monkeypatch):
    from host_services.managed_adapter import EnginePreparationError

    def fail(_request, *_args, **_kwargs):
        raise EnginePreparationError("invalid Show frame")

    host, player = _playback_with_show_wait(monkeypatch, fail)
    data, error = host.playback_seek(1250)

    assert data is None and error == "ENGINE_UNAVAILABLE"
    assert host.get_playback_state()["position_ms"] == 1250
    assert host.get_playback_state()["playback_state"] == "paused"
    player.pause.assert_called_once()
    player.seek.assert_called_once_with(1.25)
    player.resume.assert_not_called()
    player.stop.assert_not_called()


def test_stop_can_overtake_seek_waiting_for_a_show_frame(monkeypatch):
    from concurrent.futures import ThreadPoolExecutor

    entered, release, stopped = Event(), Event(), Event()

    def wait(_request, *_args, **_kwargs):
        entered.set()
        assert release.wait(3)
        return True

    host, player = _playback_with_show_wait(monkeypatch, wait)
    player.stop.side_effect = stopped.set
    with ThreadPoolExecutor(max_workers=2) as workers:
        seek = workers.submit(host.playback_seek, 1250)
        assert entered.wait(2)
        stop = workers.submit(host.playback_stop)
        try:
            stop_overtook_seek = stopped.wait(0.5)
        finally:
            release.set()
        assert stop.result(2)[1] is None
        assert seek.result(2)[1] is not None
    assert stop_overtook_seek
    player.resume.assert_not_called()


def test_stop_reports_async_sender_retirement_failure_after_stopping_media(monkeypatch):
    from types import SimpleNamespace
    from unittest.mock import Mock
    from host_services import engine_adapter as host
    from host_services.control_preferences import ControlPreferences

    adapter = ManagedAdapter("unused", "unused")
    process = SimpleNamespace(stdin=RecordingPipe(), poll=lambda: None)
    adapter.sender = process
    stopped = Event()
    player = Mock()
    player.stop.side_effect = stopped.set

    def refuse_retirement(_process):
        assert stopped.wait(2)
        raise OSError("sender retirement refused")

    monkeypatch.setattr(adapter, "_reap_sender", refuse_retirement)
    monkeypatch.setattr("host_services.managed_adapter._kill_proc", lambda *args: None)
    monkeypatch.setattr(host, "_state", dict(host._state, playback_state="playing", show_id="show"))
    monkeypatch.setattr(host, "_session_show", {"show_id": "show", "show_yaml": "show.yaml"})
    monkeypatch.setattr(host, "_mpv_observer", None)
    monkeypatch.setattr(host, "_mpv", player)
    monkeypatch.setattr(host, "_mpv_proc", None)
    monkeypatch.setattr(host, "_audio_system", None)
    monkeypatch.setattr(host, "_real_adapter", adapter)
    monkeypatch.setattr(host, "_preferences", ControlPreferences(None))

    assert host.playback_stop() == (None, "ENGINE_UNAVAILABLE")
    assert stopped.is_set()
    assert process.stdin.read_command()["role"] == "none"


def test_resume_during_seek_fence_uses_confirmed_current_position(monkeypatch):
    ready_commands = []

    def wait(spec, *, timeout):
        ready_commands.append(spec)
        assert spec["media_phase"] == "ready"
        return True

    host, player = _playback_with_show_wait(monkeypatch, wait)
    monkeypatch.setattr(host, "_media_output_phase", (host._session_generation, "seeking"))
    monkeypatch.setitem(host._state, "playback_state", "paused")

    data, error = host.playback_resume()

    assert error is None and data["position_ms"] == 1250
    assert len(ready_commands) == 1
    player.resume.assert_called_once()
