"""Exercise N10 program-audio recovery against a private PulseAudio server."""

import array
import asyncio
import grp
import math
import os
import pwd
import signal
import struct
import subprocess
import tempfile
import threading
import time
import wave
from pathlib import Path

from host_services import engine_adapter as host
from host_services.audio_routing import PulseAudioRouter
from host_services.bluez_backend import LinuxBluezBackend
from host_services.control_preferences import ControlPreferences


def wait_for(predicate, message, seconds=20):
    deadline = time.monotonic() + seconds
    while time.monotonic() < deadline:
        result = predicate()
        if result:
            return result
        time.sleep(0.1)
    raise AssertionError(message() if callable(message) else message)


def pactl(*args, env=None):
    return subprocess.check_output(["pactl", *args], text=True, timeout=5, env=env).strip()


def write_tone(path):
    with wave.open(str(path), "wb") as audio:
        audio.setparams((2, 2, 48000, 0, "NONE", "not compressed"))
        frames = (
            struct.pack("<h", round(9000 * math.sin(2 * math.pi * 440 * tick / 48000))) * 2
            for tick in range(48000 * 60)
        )
        audio.writeframes(b"".join(frames))


def read_pcm(monitor, index=None, *, env=None, allow_empty=False):
    stream = [f"--monitor-stream={index}"] if index is not None else []
    result = subprocess.run(
        ["timeout", "--signal=INT", "2", "parec", "--raw", f"--device={monitor}",
         *stream, "--format=s16le", "--rate=48000", "--channels=2",
         "--latency-msec=100"],
        capture_output=True, timeout=4, env=env,
    )
    assert result.returncode in (0, 124), result.stderr.decode(errors="replace")
    samples = array.array("h", result.stdout)
    if not samples and allow_empty:
        return 0.0
    assert len(samples) >= 4800, (monitor, index, len(samples))
    return math.sqrt(sum(sample * sample for sample in samples) / len(samples))


class PulseServer:
    def __init__(self, root, socket_path=None):
        self.root = Path(root)
        self.root.mkdir(mode=0o700, parents=True, exist_ok=True)
        pulse_user = pwd.getpwnam("pulse")
        self.socket = Path(socket_path) if socket_path else self.root / "pulse.sock"
        self.env = {
            **os.environ,
            "PULSE_SERVER": f"unix:{self.socket}",
            "PULSE_RUNTIME_PATH": str(self.root / "runtime"),
            "PULSE_STATE_PATH": str(self.root / "state"),
            "PULSE_CONFIG_PATH": str(self.root / "config"),
        }
        self.pactl_env = {**self.env, "PULSE_SERVER": f"unix:{self.socket}"}
        Path(self.env["PULSE_RUNTIME_PATH"]).mkdir(mode=0o700)
        Path(self.env["PULSE_STATE_PATH"]).mkdir(mode=0o700)
        Path(self.env["PULSE_CONFIG_PATH"]).mkdir(mode=0o700)
        for directory in (self.root, Path(self.env["PULSE_RUNTIME_PATH"]),
                          Path(self.env["PULSE_STATE_PATH"]), Path(self.env["PULSE_CONFIG_PATH"])):
            os.chown(directory, pulse_user.pw_uid, pulse_user.pw_gid)
            os.chmod(directory, 0o700)
        self.process = None
        self.log = open(self.root / "pulseaudio.log", "w", encoding="utf-8")

    def start(self):
        self.process = subprocess.Popen(
            ["pulseaudio", "--system", "--daemonize=no", "--exit-idle-time=-1",
             "--use-pid-file=no", "-n", "--log-target=stderr",
             f"--load=module-native-protocol-unix socket={self.socket} auth-anonymous=1"],
            env=self.env, stdout=self.log, stderr=subprocess.STDOUT,
        )
        wait_for(lambda: self._ready(), lambda: self._log_text(), seconds=8)
        pactl("load-module", "module-null-sink", "sink_name=rt5616", env=self.pactl_env)
        pactl("load-module", "module-null-sink", "sink_name=decoy", env=self.pactl_env)
        pactl("set-default-sink", "decoy", env=self.pactl_env)
        return self.info()

    def _ready(self):
        if self.process is None or self.process.poll() is not None:
            return False
        try:
            pactl("info", env=self.pactl_env)
            return True
        except subprocess.SubprocessError:
            return False

    def info(self):
        rows = dict(line.split(":", 1) for line in pactl("info", env=self.pactl_env).splitlines() if ":" in line)
        return {key: rows.get(key, "").strip() for key in ("Server String", "Default Sink", "Cookie")}

    def stop(self):
        if self.process is not None and self.process.poll() is None:
            self.process.send_signal(signal.SIGTERM)
            self.process.wait(timeout=5)
        self.process = None

    def _log_text(self):
        self.log.flush()
        return Path(self.root / "pulseaudio.log").read_text(encoding="utf-8", errors="replace")

    def close(self):
        self.stop()
        self.log.close()


