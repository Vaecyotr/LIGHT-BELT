import json

import pytest
from fastapi.testclient import TestClient

from host_services import accounts
from host_services.main import app


@pytest.fixture
def client(tmp_path, monkeypatch):
    monkeypatch.setenv("LIGHT_BELT_CONTROL_DIR", str(tmp_path))
    monkeypatch.setattr(accounts, "_ITERATIONS", 1)
    with TestClient(app) as test_client:
        yield test_client


def register(client, username="zhangsan", password="Pass@123", **extra):
    return client.post("/api/v1/auth/register", json={"username": username, "password": password, **extra})


def login(client, username="zhangsan", password="Pass@123"):
    return client.post("/api/v1/auth/login", json={"username": username, "password": password})


def current(client):
    return client.get("/api/v1/auth/current").json()["data"]["current_user"]


def test_register_login_logout_and_current(client):
    created = register(client, display_name="张三").json()["data"]
    assert created["user_id"].startswith("user_") and len(created["user_id"]) == 13
    assert created == {**created, "username": "zhangsan", "display_name": "张三", "created": True}
    assert current(client) is None  # registering does not log in

    user = {key: created[key] for key in ("user_id", "username", "display_name")}
    assert login(client).json()["data"] == user
    assert current(client) == user
    assert accounts.current_user() == user  # what U01 attaches to each upload

    assert client.post("/api/v1/auth/logout", json={}).json()["data"] == {"logged_out": True}
    assert current(client) is None
    assert client.post("/api/v1/auth/logout").json()["data"] == {"logged_out": True}


def test_login_replaces_the_current_user(client):
    register(client, "a")
    register(client, "b")
    login(client, "a")
    login(client, "b")
    assert current(client)["username"] == "b"


def test_display_name_defaults_to_username(client):
    assert register(client).json()["data"]["display_name"] == "zhangsan"


def test_errors(client):
    register(client)
    response = register(client)
    assert response.status_code == 409 and response.json()["error"]["code"] == "USERNAME_EXISTS"
    for bad in (login(client, password="wrong"), login(client, "nobody")):
        assert bad.status_code == 401 and bad.json()["error"]["code"] == "LOGIN_FAILED"
    assert current(client) is None
    for body in ({"username": "", "password": "x"}, {"username": "a b", "password": "x"},
                 {"username": "a", "password": ""}, {"username": "a"}):
        response = client.post("/api/v1/auth/register", json=body)
        assert response.status_code == 400 and response.json()["error"]["code"] == "INVALID_ARGUMENT"


def test_user_limit(client, monkeypatch):
    monkeypatch.setattr(accounts, "USER_LIMIT", 2)
    register(client, "a")
    register(client, "b")
    response = register(client, "c")
    assert response.status_code == 409 and response.json()["error"]["code"] == "USER_LIMIT_EXCEEDED"


def test_change_password(client):
    register(client)
    change = {"username": "zhangsan", "old_password": "wrong", "new_password": "NewPass@456"}
    response = client.put("/api/v1/auth/password", json=change)
    assert response.status_code == 401 and response.json()["error"]["code"] == "LOGIN_FAILED"

    change["old_password"] = "Pass@123"
    assert client.put("/api/v1/auth/password", json=change).json()["data"] == {"updated": True}
    assert login(client).json()["error"]["code"] == "LOGIN_FAILED"
    assert login(client, password="NewPass@456").json()["ok"] is True


def test_accounts_survive_a_restart_but_the_current_user_does_not(tmp_path, monkeypatch):
    monkeypatch.setenv("LIGHT_BELT_CONTROL_DIR", str(tmp_path))
    monkeypatch.setattr(accounts, "_ITERATIONS", 1)
    with TestClient(app) as client:
        register(client)
        login(client)
    stored = json.loads((tmp_path / "accounts.json").read_text(encoding="utf-8"))
    assert "Pass@123" not in json.dumps(stored)

    with TestClient(app) as client:
        assert current(client) is None
        assert login(client).json()["ok"] is True


def test_failed_save_keeps_the_previous_accounts(tmp_path, monkeypatch):
    monkeypatch.setenv("LIGHT_BELT_CONTROL_DIR", str(tmp_path))
    monkeypatch.setattr(accounts, "_ITERATIONS", 1)
    replace = accounts.os.replace

    def broken(*args, **kwargs):
        raise OSError("disk full")

    with TestClient(app, raise_server_exceptions=False) as client:
        accounts.os.replace = broken
        try:
            response = register(client)
        finally:
            accounts.os.replace = replace
        assert response.status_code == 500 and response.json()["error"]["code"] == "INTERNAL_ERROR"
        assert login(client).json()["error"]["code"] == "LOGIN_FAILED"
        assert not (tmp_path / "accounts.json").exists()
