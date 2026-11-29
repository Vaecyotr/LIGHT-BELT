"""The updater consumes the actual public status envelope."""
import json
from pathlib import Path
import subprocess
import sys

from fastapi.testclient import TestClient

from host_services.main import app

ROOT = Path(__file__).resolve().parents[1]


def test_status_exposes_frozen_running_identity(monkeypatch):
    with TestClient(app) as client:
        before = client.get('/api/v1/status').json()['data']
        assert len(before['commit']) == 40
        assert isinstance(before['ready'], bool)
        assert isinstance(before['source_clean'], bool)
        monkeypatch.setattr(subprocess, 'check_output', lambda *args, **kwargs: b'b' * 40)
        after = client.get('/api/v1/status').json()['data']
        assert after['commit'] == before['commit']


def test_real_adapter_initialization_failure_blocks_readiness(monkeypatch):
    from host_services import config, engine_adapter, managed_adapter
    attempts = []

    def fail_adapter(**_kwargs):
        attempts.append(True)
        raise RuntimeError('adapter initialization failed')

    monkeypatch.setattr(engine_adapter, 'ENGINE_ADAPTER', 'real')
    monkeypatch.setattr(engine_adapter, '_real_adapter', None)
    monkeypatch.setattr(engine_adapter, 'ENGINE_PROFILE_PATH', str(config.WLED_TEMPLATE_PROFILE))
    monkeypatch.setattr(engine_adapter, '_refresh_wled_profile', lambda **_kwargs: set())
    monkeypatch.setattr(managed_adapter, 'ManagedAdapter', fail_adapter)
    with TestClient(app) as client:
        data = client.get('/api/v1/status').json()['data']
        assert data['ready'] is False
        assert attempts == [True]
        assert app.state.device_probe_task is None


def test_status_identity_is_captured_from_a_clean_checkout(tmp_path):
    from host_services.runtime_health import capture_identity
    subprocess.run(['git', 'init', str(tmp_path)], check=True, capture_output=True)
    (tmp_path / 'source.txt').write_text('before', encoding='utf-8')
    subprocess.run(['git', '-C', str(tmp_path), 'add', 'source.txt'], check=True)
    subprocess.run(['git', '-C', str(tmp_path), '-c', 'user.name=Fixture', '-c', 'user.email=fixture@example.invalid',
                    'commit', '-m', 'fixture'], check=True, capture_output=True)
    identity = capture_identity(tmp_path)
    assert identity['source_clean'] is True
    (tmp_path / 'source.txt').write_text('after', encoding='utf-8')
    assert identity['source_clean'] is True
    assert capture_identity(tmp_path)['source_clean'] is False


def test_shared_health_accepts_real_status_shape_and_rejects_unready_or_wrong_instance():
    validator = ROOT / "host_services/runtime_health.py"
    with TestClient(app) as client:
        payload = client.get('/api/v1/status').json()
    expected = payload['data']['commit']
    payload['data'].update(adapter='real', ready=True, source_clean=True)

    def check(value, want=expected):
        return subprocess.run([sys.executable, str(validator), "--host-status", want],
                              input=json.dumps(value),
                              text=True, capture_output=True).returncode

    assert check(payload) == 0
    assert check(payload, 'b' * 40 if expected != 'b' * 40 else 'a' * 40) != 0
    for field, value in [('ready', False), ('source_clean', False), ('adapter', 'mock')]:
        broken = json.loads(json.dumps(payload))
        broken['data'][field] = value
        assert check(broken) != 0
    assert check({'commit': expected}) != 0
    assert check({'ok': False, 'data': payload['data']}) != 0


def test_installer_health_accepts_headless_and_requires_versioned_running_contract():
    from host_services import runtime_health

    with TestClient(app) as client:
        payload = client.get("/api/v1/status").json()
    data = payload["data"]
    data.update(adapter="real", ready=True, source_clean=True, display={
        "graphical_session": True, "compositor_output": False,
        "physical_connection": "disconnected", "mpv_ipc": False, "mpv_vo": False,
    })
    check = subprocess.run(
        [sys.executable, str(Path(runtime_health.__file__)), "--host-status", data["commit"]],
        input=json.dumps(payload), text=True, capture_output=True,
    )
    assert check.returncode == 0, check.stderr
    assert "software_health_version" in data
    data.pop("software_health_version")
    rejected = subprocess.run(
        check.args, input=json.dumps(payload), text=True, capture_output=True,
    )
    assert rejected.returncode == 1, rejected.stderr


def test_program_audio_acceptance_rejects_wrong_sink_and_silent_stream():
    from host_services.runtime_health import program_output_ready

    output = {"available": True, "index": 7, "sink": "rt5616", "muted": False, "volume_positive": True}
    stream = {"pid": 12, "sink_index": 7, "index": 31, "muted": False, "corked": False,
              "volume_positive": True, "pa_generation": 0, "flow_generation": 1}
    program = {
        "pid": 12, "mpv_backend": "pulse", "mpv_audio_device": "pulse/rt5616",
        "has_audio_track": True, "route_verified": True, "gate_requested": False,
        "mpv_muted": False, "mpv_volume": 0.6, "pulse_muted": False, "pulse_volume": 100,
        "pulse_stream": stream, "observation_age_ms": 20, "mpv_paused": False,
    }
    payload = {"ok": True, "data": {
        "video": {"state": "playing", "volume": 0.6, "user_muted": False},
        "speaker": {"kind": "program"}, "audio_output": output, "program_audio": program,
    }}

    assert program_output_ready(payload)
    for record, field, invalid in (
        (stream, "volume_positive", False), (stream, "volume_positive", None),
        (stream, "index", -1), (stream, "pa_generation", None),
        (program, "mpv_paused", True), (program, "observation_age_ms", -1),
        (program, "observation_age_ms", float("nan")), (program, "observation_age_ms", 3001),
        (program, "pulse_volume", True), (program, "pulse_volume", 99.9),
        (program, "mpv_volume", float("inf")),
    ):
        original = record[field]
        record[field] = invalid
        assert not program_output_ready(payload), field
        record[field] = original
    program["pulse_volume"] = 99.999
    assert program_output_ready(payload)
    stream["sink_index"] = 8
    assert not program_output_ready(payload)
    stream.update(sink_index=7, muted=True)
    assert not program_output_ready(payload)
    stream["muted"] = False
    output["volume_positive"] = False
    assert not program_output_ready(payload)
    assert not program_output_ready({"ok": True, "data": {"audio_output_available": True}})
