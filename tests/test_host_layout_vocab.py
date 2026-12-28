from host_services.config import WLED_TEMPLATE_PROFILE
from host_services.layout_vocab import derive_capabilities_targets, derive_device_list, derive_target_ids
from light_engine.config import Config
from light_engine.mapping import Layout, ZoneDef
from light_engine.mapping.physical import DigitalNodeMapping


def test_production_targets_match_the_cabin_and_app_controls():
    config = Config(WLED_TEMPLATE_PROFILE)
    layout = Layout.from_config(config)
    targets = derive_capabilities_targets(layout)
    names = {target["target_id"]: target["name"] for target in targets}
    assert derive_target_ids(layout) == names.keys()
    assert targets[0] == {"target_id": "all", "name": "全部灯带"}
    assert targets[-1] == {"target_id": "starry_sky", "name": "星空灯", "supported_effects": ["twinkle"]}
    assert set(names) == {"all", "starry_sky", *(strip.id for strip in layout.strips)}
    assert all(names.values())

    devices = derive_device_list(layout)
    assert {device["device_id"]: device["_targets"] for device in devices} == {
        f"node_{route['node_id']}": [route["strip_id"]]
        for route in config.get("layout.digital_outputs")
    }
    for device in devices:
        assert device["device_type"] == "wled_board"
        assert device["status"] == "offline"
        assert not device["connection_confirmed"]


def test_known_targets_keep_app_names():
    layout = Layout(strips=[ZoneDef("strip_11", pixel_count=3), ZoneDef("strip_22", pixel_count=4)])
    names = {item["target_id"]: item["name"] for item in derive_capabilities_targets(layout)}
    assert names["strip_11"] == "屏幕上方"
    assert names["strip_22"] == "地面边缘"


def test_unresolved_node_keeps_its_logical_target():
    layout = Layout(
        strips=[ZoneDef("strip_99", pixel_count=10)],
        digital_nodes=[DigitalNodeMapping(5, "wled-strip-99.local", 4048, 10, enabled=False)],
    )
    assert derive_capabilities_targets(layout)[1] == {"target_id": "strip_99", "name": "strip_99"}
    device, = derive_device_list(layout)
    assert device["device_id"] == "node_5"
    assert not device["enabled"] and not device["connection_confirmed"]
    assert device["status"] == "offline"
    assert device["error_code"] == "MDNS_UNRESOLVED"
