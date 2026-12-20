import json
import threading
from concurrent.futures import ThreadPoolExecutor
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import pytest
from fastapi.testclient import TestClient

from host_services.main import app


LIGHT = "/api/v1/peripherals/illumination/power"
MOTOR = "/api/v1/peripherals/vibrator/power"


class Output(BaseHTTPRequestHandler):
    def do_GET(self):
        self.respond(None)

    def do_PUT(self):
        body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
        self.respond(body["on"])

    def respond(self, value):
        device = self.server
        device.requests.append((self.command, self.path, value))
        if value is not None and device.apply:
            device.on = value
        if self.command in device.hold:
            device.started.set()
            device.release.wait(5)
            return
        data = device.raw if device.raw is not None else json.dumps({"on": device.on}).encode()
        self.send_response(device.status)
        self.send_header("Content-Length", str(len(data) + device.missing_bytes))
        self.end_headers()
        self.wfile.write(data)


@pytest.fixture
def devices(monkeypatch, tmp_path):
    monkeypatch.setenv("LIGHT_BELT_CONTROL_DIR", str(tmp_path))
    servers = []
    try:
        for name in ("ILLUMINATION", "VIBRATOR"):
            server = ThreadingHTTPServer(("127.0.0.1", 0), Output)
            server.on = False
            server.apply = True
            server.raw = None
            server.missing_bytes = 0
            server.status = 200
            server.requests = []
            server.hold = set()
            server.started = threading.Event()
            server.release = threading.Event()
            server.worker = threading.Thread(target=server.serve_forever, args=(0.02,))
            server.worker.start()
            servers.append(server)
            monkeypatch.setenv(f"LIGHT_BELT_{name}_IP", "127.0.0.1")
            monkeypatch.setenv(f"LIGHT_BELT_{name}_PORT", str(server.server_port))
        yield servers
    finally:
        for server in servers:
            server.release.set()
            server.shutdown()
            server.server_close()
            server.worker.join()


def test_switches(devices):
    with TestClient(app) as client:
        for index, path in enumerate((LIGHT, MOTOR)):
            output = devices[index]
            other = devices[1 - index]
            other.requests.clear()
            for value in (True, True, False, False):
                response = client.put(path, json={"on": value}, headers={"X-Request-Id": "switch"})
                assert response.json() == {"ok": True, "request_id": "switch", "data": {"on": value}}
                assert output.on is value
            output.on = True
            assert client.get(path).json()["data"]["on"] is True
            assert output.requests == [
                ("PUT", "/api/power", flag) for flag in (True, True, False, False)
            ] + [("GET", "/api/power", None)]
            assert not other.requests


@pytest.mark.parametrize("value", [None, "true", 1, 0, [], {}])
def test_invalid(devices, value):
    client = TestClient(app)
    for body in ({"on": value}, {}, {"on": True, "url": "http://localhost"}):
        assert client.put(LIGHT, json=body).status_code == 400
    assert client.get("/api/v1/peripherals/all/power").status_code == 404
    assert not any(d.requests for d in devices)


def test_config(devices, monkeypatch):
    monkeypatch.delenv("LIGHT_BELT_ILLUMINATION_IP")
    monkeypatch.delenv("LIGHT_BELT_ILLUMINATION_PORT")
    with TestClient(app) as client:
        assert client.get(LIGHT).json()["error"]["code"] == "DEVICE_NOT_CONFIGURED"
        assert client.get(MOTOR).status_code == 200
        for ip, port in [("bad", "80"), ("127.0.0.1", "65536"), ("127.0.0.1", "x")]:
            monkeypatch.setenv("LIGHT_BELT_ILLUMINATION_IP", ip)
            monkeypatch.setenv("LIGHT_BELT_ILLUMINATION_PORT", port)
            assert client.get(LIGHT).status_code == 503
            assert client.get(MOTOR).status_code == 200
        assert not devices[0].requests


@pytest.mark.parametrize("apply,hold_get,status,on", [
    (True, False, 200, True), (False, False, 409, False), (True, True, 504, None),
])
def test_timeout(devices, apply, hold_get, status, on):
    motor = devices[1]
    motor.apply = apply
    motor.hold = {"PUT", "GET"} if hold_get else {"PUT"}
    with TestClient(app) as client, ThreadPoolExecutor() as pool:
        action = pool.submit(client.put, MOTOR, json={"on": True})
        assert motor.started.wait(2)
        assert client.get(LIGHT).status_code == 200
        assert client.get("/api/v1/state").status_code == 200
        assert not action.done()
        result = action.result(timeout=4)
        assert result.status_code == status
        body = result.json()
        assert (body["data"] if body["ok"] else body["error"]["details"])["on"] is on
        assert [r[0] for r in motor.requests] == ["PUT", "GET"]
        motor.hold.clear()
        motor.release.set()
        assert client.get(MOTOR).json()["data"]["on"] is apply
        assert [r[0] for r in motor.requests] == ["PUT", "GET", "GET"]


@pytest.mark.parametrize("raw", [
    b"bad", b"{}", b'{"on":1}', b'{"on":"false"}', b'{"on":null}',
    pytest.param(b'{"on":true}' + b" " * 1024, id="oversized"),
])
def test_bad_feedback(devices, raw):
    devices[0].raw = raw
    with TestClient(app) as client:
        assert client.put(LIGHT, json={"on": True}).status_code == 502
        devices[0].raw = None
        assert client.get(LIGHT).json()["data"]["on"] is True


