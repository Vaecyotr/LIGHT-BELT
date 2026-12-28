import json
import socket
import sys
import time
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path
from threading import Thread

import pytest
import yaml

from host_services import engine_adapter as host
from host_services.control_preferences import ControlPreferences
from host_services.managed_adapter import ManagedAdapter
from host_services.wled_brightness import WledManagement
from light_engine.config import Config


def wait_until(check, seconds=12):
    deadline = time.monotonic() + seconds
    while time.monotonic() < deadline:
        if check():
            return
        time.sleep(0.03)
    raise AssertionError("未观察到预期状态")


@pytest.fixture
def local_host(tmp_path, monkeypatch):
    # 只把生产布局的一个目的地接到本机随机端口，不启动设备发现或 HTTP 写入。
    with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as receiver:
        receiver.bind(("127.0.0.1", 0))
        receiver.settimeout(0.2)
        address, port = receiver.getsockname()
        profile = Config(host.WLED_TEMPLATE_PROFILE).to_dict()
        profile["outputs"]["ddp"]["port"] = port
        for i, node in enumerate(profile["layout"]["digital_nodes"]):
            node.update(enabled=i == 0, host=f"127.0.0.{i + 1}")
        path = tmp_path / "local.yaml"
        path.write_text(yaml.safe_dump(profile), encoding="utf-8")
        adapter = ManagedAdapter(str(path), str(tmp_path / "absent.sock"))
        definition = tmp_path / "independent.yaml"
        definition.write_bytes(Path("assets/altitude-adapt/altitude-adapt.yaml").read_bytes())
        ids, _, devices = host._load_layout_vocab(path)
        assert [d["host"] for d in devices if d.get("enabled")] == [address]
        for key, value in {
            "ENGINE_ADAPTER": "real", "ENGINE_PROFILE_PATH": str(path), "_devices": devices,
            "_real_adapter": adapter, "_preferences": ControlPreferences(tmp_path),
            "_state": dict(host._state, playback_state="stopped", show_id=None),
            "_valid_target_ids": ids, "_mpv": None, "_mpv_proc": None, "_mpv_observer": None,
            "_session_show": None, "_audio_system": None, "_playback_operation": None,
            "_media_output_phase": None, "_session_generation": 0,
            "_shows": [{"show_id": "standalone", "show_yaml": str(definition), "media_path": None}],
            "_wled_management": WledManagement(1), "_lighting_error": None,
        }.items():
            monkeypatch.setattr(host, key, value)
        try:
            yield receiver, adapter
        finally:
            adapter.shutdown()


def test_independent_show_uses_own_clock_and_emits_real_ddp(local_host):
    receiver, adapter = local_host
    result, error = host.playback_play("standalone", 5000)
    assert error is None and result["duration_ms"] == 120000
    assert host._mpv is None

    def lit():
        try:
            return any(receiver.recv(4096)[10:])
        except TimeoutError:
            return False

    wait_until(lit)
    wait_until(lambda: host.get_playback_state()["position_ms"] > 5100)
    paused, error = host.playback_pause()
    assert error is None
    time.sleep(0.12)
    assert host.get_state()["position_ms"] == paused["position_ms"]
    assert host.playback_seek(23000)[1] is None
    assert host.get_playback_state()["position_ms"] == 23000
    # 暂停期间真实终止发送进程，重新建立后应仍是此节目、此位置，不能从零开始。
    sender = adapter.sender
    sender.kill()
    sender.wait(timeout=5)
    wait_until(lambda: adapter.status["role_phase"] == "fault")
    adapter.recover_sender()
    wait_until(lambda: adapter.status["role_phase"] == "applied")
    assert adapter.sender is not sender
    assert adapter.status["runtime"]["media_position_s"] == 23
    assert adapter.status["runtime"]["media_phase"] == "paused"
    assert host.playback_resume()[1] is None
    wait_until(lambda: host.get_playback_state()["position_ms"] > 23100)
    assert host.playback_stop()[1] is None
    assert host.get_state()["position_ms"] == 0
    assert adapter.sender is None


def test_sender_creation_failure_recovers_same_intent_and_respects_off(local_host, tmp_path):
    receiver, adapter = local_host
    adapter._python = str(tmp_path / "missing-python")
    host._set_manual_target("all", "static", [1, 0, 0])
    host._reconcile_lighting()
    wait_until(lambda: adapter.status["role_phase"] == "fault")
    assert adapter.sender is None
    adapter._python = sys.executable
    adapter.recover_sender()
    wait_until(lambda: adapter.status["role_phase"] == "applied")
    payload = receiver.recv(4096)[10:]
    assert any(payload[::3]) and not any(payload[1::3]) and not any(payload[2::3])
    host.control_intent("off", None)
    wait_until(lambda: adapter.sender is None)
    adapter.recover_sender()
    assert adapter.command["role"] == "none" and adapter.sender is None


