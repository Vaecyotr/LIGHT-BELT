from host_services.config import WLED_TEMPLATE_PROFILE
from host_services.layout_vocab import derive_capabilities_targets, derive_device_list, derive_target_ids
from light_engine.config import Config
from light_engine.mapping import Layout, ZoneDef
from light_engine.mapping.physical import DigitalNodeMapping


def test_production_targets_match_the_cabin_and_app_controls():
    layout = Layout.from_config(Config(WLED_TEMPLATE_PROFILE))
    targets = derive_capabilities_targets(layout)
    names = {target["target_id"]: target["name"] for target in targets}
    assert derive_target_ids(layout) == names.keys()
    assert targets[0] == {"target_id": "all", "name": "全部灯带"}
    assert targets[-1] == {"target_id": "starry_sky", "name": "星空灯", "supported_effects": ["twinkle"]}
    assert names["strip_11"] == "屏幕上方"
    assert names["strip_22"] == "地面边缘"
    assert all(names.values())

    devices = derive_device_list(layout)
    assert {device["device_id"]: device["_targets"] for device in devices} == {
        f"node_{index}": [f"strip_{strip}"]
        for index, strip in enumerate((32, 41, 44, 12, 22, 31, 43, 11, 21), start=1)
    }
    for device in devices:
        assert device["device_type"] == "wled_board"
        assert device["status"] == "offline"
        assert not device["connection_confirmed"]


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
