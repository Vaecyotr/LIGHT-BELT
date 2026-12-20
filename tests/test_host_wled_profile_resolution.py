from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace
import subprocess

import pytest
from host_services import config as host_config
from host_services import engine_adapter
from host_services import wled_brightness


def test_default_host_profile_is_the_wled_runtime_profile() -> None:
    assert Path(host_config._DEFAULT_PROFILE).resolve() == host_config.WLED_RUNTIME_PROFILE.resolve()
    assert host_config.WLED_RUNTIME_PROFILE == Path("config/runtime/wled-ddp-mdns.yaml").resolve()


def test_real_mode_resolves_only_the_default_wled_runtime_profile(monkeypatch) -> None:
    calls: list[list[str]] = []
    monkeypatch.setattr(engine_adapter, "ENGINE_ADAPTER", "real")
    monkeypatch.setattr(engine_adapter, "ENGINE_PROFILE_PATH", str(host_config.WLED_RUNTIME_PROFILE))
    monkeypatch.setattr(
        engine_adapter.subprocess,
        "run",
        lambda command, **kwargs: calls.append(command) or SimpleNamespace(returncode=0, stderr=""),
    )

    engine_adapter._run_resolve_nodes()

    assert len(calls) == 1
    assert calls[0][1:] == [
        str(Path("scripts/runtime/resolve_nodes.py").resolve()),
        "--template", str(host_config.WLED_TEMPLATE_PROFILE),
        "--out", str(host_config.WLED_RUNTIME_PROFILE),
    ]


def test_real_mode_custom_udp_v3_profile_does_not_run_wled_resolver(monkeypatch) -> None:
    calls: list[list[str]] = []
    maintenance = Path("config/profiles/udp-v3-nine-strip-maintenance.yaml").resolve()
    monkeypatch.setattr(engine_adapter, "ENGINE_ADAPTER", "real")
    monkeypatch.setattr(engine_adapter, "ENGINE_PROFILE_PATH", str(maintenance))
    monkeypatch.setattr(engine_adapter.subprocess, "run", lambda *args, **kwargs: calls.append(args[0]))

    engine_adapter._run_resolve_nodes()

    assert calls == []


def test_maintenance_profile_derives_custom_udp_v3_devices(monkeypatch) -> None:
    monkeypatch.setattr(
        engine_adapter,
        "ENGINE_PROFILE_PATH",
        str(Path("config/profiles/udp-v3-nine-strip-maintenance.yaml").resolve()),
    )
    from light_engine.config import Config
    Config.reset()

    _, _, devices = engine_adapter._load_layout_vocab()

    assert len(devices) == 9
    assert {device["device_type"] for device in devices} == {"custom_esp32_udp_v3"}


def test_custom_profile_is_for_standalone_maintenance_only(monkeypatch):
    from host_services.managed_adapter import ManagedAdapter
    from light_engine.config import Config
    from light_engine.outputs import create_outputs

    profile = Path("config/profiles/udp-v3-nine-strip-maintenance.yaml")
    monkeypatch.setattr(Config, "_instance", None)
    monkeypatch.setattr(engine_adapter, "ENGINE_PROFILE_PATH", str(profile))
    monkeypatch.setattr(engine_adapter, "ENGINE_ADAPTER", "real")
    config = Config(profile)
    assert set(create_outputs(config)) == {"udp_v3"}
    assert sum(strip["pixel_count"] for strip in config.get("layout.strips")) == 200
    _, _, devices = engine_adapter._load_layout_vocab()
    assert len(devices) == 9
    monkeypatch.setattr(engine_adapter, "_devices", devices)

    def reject_http(*args, **kwargs):
        pytest.fail("Custom firmware must not receive WLED HTTP")

    monkeypatch.setattr(engine_adapter.urllib.request, "urlopen", reject_http)
    engine_adapter._probe_devices()
    assert not engine_adapter._enabled_wled_devices()
    with pytest.raises(ValueError, match="production DDP"):
        ManagedAdapter(str(profile), "unused").validate_software()


