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
            results = apply_managed(devices, 0.5, 1, keep_off=True)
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
        assert readback["state"] == {"on": False, "bri": 128}, readback
        write_result["last_healthy_applied_ms"] = round((readback["applied"] - write_start) * 1000, 1)
    assert probe["online"] == write_result["confirmed"] == size - stalled, (probe, write_result)
    print(json.dumps({"nodes": size, "stalled": stalled, "probe": probe,
                      "write": write_result}), flush=True)


def lifecycle(http_port, ignore_live=False):
    import shutil
    import tempfile
    from types import SimpleNamespace
    from urllib.request import Request, urlopen

    import yaml

    from host_services import engine_adapter as host
    from host_services import wled_brightness
    from host_services.control_preferences import ControlPreferences
    from host_services.managed_adapter import ManagedAdapter

    old, stable, replacement = ("127.0.0.11", "127.0.0.12", "127.0.0.13")
    modes = {old: "unreadable", stable: "online", replacement: "online"}

    def local_urlopen(request, **options):
        url = request.full_url if isinstance(request, Request) else request
        address, operation = url.removeprefix("http://").split("/", 1)
        rewritten = f"http://127.0.0.1:{http_port}/{modes[address]}/{address}/{operation}"
        if isinstance(request, Request):
            rewritten = Request(rewritten, data=request.data, headers=dict(request.header_items()),
                                method=request.get_method())
        return urlopen(rewritten, **options)

    def receive(udp, *, pixels, color=None, seconds=1.0):
        end = time.monotonic() + seconds
        while time.monotonic() < end:
            try:
                packet = udp.recv(4096)
            except socket.timeout:
                continue
            if len(packet) == 10 + 3 * pixels and packet[0] == 0x41:
                r, g, b = packet[10:13]
                if (color is None or color == "red" and r > 20 and g == b == 0
                        or color == "black" and not any(packet[10:])):
                    return True
        return False

    def drain(udp):
        udp.setblocking(False)
        try:
            for _ in range(512):
                udp.recv(4096)
        except BlockingIOError:
            pass
        finally:
            udp.settimeout(.1)

    with tempfile.TemporaryDirectory(prefix="light-belt-stage05-") as directory, ExitStack() as stack:
        root = Path(directory)
        source = Path(__file__).resolve().parents[3] / "config"
        profiles = root / "config/profiles"
        profiles.mkdir(parents=True)
        for name in ("system.yaml", "layout.yaml", "effects.yaml", "outputs.yaml"):
            shutil.copyfile(source / name, profiles.parent / name)
        sockets = {}
        port = 0
        for address in (old, stable, replacement):
            udp = stack.enter_context(socket.socket(socket.AF_INET, socket.SOCK_DGRAM))
            udp.bind((address, port))
            udp.settimeout(0.1)
            port = udp.getsockname()[1]
            sockets[address] = udp
        path = profiles / "stage05.yaml"
        profile = yaml.safe_load((source / "profiles/rk3588-host-service.yaml").read_text(encoding="utf-8"))
        profile["outputs"]["ddp"]["port"] = port
        profile["system"]["audio"]["source"]["kind"] = "disabled"
        for node in profile["layout"]["digital_nodes"]:
            node["port"] = port
        path.write_text(yaml.safe_dump(profile), encoding="utf-8")
        adapter = ManagedAdapter(str(path), str(root / "unused-mpv.sock"))
        prefs = ControlPreferences(None)
        host._preferences = prefs
        host._real_adapter = adapter
        host.ENGINE_ADAPTER = "real"
        host._valid_target_ids = frozenset({"strip_32", "strip_41"})
        host._devices = [
            {"device_id": f"node_{node}", "device_type": host.WLED_DEVICE_TYPE,
             "host": address, "last_output_ms": 0}
            for node, address in enumerate((old, stable), start=1)
        ]
        if ignore_live:
            stack.enter_context(patch.object(wled_brightness, "reports_off",
                                             lambda snapshot: snapshot["state"]["on"] is False))
        with patch.object(host.urllib.request, "urlopen", local_urlopen):
            try:
                host._probe_devices()
                red = SimpleNamespace(r=255, g=0, b=0)
                for target in ("strip_32", "strip_41"):
                    assert host.lights_set(target, 1.0, None, 0, red)[1] is None
                assert receive(sockets[stable], pixels=10, color="red", seconds=25), (
                    "HEALTHY_NODE_ORACLE", host._devices, host._wled_writes, adapter.status,
                    adapter.ddp_destinations,
                )
                assert not receive(sockets[old], pixels=19, seconds=.3), "READBACK_ADMISSION_ORACLE"

                modes[old] = "online"
                host._probe_devices()
                host._reconcile_lighting()
                assert receive(sockets[old], pixels=19, color="red"), "LATE_NODE_ORACLE"

                modes[old] = "stall"
                host._probe_devices()
                host._reconcile_lighting()
                time.sleep(.1)
                drain(sockets[old])
                drain(sockets[stable])
                assert receive(sockets[stable], pixels=10, color="red"), "HEALTHY_DURING_HTTP_STALL_ORACLE"
                assert not receive(sockets[old], pixels=19, seconds=.25), "HTTP_STALL_GATE_ORACLE"

                sockets[stable].close()
                host._probe_devices()
                host._reconcile_lighting()
                assert host._devices[1]["connection_confirmed"], "HTTP_WITHOUT_UDP_RECEIVER_ORACLE"
                udp = stack.enter_context(socket.socket(socket.AF_INET, socket.SOCK_DGRAM))
                udp.bind((stable, port))
                udp.settimeout(.1)
                sockets[stable] = udp
                assert receive(udp, pixels=10, color="red"), "UDP_RECEIVER_RECOVERY_ORACLE"

                updated = [dict(host._devices[0], host=replacement, connection_confirmed=False),
                           host._devices[1]]
                with patch.object(host, "_run_resolve_nodes"), patch.object(
                    host, "_load_layout_vocab", return_value=(host._valid_target_ids, [], updated)
                ):
                    assert host._refresh_wled_profile(reason="loopback endpoint changed") == {"node_1"}
                host._probe_devices()
                host._reconcile_lighting()
                assert receive(sockets[replacement], pixels=19, color="red"), "ADDRESS_CHANGE_ORACLE"
                assert not receive(sockets[old], pixels=19, seconds=.25), "OLD_ADDRESS_ORACLE"

                host.brightness_scale_set(0.0, 0)
                assert receive(sockets[replacement], pixels=19, color="black"), "ZERO_BRIGHTNESS_KEEPS_DDP"
                host.control_intent("off", prefs.token)
                assert host.control_snapshot()["lighting"]["off_status"] == "confirmed"
                assert not receive(sockets[replacement], pixels=19, color="red", seconds=.25), "OFF_STALE_COLOR_ORACLE"
            finally:
                adapter.shutdown()
    print("WLED_LOOPBACK_LIFECYCLE_PASS", flush=True)


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--serve", action="store_true")
    parser.add_argument("--lifecycle", action="store_true")
    parser.add_argument("--ignore-live", action="store_true")
    parser.add_argument("--cases", nargs="+", default=["9:0", "9:8", "9:9", "32:24"])
    args = parser.parse_args()
    if args.serve:
        serve()
        return
    os.environ["NO_PROXY"] = "127.0.0.1"
    with subprocess.Popen([sys.executable, __file__, "--serve"], stdout=subprocess.PIPE,
                          text=True) as server:
        try:
            port = int(server.stdout.readline())
            if args.lifecycle:
                lifecycle(port, args.ignore_live)
            else:
                for case in args.cases:
                    run(port, *map(int, case.split(":")))
        finally:
            # The isolated WSL process can inherit an ignored SIGTERM.
            server.kill()
            server.wait(timeout=5)


if __name__ == "__main__":
    main()
