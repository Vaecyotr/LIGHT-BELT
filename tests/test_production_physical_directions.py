"""Production physical wiring direction through generated profiles and DDP."""

from __future__ import annotations

from pathlib import Path
from shutil import copyfile

import pytest
import yaml

from light_engine.config import Config
from light_engine.mapping import Layout, PhysicalMapping
from light_engine.models import DigitalStrip, PixelFrame
from light_engine.outputs.ddp_output import DdpOutput
from scripts.runtime.resolve_nodes import resolve_profile


@pytest.mark.parametrize("alternate", [False, True])
def test_generated_production_ddp_matches_each_physical_route(tmp_path: Path, alternate: bool) -> None:
    template = Path("config/profiles/rk3588-host-service.yaml")
    data = yaml.safe_load(template.read_text(encoding="utf-8"))
    raw = data["layout"]
    if alternate:
        # 非连续节点、交换映射、跨包反向和不同路数。
        raw["strips"] = [
            {"id": "strip_a", "type": "digital", "pixel_count": 493, "video_zone": "top"},
            {"id": "strip_b", "type": "digital", "pixel_count": 7, "video_zone": "left"},
        ]
        raw["video_zone_map"] = {"top": ["strip_a"], "left": ["strip_b"]}
        raw["digital_nodes"] = [
            {"node_id": 7, "host": "wled-strip-a.local", "port": 4048},
            {"node_id": 3, "host": "wled-strip-b.local", "port": 4048},
        ]
        raw["digital_outputs"] = [
            {"node_id": 3, "output_id": 1, "gpio": 16, "strip_id": "strip_a", "direction": "reverse"},
            {"node_id": 7, "output_id": 1, "gpio": 16, "strip_id": "strip_b", "direction": "forward"},
        ]
        template = tmp_path / "alternate.yaml"
        template.write_text(yaml.safe_dump(data), encoding="utf-8")
    addresses = {n["host"]: f"192.0.2.{i}" for i, n in enumerate(raw["digital_nodes"], 1)}
    assert len(addresses) == len(raw["digital_nodes"]) > 0
    source_rgb = {
        strip["id"]: [(i, index >> 8, index & 255) for index in range(strip["pixel_count"])]
        for i, strip in enumerate(raw["strips"], 1)
    }

    def resolve(command: list[str], _timeout: int) -> str:
        return f"{command[-1]} {addresses[command[-1]]}\n"

    for name in ("system.yaml", "layout.yaml", "effects.yaml", "outputs.yaml"):
        copyfile(Path("config") / name, tmp_path / name)
    runtime_profile = tmp_path / "runtime" / "directions.yaml"
    try:
        assert resolve_profile(template, runtime_profile, resolve) == 0
        Config.reset()
        layout = Layout.from_config(Config(runtime_profile))
        assert {s.id: s.direction for s in layout.strips} == {
            s["id"]: s.get("direction", "forward") for s in raw["strips"]
        }
        logical = PixelFrame(
            timestamp=4.0,
            sequence=9,
            strips=[
                DigitalStrip(
                    strip_id=strip_id,
                    pixel_count=len(pixels),
                    pixels=[tuple(channel / 255 for channel in pixel) for pixel in pixels],
                )
                for strip_id, pixels in source_rgb.items()
            ],
        )
        original = {strip.strip_id: list(strip.pixels) for strip in logical.strips}
        physical = PhysicalMapping(layout).map(logical)
        assert {strip.strip_id: strip.pixels for strip in logical.strips} == original

        output = DdpOutput(mode="memory")
        output.open()
        try:
            output.send_frame(physical)
            datagrams = output.get_sent_datagrams()
        finally:
            output.close()

        destinations = {n["node_id"]: (addresses[n["host"]], n["port"]) for n in raw["digital_nodes"]}
        assert {address for _, address in datagrams} == set(destinations.values())
        for route in raw["digital_outputs"]:
            pixels = source_rgb[route["strip_id"]]
            if route.get("direction", "forward") == "reverse":
                pixels = pixels[::-1]
            expected = bytes(channel for pixel in pixels for channel in pixel)
            address = destinations[route["node_id"]]
            packets = [packet for packet, target in datagrams if target == address]
            payload = bytearray()
            for index, packet in enumerate(packets):
                assert packet[:4] == bytes((0x41 if index == len(packets)-1 else 0x40,
                                            (8 + index) % 15 + 1, 0x0B, 1))
                assert int.from_bytes(packet[4:8], "big") == len(payload)
                assert int.from_bytes(packet[8:10], "big") == len(packet) - 10 > 0
                payload.extend(packet[10:])
            assert payload == expected
    finally:
        Config.reset()