def test_valid_targets_survive_retirement_and_unwritable_settings(local_host, tmp_path):
    active = next(t for t in host._valid_target_ids if t.startswith("strip_"))
    path = tmp_path / "preferences.json"
    path.write_text(json.dumps({"intent": "manual", "targets": {
        active: {"target_id": active}, "retired": {"target_id": "retired"}}}), encoding="utf-8")
    prefs = host._preferences = ControlPreferences(tmp_path)
    assert prefs.data["intent"] == "manual" and set(prefs.data["targets"]) == {active}
    assert "retired" in prefs.recovery_error
    # 普通文件不能作为目录，触发真实写失败。
    prefs.path = path / "unwritable"
    assert host.audio_set(0.1, True, 0)[1] is None
    assert host.brightness_scale_set(0, 0)[0]["preferences_saved"] is False
    assert prefs.data["muted"] and prefs.data["volume"] == 0.1
    assert prefs.data["brightness"] == 0 and not prefs.saved and prefs.persistence_error
    prefs.path = path
    host.brightness_scale_set(0.25, 0)
    assert ControlPreferences(tmp_path).data == prefs.data

def test_wall_clock_correction_keeps_current_endpoint_only(local_host):
    device = next(d for d in host._devices if d["enabled"])
    node = device["device_id"].removeprefix("node_")
    for stamp, address in [(999999, device["host"]), (1000, device["host"]), (1200, "192.0.2.20")]:
        host._record_ddp_submissions({"submitted_ms": stamp, "node_submissions": {
            node: {"host": address, "submitted": True},
        }})
    current = next(d for d in host.get_state()["devices"] if d["device_id"] == device["device_id"])
    assert current["last_output_ms"] == 1000


def test_partial_or_incomplete_off_readback_is_not_whole_cabin_confirmation(local_host):
    class Receiver(BaseHTTPRequestHandler):
        def do_POST(self):
            body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
            assert self.path == "/json/state"
            self.server.state = {"on": body["on"]}
            self.server.info = {"ver": "local", "live": body["live"]}
            self.send_response(200)
            self.end_headers()

        def do_GET(self):
            assert self.path == "/json/si"
            self.send_response(200)
            self.end_headers()
            self.wfile.write(json.dumps({"state": self.server.state, "info": self.server.info}).encode())

    with HTTPServer(("127.0.0.1", 0), Receiver) as server:
        worker = Thread(target=server.serve_forever)
        worker.start()
        device = next(d for d in host._devices if d["enabled"])
        device["host"] = "127.0.0.1:" + str(server.server_port)
        management = host._wled_management
        management.start()
        try:
            host.control_intent("off", None)
            wait_until(lambda: management.status()[1])
            assert host.control_snapshot()["lighting"]["off_status"] == "unknown"
            host._devices = [device]
            assert host.control_snapshot()["lighting"]["off_status"] == "confirmed"
            # 缺少实时状态时，不能延用上次确认。随后由同一条路径重读。
            server.info.pop("live")
            management.observe(management.confirmed(), {device["host"]: {"info": server.info, "state": server.state}})
            wait_until(lambda: "live" in server.info and management.status()[1])
            assert host.control_snapshot()["lighting"]["off_status"] == "confirmed"
        finally:
            management.close()
            server.shutdown()
            worker.join()


def test_unconfigured_mic_preserves_current_mode(local_host, monkeypatch):
    monkeypatch.delenv("LIGHT_BELT_MIC_SENDER", raising=False)
    with pytest.raises(ValueError):
        host.control_mode("mic")
    assert host.control_snapshot()["analysis"]["mode"] == "auto"


def test_off_wins_over_failed_start(local_host, tmp_path):
    _, adapter = local_host
    adapter._python = str(tmp_path / "missing-python")
    host._set_manual_target("all", "static", [0, 1, 0])
    host._reconcile_lighting()
    wait_until(lambda: adapter.status["role_phase"] == "fault")
    host.control_intent("off", None)
    adapter._python = sys.executable
    adapter.recover_sender()
    wait_until(lambda: adapter.status["role_phase"] == "idle")
    assert adapter.sender is None and adapter.command["role"] == "none"
