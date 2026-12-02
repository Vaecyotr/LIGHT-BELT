"""Read-only Host, player, process and DDP capture for the RK3588 acceptance run."""

import argparse
from concurrent.futures import ThreadPoolExecutor
import hashlib
import json
from pathlib import Path
import platform
import shutil
import subprocess
import sys
import time
from urllib.error import URLError
from urllib.request import urlopen

from light_engine.config import Config, ConfigError
from light_engine.media.mpv_adapter import MpvIPCAdapter, MpvIPCError


def command_output(*command):
    try:
        result = subprocess.run(command, capture_output=True, text=True, timeout=5)
        return {"returncode": result.returncode, "output": result.stdout.strip()}
    except (OSError, subprocess.TimeoutExpired) as exc:
        return {"error": str(exc)}


def process_sample(pid):
    root = Path("/proc") / str(pid)
    try:
        stat = (root / "stat").read_text().split(") ", 1)[1].split()
        status = dict(line.split(":", 1) for line in (root / "status").read_text().splitlines())
        return {
            "pid": pid, "name": status["Name"].strip(), "start_ticks": int(stat[19]),
            "user_ticks": int(stat[11]), "system_ticks": int(stat[12]),
            "threads": int(status["Threads"]), "rss_kb": int(status["VmRSS"].split()[0]),
            "fds": len(list((root / "fd").iterdir())),
        }
    except (OSError, KeyError, ValueError, IndexError):
        return {"pid": pid, "available": False}


def host_sample(url):
    try:
        with urlopen(url.rstrip("/") + "/control/state", timeout=1) as response:
            body = json.load(response)["data"]
        return {key: body.get(key) for key in ("video", "lighting", "analysis", "program_audio")}
    except (URLError, OSError, ValueError, KeyError) as exc:
        return {"error": str(exc)}


def file_identity(path):
    if path is None:
        return None
    try:
        with path.open("rb") as stream:
            return {"path": str(path.resolve()), "sha256": hashlib.file_digest(stream, "sha256").hexdigest()}
    except OSError as exc:
        return {"path": str(path), "error": str(exc)}


def output_profile(path):
    try:
        profile = Config(path.resolve())
        return {
            "fps": profile.get("system.output_fps"),
            "port": profile.get("outputs.ddp.port"),
            "strips": profile.get("layout.strips"),
            "nodes": profile.get("layout.digital_nodes"),
            "outputs": profile.get("layout.digital_outputs"),
        }
    except (ConfigError, OSError, ValueError) as exc:
        return {"error": str(exc)}


def wled_readback(nodes):
    def read(node):
        host = node.get("host")
        if not host or node.get("enabled") is False:
            return {"node_id": node["node_id"], "enabled": False}
        result = {"node_id": node["node_id"], "host": host}
        try:
            with urlopen(f"http://{host}/json/si", timeout=1.5) as response:
                body = json.load(response)
            if not isinstance(body, dict):
                raise ValueError("WLED returned an unexpected JSON document")
            info, state = body.get("info", {}), body.get("state", {})
            result["info"] = {key: info[key] for key in ("ver", "vid", "arch", "leds", "live", "lm", "lip")
                              if key in info}
            result["state"] = {key: state[key] for key in ("on", "bri", "lor") if key in state}
        except (URLError, OSError, ValueError, TypeError) as exc:
            result["error"] = str(exc)
        return result

    with ThreadPoolExecutor(max_workers=9) as pool:
        return list(pool.map(read, nodes))


