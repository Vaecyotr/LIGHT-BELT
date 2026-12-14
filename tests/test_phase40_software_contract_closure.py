"""Internal Show discovery can grow independently of the released APP V1 facade."""

from dataclasses import asdict
import json
from pathlib import Path

import pytest

from host_services.app_v1 import capabilities
from light_engine.effects import base, list_effect_registrations, register_effect, validate_effect_params
from light_engine.effects.base import ParameterSpec
from light_engine.show import ShowValidationError, TargetCatalog, validate_show_data
from scripts.dev.export_authoring_contract import authoring_contract


def test_export_tracks_live_effects_and_parameter_specs():
    exported = authoring_contract()["effects"]
    by_id = {item["id"]: item for item in exported}
    registrations = list_effect_registrations()
    assert len(by_id) == len(exported)
    assert set(by_id) == {item.id for item in registrations}
    assert by_id["history_stream"]["color_source_support"] == "HISTORY"
    for registration in registrations:
        item = by_id[registration.id]
        assert item["color_source_support"] == registration.color_source_support
        assert item["parameters"] == [asdict(spec) for spec in registration.parameter_specs]
        assert {spec["name"] for spec in item["parameters"]} == registration.parameter_keys
        for spec in item["parameters"]:
            if spec["modulatable"]:
                assert spec["runtime_mutable"] and spec["kind"] == "float"


def test_internal_extension_is_discoverable_without_changing_app_v1(monkeypatch):
    # Register in an isolated copy so no other test can see the extra effect.
    monkeypatch.setattr(base, "_EFFECT_REGISTRY", base._EFFECT_REGISTRY.copy())
    public = capabilities([])["effects"]
    gain = ParameterSpec("gain", "float", minimum=0, maximum=1,
                         runtime_mutable=True, modulatable=True)
    effect_id = "internal_gain_probe"
    register_effect(effect_id, base.get_effect_registration("static").renderer,
                    parameter_specs=(gain,))
    exported = {item["id"]: item for item in authoring_contract()["effects"]}
    assert exported[effect_id]["parameters"] == [asdict(gain)]
    assert validate_effect_params(effect_id, {"gain": 0.5}) == {"gain": 0.5}
    with pytest.raises(ValueError, match="gain"):
        validate_effect_params(effect_id, {"gain": 1.5})
    assert capabilities([])["effects"] == public


@pytest.mark.parametrize("fields", [
    {"minimum": 1, "maximum": 0},
    {"kind": "enum", "choices": ("one", "one")},
    {"modulatable": True, "runtime_mutable": False},
])
def test_invalid_parameter_metadata_fails_before_publication(fields):
    with pytest.raises(ValueError):
        ParameterSpec(**{"name": "gain", "kind": "float", **fields})


@pytest.mark.parametrize("params, valid", [
    ({"min_brightness": 0.0, "waveform": "triangle"}, True),
    ({"min_brightness": 1.0}, True),
    ({"min_brightness": 1.01}, False),
    ({"min_brightness": True}, False),
    ({"waveform": "invalid"}, False),
    ({"unknown_breath_parameter": 0}, False),
])
def test_show_loader_enforces_breath_parameters(params, valid):
    cue = {
        "id": "pulse", "start": 0, "end": 1,
        "target": {"type": "digital_strip", "id": "strip_11"},
        "effect": {"mode": "fixed", "id": "breath", "params": params},
    }
    document = {"schema_version": 2, "show": {"id": "example", "duration": 1, "cues": [cue]}}
    targets = TargetCatalog(digital_strips={"strip_11"})
    if valid:
        show = validate_show_data(document, targets)
        assert dict(show.cues[0].effect.params) == params
    else:
        with pytest.raises(ShowValidationError, match=next(iter(params))):
            validate_show_data(document, targets)


def test_app_v1_advertises_only_the_released_general_effects():
    fixture = Path(__file__).parent / "fixtures/app_v1/pre_phase32_0380e4e.json"
    released = json.loads(fixture.read_text(encoding="utf-8"))["app_visible_effects"]
    public = capabilities([])["effects"]
    assert len(public) == 12
    assert public == released
    assert {item["effect_type"] for item in public} <= {
        registration.id for registration in list_effect_registrations()
    }
