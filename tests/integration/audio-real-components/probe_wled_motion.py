"""Measure managed DDP packet cadence and verify pixel content advances."""

from __future__ import annotations

import json
import hashlib
import math
import select
import shutil
import socket
import statistics
import struct
import sys
import tempfile
import time
from dataclasses import dataclass
from pathlib import Path

import yaml


DDP_HEADER = struct.Struct("!BBBBIH")
DDP_VERSION_1 = 0x40
DDP_PUSH = 0x01
DDP_RGB24 = 0x0B
DDP_DISPLAY = 1
MOTION_SPEED = 10.0
STATIC_SECONDS = 1.0
MOTION_SECONDS = 3.2


@dataclass(frozen=True)
class Datagram:
    received_at: float
    sequence: int
    payload: bytes


def parse_ddp(packet: bytes, expected_pixels: int) -> Datagram:
    if len(packet) < DDP_HEADER.size:
        raise AssertionError(f"DDP_ORACLE: short packet ({len(packet)} bytes)")
    flags, sequence, data_type, destination, offset, length = DDP_HEADER.unpack_from(packet)
    payload = packet[DDP_HEADER.size:]
    if flags & 0xC0 != DDP_VERSION_1 or not flags & DDP_PUSH:
        raise AssertionError(f"DDP_ORACLE: invalid version or missing PUSH: flags={flags:#x}")
    if sequence == 0 or sequence > 15:
        raise AssertionError(f"DDP_ORACLE: unexpected sequence number {sequence}")
    if data_type != DDP_RGB24 or destination != DDP_DISPLAY or offset != 0:
        raise AssertionError(
            f"DDP_ORACLE: unexpected header type={data_type:#x} destination={destination} offset={offset}"
        )
    if length != len(payload) or length != expected_pixels * 3:
        raise AssertionError(
            f"DDP_ORACLE: payload length {len(payload)} declared {length}; expected {expected_pixels * 3}"
        )
    return Datagram(time.perf_counter(), sequence, payload)


def independent_packet(pixels: list[tuple[int, int, int]], sequence: int) -> bytes:
    """Build a single-packet DDP RGB frame without using the production codec."""
    payload = bytes(channel for pixel in pixels for channel in pixel)
    header = DDP_HEADER.pack(
        DDP_VERSION_1 | DDP_PUSH,
        ((sequence - 1) % 15) + 1,
        DDP_RGB24,
        DDP_DISPLAY,
        0,
        len(payload),
    )
    return header + payload


def output_routes(profile):
    layout = profile["layout"]
    nodes = {node["node_id"]: node for node in layout["digital_nodes"]}
    strips = {strip["id"]: strip["pixel_count"] for strip in layout["strips"]}
    outputs = {item["node_id"]: item for item in layout["digital_outputs"]}
    if (not nodes or nodes.keys() != outputs.keys()
            or len(nodes) != len(layout["digital_nodes"]) or len(nodes) != len(layout["digital_outputs"])
            or len(nodes) != len(layout["strips"]) or {item["strip_id"] for item in outputs.values()} != strips.keys()
            or any(item["output_id"] != 1 for item in outputs.values())):
        raise AssertionError("DDP_ORACLE: expected one independent output per WLED node")
    pixels = {key: strips[item["strip_id"]] for key, item in outputs.items()}
    reverse = {key for key, item in outputs.items() if item.get("direction") == "reverse"}
    return nodes, outputs, pixels, reverse


def socket_routes(profile: dict) -> tuple[dict[int, socket.socket], dict[int, str], dict[int, int]]:
    nodes, _, pixels, _ = output_routes(profile)
    node_ids = sorted(nodes)
    with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as probe:
        probe.bind(("127.0.0.1", 0))
        port = probe.getsockname()[1]

    sockets = {}
    destinations = {}
    for index, node_id in enumerate(node_ids, start=2):
        address = f"127.0.0.{index}"
        receiver = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        try:
            receiver.bind((address, port))
        except OSError:
            receiver.close()
            for opened in sockets.values():
                opened.close()
            raise
        receiver.setblocking(False)
        sockets[node_id] = receiver
        destinations[node_id] = address
    return sockets, destinations, pixels


