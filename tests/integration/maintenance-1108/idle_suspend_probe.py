"""Measure PulseAudio idle transitions and mpv AO ownership in a private daemon."""

from __future__ import annotations

import argparse
import json
import os
from pathlib import Path
import signal
import socket
import struct
import subprocess
import time
from typing import Callable


def command(*arguments: str) -> str:
    return subprocess.check_output(arguments, text=True).strip()


def wait_until(predicate: Callable[[], bool], timeout: float = 9.0) -> None:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if predicate():
            return
        time.sleep(0.05)
    raise AssertionError("Expected audio state was not reached before the observation deadline")


class IdleProbe:
    def __init__(self, directory: Path):
        self.directory = directory
        self.socket_path = directory / "mpv.sock"
        self.started = time.monotonic()
        self.results: list[dict] = []

    def sinks(self) -> dict[str, dict]:
        rows = json.loads(command("pactl", "--format=json", "list", "sinks"))
        return {row["name"]: row for row in rows}

    def state(self, name: str = "target") -> str:
        return self.sinks()[name]["state"]

    def streams(self) -> list[dict]:
        return json.loads(command("pactl", "--format=json", "list", "sink-inputs"))

    def record(self, name: str, passed: bool, **observations) -> None:
        row = {"check": name, "passed": bool(passed), **observations}
        self.results.append(row)
        print(json.dumps(row, sort_keys=True), flush=True)
        if not passed:
            raise AssertionError(f"Audio idle oracle failed: {name}")

    def ipc(self, *arguments):
        with socket.socket(socket.AF_UNIX) as connection:
            connection.settimeout(2)
            connection.connect(str(self.socket_path))
            request = {"command": list(arguments), "request_id": 1}
            connection.sendall(json.dumps(request).encode() + b"\n")
            with connection.makefile("rb") as reader:
                for line in reader:
                    response = json.loads(line)
                    if response.get("request_id") == 1:
                        if response.get("error") != "success":
                            raise AssertionError(response)
                        return response.get("data")
        raise AssertionError("mpv closed IPC before the matching response")

    def update_target_timeout(self, value: int) -> None:
        # The daemon CLI is private to this experiment. Jammy pactl has no
        # sink-proplist update command.
        with socket.socket(socket.AF_UNIX) as connection:
            connection.settimeout(0.2)
            connection.connect(str(self.directory / "pulse" / "cli"))
            connection.sendall(
                f"update-sink-proplist target module-suspend-on-idle.timeout={value}\n".encode()
            )
            try:
                while connection.recv(4096):
                    pass
            except TimeoutError:
                pass
        observed = self.sinks()["target"]["properties"].get("module-suspend-on-idle.timeout")
        if observed != str(value):
            raise AssertionError(f"Private sink property was not updated: {observed!r}")

    def generate_media(self) -> None:
        for filename, source in (
            ("wake.wav", "sine=frequency=330:duration=0.3"),
            ("long.wav", "sine=frequency=440:duration=30"),
            ("short.wav", "sine=frequency=660:duration=0.5"),
        ):
            command(
                "ffmpeg", "-nostdin", "-v", "error", "-f", "lavfi",
                "-i", source, "-y", str(self.directory / filename),
            )
        command(
            "ffmpeg", "-nostdin", "-v", "error", "-f", "lavfi",
            "-i", "color=red:size=160x90:duration=30",
            "-an", "-y", str(self.directory / "silent.mp4"),
        )
        command(
            "ffmpeg", "-nostdin", "-v", "error",
            "-i", str(self.directory / "silent.mp4"),
            "-i", str(self.directory / "long.wav"),
            "-c:v", "copy", "-c:a", "aac", "-y", str(self.directory / "av.mp4"),
        )

    def start_player(self, media: Path | None = None) -> subprocess.Popen:
        self.socket_path.unlink(missing_ok=True)
        arguments = [
            "mpv", "--no-config", "--idle=yes", "--no-terminal",
            "--vo=null", "--ao=pulse",
            "--audio-client-name=LIGHT-BELT-LocalMedia",
            f"--input-ipc-server={self.socket_path}",
        ]
        if media is not None:
            arguments.append(str(media))
        with (self.directory / "mpv.log").open("ab") as log:
            player = subprocess.Popen(arguments, stdout=subprocess.DEVNULL, stderr=log)
        wait_until(self.socket_path.exists)
        return player

    def close_player(self, player: subprocess.Popen) -> None:
        if player.poll() is not None:
            return
        try:
            self.ipc("quit")
        except (OSError, AssertionError):
            player.terminate()
        try:
            player.wait(timeout=3)
        except subprocess.TimeoutExpired:
            player.kill()
            player.wait(timeout=3)

    def play(self) -> None:
        self.ipc("loadfile", str(self.directory / "long.wav"), "replace")
        wait_until(lambda: len(self.streams()) == 1)
        self.ipc("set_property", "pause", False)
        wait_until(lambda: self.state() == "RUNNING")

    def wait_for_idle_suspend(self) -> float:
        started = time.monotonic()
        wait_until(lambda: self.state() == "SUSPENDED")
        return round(time.monotonic() - started, 3)

    def audio_snapshot(self) -> dict:
        try:
            output = self.ipc("get_property", "current-ao")
        except AssertionError:
            output = None
        tracks = self.ipc("get_property", "track-list")
        return {
            "position": self.ipc("get_property", "time-pos"),
            "ao": output,
            "selected_audio": [
                track for track in tracks if track["type"] == "audio" and track.get("selected")
            ],
            "pulse_streams": len(self.streams()),
        }

    def pcm_rms(self) -> float:
        capture = subprocess.Popen(
            ["parec", "--device=target.monitor", "--raw", "--format=s16le",
             "--channels=2", "--rate=44100", "--latency-msec=30"],
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
        )
        try:
            data, error = capture.communicate(timeout=3)
        except subprocess.TimeoutExpired:
            capture.send_signal(signal.SIGINT)
            try:
                data, error = capture.communicate(timeout=2)
            except subprocess.TimeoutExpired:
                capture.kill()
                data, error = capture.communicate()
        if capture.returncode not in (0, -signal.SIGINT) or len(data) < 8820:
            raise AssertionError(f"PCM capture failed: bytes={len(data)} error={error!r}")
        samples = struct.unpack(f"<{len(data) // 2}h", data[:len(data) // 2 * 2])
        return (sum(sample * sample for sample in samples) / len(samples)) ** 0.5

    def run_server_recovery(self) -> None:
        player = self.start_player()
        restarted_server = None
        try:
            self.ipc("loadfile", str(self.directory / "av.mp4"), "replace")
            wait_until(lambda: bool(self.streams()))
            self.ipc("set_property", "pause", False)
            time.sleep(0.2)
            original = self.audio_snapshot()
            initial_rms = self.pcm_rms()
            self.record("PRE_RESTART_PCM", initial_rms > 20, rms=round(initial_rms, 2))
            os.kill(int(os.environ["LIGHT_BELT_IDLE_PULSE_PID"]), signal.SIGTERM)
            time.sleep(0.5)
            native = self.directory / "pulse" / "native"
            cli = self.directory / "pulse" / "cli"
            native.unlink(missing_ok=True)
            cli.unlink(missing_ok=True)
            with (self.directory / "pulseaudio-restart.log").open("wb") as log:
                restarted_server = subprocess.Popen(
                    [
                        "pulseaudio", "--system", "--daemonize=no", "--exit-idle-time=-1",
                        "-n", "--log-level=debug",
                        f"--load=module-native-protocol-unix socket={native} auth-anonymous=1",
                        f"--load=module-cli-protocol-unix socket={cli}",
                    ],
                    stdout=log, stderr=subprocess.STDOUT,
                )
            wait_until(native.exists)
            command("pactl", "info")
            command("pactl", "load-module", "module-null-sink", "sink_name=target")
            command("pactl", "set-default-sink", "target")
            time.sleep(0.6)
            same_playback = self.audio_snapshot()
            self.record(
                "PULSE_RESTART_SAME_PLAYBACK_OBSERVATION",
                same_playback["position"] > original["position"],
                before=original, recovered_server=same_playback,
            )
            self.ipc("loadfile", str(self.directory / "av.mp4"), "replace")
            self.ipc("set_property", "pause", False)
            time.sleep(0.6)
            snapshot = self.audio_snapshot()
            self.record(
                "PULSE_RESTART_NEW_PLAY", snapshot["ao"] == "pulse" and snapshot["pulse_streams"] == 1,
                snapshot=snapshot, rms=round(self.pcm_rms(), 2),
            )
            self.ipc("stop")
            wait_until(lambda: not self.streams())
            module = self.sinks()["target"]["owner_module"]
            command("pactl", "unload-module", str(module))
            self.ipc("loadfile", str(self.directory / "av.mp4"), "replace")
            self.ipc("set_property", "pause", False)
            time.sleep(0.6)
            missing = self.audio_snapshot()
            command("pactl", "load-module", "module-null-sink", "sink_name=target")
            command("pactl", "set-default-sink", "target")
            time.sleep(0.6)
            gained = self.audio_snapshot()
            self.record(
                "SINK_GAIN_SAME_PLAYBACK_OBSERVATION",
                gained["position"] > missing["position"],
                absent=missing, gained=gained,
            )
            self.ipc("loadfile", str(self.directory / "av.mp4"), "replace")
            wait_until(lambda: bool(self.streams()))
            self.ipc("set_property", "pause", False)
            recovered = self.audio_snapshot()
            self.record(
                "SINK_GAIN_NEW_PLAY_RECOVERS",
                recovered["ao"] == "pulse" and recovered["pulse_streams"] == 1,
                snapshot=recovered, rms=round(self.pcm_rms(), 2),
            )
        finally:
            self.close_player(player)
            if restarted_server is not None:
                restarted_server.terminate()
                restarted_server.wait(timeout=3)

    def run(self) -> None:
        self.generate_media()
        for name in ("target", "other"):
            command("pactl", "load-module", "module-null-sink", f"sink_name={name}")
        command(
            "pactl", "load-module", "module-null-sink", "sink_name=protected",
            "sink_properties=module-suspend-on-idle.timeout=-1",
        )
        idle_module = command("pactl", "load-module", "module-suspend-on-idle")
        delay = self.wait_for_idle_suspend()
        wait_until(lambda: self.state("other") == "SUSPENDED")
        self.record(
            "NEVER_PLAYED_IDLE", self.state("protected") == "IDLE",
            seconds=delay, states={name: row["state"] for name, row in self.sinks().items()},
        )

        self.update_target_timeout(-1)
        command("paplay", "--device=target", str(self.directory / "wake.wav"))
        delay = self.wait_for_idle_suspend()
        self.record("LATE_PROPERTY_REQUIRES_POLICY_RELOAD", delay > 4.0, seconds=delay)

        command("pactl", "unload-module", idle_module)
        idle_module = command("pactl", "load-module", "module-suspend-on-idle")
        time.sleep(5.5)
        self.record(
            "TARGET_PROPERTY_PRESERVES_OTHER_IDLE_POLICY",
            self.state() == "IDLE" and self.state("other") == "SUSPENDED",
            states={name: row["state"] for name, row in self.sinks().items()},
        )
        command("pactl", "suspend-sink", "target", "1")
        self.record("EXPLICIT_ADMIN_SUSPEND", self.state() == "SUSPENDED", state=self.state())
        command("pactl", "suspend-sink", "target", "0")

        self.update_target_timeout(5)
        command("pactl", "unload-module", idle_module)
        command("pactl", "load-module", "module-suspend-on-idle")
        command("pactl", "set-default-sink", "target")
        player = self.start_player()
        try:
            self.play()
            stream_index = self.streams()[0]["index"]
            self.ipc("set_property", "mute", True)
            time.sleep(5.5)
            self.record(
                "MUTED_PLAYBACK_IS_ACTIVE",
                self.state() == "RUNNING" and self.ipc("get_property", "mute") is True,
                state=self.state(),
            )
            self.ipc("set_property", "mute", False)
            self.ipc("set_property", "volume", 0)
            time.sleep(5.5)
            self.record(
                "ZERO_VOLUME_IS_ACTIVE",
                self.state() == "RUNNING" and self.ipc("get_property", "volume") == 0,
                state=self.state(),
            )
            self.ipc("set_property", "volume", 50)
            self.ipc("set_property", "pause", True)
            time.sleep(0.5)
            self.record(
                "SHORT_PAUSE",
                self.state() == "IDLE" and self.streams()[0]["index"] == stream_index,
                state=self.state(),
            )
            self.ipc("set_property", "pause", False)
            wait_until(lambda: self.state() == "RUNNING")
            self.play()
            self.record(
                "COMPATIBLE_FORMAT_SWITCH_REUSES_AO",
                self.streams()[0]["index"] == stream_index,
                stream=self.streams()[0]["index"],
            )
            self.ipc("set_property", "pause", True)
            wait_until(lambda: self.streams()[0]["corked"])
            delay = self.wait_for_idle_suspend()
            self.record(
                "LONG_PAUSE_KEEPS_CORKED_AO",
                len(self.streams()) == 1 and self.streams()[0]["index"] == stream_index,
                seconds=delay, state=self.state(), stream=stream_index,
            )
            self.ipc("set_property", "pause", False)
            wait_until(lambda: self.state() == "RUNNING")
            self.record(
                "RESUME_REUSES_AO", self.streams()[0]["index"] == stream_index,
                stream=self.streams()[0]["index"],
            )
            self.ipc("stop")
            wait_until(lambda: not self.streams())
            self.record("STOP_RELEASES_AO", True, seconds=self.wait_for_idle_suspend())
            self.play()
            self.ipc("loadfile", str(self.directory / "silent.mp4"), "replace")
            wait_until(lambda: not self.streams())
            self.record(
                "SILENT_VIDEO_RELEASES_AO", True,
                path=self.ipc("get_property", "path"),
            )
            self.play()
            player.kill()
            player.wait(timeout=3)
            wait_until(lambda: not self.streams())
            self.record("PLAYER_CRASH_RELEASES_AO", True, seconds=self.wait_for_idle_suspend())
        finally:
            self.close_player(player)

        player = self.start_player(self.directory / "short.wav")
        try:
            wait_until(lambda: bool(self.streams()))
            wait_until(lambda: not self.streams())
            self.record("NATURAL_END_RELEASES_AO", True, seconds=self.wait_for_idle_suspend())
        finally:
            self.close_player(player)
        self.run_server_recovery()
        print(
            json.dumps(
                {
                    "result": "PASS", "checks": len(self.results),
                    "elapsed_seconds": round(time.monotonic() - self.started, 3),
                    "hardware": "NOT HARDWARE VERIFIED",
                },
                sort_keys=True,
            ),
            flush=True,
        )


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--work-dir", type=Path, required=True)
    parser.add_argument("--recovery-only", action="store_true")
    arguments = parser.parse_args()
    directory = arguments.work_dir.resolve()
    if os.environ.get("PULSE_SERVER") != f"unix:{directory}/pulse/native":
        parser.error("Use the private PulseAudio daemon created by run-idle-probe.sh")
    probe = IdleProbe(directory)
    if arguments.recovery_only:
        probe.generate_media()
        command("pactl", "load-module", "module-null-sink", "sink_name=target")
        command("pactl", "set-default-sink", "target")
        probe.run_server_recovery()
    else:
        probe.run()


if __name__ == "__main__":
    main()