class PulseMonitor:
    def __init__(self, router):
        self.router = router
        self.loop = asyncio.new_event_loop()
        self.thread = threading.Thread(target=self._run, name="n10-pa-monitor", daemon=True)
        self.thread.start()
        asyncio.run_coroutine_threadsafe(router.start_monitor(lambda: None), self.loop).result(timeout=5)

    def _run(self):
        asyncio.set_event_loop(self.loop)
        self.loop.run_forever()

    def close(self):
        asyncio.run_coroutine_threadsafe(self.router.stop_monitor(), self.loop).result(timeout=5)
        self.loop.call_soon_threadsafe(self.loop.stop)
        self.thread.join(timeout=5)
        self.loop.close()


def exercise(root):
    root = Path(root)
    root.mkdir(mode=0o700, parents=True, exist_ok=True)
    stable_socket = root / "pulse-current.sock"
    os.chmod(root, 0o711)
    old_socket = root / "pulse-old" / "pulse.sock"
    replacement_socket = root / "pulse-new" / "pulse.sock"
    stable_temp = root / "pulse-current.next"
    stable_temp.symlink_to(old_socket)
    os.replace(stable_temp, stable_socket)
    server = PulseServer(root / "pulse-old", old_socket)
    replacement = None
    router = None
    player = None
    original_env = os.environ.copy()
    log = None
    client = None
    try:
        server_info = server.start()
        os.environ.update(server.env)
        os.environ["PULSE_SERVER"] = f"unix:{stable_socket}"
        assert str(server.socket) in server_info["Server String"] and server_info["Default Sink"] == "decoy", server_info
        print(f"N10_PA_TEXT_INFO_OLD={server_info}")
        tone = root / "n10-known-440hz.wav"
        endpoint = root / "mpv.sock"
        write_tone(tone)
        log = open(root / "mpv.log", "w", encoding="utf-8")
        player = subprocess.Popen(
            ["mpv", "--no-config", "--no-video", "--audio-client-name=N10Program",
             "--audio-device=null/", "--audio-fallback-to-null=yes", "--pulse-allow-suspended=yes",
             f"--input-ipc-server={endpoint}", "--mute=yes", "--loop-file=inf", str(tone)],
            stdout=log, stderr=log,
        )
        wait_for(endpoint.is_socket, "mpv IPC did not start")
        client = host.MpvClient(str(endpoint))
        client.peer_pid = player.pid
        host.MANAGED_PULSE_AUDIO = True
        host._mpv, host._mpv_proc = client, player
        host._session_generation += 1
        host._mpv_observer = {"audio_epoch": 0}
        host._preferences = ControlPreferences(root)
        host._preferences.save(volume=0.333, muted=False)
        host._state["playback_state"] = "playing"
        host._route_gate = False
        router = PulseAudioRouter()
        backend = LinuxBluezBackend(
            bus=object(), router=router, sink="rt5616", program_pid=host.program_mpv_pid,
            require_program_pid=True,
        )
        monitor = PulseMonitor(router)

        def probe():
            return asyncio.run(backend.program_audio_facts(converge=False))

        def property_value(name):
            reply = client._send(["get_property", name])
            assert reply.get("error") == "success", (name, reply)
            return reply.get("data")

        def observe():
            host.observe_media(probe_program_audio=probe)
            return host._program_audio_observation

        def applied():
            observe()
            return host._program_audio_observation.get("pulse_stream") if host.get_audio()["mpv_applied"] else None

        stream = wait_for(applied, lambda: repr(host._program_audio_observation))
        facts = probe()
        cookie_before = facts["program_pa_cookie"]
        generation_before = facts["program_pa_generation"]
        target_sink_before = facts["audio_output"]["index"]
        assert facts["program_stream"]["pid"] == player.pid, facts
        assert stream["sink_index"] == target_sink_before, stream
        assert property_value("current-ao") == "pulse"
        assert math.isclose(property_value("volume"), 33.3, abs_tol=0.01)
        initial_pcm = read_pcm("rt5616.monitor", stream["index"])
        assert initial_pcm > 50, initial_pcm

        # A one-sample identity gap is an observation failure, not proof that
        # the live PulseAudio output needs rebuilding.
        def temporary_gap():
            facts = probe()
            facts["program_stream"] = None
            return facts

        host.observe_media(probe_program_audio=temporary_gap)
        assert property_value("mute") is True
        host.observe_media(probe_program_audio=probe)
        assert host.get_audio()["mpv_applied"] is True
        assert property_value("mute") is False
        resumed_pcm = read_pcm("rt5616.monitor", stream["index"])
        assert resumed_pcm > 50, resumed_pcm
        assert cookie_before == probe()["program_pa_cookie"]
        print(f"N10_TRANSIENT_IDENTITY_GAP_PASS rms={resumed_pcm:.2f} cookie={cookie_before}")

        # Replace the socket target while leaving the original server and mpv's
        # established PulseAudio context alive. New pactl clients see a new
        # server, but mpv can still read mute from its old sink-input.
        generation_before_restart = router.generation
        old_env = dict(server.env)
        replacement = PulseServer(root / "pulse-new", replacement_socket)
        replacement_info = replacement.start()
        assert str(replacement_socket) in replacement_info["Server String"], replacement_info
        print(f"N10_PA_TEXT_INFO_NEW={replacement_info}")
        new_link = root / "pulse-current.new"
        new_link.symlink_to(replacement_socket)
        socket_switched_at = time.monotonic()
        os.replace(new_link, stable_socket)
        os.environ.update(replacement.env)
        os.environ["PULSE_SERVER"] = f"unix:{stable_socket}"
        replacement_facts = probe()
        assert replacement_facts["program_pa_cookie"] != cookie_before, (
            cookie_before, replacement_facts, server_info, replacement_info,
        )
        assert replacement_facts["program_stream"] is None, replacement_facts
        assert property_value("current-ao") == "pulse"
        assert type(property_value("ao-mute")) is bool
        host.observe_media(probe_program_audio=probe)
        observation = host._program_audio_observation
        assert observation.get("route_verified") is False, observation
        assert not host.get_audio()["mpv_applied"]
        assert property_value("mute") is True and type(property_value("ao-mute")) is bool
        assert router.generation == generation_before_restart, (generation_before_restart, router.generation)
        old_server_pcm = read_pcm("rt5616.monitor", stream["index"], env=old_env)
        assert old_server_pcm <= 1, old_server_pcm
        print(
            "N10_OLD_SERVER_AO_MUTE_FALSE_POSITIVE "
            f"old_cookie={cookie_before} new_cookie={replacement_facts['program_pa_cookie']} "
            f"old_flow={stream['flow_generation']} new_flow=missing "
            f"ao_mute={property_value('ao-mute')} old_pcm={old_server_pcm:.2f}"
        )

        reply, error = host.audio_set(0.473, True, 0)
        assert error is None and reply["accepted"]

        suppress_reload = os.getenv("LIGHT_BELT_SUPPRESS_PROGRAM_AO_RELOAD") == "1"
        suppressed = []
        real_command = client._command
        if suppress_reload:
            def without_reload(command):
                if command == ["ao-reload"]:
                    suppressed.append(command)
                    return None
                return real_command(command)

            client._command = without_reload
        try:
            try:
                recovered = wait_for(
                    lambda: (row if (row := applied()) and row["sink_index"] == target_sink_before else None),
                    "N10_NEW_SERVER_PCM_ORACLE: no current server route was proven in time "
                    f"(reload_suppressed={suppress_reload})",
                    seconds=16 if suppress_reload else 30,
                )
            except AssertionError:
                if suppress_reload:
                    assert suppressed, "suppression probe did not reach the ao-reload remedy"
                    assert not host.get_audio()["mpv_applied"]
                    assert read_pcm("rt5616.monitor", allow_empty=True) <= 1
                raise
        finally:
            client._command = real_command
        route_proof_seconds = time.monotonic() - socket_switched_at
        recovered_facts = probe()
        assert recovered_facts["program_pa_cookie"] == replacement_facts["program_pa_cookie"]
        assert recovered_facts["program_pa_generation"] == generation_before
        assert recovered_facts["audio_output"]["index"] == target_sink_before
        assert recovered_facts["program_stream"]["pid"] == player.pid
        if recovered["index"] == stream["index"]:
            assert recovered["flow_generation"] != stream["flow_generation"] or (
                recovered_facts["program_pa_cookie"] != cookie_before
            ), (stream, recovered)
        assert property_value("mute") is True and property_value("ao-mute") is True
        assert math.isclose(property_value("volume"), 47.3, abs_tol=0.01)
        assert read_pcm("rt5616.monitor", recovered["index"]) <= 1
        reply, error = host.audio_set(None, False, 0)
        assert error is None and reply["accepted"]
        wait_for(lambda: applied() and property_value("mute") is False,
                 lambda: repr(host._program_audio_observation))
        recovered_pcm = read_pcm("rt5616.monitor", recovered["index"])
        pcm_verified_seconds = time.monotonic() - socket_switched_at
        assert recovered_pcm > 50, recovered_pcm
        print(
            "N10_REPLACEMENT_SERVER_RECOVERY_PASS "
            f"input={stream['index']}->{recovered['index']} "
            f"flow={stream['flow_generation']}->{recovered['flow_generation']} "
            f"sink={target_sink_before} pcm={initial_pcm:.2f}->{recovered_pcm:.2f} "
            f"route_proof_s={route_proof_seconds:.3f} pcm_verified_s={pcm_verified_seconds:.3f}"
        )
        print("NOT HARDWARE VERIFIED")
    except Exception:
        if log is not None:
            log.flush()
            print(Path(root / "mpv.log").read_text(encoding="utf-8", errors="replace"))
        print(server._log_text())
        raise
    finally:
        if router is not None and "monitor" in locals():
            try:
                monitor.close()
            except Exception:
                pass
        if player is not None:
            player.terminate()
            player.wait(timeout=5)
        if log is not None:
            log.close()
        server.close()
        if replacement is not None:
            replacement.close()
        os.environ.clear()
        os.environ.update(original_env)


if __name__ == "__main__":
    with tempfile.TemporaryDirectory(prefix="light-belt-n10-") as directory:
        exercise(directory)