def send_reference(sockets, destinations, pixel_counts, positions, sequence):
    for node_id, receiver in sockets.items():
        count = pixel_counts[node_id]
        pixels = [(0, 0, 0)] * count
        if positions is None:
            pixels = [(20, 80, 180)] * count
        else:
            pixels[positions % count] = (0, 200, 20)
        packet = independent_packet(pixels, sequence)
        with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as sender:
            sender.sendto(packet, (destinations[node_id], receiver.getsockname()[1]))
    return sequence + 1


def drain(sockets) -> None:
    for receiver in sockets.values():
        while True:
            try:
                receiver.recv(4096)
            except BlockingIOError:
                break


def capture(sockets, pixels, duration: float) -> dict[int, list[Datagram]]:
    stop_at = time.perf_counter() + duration
    frames = {node_id: [] for node_id in sockets}
    while time.perf_counter() < stop_at:
        remaining = stop_at - time.perf_counter()
        ready, _, _ = select.select(list(sockets.values()), [], [], min(remaining, 0.1))
        for receiver in ready:
            while True:
                try:
                    packet = receiver.recv(4096)
                except BlockingIOError:
                    break
                node_id = next(key for key, value in sockets.items() if value is receiver)
                frames[node_id].append(parse_ddp(packet, pixels[node_id]))
    return frames


def require_complete_frames(frames, label: str, minimum: int = 20) -> None:
    counts = {node_id: len(items) for node_id, items in frames.items()}
    missing = {node: count for node, count in counts.items() if count < minimum}
    if missing:
        raise AssertionError(f"{label}: insufficient received frames per node: {missing}; all={counts}")


def pixel_triplets(payload: bytes) -> list[tuple[int, int, int]]:
    return [tuple(payload[index:index + 3]) for index in range(0, len(payload), 3)]


def peak_position(payload: bytes) -> int:
    pixels = pixel_triplets(payload)
    energies = [sum(pixel) for pixel in pixels]
    maximum = max(energies, default=0)
    if maximum == 0 or energies.count(maximum) != 1:
        raise AssertionError("MOTION_ORACLE: expected exactly one nonzero peak pixel")
    return energies.index(maximum)


def verify_trajectory(frames: dict[int, list[Datagram]], pixel_counts: dict[int, int], speed: float, reverse=()) -> dict[int, dict]:
    evidence = {}
    for node_id, items in frames.items():
        if len(items) < 2:
            raise AssertionError(f"MOTION_ORACLE: node {node_id} received fewer than two frames")
        items = sorted(items, key=lambda frame: frame.received_at)
        positions = [peak_position(frame.payload) for frame in items]
        count = pixel_counts[node_id]
        if node_id in reverse:
            positions = [count - 1 - position for position in positions]
        origin = items[0].received_at
        first_position = positions[0]
        errors = []
        for frame, position in zip(items[1:], positions[1:]):
            expected = (first_position + math.floor((frame.received_at - origin) * speed + 1e-9)) % count
            forward_error = (position - expected) % count
            errors.append(min(forward_error, count - forward_error))
        unique_positions = len(set(positions))
        if unique_positions < 4 or max(errors, default=0) > 2:
            raise AssertionError(
                f"MOTION_ORACLE: node {node_id} failed forward trajectory; "
                f"unique={unique_positions}, max_pixel_error={max(errors, default=0)}"
            )
        evidence[node_id] = cadence(items) | {
            "unique_positions": unique_positions,
            "start_position": positions[0],
            "end_position": positions[-1],
            "max_trajectory_error_px": max(errors, default=0),
            "payload_changes": content_changes(items),
            "longest_repeated_payload_ms": repeat_window_ms(items),
        }
    return evidence


def intervals(items: list[Datagram]) -> list[float]:
    ordered = sorted(items, key=lambda item: item.received_at)
    return [(right.received_at - left.received_at) * 1000
            for left, right in zip(ordered, ordered[1:])]


def percentile(values: list[float], fraction: float) -> float | None:
    if not values:
        return None
    ordered = sorted(values)
    index = (len(ordered) - 1) * fraction
    lower = int(index)
    upper = min(lower + 1, len(ordered) - 1)
    return ordered[lower] + (ordered[upper] - ordered[lower]) * (index - lower)


