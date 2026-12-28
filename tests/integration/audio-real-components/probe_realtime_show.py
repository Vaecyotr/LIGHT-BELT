"""Record the original 305-second Show through the Host, mpv and the configured UDP receivers."""

import argparse
import asyncio
from collections import Counter
from contextlib import ExitStack
import hashlib
import json
import os
from pathlib import Path
from queue import SimpleQueue
import selectors
import shutil
import socket
import subprocess
import tempfile
from threading import Event, Thread
import time
from unittest.mock import patch

from fastapi import Request
from host_services import config, engine_adapter as host
from host_services.audio_routing import PulseAudioRouter
from host_services.bluez_backend import LinuxBluezBackend
from host_services.control_preferences import ControlPreferences
from host_services.managed_adapter import ManagedAdapter
from host_services.routers.playback import play
from host_services.schemas import PlayRequest
from scripts.hardware.capture_realtime_acceptance import process_sample
from probe import pactl_with_installed_bt_policy
from probe_av_sync import local_profile
from probe_playback import compositor
from probe_wled_motion import parse_ddp
import yaml


FAULT_TARGET = "198.18.0.2"


def route_failure(blocked):
    """Only callable in the network namespace created by the integration runner."""
    own_namespace = os.stat("/proc/self/ns/net").st_ino
    init_namespace = os.stat("/proc/1/ns/net").st_ino
    if own_namespace == init_namespace:
        raise RuntimeError("network fault injection requires a private network namespace")
    commands = (
        [("addr", "del", FAULT_TARGET + "/32", "dev", "lo"),
         ("route", "add", "unreachable", FAULT_TARGET + "/32")]
        if blocked else
        [("route", "del", "unreachable", FAULT_TARGET + "/32"),
         ("addr", "add", FAULT_TARGET + "/32", "dev", "lo")]
    )
    for command in commands:
        subprocess.run(["ip", *command], check=True, timeout=3)


def receivers(stack, fault_node):
    poller = stack.enter_context(selectors.DefaultSelector())
    addresses = {}
    port = 0
    nodes = yaml.safe_load(config.WLED_TEMPLATE_PROFILE.read_text(encoding="utf-8"))["layout"]["digital_nodes"]
    if fault_node is not None and fault_node not in {item["node_id"] for item in nodes}:
        raise ValueError(f"unknown fault node: {fault_node}")
    for item in nodes:
        node = item["node_id"]
        address = FAULT_TARGET if node == fault_node else f"127.0.0.{node}"
        wire = stack.enter_context(socket.socket(socket.AF_INET, socket.SOCK_DGRAM))
        wire.setsockopt(socket.SOL_SOCKET, socket.SO_RCVBUF, 512 * 1024)
        wire.bind((address, port))
        port = wire.getsockname()[1]
        poller.register(wire, selectors.EVENT_READ, node)
        addresses[node] = address
    return poller, port, addresses


def record_wire(poller, pixels, journal, done, failures, counts):
    try:
        while not done.is_set():
            for event, _ in poller.select(0.1):
                packet = event.fileobj.recv(4096)
                node = event.data
                frame = parse_ddp(packet, pixels[node])
                journal({
                    "event": "udp", "node": node, "wire_seq": frame.sequence,
                    "rgb": frame.payload.hex(),
                })
                counts[node] += 1
    except (OSError, AssertionError) as exc:
        failures.put(exc)


def record_player(peer, journal, done, eof, failures):
    pending = b""
    try:
        while not done.is_set():
            try:
                chunk = peer.recv(8192)
            except TimeoutError:
                continue
            if not chunk:
                return
            pending += chunk
            while b"\n" in pending:
                line, pending = pending.split(b"\n", 1)
                event = json.loads(line)
                if event.get("event") in {"property-change", "end-file"}:
                    journal(event)
                if event.get("event") == "end-file" and event.get("reason") == "eof":
                    eof.set()
    except (OSError, ValueError) as exc:
        failures.put(exc)


