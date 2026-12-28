"""Measure managed WLED HTTP including stalled peers, using loopback sockets."""

import argparse
import json
import os
import socket
import subprocess
import sys
import threading
import time
from contextlib import contextmanager, ExitStack
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from unittest.mock import patch


def serve():
    class WledFixture(BaseHTTPRequestHandler):
        def do_POST(self):
            payload = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
            key = self.path.rsplit("/", 1)[0]
            with self.server.state_lock:
                previous, _ = self.server.states.get(key, ({"bri": 1}, None))
                self.server.states[key] = (
                    {"on": payload["on"], "bri": payload.get("bri", previous["bri"])},
                    time.perf_counter(),
                )
            self.reply({"success": True})

        def do_GET(self):
            key, operation = self.path.rsplit("/", 1)
            if operation in {"si", "sample"}:
                with self.server.state_lock:
                    state, applied = self.server.states.get(key, ({"on": True, "bri": 1}, None))
                if operation == "sample":
                    self.reply({"state": state, "applied": applied})
                    return
            if self.path.startswith("/stall/"):
                time.sleep(1.25)
            if self.path.startswith("/unreadable/") and operation == "si":
                self.reply({"state": state, "info": {"live": True}})
                return
            payload = {"ver": "loopback"}
            if operation == "si":
                payload = {"state": state, "info": {"live": False}}
            self.reply(payload)

        def reply(self, value):
            body = json.dumps(value).encode()
            self.send_response(200)
            self.send_header("Content-Length", str(len(body)))
            try:
                self.end_headers()
                self.wfile.write(body)
            except (BrokenPipeError, ConnectionResetError, ConnectionAbortedError):
                pass

        def log_message(self, *args):
            pass

    with ThreadingHTTPServer(("127.0.0.1", 0), WledFixture) as server:
        server.request_queue_size = 128
        server.socket.listen(server.request_queue_size)
        server.states = {}
        server.state_lock = threading.Lock()
        print(server.server_port, flush=True)
        server.serve_forever()


@contextmanager
def observe_ddp():
    from light_engine.mapping.physical import DigitalNodeFrame, PhysicalFrame
    from light_engine.outputs.ddp_output import DdpOutput

    stop = threading.Event()
    arrivals = []
    with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as receiver:
        receiver.bind(("127.0.0.1", 0))
        receiver.settimeout(0.05)
        address, port = receiver.getsockname()
        output = DdpOutput(mode="production", port=port)
        output.open()

        def transmit():
            sequence = 1
            deadline = time.perf_counter()
            while not stop.is_set():
                pixels = [(0.5, 0, 0)] * 75
                pixels[sequence % 75] = (1, 0, 0)
                node = DigitalNodeFrame(1, address, port, pixels=pixels)
                output.send_frame(PhysicalFrame(sequence, deadline, digital_frames=[node]))
                sequence += 1
                deadline += 1 / 30
                stop.wait(max(0, deadline - time.perf_counter()))

        def receive():
            while not stop.is_set():
                try:
                    data = receiver.recv(4096)
                except socket.timeout:
                    continue
                if len(data) == 235 and data[0] == 0x41 and data[10:].count(255) == 1:
                    arrivals.append(time.perf_counter())

        workers = [threading.Thread(target=task) for task in (transmit, receive)]
        for worker in workers:
            worker.start()
        try:
            yield arrivals
        finally:
            stop.set()
            for worker in workers:
                worker.join()
            output.close()


def measure(operation):
    values = {}
    proc_fd = Path("/proc/self/fd")
    monitor_stop = threading.Event()

    def observe():
        while not monitor_stop.is_set():
            values["peak_threads"] = max(values["peak_threads"], threading.active_count() - 1)
            if proc_fd.is_dir():
                current = len(list(proc_fd.iterdir()))
                values["peak_fds"] = max(values.get("peak_fds", 0), current)
            monitor_stop.wait(0.002)

    values["peak_threads"] = threading.active_count()
    if proc_fd.is_dir():
        values["base_fds"] = len(list(proc_fd.iterdir()))
    monitor = threading.Thread(target=observe)
    monitor.start()
    try:
        before = time.perf_counter()
        evidence = operation()
        after = time.perf_counter()
        values["duration_ms"] = round((after - before) * 1000, 1)
        values.update(evidence)
    finally:
        monitor_stop.set()
        monitor.join()
    return values, before, after


