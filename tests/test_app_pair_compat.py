import base64
import hashlib
import hmac
import json
import subprocess
import sys
from urllib.parse import urlsplit

import pytest
from fastapi.testclient import TestClient

from host_services.main import app


PAIR = "/api/v1/auth/pair"
REFRESH = "/api/v1/auth/refresh"
BODY = dict(pairing_code="123456", client_id="旧-app", client_name="Tablet",
            client_type="tablet", app_version="1.0")
SCOPE = ["state:read", "playback:write", "lights:write", "effects:write",
         "audio:write", "scenes:write"]


def test_pairing_and_ticket_routes_are_registered_once():
    paths = (PAIR, REFRESH, "/api/v1/session/ws-ticket")
    routes = [
        endpoint.path
        for route in app.routes
        for endpoint in getattr(getattr(route, "original_router", None), "routes", ())
        if endpoint.path in paths and "POST" in endpoint.methods
    ]
    for path in paths:
        assert routes.count(path) == 1
    operations = app.openapi()["paths"]
    for path in (PAIR, REFRESH):
        responses = operations[path]["post"]["responses"]
        assert {"200", "400"} <= responses.keys()
        assert "422" not in responses
    assert "401" in operations[REFRESH]["post"]["responses"]


@pytest.fixture
def client(monkeypatch, tmp_path):
    monkeypatch.setenv("LIGHT_BELT_CONTROL_DIR", str(tmp_path))
    with TestClient(app) as client:
        yield client


@pytest.mark.parametrize("path,body,status,code", [
    (PAIR, {**BODY, "pairing_code": "bad"}, 400, "PAIRING_CODE_INVALID"),
    (PAIR, {**BODY, "client_type": "bad", "pairing_code": "bad"}, 400, "INVALID_ARGUMENT"),
    (PAIR, {}, 400, "INVALID_ARGUMENT"),
    (PAIR, {**BODY, "pairing_code": 123456}, 400, "INVALID_ARGUMENT"),
    (REFRESH, {"refresh_token": ""}, 400, "INVALID_ARGUMENT"),
    (REFRESH, {"refresh_token": "unknown"}, 401, "UNAUTHORIZED"),
])
def test_legacy_errors(client, path, body, status, code):
    response = client.post(path, json=body, headers={"X-Request-Id": "legacy"})
    assert response.status_code == status
    envelope = response.json()
    assert envelope["request_id"] == "legacy"
    assert envelope["ok"] is False
    assert envelope["error"]["code"] == code


def decode(segment):
    return base64.urlsafe_b64decode(segment + "=" * (-len(segment) % 4))


def test_pair_and_one_use_refresh(client, monkeypatch):
    from host_services import auth_manager

    now = 1_700_000_000
    monkeypatch.setattr(auth_manager, "_now", lambda: now)
    response = client.post(PAIR, json=BODY, headers={"X-Request-Id": "legacy"})
    assert response.status_code == 200
    envelope = response.json()
    data = envelope["data"]
    assert envelope == {"ok": True, "request_id": "legacy", "data": data}
    assert set(data) == {"access_token", "refresh_token", "token_type", "expires_in", "scope"}
    assert data["token_type"] == "Bearer"
    assert data["expires_in"] == 3600
    assert data["scope"] == SCOPE
    assert len(data["refresh_token"]) == 19 and data["refresh_token"].startswith("rt_")
    int(data["refresh_token"][3:], 16)
    head, payload, signature = data["access_token"].split(".")
    assert json.loads(decode(head)) == {"alg": "HS256", "typ": "JWT"}
    assert json.loads(decode(payload)) == {
        "sub": BODY["client_id"], "scope": SCOPE, "exp": now + 3600, "type": "access",
    }
    assert decode(signature) == hmac.digest(
        b"light-belt-dev-secret-change-in-production", f"{head}.{payload}".encode(), hashlib.sha256,
    )
    original = {"refresh_token": data["refresh_token"]}
    now += 86400
    result = client.post(REFRESH, json=original)
    assert result.status_code == 200
    rotated = result.json()["data"]
    assert set(rotated) == set(data)
    assert rotated["refresh_token"] != original["refresh_token"]
    assert rotated["access_token"] != data["access_token"]
    assert client.post(REFRESH, json=original).status_code == 401
    now += 86401
    rejected = client.post(REFRESH, json={"refresh_token": rotated["refresh_token"]})
    assert rejected.status_code == 401
    assert rejected.json()["error"] == {"code": "UNAUTHORIZED", "message": "Invalid or expired refresh token"}


@pytest.mark.parametrize("auth", ["absent", "valid", "invalid", "expired"])
def test_app_rest_and_websocket_reconnect(client, auth, monkeypatch):
    token = "invalid"
    if auth in {"valid", "expired"}:
        if auth == "expired":
            from host_services import auth_manager

            monkeypatch.setattr(auth_manager, "_now", lambda: 1_700_000_000)
        response = client.post(PAIR, json=BODY)
        assert response.status_code == 200
        token = response.json()["data"]["access_token"]
    headers = {} if auth == "absent" else {"Authorization": f"Bearer {token}"}
    assert client.get("/api/v1/state", headers=headers).status_code == 200
    assert client.post("/api/v1/brightness/set", json={"brightness_scale": 0.4}, headers=headers).status_code == 200
    assert client.get("/api/v1/brightness", headers=headers).json()["data"]["brightness_scale"] == 0.4
    for _ in range(2):
        ticket = client.post("/api/v1/session/ws-ticket", json={"subscribe": ["heartbeat"]}, headers=headers)
        assert ticket.status_code == 200
        data = ticket.json()["data"]
        url = urlsplit(data["ws_url"])
        with client.websocket_connect(f"{url.path}?{url.query}", headers=headers) as socket:
            assert socket.receive_json()["type"] == "session.connected"


def test_new_process_repair_and_recovery(client):
    result = client.post(PAIR, json=BODY)
    assert result.status_code == 200
    script = """
import json
import sys
from fastapi.testclient import TestClient
from host_services.main import app

body, tokens = json.load(sys.stdin)
with TestClient(app) as client:
    headers = {"Authorization": "Bearer " + tokens["access_token"]}
    assert client.get("/api/v1/state", headers=headers).status_code == 200
    refresh = client.post("/api/v1/auth/refresh", json={"refresh_token": tokens["refresh_token"]})
    assert refresh.status_code == 401, refresh.text
    repaired = client.post("/api/v1/auth/pair", json=body)
    assert repaired.status_code == 200, repaired.text
    fresh = repaired.json()["data"]
    assert fresh["refresh_token"] != tokens["refresh_token"]
    renewed = client.post("/api/v1/auth/refresh", json={"refresh_token": fresh["refresh_token"]})
    assert renewed.status_code == 200, renewed.text
    headers = {"Authorization": "Bearer " + renewed.json()["data"]["access_token"]}
    ticket = client.post("/api/v1/session/ws-ticket", json={"subscribe": ["heartbeat"]}, headers=headers)
    assert ticket.status_code == 200, ticket.text
    with client.websocket_connect("/ws?ticket=" + ticket.json()["data"]["ws_ticket"]) as ws:
        assert ws.receive_json()["type"] == "session.connected"
"""
    result = subprocess.run([sys.executable, "-c", script], input=json.dumps([BODY, result.json()["data"]]),
                            text=True, capture_output=True, timeout=45)
    assert result.returncode == 0, result.stdout + result.stderr