def test_real_mode_wled_resolver_nonzero_exit_fails_closed(monkeypatch) -> None:
    monkeypatch.setattr(engine_adapter, "ENGINE_ADAPTER", "real")
    monkeypatch.setattr(engine_adapter, "ENGINE_PROFILE_PATH", str(host_config.WLED_RUNTIME_PROFILE))
    monkeypatch.setattr(
        engine_adapter.subprocess,
        "run",
        lambda *args, **kwargs: SimpleNamespace(returncode=7, stderr="resolver diagnostic"),
    )

    with pytest.raises(RuntimeError, match="7: resolver diagnostic"):
        engine_adapter._run_resolve_nodes()


def test_real_mode_wled_resolver_timeout_fails_closed(monkeypatch) -> None:
    monkeypatch.setattr(engine_adapter, "ENGINE_ADAPTER", "real")
    monkeypatch.setattr(engine_adapter, "ENGINE_PROFILE_PATH", str(host_config.WLED_RUNTIME_PROFILE))
    monkeypatch.setattr(
        engine_adapter.subprocess,
        "run",
        lambda *args, **kwargs: (_ for _ in ()).throw(subprocess.TimeoutExpired("resolve_nodes", 30)),
    )

    with pytest.raises(RuntimeError, match="timed out"):
        engine_adapter._run_resolve_nodes()


def test_disabled_devices_are_never_probed_or_sent_http_output(monkeypatch) -> None:
    disabled = {
        "device_id": "node_1", "host": "wled-strip-32.local", "enabled": False, "status": "online",
        "connection_confirmed": True, "error_code": None, "last_output_ms": 17,
        "device_type": "wled_board",
    }
    enabled = {
        "device_id": "node_2", "host": "192.168.31.50", "enabled": True, "last_output_ms": 0,
        "device_type": "wled_board",
    }
    monkeypatch.setattr(engine_adapter, "_devices", [disabled, enabled])
    calls: list[object] = []
    monkeypatch.setattr(engine_adapter.urllib.request, "urlopen", lambda *args, **kwargs: calls.append(args) or None)
    monkeypatch.setattr(engine_adapter, "_now_ms", lambda: 99)
    monkeypatch.setattr(engine_adapter, "ENGINE_ADAPTER", "real")
    monkeypatch.setattr(engine_adapter, "_real_adapter", SimpleNamespace(sender=object()))
    management = wled_brightness.WledManagement(0.1)
    monkeypatch.setattr(engine_adapter, "_wled_management", management)

    engine_adapter._probe_devices()
    engine_adapter._record_ddp_submissions({
        "submitted_ms": 99, "node_submissions": {
            "1": {"host": disabled["host"], "submitted": True},
            "2": {"host": enabled["host"], "submitted": True},
        },
    })
    disabled, enabled = engine_adapter._devices
    devices = engine_adapter._enabled_wled_devices()
    assert [device["device_id"] for device in devices] == ["node_2"]
    management.start()
    try:
        management.request(devices, None)
    finally:
        management.close()

    assert disabled["status"] == "offline"
    assert disabled["connection_confirmed"] is False
    assert disabled["error_code"] == "MDNS_UNRESOLVED"
    assert disabled["last_output_ms"] == 17
    assert enabled["last_output_ms"] == 99
    assert all("wled-strip-32.local" not in str(call) for call in calls)
    assert len(calls) == 2


def test_enabled_custom_udp_v3_device_skips_wled_http_but_records_output(monkeypatch) -> None:
    custom = {
        "device_id": "node_1", "host": "192.0.2.31", "enabled": True, "device_type": "custom_esp32_udp_v3",
        "status": "offline", "connection_confirmed": False, "error_code": None,
        "last_output_ms": 0,
    }
    monkeypatch.setattr(engine_adapter, "_devices", [custom])
    calls: list[object] = []
    monkeypatch.setattr(engine_adapter.urllib.request, "urlopen", lambda *args, **kwargs: calls.append(args))
    monkeypatch.setattr(engine_adapter, "_now_ms", lambda: 123)
    monkeypatch.setattr(engine_adapter, "ENGINE_ADAPTER", "real")
    monkeypatch.setattr(engine_adapter, "_real_adapter", SimpleNamespace(sender=object()))

    engine_adapter._probe_devices()
    assert not engine_adapter._enabled_wled_devices()
    engine_adapter._record_ddp_submissions({
        "submitted_ms": 123,
        "node_submissions": {"1": {"host": custom["host"], "submitted": True}},
    })

    assert calls == []
    assert custom["status"] == "offline"
    assert engine_adapter._devices[0]["last_output_ms"] == 123


