import socket

import pytest

from host_services import starry_sky as ss
from host_services.managed_adapter import ManagedAdapter


@pytest.fixture
def receiver(monkeypatch):
    with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as sock:
        sock.bind(("127.0.0.1", 0))
        sock.settimeout(2)
        host, port = sock.getsockname()
        monkeypatch.setattr(ss, "HOST", host)
        monkeypatch.setattr(ss, "PORT", port)
        monkeypatch.setattr(ss, "_assumed_on", False)
        yield sock


def test_toggle_only_on_state_changes(receiver):
    assert not ss.ensure_off()
    for submit, wanted in [(ss.ensure_on, True), (ss.ensure_off, False)]:
        assert submit()
        assert receiver.recv(64) == b"toggle"
        assert ss.get_assumed_state() is wanted
        assert not submit()
    ss.reset_state()
    assert not ss.get_assumed_state()
    receiver.setblocking(False)
    with pytest.raises(BlockingIOError):
        receiver.recv(64)


def test_failed_toggle_can_be_submitted_again(receiver, monkeypatch):
    for submit, wanted in [(ss.ensure_on, True), (ss.ensure_off, False)]:
        with monkeypatch.context() as invalid:
            invalid.setattr(ss, "HOST", "::1")
            with pytest.raises(OSError):
                submit()
        assert ss.get_assumed_state() is not wanted
        assert submit()
        assert receiver.recv(64) == b"toggle"


def test_program_poll_uses_latest_action_at_seek_position(receiver, monkeypatch):
    from host_services import engine_adapter

    monkeypatch.setattr(engine_adapter, "_mpv", None)
    adapter = ManagedAdapter(profile_path="", mpv_socket_path="")
    triggers = [{"at_ms": at, "target": "starry_sky", "action": action}
                for at, action in [(100, "off"), (200, "on"), (300, "off")]]
    try:
        adapter.on_playback_start({"aux_triggers": triggers}, 250)
        assert receiver.recv(64) == b"toggle"
        assert ss.get_assumed_state()
        adapter.on_playback_start({"aux_triggers": triggers}, 350)
        assert receiver.recv(64) == b"toggle"
        assert not ss.get_assumed_state()
    finally:
        adapter.on_playback_stop()
        adapter.shutdown()