def run(args):
    dest = args.evidence.resolve()
    dest.mkdir(parents=True, exist_ok=False)
    with tempfile.TemporaryDirectory(prefix="lb-realtime-") as temporary, ExitStack() as stack:
        root = Path(temporary)
        endpoint = str(root / "mpv.sock")
        poller, port, addresses = receivers(stack, args.fault_node)
        profile = local_profile(root, port, addresses)
        layout = yaml.safe_load(profile.read_text())["layout"]
        strips = {strip["id"]: strip["pixel_count"] for strip in layout["strips"]}
        pixels = {item["node_id"]: strips[item["strip_id"]] for item in layout["digital_outputs"]}
        media = Path("/work/assets/energy-wakeup/energy-wakeup.mp4")
        source = root / "energy-wakeup.mp4"
        shutil.copyfile(media, source)
        with source.open("rb") as stream:
            signature = hashlib.file_digest(stream, "sha256").hexdigest()
        show = {
            "show_id": "energy-wakeup", "media_path": str(source), "duration_ms": 305621,
            "show_yaml": "/work/assets/energy-wakeup/energy-wakeup.yaml",
        }
        adapter = ManagedAdapter(str(profile), endpoint)
        host._preferences = ControlPreferences(root)
        host._real_adapter = adapter
        host.MANAGED_PULSE_AUDIO = True
        host.ENGINE_ADAPTER = "real"
        host.ENGINE_PROFILE_PATH = str(profile)
        host._enabled_wled_devices = lambda: []
        host._find_show = {show["show_id"]: show}.get
        adapter.set_ddp_destinations(addresses)
        program_audio = LinuxBluezBackend(
            bus=object(), router=PulseAudioRouter(runner=pactl_with_installed_bt_policy),
            sink="rt5616", program_pid=host.program_mpv_pid, require_program_pid=True,
        )

        def program_facts():
            return asyncio.run(program_audio.program_audio_facts(converge=False))

        samples = stack.enter_context((dest / "samples.jsonl").open("w", buffering=1))
        wire = stack.enter_context((dest / "wire.jsonl").open("w", buffering=1))
        player_log = stack.enter_context((dest / "player.jsonl").open("w", buffering=1))
        done, failures, counts = Event(), SimpleQueue(), Counter()
        eof = Event()
        player_thread = None

        def write(stream, event):
            stream.write(json.dumps(dict(event, at=time.monotonic()), ensure_ascii=False) + "\n")

        thread = Thread(target=record_wire, args=(
            poller, pixels, lambda event: write(wire, event), done, failures, counts,
        ))
        thread.start()
        senders = set()
        observed_faults = set()
        try:
            with patch.object(config, "MPV_SOCKET_PATH", endpoint), \
                    patch.object(config, "uses_wayland", lambda: True), \
                    patch.object(host, "_publish_wled_destinations",
                                 lambda _: adapter.set_ddp_destinations(addresses)), \
                    compositor(root, 800, 600):
                try:
                    started = time.monotonic()
                    write(samples, {"event": "start", "media_sha256": signature, "pixels": pixels})
                    host._start_natural_end_watchdog()
                    response = play(PlayRequest(show_id=show["show_id"], start_position_ms=args.start_ms),
                                    Request({"type": "http", "headers": []}))
                    body = json.loads(response.body)
                    write(samples, {"event": "api_reply", "path": "/api/v1/playback/play",
                                    "status": response.status_code, "body": body})
                    assert response.status_code == 200 and body["data"]["show_id"] == show["show_id"], body
                    playback_started = time.monotonic()
                    peer = stack.enter_context(socket.socket(socket.AF_UNIX, socket.SOCK_STREAM))
                    peer.settimeout(0.25)
                    peer.connect(endpoint)
                    peer.sendall(b'{"command":["observe_property",1,"time-pos"],"request_id":1}\n')
                    player_thread = Thread(target=record_player, args=(
                        peer, lambda event: write(player_log, event), done, eof, failures,
                    ))
                    player_thread.start()
                    write(samples, {"event": "play_accepted",
                                    "startup_s": playback_started - started})
                    blocked = False
                    saw_failure = False
                    saw_recovery = False
                    fault_counts = None
                    fault_installed_at = None
                    recovered_from = None
                    saw_program_pcm = False
                    next_observation = playback_started
                    max_position = 0
                    while time.monotonic() - playback_started < args.seconds + 15:
                        if not failures.empty():
                            raise failures.get()
                        if time.monotonic() >= next_observation:
                            host.observe_media(probe_program_audio=program_facts)
                            next_observation = time.monotonic() + config.STATE_PUBLISH_INTERVAL_SECONDS
                        playback = host.get_playback_state()
                        status = adapter.status
                        if adapter.sender is not None:
                            senders.add(adapter.sender)
                        if status.get("role_phase") == "fault":
                            observed_faults.add(status.get("reason"))
                        audio = status.get("audio", {})
                        saw_program_pcm |= audio.get("effective") == "program_pcm" and audio.get("phase") == "applied"
                        position = playback.get("position_ms", 0)
                        max_position = max(max_position, position)
                        pids = [host.program_mpv_pid(), adapter.sender.pid if adapter.sender else None]
                        write(samples, {"event": "status", "playback": playback,
                                        "lighting": status, "packets": dict(counts),
                                        "processes": [process_sample(pid) for pid in pids if pid]})
                        if args.fault_node and position >= args.start_ms + 12000 and not blocked and not saw_recovery:
                            route_failure(True)
                            fault_installed_at = time.monotonic()
                            blocked = True
                            write(samples, {"event": "route_blocked", "node": args.fault_node})
                        if blocked:
                            if fault_counts is None and time.monotonic() - fault_installed_at >= 0.25:
                                # Exclude release of packets already queued before route installation.
                                fault_counts = counts.copy()
                                write(samples, {"event": "outage_measurement_start", "packets": fault_counts})
                            submission = status.get("node_submissions", {}).get(str(args.fault_node), {})
                            healthy = [entry for node, entry in status.get("node_submissions", {}).items()
                                       if node != str(args.fault_node) and entry.get("submitted")]
                            if healthy and submission.get("submitted") is False:
                                saw_failure = True
                            if position >= args.start_ms + 16000:
                                ended_fault = counts.copy()
                                assert fault_counts is not None, "route outage window was not sampled"
                                assert ended_fault[args.fault_node] == fault_counts[args.fault_node]
                                assert all(ended_fault[node] - fault_counts[node] >= 40
                                           for node in addresses if node != args.fault_node)
                                route_failure(False)
                                blocked = False
                                saw_recovery = True
                                recovered_from = ended_fault[args.fault_node]
                                write(samples, {"event": "route_restored", "node": args.fault_node})
                        if max_position >= args.start_ms + args.seconds * 1000 and args.seconds < 305:
                            break
                        if playback["playback_state"] in ("stopped", "error"):
                            break
                        time.sleep(0.2)
                    assert playback["playback_state"] != "error", playback
                    assert not observed_faults, observed_faults
                    assert saw_program_pcm, ("PROGRAM_PCM_ORACLE", status)
                    if args.seconds == 305:
                        assert playback["playback_state"] == "stopped", playback
                        assert eof.wait(2), "mpv did not report a natural end on the independent connection"
                    else:
                        assert max_position >= args.start_ms + (args.seconds - 1) * 1000, (
                            max_position, playback,
                        )
                    expected_packets = int(20 * args.seconds)
                    assert min(counts.values(), default=0) >= expected_packets and counts.keys() == addresses.keys(), counts
                    if args.fault_node:
                        assert saw_failure and saw_recovery, status
                        assert counts[args.fault_node] > recovered_from + 30, counts
                    print(json.dumps({"max_position_ms": max_position, "packets": counts,
                                      "elapsed_s": time.monotonic() - started,
                                      "natural_eof": eof.is_set(),
                                      "hardware_verified": False}), flush=True)
                finally:
                    host.shutdown()
                assert senders and all(sender.poll() == 0 for sender in senders), [
                    (sender.pid, sender.poll()) for sender in senders
                ]
        finally:
            done.set()
            thread.join(timeout=2)
            if player_thread is not None:
                player_thread.join(timeout=2)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--evidence", required=True, type=Path)
    parser.add_argument("--seconds", type=int, default=305)
    parser.add_argument("--start-ms", type=int, default=0)
    parser.add_argument("--fault-node", type=int)
    args = parser.parse_args()
    if (args.seconds < (20 if args.fault_node else 6) or args.start_ms < 0
            or args.start_ms + args.seconds * 1000 > 305000):
        parser.error("the network case needs 20–305 seconds and the run must fit the Show")
    run(args)


if __name__ == "__main__":
    main()