def capture(args):
    args.output.mkdir(parents=True, exist_ok=False)
    profile = output_profile(args.profile)
    identity = {
        "revision": command_output("git", "rev-parse", "HEAD"),
        "kernel": platform.uname()._asdict(),
        "python": sys.version,
        "mpv": command_output("mpv", "--version"),
        "service": command_output(
            "systemctl", "--user", "show", args.service,
            "-p", "ActiveState", "-p", "MainPID", "-p", "FragmentPath",
        ),
        "profile": file_identity(args.profile),
        "profile_output": profile,
        "show": file_identity(args.show),
        "media": file_identity(args.media),
        "media_streams": command_output(
            "ffprobe", "-v", "error", "-show_entries",
            "format=duration:stream=index,codec_type,codec_name,avg_frame_rate",
            "-of", "json", str(args.media),
        ),
        "hardware_verified": False,
    }
    if args.wled_readback:
        identity["wled"] = wled_readback(profile.get("nodes") or [])
    (args.output / "identity.json").write_text(json.dumps(identity, indent=2), encoding="utf-8")
    player = MpvIPCAdapter(args.mpv_socket, timeout=0.2)
    host_pid = next(
        (int(line.partition("=")[2]) for line in identity["service"].get("output", "").splitlines()
         if line.startswith("MainPID=")),
        0,
    )
    sniffer = None
    with (args.output / "packets.log").open("w", encoding="utf-8") as transport, \
            (args.output / "samples.jsonl").open("w", encoding="utf-8") as samples:
        if shutil.which("tcpdump"):
            try:
                sniffer = subprocess.Popen(
                    ["tcpdump", "-p", "-n", "-i", args.interface, "-U", "-s", "0",
                     "-w", str(args.output / "ddp.pcap"), "udp", "dst", "port", str(args.port)],
                    stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=transport,
                )
            except OSError as exc:
                print(f"tcpdump could not start: {exc}", file=transport, flush=True)
        else:
            print("tcpdump unavailable", file=transport, flush=True)
        print(f"Capture started in {args.output}. Use the normal Host controls now.", flush=True)
        started = time.monotonic()
        next_sample = started
        try:
            while time.monotonic() < started + args.duration:
                entry = {"monotonic": time.monotonic(), "unix": time.time()}
                try:
                    entry["mpv"] = vars(player.read_state())
                except MpvIPCError as exc:
                    entry["mpv"] = {"error": str(exc)}
                entry["mpv_read_ms"] = (time.monotonic() - entry["monotonic"]) * 1000
                entry["host"] = host_sample(args.host_url)
                if host_pid:
                    children = Path(f"/proc/{host_pid}/task/{host_pid}/children")
                    try:
                        child_pids = [int(pid) for pid in children.read_text().split()]
                    except OSError:
                        child_pids = []
                    entry["processes"] = [process_sample(pid) for pid in [host_pid, *child_pids]]
                samples.write(json.dumps(entry, ensure_ascii=False) + "\n")
                samples.flush()
                next_sample = max(next_sample + args.interval, time.monotonic())
                time.sleep(max(0.0, next_sample - time.monotonic()))
        finally:
            player.close()
            if sniffer is not None and sniffer.poll() is None:
                sniffer.terminate()
                try:
                    sniffer.wait(timeout=3)
                except subprocess.TimeoutExpired:
                    sniffer.kill()
                    sniffer.wait(timeout=3)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output", required=True, type=Path)
    parser.add_argument("--host-url", default="http://127.0.0.1:8443")
    parser.add_argument("--mpv-socket", required=True)
    parser.add_argument("--profile", required=True, type=Path)
    parser.add_argument("--show", required=True, type=Path)
    parser.add_argument("--media", required=True, type=Path)
    parser.add_argument("--service", default="light-belt-host.service")
    parser.add_argument("--interface", default="any")
    parser.add_argument("--port", default=4048, type=int)
    parser.add_argument("--wled-readback", action="store_true",
                        help="read firmware and realtime fields from configured WLED destinations")
    parser.add_argument("--duration", default=330.0, type=float)
    parser.add_argument("--interval", default=0.25, type=float)
    args = parser.parse_args()
    if not (1 <= args.port <= 65535 and 0 < args.interval <= args.duration):
        parser.error("the capture duration, interval and UDP port must be valid")
    capture(args)


if __name__ == "__main__":
    main()