def cadence(items: list[Datagram]) -> dict:
    values = intervals(items)
    ordered = sorted(items, key=lambda item: item.received_at)
    duration = ordered[-1].received_at - ordered[0].received_at if len(ordered) > 1 else 0.0
    unique_payloads = {item.payload for item in ordered}
    return {
        "packets": len(items),
        "sample_duration_ms": round(duration * 1000, 2),
        "packet_interval_ms_p50": round(statistics.median(values), 2) if values else None,
        "packet_interval_ms_p95": round(percentile(values, .95), 2) if values else None,
        "packet_interval_ms_max": round(max(values), 2) if values else None,
        "wire_sequences": len({item.sequence for item in items}),
        "unique_payloads": len(unique_payloads),
        "first_payload_sha256": hashlib.sha256(ordered[0].payload).hexdigest()[:16] if ordered else None,
        "last_payload_sha256": hashlib.sha256(ordered[-1].payload).hexdigest()[:16] if ordered else None,
        "payload_updates_per_second": round(content_changes(ordered) / duration, 2) if duration > 0 else 0.0,
    }


def content_changes(items: list[Datagram]) -> int:
    ordered = sorted(items, key=lambda item: item.received_at)
    return sum(left.payload != right.payload for left, right in zip(ordered, ordered[1:]))


def repeat_window_ms(items: list[Datagram]) -> float:
    ordered = sorted(items, key=lambda item: item.received_at)
    longest = 0.0
    start = 0
    for index in range(1, len(ordered) + 1):
        if index == len(ordered) or ordered[index].payload != ordered[start].payload:
            if index - start > 1:
                longest = max(longest, (ordered[index - 1].received_at - ordered[start].received_at) * 1000)
            start = index
    return round(longest, 2)


def manual_spec(targets):
    return {
        "role": "manual",
        "role_on_video_end": "none",
        "show": None,
        "mode": "auto",
        "target": {"kind": "none"},
        "video_generation": 1,
        "seek_generation": 0,
        "program_playing": False,
        "mic_sender": None,
        "targets": targets,
    }


def manual_targets(pixel_counts, effect, color, params=None):
    targets = []
    for node_id in pixel_counts:
        strip_id = STRIP_BY_NODE[node_id]
        targets.append({
            "target_id": strip_id,
            "effect_type": effect,
            "color": color,
            "effect_params": params or {},
        })
    return targets


STRIP_BY_NODE = {}


def report_static(frames):
    result = {}
    for node_id, items in frames.items():
        payloads = {frame.payload for frame in items}
        pixels = pixel_triplets(items[-1].payload)
        if len(payloads) != 1 or not pixels or len(set(pixels)) != 1:
            raise AssertionError(
                f"STATIC_ORACLE: node {node_id} changed content or had nonuniform output; "
                f"payloads={len(payloads)}"
            )
        result[node_id] = cadence(items) | {
            "payload_changes": content_changes(items),
            "longest_repeated_payload_ms": repeat_window_ms(items),
            "pixel": pixels[0],
        }
    return result


def reject_fresh_static_replay(frames, pixel_counts):
    low_sequence_nodes = [node for node, items in frames.items()
                          if len({item.sequence for item in items}) < 2]
    if low_sequence_nodes:
        raise AssertionError(
            f"NEGATIVE_ORACLE: replay did not use fresh sequence values: {low_sequence_nodes}"
        )
    try:
        verify_trajectory(frames, pixel_counts, MOTION_SPEED)
    except AssertionError as exc:
        if "MOTION_ORACLE" not in str(exc):
            raise
        return str(exc)
    raise AssertionError("NEGATIVE_ORACLE: fresh datagrams with stale static content were accepted as motion")


def independent_reference_check(sockets, destinations, pixel_counts):
    sequence = 1
    for _ in range(3):
        sequence = send_reference(sockets, destinations, pixel_counts, None, sequence)
    static = capture(sockets, pixel_counts, .15)
    # A short collection window may coalesce reference traffic; verify parsed content directly below.
    if not any(static.values()):
        raise AssertionError("REFERENCE_ORACLE: constant DDP packet was not received")
    for items in static.values():
        if items and any(len(set(pixel_triplets(frame.payload))) != 1 for frame in items):
            raise AssertionError("REFERENCE_ORACLE: constant reference frame was not constant")

    drain(sockets)
    sequence = 1
    expected = {node_id: set() for node_id in sockets}
    for position in range(6):
        sequence = send_reference(sockets, destinations, pixel_counts, position, sequence)
        received = capture(sockets, pixel_counts, .02)
        for node_id, items in received.items():
            expected[node_id].update(peak_position(item.payload) for item in items)
    if any(len(positions) < 3 for positions in expected.values()):
        raise AssertionError(f"REFERENCE_ORACLE: known moving DDP control did not advance: {expected}")
    drain(sockets)
    return {node: len(positions) for node, positions in expected.items()}


