from pathlib import Path
import re

from host_services.config import WLED_RUNTIME_PROFILE, WLED_TEMPLATE_PROFILE
from light_engine.config import Config
from light_engine.mapping import Layout
from light_engine.outputs import OutputMode, create_outputs


ROOT = Path(__file__).resolve().parents[1]


def test_service_starts_real_host_with_generated_profile():
    unit = (ROOT / "systemd/user/light-belt-host.service").read_text(encoding="utf-8")
    defaults = dict(re.findall(r"^Environment=(\w+)=(.+)$", unit, re.MULTILINE))
    assert defaults["ENGINE_ADAPTER"] == "real"
    assert (ROOT / defaults["ENGINE_PROFILE_PATH"]).resolve() == WLED_RUNTIME_PROFILE.resolve()
    assert WLED_RUNTIME_PROFILE.resolve() != WLED_TEMPLATE_PROFILE.resolve()
    assert any(
        line.startswith("ExecStart=") and line.split()[-2:] == ["-m", "host_services"]
        for line in unit.splitlines()
    )
    assert (ROOT / "host_services/__main__.py").is_file()


def test_current_profile_maps_one_independent_ddp_route_per_strip():
    config = Config(WLED_TEMPLATE_PROFILE)
    outputs = create_outputs(config)
    assert set(outputs) == {"ddp"}
    assert outputs["ddp"].mode is OutputMode.PRODUCTION
    strips = Layout.from_config(config).strips
    counts = {strip.id: strip.pixel_count for strip in strips}
    nodes = config.get("layout.digital_nodes")
    routes = config.get("layout.digital_outputs")
    assert len(nodes) == len(strips) == len(routes) == 9
    assert len({node["host"] for node in nodes}) == len(nodes)
    assert {route["node_id"] for route in routes} == {node["node_id"] for node in nodes}
    assert len({route["node_id"] for route in routes}) == len(nodes)
    assert {route["strip_id"] for route in routes} == set(counts)
    assert all(route["output_id"] == 1 for route in routes)
    assert counts["strip_44"] == 35
    assert sum(counts.values()) == 279