def run(port, size, stalled):
    from urllib.request import urlopen

    from host_services import engine_adapter as host
    from host_services.wled_brightness import ManagedStateError, apply_managed

    host._preferences = None
    devices = [
        {"device_id": f"node_{i}", "device_type": host.WLED_DEVICE_TYPE,
         "host": f"127.0.0.1:{port}/{'stall' if i < stalled else 'online'}/{i}"}
        for i in range(size)
    ]
    host._devices = devices

    def detect():
        host._probe_devices()
        return {"online": sum(d.get("connection_confirmed", False) for d in host._devices)}

    def write():
        try:
            results = apply_managed(devices, None, 1)
        except ManagedStateError as exc:
            results = exc.attempts
        return {"confirmed": sum(d["confirmed"] for d in results)}

    with observe_ddp() as arrivals:
        probe, start, end = measure(detect)
        write_result, write_start, write_end = measure(write)
    for result, started, ended in ((probe, start, end), (write_result, write_start, write_end)):
        captured = [received for received in arrivals if started <= received <= ended]
        gaps = sorted((b - a) * 1000 for a, b in zip(captured, captured[1:]))
        result["ddp_samples"] = len(captured)
        if gaps:
            result["ddp_gap_p95_ms"] = round(gaps[int(0.95 * (len(gaps) - 1))], 1)
            result["ddp_gap_max_ms"] = round(gaps[-1], 1)
    if size > stalled:
        with urlopen(f"http://{devices[-1]['host']}/json/sample", timeout=2) as response:
            readback = json.load(response)
        assert readback["state"] == {"on": False, "bri": 1}, readback
        write_result["last_healthy_applied_ms"] = round((readback["applied"] - write_start) * 1000, 1)
    assert probe["online"] == write_result["confirmed"] == size - stalled, (probe, write_result)
    print(json.dumps({"nodes": size, "stalled": stalled, "probe": probe,
                      "write": write_result}), flush=True)


