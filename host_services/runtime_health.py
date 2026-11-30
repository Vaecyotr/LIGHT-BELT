"""Software deployment contract and independent player acceptance checks."""
from pathlib import Path
import math
import re
import subprocess

SOFTWARE_HEALTH_VERSION = 1


def host_software_ready(payload: dict, expected: str) -> bool:
    if not re.fullmatch(r"[0-9a-f]{40}", expected) or not isinstance(payload, dict):
        return False
    data = payload.get("data")
    return (
        payload.get("ok") is True
        and isinstance(data, dict)
        and data.get("service") == "light-belt-host"
        and data.get("adapter") == "real"
        and type(data.get("software_health_version")) is int
        and data["software_health_version"] == SOFTWARE_HEALTH_VERSION
        and data.get("ready") is True
        and data.get("source_clean") is True
        and data.get("commit") == expected
    )


def display_ready(payload: dict) -> bool:
    data = payload.get("data") if isinstance(payload, dict) else None
    display = data.get("display") if isinstance(data, dict) else None
    return (
        isinstance(display, dict)
        and display.get("graphical_session") is True
        and display.get("compositor_output") is True
        and display.get("physical_connection") == "connected"
        and display.get("mpv_ipc") is True
        and display.get("mpv_vo") is True
    )


def program_output_ready(payload: dict) -> bool:
    """Confirm a running program's digital output path from the control state."""
    if not isinstance(payload, dict) or payload.get("ok") is not True:
        return False
    data = payload.get("data")
    if not isinstance(data, dict):
        return False
    video, speaker, output, program = (
        data.get(key) for key in ("video", "speaker", "audio_output", "program_audio")
    )
    if not all(isinstance(item, dict) for item in (video, speaker, output, program)):
        return False
    stream = program.get("pulse_stream")
    if not isinstance(stream, dict):
        return False
    volume, user_volume = program.get("mpv_volume"), video.get("volume")
    age, ao_volume = program.get("observation_age_ms"), program.get("pulse_volume")
    sink = output.get("sink")
    pid = stream.get("pid")
    return (
        speaker.get("kind") == "program"
        and video.get("state") == "playing"
        and video.get("user_muted") is False
        and program.get("mpv_paused") is False
        and type(age) in (int, float) and 0 <= age <= 3000
        and type(volume) in (int, float) and 0 < volume <= 1
        and type(user_volume) in (int, float) and 0 < user_volume <= 1
        and math.isclose(volume, user_volume, rel_tol=1e-7, abs_tol=1e-12)
        and output.get("available") is True
        and output.get("muted") is False
        and output.get("volume_positive") is True
        and type(output.get("index")) is int and output["index"] >= 0
        and isinstance(sink, str) and bool(sink)
        and program.get("mpv_backend") == "pulse"
        and program.get("mpv_audio_device") == f"pulse/{output['sink']}"
        and program.get("has_audio_track") is True
        and program.get("route_verified") is True
        and program.get("gate_requested") is False
        and program.get("mpv_muted") is False
        and program.get("pulse_muted") is False
        and type(ao_volume) in (int, float) and math.isclose(ao_volume, 100, rel_tol=0, abs_tol=0.002)
        and type(pid) is int and pid > 0 and pid == program.get("pid")
        and type(stream.get("index")) is int and stream["index"] >= 0
        and type(stream.get("sink_index")) is int and stream["sink_index"] == output["index"]
        and all(type(stream.get(key)) is int and stream[key] >= 0 for key in ("pa_generation", "flow_generation"))
        and stream.get("corked") is False
        and stream.get("muted") is False
        and stream.get("volume_positive") is True
    )


def capture_identity(root: Path) -> dict:
    try:
        commit = subprocess.check_output(
            ['git', '-C', str(root), 'rev-parse', 'HEAD'], timeout=5,
        ).decode('ascii').strip()
        if not re.fullmatch(r'[0-9a-f]{40}', commit):
            raise ValueError('Invalid build commit')
        dirty = subprocess.check_output(
            ['git', '-C', str(root), 'status', '--porcelain', '--untracked-files=normal'], timeout=5,
        )
        return {'commit': commit, 'source_clean': not bool(dirty)}
    except (OSError, subprocess.SubprocessError, UnicodeError, ValueError):
        return {'commit': None, 'source_clean': False}


WAYLAND_WINDOW_PROPERTIES = ('vo-configured', 'fullscreen', 'options/gpu-context', 'osd-dimensions')


def fullscreen_wayland_size(properties: dict) -> tuple[int, int] | None:
    if (properties.get('vo-configured') is not True or properties.get('fullscreen') is not True
            or properties.get('options/gpu-context') != 'wayland'):
        return None
    dimensions = properties.get('osd-dimensions')
    if not isinstance(dimensions, dict):
        return None
    width, height = dimensions.get('w'), dimensions.get('h')
    if type(width) is int and type(height) is int and width > 0 and height > 0:
        return width, height
    return None


def check_mpv(ipc_path: str) -> dict:
    from light_engine.media.mpv_adapter import MpvIPCAdapter
    client = MpvIPCAdapter(ipc_path)
    try:
        client.connect()
        values = {name: client.get_property(name) for name in (*WAYLAND_WINDOW_PROPERTIES, 'idle-active')}
        size = fullscreen_wayland_size(values)
        values['mpv_ready'] = (isinstance(values['idle-active'], bool) and size is not None and min(size) > 1)
        return values
    finally:
        client.close()


if __name__ == '__main__':
    import argparse
    import json
    import sys
    parser = argparse.ArgumentParser()
    checks = parser.add_mutually_exclusive_group(required=True)
    checks.add_argument('--host-status', metavar='EXPECTED_COMMIT')
    checks.add_argument('--display-status', action='store_true')
    checks.add_argument('--program-audio', action='store_true')
    checks.add_argument('--mpv-socket')
    args = parser.parse_args()
    if not args.mpv_socket:
        try:
            payload = json.load(sys.stdin)
        except (ValueError, UnicodeError):
            sys.exit(1)
        if args.program_audio:
            good = program_output_ready(payload)
        elif args.display_status:
            good = display_ready(payload)
        else:
            good = host_software_ready(payload, args.host_status)
        sys.exit(0 if good else 1)

    try:
        result = check_mpv(args.mpv_socket)
    except (OSError, RuntimeError) as exc:
        result = {'mpv_ready': False, 'error': str(exc)}
    print(json.dumps(result))
    sys.exit(0 if result['mpv_ready'] else 1)
