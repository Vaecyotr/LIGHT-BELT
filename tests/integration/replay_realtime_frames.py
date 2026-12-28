"""Replay fixed AV observations through a checkout and record independently comparable frames."""

import argparse
import hashlib
import json
import math
from pathlib import Path
import random
import subprocess
import time
from types import SimpleNamespace

import numpy as np

from light_engine.config import Config
from light_engine.effects import create_effect, list_effects
from light_engine.mapping import Layout, PhysicalMapping
from light_engine.models import AudioFeatures, AudioInputFrame, EffectContext, VideoFeatures
from light_engine.outputs.ddp_output import encode_ddp_packets
from light_engine.outputs.transform import OutputTransform
from light_engine.show.compositor import ShowRuntime, black_base_frame
from light_engine.show.loader import TargetCatalog, load_show


FPS = 30
# 仅用于同历史归档逐帧比较，默认回放使用 Host 的实际布局。
SCALED_STRIPS = ("strip_12", "strip_22", "strip_32", "strip_43", "strip_44")
LENGTHS = {200: (40, 40, 40, 20, 20), 107: (17, 20, 10, 10, 10),
           279: (75, 75, 19, 35, 35)}


def layout_for(size=None):
    profile = Config(Path("config/profiles/rk3588-host-service.yaml").resolve())
    if size is not None:
        counts = dict(zip(SCALED_STRIPS, LENGTHS[size]))
        for strip in profile.get("layout.strips"):
            strip["pixel_count"] = counts.get(strip["id"], 10)
    Config._instance = profile
    layout = Layout.from_config(profile)
    if size is not None:
        assert sum(strip.pixel_count for strip in layout.strips) == size
    return profile, layout


def audio_at(at):
    return AudioFeatures(
        at, rms=0.45 + 0.22 * math.sin(at * 2.1), bass=0.5 + 0.23 * math.sin(at * 3),
        mid=0.4, treble=0.3, onset=0.85 if round(at * FPS) % 15 == 0 else 0.05,
        dominant_frequency=800 + 300 * math.sin(at), beat=round(at * FPS) % 15 == 0,
        silence=False,
    )


def video_at(at):
    color = tuple(0.42 + 0.25 * math.sin(at * rate + phase)
                  for phase, rate in enumerate((0.7, 0.4, 0.5)))
    zones = ("left", "right", "top", "bottom", "center")
    edge = tuple((index / 40, 0.4 + 0.3 * math.sin(at), 1 - index / 40)
                 for index in range(41))
    extra = {}
    if "edge_profiles" in VideoFeatures.__dataclass_fields__:
        extra["edge_profiles"] = {zone: edge for zone in zones[:4]}
    return VideoFeatures(
        at, color, color, {zone: color for zone in zones}, 0.45, 0.5, 0, **extra,
    )


def digest(data):
    return hashlib.sha256(data).hexdigest()


def payloads(physical):
    def bytes_for(node):
        colors = [tuple(round(channel * 255) for channel in pixel)
                  for output in node.outputs for pixel in output.pixels]
        return b"".join(encode_ddp_packets(colors, sequence=physical.sequence))
    return {node.node_id: bytes_for(node) for node in physical.digital_frames}


def packet_rgb(wire):
    rgb = bytearray()
    while wire:
        assert len(wire) >= 10 and int.from_bytes(wire[4:8], "big") == len(rgb)
        length = int.from_bytes(wire[8:10], "big")
        assert 0 < length <= len(wire) - 10
        rgb.extend(wire[10:10 + length])
        wire = wire[10 + length:]
    return bytes(rgb)


def measure(produced, mapper, transform):
    assert produced.all_pixels_valid(), produced.timestamp
    rgb = np.array([color for strip in produced.strips for color in strip.pixels],
                   dtype="<f8")
    mapped = mapper.map(transform.apply_to_frame(produced))
    wire = payloads(mapped)
    return {
        "t": produced.timestamp, "logical": digest(rgb.tobytes()),
        "physical": digest(b"".join(wire.values())),
        "node_payloads": {node: digest(packet_rgb(packet)) for node, packet in wire.items()},
    }