def run():
    global STRIP_BY_NODE
    repository = Path(__file__).resolve().parents[3]
    if str(repository) not in sys.path:
        sys.path.insert(0, str(repository))
    from host_services.managed_adapter import ManagedAdapter

    source = repository / "config"
    config = yaml.safe_load((source / "profiles/rk3588-host-service.yaml").read_text(encoding="utf-8"))
    output_fps = float(config["system"]["output_fps"])
    _, outputs, _, reverse = output_routes(config)
    STRIP_BY_NODE = {key: item["strip_id"] for key, item in outputs.items()}
    with tempfile.TemporaryDirectory(prefix="light-belt-ddp-motion-") as temp:
        root = Path(temp)
        local = root / "config"
        (local / "profiles").mkdir(parents=True)
        for name in ("system.yaml", "layout.yaml", "effects.yaml", "outputs.yaml"):
            shutil.copyfile(source / name, local / name)
        sockets, destinations, pixel_counts = socket_routes(config)
        try:
            independent_reference = independent_reference_check(sockets, destinations, pixel_counts)
            port = next(iter(sockets.values())).getsockname()[1]
            config["outputs"]["ddp"]["port"] = port
            for node in config["layout"]["digital_nodes"]:
                node["host"] = destinations[int(node["node_id"])]
                node["port"] = port
            profile = local / "profiles/loopback.yaml"
            profile.write_text(yaml.safe_dump(config), encoding="utf-8")
            adapter = ManagedAdapter(str(profile), "unused")
            adapter.set_ddp_destinations(destinations)
            try:
                adapter.configure(manual_spec(manual_targets(
                    pixel_counts, "static", [0.55, 0.12, 0.04])), wait=True)
                time.sleep(.65)
                drain(sockets)
                static_frames = capture(sockets, pixel_counts, STATIC_SECONDS)
                require_complete_frames(static_frames, "STATIC_ORACLE")
                static_result = report_static(static_frames)

                drain(sockets)
                adapter.configure(manual_spec(manual_targets(
                    pixel_counts, "single_dot", [0.0, 0.2, 1.0],
                    {"speed": MOTION_SPEED, "direction": "forward"})), wait=True)
                time.sleep(.65)
                drain(sockets)
                motion_frames = capture(sockets, pixel_counts, MOTION_SECONDS)
                require_complete_frames(motion_frames, "MOTION_ORACLE")
                motion_result = verify_trajectory(motion_frames, pixel_counts, MOTION_SPEED, reverse)

                drain(sockets)
                adapter.configure(manual_spec(manual_targets(
                    pixel_counts, "single_dot", [0.0, 0.2, 1.0],
                    {"speed": 0.0, "direction": "forward"})), wait=True)
                time.sleep(.65)
                drain(sockets)
                stale_frames = capture(sockets, pixel_counts, 1.0)
                require_complete_frames(stale_frames, "NEGATIVE_ORACLE")
                stale_rejected = reject_fresh_static_replay(stale_frames, pixel_counts)
            finally:
                adapter.configure({"role": "none"})
            print(json.dumps({
                "result": "PASS",
                "profile_nodes": len(sockets),
                "profile_pixels": pixel_counts,
                "output_fps_configured": output_fps,
                "motion_speed_pixels_per_second": MOTION_SPEED,
                "static_duration_seconds": STATIC_SECONDS,
                "motion_duration_seconds": MOTION_SECONDS,
                "independent_reference_unique_positions": independent_reference,
                "static": static_result,
                "fresh_sequence_stale_payload_negative": {
                    "result": "REJECTED_AS_EXPECTED",
                    "packets": {node: len(items) for node, items in stale_frames.items()},
                    "reason": stale_rejected,
                },
                "managed_motion": motion_result,
            }, sort_keys=True), flush=True)
        finally:
            for receiver in sockets.values():
                receiver.close()


if __name__ == "__main__":
    run()