def test_ordered_switches(devices):
    output = devices[0]
    output.hold.add("PUT")
    with TestClient(app) as client, ThreadPoolExecutor() as pool:
        first = pool.submit(client.put, LIGHT, json={"on": True})
        assert output.started.wait(2)
        output.hold.clear()
        last = pool.submit(client.put, LIGHT, json={"on": False})
        assert client.put(MOTOR, json={"on": True}).status_code == 200
        assert not first.done()
        assert first.result(timeout=3).json()["data"]["on"] is True
        assert last.result(timeout=3).json()["data"]["on"] is False
        assert [r[0] for r in output.requests] == ["PUT", "GET", "PUT"]
        assert not output.on and devices[1].on


def test_query_failure_and_recovery(devices, monkeypatch):
    output = devices[0]
    with TestClient(app) as client:
        output.hold.add("GET")
        assert client.get(LIGHT).status_code == 504
        assert len(output.requests) == 1
        output.release.set()
        assert client.get(LIGHT).status_code == 502
        output.hold.clear()
        for status in (302, 500):
            output.status = status
            assert client.get(LIGHT).json()["error"]["code"] == "DEVICE_HTTP_ERROR"
        output.status = 200
        output.apply = False
        assert client.put(LIGHT, json={"on": True}).status_code == 409
        output.shutdown()
        output.server_close()
        # Windows 对已关闭的回环端口也可能先触发连接超时。
        failure = client.get(LIGHT)
        assert (failure.status_code, failure.json()["error"]["code"]) in {
            (502, "DEVICE_CONNECTION_ERROR"), (504, "DEVICE_TIMEOUT"),
        }
        assert failure.json()["error"]["details"]["on"] is None
        assert client.get(MOTOR).status_code == 200
    monkeypatch.setenv("LIGHT_BELT_ILLUMINATION_PORT", str(devices[1].server_port))
    monkeypatch.delenv("LIGHT_BELT_VIBRATOR_PORT")
    with TestClient(app) as client:
        assert client.get(LIGHT).status_code == 200
        assert client.get(MOTOR).status_code == 503
        assert [r[0] for r in devices[1].requests] == ["GET", "GET"]


def test_existing_controls(devices, tmp_path, monkeypatch):
    from host_services import engine_adapter
    from host_services.shows_loader import load_shows

    monkeypatch.setattr(engine_adapter, "SCENE_FILE_PATH", str(tmp_path / "scenes.json"))
    monkeypatch.setattr(engine_adapter, "_scenes", {})
    manifest = tmp_path / "shows.json"
    manifest.write_text('{"demo":{"duration_ms":30000}}', encoding="utf-8")
    monkeypatch.setattr(engine_adapter, "_shows", load_shows(tmp_path, manifest))
    with TestClient(app) as client:
        show = "demo"
        before = client.get("/api/v1/playback/state").json()["data"]
        assert client.put(LIGHT, json={"on": True}).status_code == 200
        assert client.get("/api/v1/playback/state").json()["data"]["playback_state"] == before["playback_state"]
        entry = {"target_id": "all", "brightness": 0.4}
        for path, body in [
            ("lights/set", entry), ("effects/set", {"target_id": "all", "effect_type": "static"}),
            ("scenes/save", {"scene_id": "test", "name": "test", "entries": [entry]}),
            ("scenes/apply", {"scene_id": "test"}), ("playback/play", {"show_id": show}),
            ("playback/stop", {}),
        ]:
            response = client.post("/api/v1/" + path, json=body)
            assert response.status_code == 200, (path, response.text)
        for intent in ("music", "off"):
            assert client.put("/control/lighting", json={"intent": intent}).status_code == 200
        assert devices[0].on and not devices[1].on
        assert devices[0].requests == [("PUT", "/api/power", True)]
        assert not devices[1].requests


@pytest.mark.parametrize("address", ["127.0.0.1", "::ffff:127.0.0.1"])
def test_same_endpoint_is_ambiguous(devices, monkeypatch, address):
    monkeypatch.setenv("LIGHT_BELT_VIBRATOR_IP", address)
    monkeypatch.setenv("LIGHT_BELT_VIBRATOR_PORT", "0" + str(devices[0].server_port))
    with TestClient(app) as client:
        for path in (LIGHT, MOTOR):
            for response in (client.get(path), client.put(path, json={"on": True})):
                assert response.status_code == 503
                assert response.json()["error"]["code"] == "DEVICE_INVALID_CONFIG"
        assert not any(device.requests for device in devices)


def test_incomplete_response_is_unknown(devices):
    devices[0].missing_bytes = 1
    with TestClient(app) as client:
        response = client.get(LIGHT)
        assert response.status_code == 502
        assert response.json()["error"]["details"]["on"] is None


def test_old_installation(tmp_path, monkeypatch):
    monkeypatch.setenv("LIGHT_BELT_CONTROL_DIR", str(tmp_path))
    for name in ("ILLUMINATION", "VIBRATOR"):
        for part in ("IP", "PORT"):
            monkeypatch.delenv(f"LIGHT_BELT_{name}_{part}", raising=False)
    with TestClient(app) as client:
        assert client.get("/api/v1/state").status_code == 200
        for path in (LIGHT, MOTOR):
            assert client.get(path).json()["error"]["code"] == "DEVICE_NOT_CONFIGURED"
        assert client.post("/api/v1/lights/set", json={"target_id": "all", "brightness": 0.5}).is_success