def direction_oracle(profile, layout, transform):
    frame = black_base_frame(timestamp=0, sequence=1, analog_zones=layout.zones,
                             digital_strips=layout.strips)
    strip = max(frame.strips, key=lambda item: item.pixel_count)
    strip.pixels = [(index / max(1, strip.pixel_count - 1), 0.25, 0)
                    for index in range(strip.pixel_count)]
    transformed = transform.apply_to_frame(frame)
    output = next(route for route in profile.get("layout.digital_outputs")
                  if route["strip_id"] == strip.strip_id)
    node = output["node_id"]
    original = output.get("direction")
    try:
        output["direction"] = "forward"
        forward = payloads(PhysicalMapping(Layout.from_config(profile)).map(transformed))
        output["direction"] = "reverse"
        reverse = payloads(PhysicalMapping(Layout.from_config(profile)).map(transformed))
    finally:
        if original is None:
            del output["direction"]
        else:
            output["direction"] = original
    logical = next(item for item in transformed.strips if item.strip_id == strip.strip_id)
    colors = [bytes(round(value * 255) for value in pixel) for pixel in logical.pixels]
    assert packet_rgb(forward[node]) == b"".join(colors)
    assert packet_rgb(reverse[node]) == b"".join(reversed(colors))
    assert all(reverse[other] == value for other, value in forward.items() if other != node)
    return {"node": node, "forward": forward[node].hex(), "reverse": reverse[node].hex()}


def replay_show(profile, layout, show_path, managed):
    if managed:
        from light_engine.managed import Content
        from light_engine.media.media_observer import MediaObservation
        from light_engine.media.mpv_adapter import MpvState

        command = {"role": "show", "mpv_socket": "offline", "target": {"kind": "none"},
                   "video_generation": 1, "seek_generation": 0,
                   "show": {"show_yaml": str(show_path), "media_path": "offline.flac"}}
        content = Content(profile, command, layout, definition=Content.prepare(profile, command, layout))
        audio = SimpleNamespace(poll=lambda at, **_options: AudioInputFrame(features=audio_at(at)))

        def render(at, _dt, _index):
            content.media_observer = SimpleNamespace(snapshot=lambda: MediaObservation(
                timeline=(1, 0), state=MpvState(at, False, False, at), received_at=at, quality="fresh"))
            content.renderer._latest_video = video_at(at)
            return content.render(audio, command)
        return render, content.close
    show = load_show(show_path, TargetCatalog.from_layout(layout))
    runtime = ShowRuntime.from_layout(show, layout, seed=17)

    def render(at, dt, index):
        base = black_base_frame(timestamp=at, sequence=0, analog_zones=layout.zones,
                                 digital_strips=layout.strips)
        context = EffectContext(at, dt, 0, video_at(at), audio_input=AudioInputFrame(features=audio_at(at)))
        return runtime.render(context, base)
    return render, lambda: None


def run(args):
    started = time.perf_counter()
    show_path = Path("assets/energy-wakeup/energy-wakeup.yaml").resolve()
    revision = args.archive_revision or subprocess.check_output(
        ["git", "rev-parse", "HEAD"], text=True,
    ).strip()
    output = {"revision": revision,
              "managed": args.managed, "stride": args.stride,
              "show_sha256": digest(show_path.read_bytes().replace(b"\r\n", b"\n")),
              "layouts": {}}
    for size in (LENGTHS if args.historical else (None,)):
        random.seed(17)
        profile, layout = layout_for(size)
        mapper = PhysicalMapping(layout)
        transform = OutputTransform(global_brightness=profile.get("system.smoothing.max_brightness"),
                                    gamma=profile.get("system.smoothing.gamma"))
        render, close = replay_show(profile, layout, show_path, args.managed)
        try:
            frames = [measure(render(index / FPS, args.stride / FPS, index), mapper, transform)
                      for index in range(0, 305 * FPS, args.stride)]
        finally:
            close()
        definitions = {"strip_defs": profile.get("layout.strips"), "zone_defs": profile.get("layout.zones")}
        effects = {}
        for name in sorted(list_effects()):
            random.seed(17)
            effect = create_effect(name)
            effects[name] = []
            for index in range(60):
                at = index / FPS
                context = EffectContext(at, 1 / FPS, 0, video_at(at), audio_input=AudioInputFrame(features=audio_at(at)),
                                        mode_parameters=definitions)
                effects[name].append(measure(effect.process(context), mapper, transform))
        output["layouts"][sum(strip.pixel_count for strip in layout.strips)] = {"show": frames, "effects": effects,
                                   "direction": direction_oracle(profile, layout, transform)}
    output["elapsed_s"] = time.perf_counter() - started
    args.output.write_text(json.dumps(output, separators=(",", ":")), encoding="utf-8")
    print(json.dumps({"revision": output["revision"], "elapsed_s": output["elapsed_s"],
                      "frames_per_layout": len(frames), "effects": len(effects)}))


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument("--stride", type=int, default=6)
    parser.add_argument("--historical", action="store_true", help="Replay archived fixture sizes only")
    parser.add_argument("--managed", action="store_true")
    parser.add_argument("--archive-revision", help="Commit recorded when extracting a Git archive")
    options = parser.parse_args()
    if not 1 <= options.stride <= 30:
        parser.error("stride must be in 1–30")
    run(options)