def test_refresh_resolves_before_reloading_runtime_devices(monkeypatch) -> None:
    """A safe-boundary refresh must resolve first, then replace Host device data."""
    old_devices = [{"device_id": "strip_11", "host": "192.0.2.11"}]
    new_devices = [{"device_id": "strip_11", "host": "192.0.2.99"}]
    events: list[str] = []
    monkeypatch.setattr(engine_adapter, "ENGINE_ADAPTER", "real")
    monkeypatch.setattr(engine_adapter, "_devices", old_devices)
    monkeypatch.setattr(engine_adapter, "_valid_target_ids", frozenset({"strip_11"}))
    monkeypatch.setattr(engine_adapter, "_capability_targets", [])
    monkeypatch.setattr(engine_adapter, "_run_resolve_nodes", lambda: events.append("resolve"))
    monkeypatch.setattr(
        engine_adapter,
        "_load_layout_vocab",
        lambda: events.append("load") or (frozenset({"strip_11"}), [{"id": "strip_11"}], new_devices),
    )

    changed = engine_adapter._refresh_wled_profile(reason="test refresh")

    assert events == ["resolve", "load"]
    assert changed == {"strip_11"}
    assert engine_adapter._devices == new_devices
    assert engine_adapter._valid_target_ids == frozenset({"strip_11"})


def test_playback_starts_without_waiting_for_discovery(monkeypatch) -> None:
    events: list[tuple[str, str]] = []
    adapter = SimpleNamespace(
        on_playback_stop=lambda: events.append(("adapter", "stop")),
        on_playback_start=lambda _show, _start: events.append(("adapter", "playback_start")),
    )
    monkeypatch.setattr(engine_adapter, "_real_adapter", adapter)
    monkeypatch.setattr(
        engine_adapter,
        "_refresh_wled_profile",
        lambda *, reason: events.append(("refresh", reason)) or set(),
    )
    monkeypatch.setattr(
        engine_adapter,
        "_find_show",
        lambda _show_id: {"show_id": "demo", "duration_ms": 1_000, "media_path": None},
    )
    monkeypatch.setattr(engine_adapter, "_mpv", None)

    data, error = engine_adapter.playback_play("demo", None)

    assert error is None
    assert data is not None
    assert events == [("adapter", "stop"), ("adapter", "playback_start")]


def test_manual_command_uses_profile_and_updates_the_managed_sender(monkeypatch) -> None:
    from host_services.control_preferences import ControlPreferences

    commands = []
    renderer = SimpleNamespace(
        sender=None, seek_generation=0,
        configure=lambda spec, *, wait: commands.append(spec),
    )
    monkeypatch.setattr(engine_adapter, "_preferences", ControlPreferences(None))
    monkeypatch.setattr(engine_adapter, "_real_adapter", renderer)
    monkeypatch.setattr(engine_adapter, "_valid_target_ids", frozenset({"strip_11"}))

    _, error = engine_adapter.lights_set("strip_11", 0.8, None, 0)

    assert error is None
    assert commands[-1]["role"] == "manual"
    assert commands[-1]["targets"][0]["target_id"] == "strip_11"
    assert commands[-1]["targets"][0]["color"] == [0.8] * 3


