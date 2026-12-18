"""Check the entry points a maintainer follows from the project documentation."""

from pathlib import Path
import re
from urllib.parse import unquote, urlsplit

import pytest

from host_services.config import WLED_RUNTIME_PROFILE, WLED_TEMPLATE_PROFILE
from light_engine.config import Config
from light_engine.mapping import Layout
from light_engine.outputs import OutputMode, create_outputs


ROOT = Path(__file__).resolve().parents[1]


def test_friday_install_migration_and_update_sources():
    guide = (ROOT / "docs/current/rk3588-bootstrap.md").read_text(encoding="utf-8")
    branch = "1130-1201-forFriday"
    assert guide.count(f"UnifiedBranch={branch}") == 2
    assert f"refs/heads/{branch}" in guide
    assert 'LIGHT_BELT_APPROVED_COMMIT="$ApprovedCommit" bash scripts/maintenance/update.sh' in guide
    assert "refs/heads/1126" not in guide


def _local_links(document: str) -> set[Path]:
    path = ROOT / document
    text = path.read_text(encoding="utf-8")
    inline = re.findall(r"\]\(([^)\s]+)", text)
    references = re.findall(r"^ {0,3}\[[^\]]+\]:\s*(\S+)", text, re.MULTILINE)
    targets = set()
    for href in inline + references:
        url = urlsplit(href.strip("<>"))
        if url.scheme or url.netloc or not url.path:
            continue
        target = (path.parent / unquote(url.path)).resolve()
        assert target.exists(), f"{document} links to missing {href}"
        targets.add(target)
    return targets


@pytest.mark.parametrize(
    "document", ["AGENTS.md", "README.md", "INSTALL_AND_RUN.md", "docs/IMPLEMENTATION_PLAN.md"]
)
def test_entry_points_have_resolvable_local_navigation(document):
    assert _local_links(document)


def test_quick_start_reaches_production_configuration_and_installer():
    links = _local_links("README.md")
    assert WLED_TEMPLATE_PROFILE.resolve() in links
    assert ROOT / "INSTALL_AND_RUN.md" in links
    deployment = ROOT / "docs/current/rk3588-bootstrap.md"
    assert deployment in _local_links("INSTALL_AND_RUN.md")
    installer = ROOT / "scripts/bootstrap-rk3588.sh"
    assert installer in links
    assert ROOT / "systemd/user/light-belt-host.service" in links
    assert (installer.parent / "deploy/rk3588/bootstrap.sh").is_file()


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