def core_regression(case):
    """Exercise Host routing against independent TCP and UDP endpoints."""
    import select
    import shutil
    import tempfile
    from urllib.request import Request, urlopen

    import yaml
    import probe_wled_motion as motion
    from host_services import engine_adapter as host
    from host_services.control_preferences import ControlPreferences
    from host_services.managed_adapter import ManagedAdapter
    from scripts.runtime.resolve_nodes import resolve_profile

    old, stable, replacement = "127.0.0.11", "127.0.0.12", "127.0.0.13"
    modes = {address: "online" for address in (old, stable, replacement)}
    states = {address: {"on": True, "bri": 128, "live": False}
              for address in modes}
    posts = []
    entered = threading.Event()
    release = threading.Event()
    release.set()
    workers = []
    errors = []

    class WledFixture(BaseHTTPRequestHandler):
        def do_GET(self):
            self.respond(False)

        def do_POST(self):
            self.respond(True)

        def respond(self, post):
            address, operation = self.path.strip("/").split("/", 1)
            mode = modes[address]
            payload = json.loads(self.rfile.read(int(self.headers["Content-Length"]))) if post else None
            if mode == "blocked" or mode == "post_blocked" and post:
                entered.set()
                release.wait(10)
            if mode == "failed":
                self.send_error(503)
                return
            state = states[address]
            if post:
                state.update({key: value for key, value in payload.items()
                              if key in {"on", "bri", "live"}})
                posts.append((address, payload, time.monotonic()))
                body = {"success": True}
            elif operation.endswith("/info"):
                body = {"ver": "loopback"}
            elif operation.endswith("/si"):
                body = {"state": {key: state[key] for key in ("on", "bri")},
                        "info": {"live": state["live"], "ver": "loopback"}}
            else:
                body = {key: state[key] for key in ("on", "bri")}
            encoded = json.dumps(body).encode()
            self.send_response(200)
            self.send_header("Content-Length", str(len(encoded)))
            self.end_headers()
            try:
                self.wfile.write(encoded)
            except (BrokenPipeError, ConnectionResetError, ConnectionAbortedError):
                pass

        def log_message(self, *args):
            pass

    def background(operation):
        def run():
            try:
                operation()
            except BaseException as exc:
                errors.append(exc)
        worker = threading.Thread(target=run)
        worker.start()
        workers.append(worker)
        return worker

    def eventually(predicate, label, seconds=5):
        deadline = time.monotonic() + seconds
        while time.monotonic() < deadline:
            if predicate():
                return
            time.sleep(.02)
        raise AssertionError(label)

    with tempfile.TemporaryDirectory(prefix="light-belt-ddp-http-") as directory, ExitStack() as stack:
        root = Path(directory)
        source = Path(__file__).resolve().parents[3] / "config"
        profiles = root / "config/profiles"
        profiles.mkdir(parents=True)
        for name in ("system.yaml", "layout.yaml", "effects.yaml", "outputs.yaml"):
            shutil.copyfile(source / name, profiles.parent / name)
        sockets = {}
        port = 0
        for address in modes:
            receiver = stack.enter_context(socket.socket(socket.AF_INET, socket.SOCK_DGRAM))
            receiver.bind((address, port))
            receiver.setblocking(False)
            port = receiver.getsockname()[1]
            sockets[address] = receiver
        template = profiles / "template.yaml"
        profile = yaml.safe_load((source / "profiles/rk3588-host-service.yaml").read_text(encoding="utf-8"))
        profile["outputs"]["ddp"]["port"] = port
        profile["system"]["audio"]["source"]["kind"] = "disabled"
        for node in profile["layout"]["digital_nodes"]:
            node["port"] = port
        template.write_text(yaml.safe_dump(profile), encoding="utf-8")
        path = profiles / "resolved.yaml"
        nodes, outputs, counts, reverse = motion.output_routes(profile)
        if len(nodes) < 2:
            raise AssertionError("两路故障隔离验证至少需要两个独立节点")
        primary, peer = list(nodes)[:2]
        targets = [outputs[key]["strip_id"] for key in (primary, peer)]
        primary_host, peer_host = (nodes[key]["host"] for key in (primary, peer))
        addresses = {primary_host: old, peer_host: stable}
        pixels = {key: counts[key] for key in (primary, peer)}

        def resolve():
            def runner(command, timeout):
                hostname = command[-1]
                address = addresses.get(hostname)
                return f"{hostname}\t{address}" if address else ""
            # The fixture's temporary directory is outside the source checkout.
            with patch("scripts.runtime.resolve_nodes.is_git_tracked", return_value=False):
                resolve_profile(template, path, runner)

        resolve()
        server = ThreadingHTTPServer(("127.0.0.1", 0), WledFixture)
        server.daemon_threads = True
        server_thread = threading.Thread(target=server.serve_forever)
        server_thread.start()
        original_urlopen = urlopen

        def local_urlopen(request, **options):
            url = request.full_url if isinstance(request, Request) else request
            address, operation = url.removeprefix("http://").split("/", 1)
            rewritten = f"http://127.0.0.1:{server.server_port}/{address}/{operation}"
            if isinstance(request, Request):
                rewritten = Request(rewritten, data=request.data, headers=dict(request.header_items()),
                                    method=request.get_method())
            return original_urlopen(rewritten, **options)

        adapter = ManagedAdapter(str(path), str(root / "mpv.sock"))
        prefs = ControlPreferences(None)
        for name, value in {
            "ENGINE_ADAPTER": "real", "ENGINE_PROFILE_PATH": str(path),
            "_preferences": prefs, "_real_adapter": adapter, "_audio_system": None,
            "_session_show": None, "_lighting_error": None,
            "_state": dict(host._state, playback_state="stopped", position_ms=0),
            "_run_resolve_nodes": lambda **kwargs: None,
        }.items():
            stack.enter_context(patch.object(host, name, value))
        stack.enter_context(patch.object(host.urllib.request, "urlopen", local_urlopen))
        management = getattr(host, "_wled_management", None)
        if management is not None:
            management.start()
        host._refresh_wled_profile(reason="loopback initial mapping", discover=False)

        def start():
            for target in targets:
                result, error = host.effects_set(target, "single_dot", 0,
                                                 effect_params={"speed": 10, "direction": "forward"})
                assert error is None, (result, error)

        def capture(label, first=old, duration=.8, zero_requested_at=None):
            selected = {primary: sockets[first], peer: sockets[stable]}
            motion.drain(selected)
            frames = motion.capture(selected, pixels, duration)
            motion.require_complete_frames(frames, label, minimum=10)
            if zero_requested_at is None:
                evidence = motion.verify_trajectory(frames, pixels, 10, reverse)
                assert all(value["packet_interval_ms_max"] < 250 for value in evidence.values()), (label, evidence)
            else:
                evidence = {}
                for node, items in frames.items():
                    black_at = next((i for i, item in enumerate(items) if not any(item.payload)), None)
                    assert black_at is not None and len(items[black_at:]) >= 10, (label, node)
                    delay = items[black_at].received_at - zero_requested_at
                    assert delay < .25 and all(not any(item.payload) for item in items[black_at:]), (
                        label, node, delay,
                    )
                    evidence[node] = dict(motion.cadence(items[black_at:]),
                                          first_black_ms=round(delay * 1000, 2))
            print(json.dumps({"check": label, "udp": evidence}), flush=True)
            return frames

        def warm_up():
            start()
            wait_first("STARTUP_DDP_ORACLE")
            for state in states.values():
                state["live"] = True
            time.sleep(.15)

        def wait_first(label):
            # Wait for the subprocess to render before measuring a fresh window.
            def moving_packet():
                status = adapter.status
                assert status["role_phase"] != "fault", status
                if not select.select([sockets[old]], [], [], 0)[0]:
                    return False
                return any(motion.parse_ddp(sockets[old].recv(4096), pixels[primary]).payload)

            eventually(moving_packet, label, seconds=20)

        def refresh():
            resolve()
            host._refresh_wled_profile(reason="loopback mapping changed")

        def no_packets(address, label):
            motion.drain({primary: sockets[address]})
            assert not select.select([sockets[address]], [], [], .3)[0], label

        def probe_and_retry():
            host._probe_devices()
            # Old production reasserts admission after every probe. Fixed
            # production requests independent management work from the probe.
            reconcile = getattr(host, "_reconcile_lighting_after_device_probe", None)
            if reconcile is not None:
                reconcile()

        try:
            if case == "startup":
                modes.update({old: "failed", stable: "failed"})
                host._probe_devices()
                warm_up()
                capture("FIRST_DISCOVERY_WITHOUT_HTTP")
                modes.update({old: "blocked", stable: "blocked"})
                release.clear()
                entered.clear()
                probe = background(host._probe_devices)
                assert entered.wait(2), "HTTP_PROBE_DID_NOT_ENTER"
                capture("DDP_WHILE_HTTP_PROBE_PENDING")
                release.set()
                probe.join(5)
            else:
                host._probe_devices()
                warm_up()
                capture("NORMAL_DYNAMIC_OUTPUT")
                if case == "recovery":
                    modes[old] = "failed"
                    host.brightness_scale_set(.25, 0)
                    probe_and_retry()
                    capture("HTTP_OUTAGE_PRESERVES_DDP")
                    assert states[old]["bri"] != 64 and states[stable]["bri"] == 64
                    before = len(posts)
                    def restore_http():
                        time.sleep(.2)
                        modes[old] = "online"
                        probe_and_retry()

                    recovery = background(restore_http)
                    capture("HTTP_RECOVERY_PRESERVES_DDP")
                    recovery.join(5)
                    assert not recovery.is_alive()
                    eventually(lambda: states[old]["bri"] == 64, "LATEST_BRIGHTNESS_NOT_RESTORED")
                    assert all(payload.get("on") is not False and "live" not in payload
                               for _, payload, _ in posts[before:]), "RECOVERY_MUST_NOT_TURN_OFF_OR_EXIT_REALTIME"
                elif case == "routes":
                    addresses[primary_host] = replacement
                    refresh()
                    time.sleep(.15)
                    capture("ADDRESS_CHANGE", first=replacement)
                    no_packets(old, "OLD_ADDRESS_STILL_RECEIVES")
                    addresses.pop(primary_host)
                    refresh()
                    time.sleep(.15)
                    no_packets(replacement, "DISABLED_NODE_STILL_RECEIVES")
                    selected = {peer: sockets[stable]}
                    motion.drain(selected)
                    frames = motion.capture(selected, pixels, .8)
                    motion.require_complete_frames(frames, "UNAFFECTED_NODE", minimum=10)
                    motion.verify_trajectory(frames, pixels, 10, reverse)
                    addresses.update({primary_host: replacement,
                                      peer_host: replacement})
                    refresh()
                    time.sleep(.15)
                    no_packets(replacement, "CONFLICTED_ADDRESS_STILL_RECEIVES")
                    motion.drain({peer: sockets[stable]})
                    assert not motion.capture({peer: sockets[stable]}, pixels, .3)[peer], "CONFLICT_OLD_ADDRESS"
                    addresses[peer_host] = stable
                    refresh()
                    capture("CONFLICT_RECOVERY", first=replacement)
                elif case == "intent":
                    modes[old] = "post_blocked"
                    release.clear()
                    entered.clear()
                    host.brightness_scale_set(.75, 0)
                    assert entered.wait(3), "BRIGHTNESS_POST_DID_NOT_ENTER"
                    modes[old] = "online"
                    capture("DDP_DURING_BRIGHTNESS_POST")
                    zero_requested_at = time.perf_counter()
                    host.brightness_scale_set(0, 0)
                    capture("ZERO_IGNORES_STALLED_HTTP", zero_requested_at=zero_requested_at)
                    host.control_intent("off", prefs.token)
                    expected_ids = {f"node_{key}" for key in pixels}
                    expected_status = "unknown" if len(nodes) > len(pixels) else "confirmed"

                    def both_off():
                        lighting = host.control_snapshot()["lighting"]
                        confirmed = {item["device_id"] for item in lighting["wled_writes"]
                                     if item["submitted"] and item["confirmed"]}
                        return (confirmed == expected_ids and lighting["off_status"] == expected_status
                                and all(not states[ip]["on"] and not states[ip]["live"] for ip in (old, stable)))

                    eventually(both_off, "OFF_READBACK_OR_CABIN_SCOPE_INCORRECT")
                    print("OFF_READBACK", sorted(expected_ids), "cabin", expected_status, flush=True)
                    selected = {primary: sockets[old], peer: sockets[stable]}
                    tail = motion.capture(selected, pixels, .2)
                    assert all(not any(frame.payload) for frames in tail.values() for frame in frames), (
                        "OFF_NONBLACK_DDP",
                    )
                    eventually(lambda: adapter.sender is None, "OFF_SENDER_NOT_RETIRED")
                    no_packets(old, "OFF_STALE_DDP")
                    no_packets(stable, "OFF_STALE_PEER_DDP")
                    release.set()
                    eventually(lambda: states[old]["on"] and states[old]["bri"] == 191,
                               "OLD_POST_DID_NOT_APPLY_AFTER_CURRENT_OFF")
                    probe_and_retry()
                    eventually(lambda: not states[old]["on"] and not states[stable]["on"],
                               "LATE_BRIGHTNESS_OVERRIDES_OFF")
                    no_packets(old, "LATE_POST_RESTARTED_DDP")
                    print("LATE_POST_AFTER_TIMEOUT_RECONCILED", flush=True)

                    prefs.set_intent("manual", prefs.token)
                    host.brightness_scale_set(.5, 0)
                    wait_first("RESTORED_DDP_ORACLE")
                    capture("RESTORE_AFTER_OFF")

                    def fail_retirement(process):
                        process.wait(timeout=3)
                        raise OSError("injected stop failure")

                    with patch.object(adapter, "_reap_sender", fail_retirement):
                        host.control_intent("off", prefs.token)
                        eventually(lambda: adapter.software_fault == "injected stop failure",
                                   "STOP_FAILURE_NOT_EXERCISED")
                        no_packets(old, "STOP_FAILURE_STALE_DDP")
                        no_packets(stable, "STOP_FAILURE_STALE_PEER_DDP")
                    host._reconcile_lighting()

                    if hasattr(socket, "AF_UNIX"):
                        from socketserver import StreamRequestHandler, ThreadingUnixStreamServer

                        # Feed the production renderer a controlled mpv IPC clock.
                        # The clock is a fixture. The rendered Show, DDP and Host
                        # natural-end transition use the production implementations.
                        ended = threading.Event()
                        resumed = threading.Event()
                        began = time.monotonic()
                        entry_id = 1

                        class ClockFixture(StreamRequestHandler):
                            rbufsize = 0

                            def handle(self):
                                subscriptions = {}
                                last = {}
                                try:
                                    while True:
                                        readable = select.select([self.connection], [], [], .02)[0]
                                        properties = {
                                            "playback-time": time.monotonic() - began if resumed.is_set() else 0.0,
                                            "pause": not resumed.is_set(),
                                            "idle-active": ended.is_set(),
                                            "eof-reached": ended.is_set(),
                                            "seeking": False,
                                            "track-list": [{"type": "audio", "id": 1, "selected": True}],
                                            "playlist": [{"id": entry_id, "playing": not ended.is_set()}],
                                        }
                                        if readable:
                                            line = self.rfile.readline()
                                            if not line:
                                                return
                                            request = json.loads(line)
                                            command = request["command"]
                                            reply = {"request_id": request["request_id"], "error": "success"}
                                            if command[0] == "observe_property":
                                                subscriptions[command[1]] = command[2]
                                            else:
                                                reply["data"] = properties[command[1]]
                                            self.send(reply)
                                        for number, name in subscriptions.items():
                                            value = properties[name]
                                            if last.get(number) != value:
                                                self.send({"event": "property-change", "id": number,
                                                           "name": name, "data": value})
                                                last[number] = value
                                except (BrokenPipeError, ConnectionResetError):
                                    return

                            def send(self, message):
                                self.wfile.write(json.dumps(message).encode() + b"\n")

                        clock = stack.enter_context(ThreadingUnixStreamServer(str(root / "mpv.sock"), ClockFixture))
                        clock.daemon_threads = True
                        clock_worker = threading.Thread(target=clock.serve_forever, daemon=True)
                        clock_worker.start()
                        stack.callback(clock_worker.join, 2)
                        stack.callback(clock.shutdown)
                        show_path = root / "loopback-show.yaml"
                        show_path.write_text(yaml.safe_dump({
                            "schema_version": 2,
                            "show": {
                                "id": "loopback",
                                "duration": 30,
                                "defaults": {"fade_in": 0, "fade_out": 0, "blend": "replace"},
                                "cues": [{
                                    "id": f"moving-{target}", "start": 0, "end": 30,
                                    "target": {"type": "digital_strip", "id": target},
                                    "effect": {"mode": "fixed", "id": "single_dot",
                                               "intensity": 1, "speed": 1, "params": {"speed": 10}},
                                    "color": {"mode": "solid", "color": [1, 1, 1]},
                                } for target in targets],
                            },
                        }), encoding="utf-8")
                        host._session_show = {"show_yaml": str(show_path),
                                              "media_path": str(root / "source.wav"),
                                              "_engine_duration_ms": 30000}
                        host._state.update(playback_state="playing", duration_ms=30000)
                        configure = adapter.configure

                        def configure_fixture_show(spec, *, wait=False):
                            return configure(dict(spec, media_pid=os.getpid(), media_entry_id=entry_id), wait=wait)

                        # The clock fixture runs in this process. The real sender still
                        # checks the peer PID and playing playlist entry on its own socket.
                        with patch.object(adapter, "configure", configure_fixture_show):
                            host.control_intent("follow", prefs.token)
                        wait_first("SHOW_DDP_ORACLE")
                        began = time.monotonic()
                        resumed.set()
                        capture("SHOW_DYNAMIC_OUTPUT")
                    else:
                        # Windows' bundled interpreter has no AF_UNIX. Drive
                        # the Host's end transition with a live production sender.
                        prefs.set_intent("manual", prefs.token)
                        host.brightness_scale_set(.5, 0)
                        wait_first("PRE_END_DDP_ORACLE")
                        capture("OUTPUT_BEFORE_HOST_NATURAL_END")
                        prefs.set_intent("follow", prefs.token)
                        host._state.update(playback_state="playing", duration_ms=30000)
                    motion.drain({primary: sockets[old]})
                    if hasattr(socket, "AF_UNIX"):
                        ended.set()
                    else:
                        host._finalize_natural_end(host._session_generation)
                    tail = motion.capture({primary: sockets[old]}, pixels, .7)[primary]
                    black = next((i for i, item in enumerate(tail) if not any(item.payload)), None)
                    assert black is not None and all(not any(item.payload) for item in tail[black:]), (
                        "PROGRAM_END_BLACK_ORACLE", len(tail),
                    )
                    if hasattr(socket, "AF_UNIX"):
                        host._finalize_natural_end(host._session_generation)
                    no_packets(old, "PROGRAM_END_STALE_DDP")
                    eventually(lambda: not states[old]["on"] and not states[stable]["on"],
                               "PROGRAM_END_LOCAL_STATE_NOT_OFF")
                    print("PROGRAM_END_BLACK_AND_STOP", flush=True)
            assert not errors, errors
        finally:
            release.set()
            for worker in workers:
                worker.join(12)
            if management is not None:
                management.close()
            adapter.shutdown()
            server.shutdown()
            server.server_close()
            server_thread.join(2)
    print(f"WLED_CORE_{case.upper()}_PASS", flush=True)


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--serve", action="store_true")
    parser.add_argument("--lifecycle", action="store_true")
    parser.add_argument("--core", choices=("startup", "recovery", "routes", "intent"))
    parser.add_argument("--cases", nargs="+", default=["9:0", "9:8", "9:9", "32:24"])
    args = parser.parse_args()
    if args.serve:
        serve()
        return
    os.environ["NO_PROXY"] = "127.0.0.1"
    if args.core:
        core_regression(args.core)
        return
    if args.lifecycle:
        for case in ("startup", "recovery", "routes", "intent"):
            core_regression(case)
        return
    with subprocess.Popen([sys.executable, __file__, "--serve"], stdout=subprocess.PIPE,
                          text=True) as server:
        try:
            port = int(server.stdout.readline())
            for case in args.cases:
                run(port, *map(int, case.split(":")))
        finally:
            # The isolated WSL process can inherit an ignored SIGTERM.
            server.kill()
            server.wait(timeout=5)


if __name__ == "__main__":
    main()