def test_playback_reset_resumes_without_waiting_for_discovery(monkeypatch) -> None:
    events: list[tuple[str, str]] = []
    adapter = SimpleNamespace(
        resume_aux=lambda show: events.append(("adapter", "resume_yaml")) or True,
    )
    monkeypatch.setattr(engine_adapter, "_real_adapter", adapter)
    monkeypatch.setattr(
        engine_adapter,
        "_refresh_wled_profile",
        lambda *, reason: events.append(("refresh", reason)) or set(),
    )
    monkeypatch.setitem(engine_adapter._state, "playback_state", "playing")

    data, error = engine_adapter.playback_reset()

    assert error is None
    assert data is not None
    assert events == [("adapter", "resume_yaml")]


def test_long_running_discovery_updates_devices_without_restarting_playback(monkeypatch) -> None:
    events: list[str] = []
    adapter = SimpleNamespace(
        on_playback_start=lambda *_args: events.append("playback_start"),
        resume_aux=lambda show: events.append("resume_yaml"),
        on_manual_command=lambda *_args: events.append("manual_command"),
        on_playback_stop=lambda: events.append("playback_stop"),
    )
    monkeypatch.setattr(engine_adapter, "ENGINE_ADAPTER", "real")
    monkeypatch.setattr(engine_adapter, "_real_adapter", adapter)
    waits = []
    monkeypatch.setattr(engine_adapter, "_watchdog_stop", SimpleNamespace(
        wait=lambda seconds: waits.append(seconds) or len(waits) == 11,
    ))
    monkeypatch.setattr(engine_adapter, "_run_resolve_nodes", lambda: None)
    previous = [{"device_id": "node_1", "host": "wled-strip-11.local"}]
    resolved = [{"device_id": "node_1", "host": "192.0.2.11"}]
    reassigned = [{"device_id": "node_1", "host": "192.0.2.99"}]
    monkeypatch.setattr(engine_adapter, "_devices", previous)
    monkeypatch.setattr(engine_adapter, "_valid_target_ids", {"strip_11"})
    monkeypatch.setattr(engine_adapter, "_capability_targets", [])
    monkeypatch.setattr(engine_adapter, "_load_layout_vocab", lambda: (
        {"strip_11"}, [{"target_id": "strip_11"}],
        resolved if len(waits) <= 9 else reassigned,
    ))

    engine_adapter._deferred_re_resolve()

    assert engine_adapter._devices == reassigned
    assert len(waits) == 11
    assert engine_adapter._valid_target_ids == {"strip_11"}
    assert events == []  # Discovery must not invoke any active playback operation.


def test_invalid_refresh_preserves_installed_routes_until_recovery(tmp_path, monkeypatch):
    import yaml
    from light_engine.config import Config

    host = engine_adapter
    path = tmp_path / "profile.yaml"
    data = Config(host.WLED_TEMPLATE_PROFILE).to_dict()
    node = data["layout"]["digital_nodes"][0]
    node["host"] = "127.0.0.1"
    path.write_text(yaml.safe_dump(data), encoding="utf-8")
    monkeypatch.setattr(host, "ENGINE_ADAPTER", "real")
    monkeypatch.setattr(host, "ENGINE_PROFILE_PATH", str(path))
    monkeypatch.setattr(host, "_real_adapter", None)
    monkeypatch.setattr(host, "_wled_management", wled_brightness.WledManagement(1))
    for field in ("_devices", "_valid_target_ids", "_capability_targets", "_wled_profile_revision"):
        monkeypatch.setattr(host, field, getattr(host, field))
    host._refresh_wled_profile(reason="initial")
    installed = host._devices
    assert installed[0]["host"] == "127.0.0.1"
    path.write_text("layout: [", encoding="utf-8")
    with pytest.raises(yaml.YAMLError):
        host._refresh_wled_profile(reason="invalid")
    from light_engine.config import ConfigError
    path.write_text("[]", encoding="utf-8")
    with pytest.raises(ConfigError, match="mapping"):
        host._refresh_wled_profile(reason="invalid root")
    assert host._devices == installed
    assert "strip_32" in host._valid_target_ids
    node["host"] = "127.0.0.2"
    path.write_text(yaml.safe_dump(data), encoding="utf-8")
    assert host._refresh_wled_profile(reason="recovered") == {installed[0]["device_id"]}
    assert host._devices[0]["host"] == "127.0.0.2"
