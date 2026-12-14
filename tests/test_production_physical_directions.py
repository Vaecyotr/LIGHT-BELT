"""Production physical wiring direction through generated profiles and DDP."""

from __future__ import annotations

from pathlib import Path
from shutil import copyfile

from light_engine.config import Config
from light_engine.mapping import Layout, PhysicalMapping
from light_engine.models import DigitalStrip, PixelFrame
from light_engine.outputs.ddp_output import DdpOutput
from scripts.runtime.resolve_nodes import resolve_profile


def test_generated_production_ddp_reverses_only_strips_43_and_44(
    tmp_path: Path,
) -> None:
    # Each RGB triple identifies both its strip and its position. A uniform
    # fill, endpoint-only check, or a second reversal cannot satisfy this.
    pixel_counts = {
        "strip_11": 10, "strip_12": 75, "strip_21": 10,
        "strip_22": 75, "strip_31": 10, "strip_32": 19,
        "strip_41": 10, "strip_43": 35, "strip_44": 35,
    }
    source_rgb = {
        strip_id: [(int(strip_id[6:]), index, 255 - index)
                   for index in range(count)]
        for strip_id, count in pixel_counts.items()
    }
    expected_rgb = {
        strip_id: [(int(strip_id[6:]), index, 255 - index)
                   for index in (range(count - 1, -1, -1)
                                 if strip_id in {"strip_43", "strip_44"}
                                 else range(count))]
        for strip_id, count in pixel_counts.items()
    }

    def resolve(command: list[str], _timeout: int) -> str:
        hostname = command[-1]
        label = hostname.removeprefix("wled-strip-").removesuffix(".local")
        return f"{hostname} 192.0.2.{label}\n"

    for name in ("system.yaml", "layout.yaml", "effects.yaml", "outputs.yaml"):
        copyfile(Path("config") / name, tmp_path / name)
    runtime_profile = tmp_path / "runtime" / "directions.yaml"
    try:
        assert resolve_profile(
            Path("config/profiles/rk3588-host-service.yaml"), runtime_profile, resolve,
        ) == 0
        Config.reset()
        layout = Layout.from_config(Config(runtime_profile))
        assert {strip.id: strip.direction for strip in layout.strips} == {
            strip_id: "forward" for strip_id in pixel_counts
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

        # Check complete real encoder output, including PUSH, sequence, RGB24,
        # display ID, channel offset and length, independently of encoder helpers.
        expected = {
            (f"192.0.2.{strip_id[6:]}", 4048): (
                bytes((0x41, 9, 0x0B, 1, 0, 0, 0, 0, 0, len(pixels) * 3))
                + bytes(channel for pixel in pixels for channel in pixel)
            )
            for strip_id, pixels in expected_rgb.items()
        }
        assert len(datagrams) == 9
        assert {address: packet for packet, address in datagrams} == expected
    finally:
        Config.reset()
