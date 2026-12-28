import asyncio
import os
import socket
import tempfile
from pathlib import Path

import yaml

from host_services import config, engine_adapter as host
from host_services.audio_routing import PulseAudioRouter
from host_services.bluez_backend import LinuxBluezBackend
from host_services.control_preferences import ControlPreferences
from light_engine.config import Config
from probe import read_pcm, wait_for, write_tone


def main():
    with tempfile.TemporaryDirectory(prefix="lb-isolated-") as directory:
        root = Path(directory)
        os.environ.update(XDG_RUNTIME_DIR=directory, MPV_GPU_CONTEXT="wayland")
        config.MPV_SOCKET_PATH = str(root / "mpv.sock")
        profile = Config(config.WLED_TEMPLATE_PROFILE).to_dict()
        for node in profile["layout"]["digital_nodes"]:
            node["enabled"] = False
        path = root / "offline.yaml"
        path.write_text(yaml.safe_dump(profile), encoding="utf-8")
        host.ENGINE_PROFILE_PATH = str(path)
        host.ENGINE_ADAPTER = "real"
        host.MANAGED_PULSE_AUDIO = True
        host._preferences = ControlPreferences(root)
        tone = root / "signal.wav"
        write_tone(str(tone))
        host._shows = [{"show_id": "local", "media_path": str(tone)}]
        backend = LinuxBluezBackend(sink="rt5616", router=PulseAudioRouter(),
                                    program_pid=host.program_mpv_pid, require_program_pid=True)

        def observe():
            return asyncio.run(backend.program_audio_facts(converge=False))

        def output():
            host.observe_media(probe_program_audio=observe)
            return observe()["program_pcm"] if host.get_audio()["mpv_applied"] else None

        try:
            with socket.socket(socket.AF_UNIX, socket.SOCK_DGRAM) as occupied:
                occupied.bind("\0light-belt-ddp-writer")
                host.startup()
                assert host._real_adapter is None and host._watchdog_thread.is_alive()
                assert host.playback_play("local", None)[1] is None
                target = wait_for(output, lambda: repr(host._program_audio_observation))
                pid = host.program_mpv_pid()
                rms = read_pcm(target["device"], index=target["monitor_stream"])
                assert rms > 50 and host._real_adapter is None
                print("HEADLESS_AUDIO_WITHOUT_DDP", rms)
            adapter = wait_for(lambda: host._real_adapter, "DDP lock released but no adapter")
            wait_for(lambda: adapter.status["role_phase"] == "applied"
                     and adapter.status["effective_role"] == "auto", lambda: repr(adapter.status))
            assert adapter.status["effective_role"] == "auto"
            assert adapter.status["node_submissions"] == {}
            assert host.program_mpv_pid() == pid
            assert host.playback_stop()[1] is None
            print("ADAPTER_RECOVERED_SAME_PLAYER_NO_DESTINATIONS")
        finally:
            host.shutdown()


if __name__ == "__main__":
    main()
