import json
import socket
import subprocess
import threading
from unittest.mock import MagicMock, patch

import pytest

from host_services import engine_adapter as host


class ReplySocket:
    def __init__(self, replies):
        self.replies = replies

    def settimeout(self, value):
        pass

    def connect(self, path):
        pass

    def sendall(self, payload):
        request = json.loads(payload)
        self.chunks = iter(self.replies(request['request_id']))

    def recv(self, size):
        return next(self.chunks, b'')

    def close(self):
        pass

    def shutdown(self, how):
        pass


def test_ipc_matches_fragmented_reply_after_unrelated_messages():
    def replies(request_id):
        response = json.dumps({'request_id': request_id, 'error': 'success', 'data': 17}).encode()
        return [b'{"event":"pause"}\n{"request_id":999,"error":"success"}\n' + response[:9],
                response[9:] + b'\n{"event":"idle"}\n']

    client = host.MpvClient('socket', socket_factory=lambda: ReplySocket(replies))
    assert client._send(['get_property', 'volume'])['data'] == 17


def test_ipc_command_rejection_is_not_silently_successful():
    client = host.MpvClient('socket', socket_factory=lambda: ReplySocket(
        lambda rid: [json.dumps({'request_id': rid, 'error': 'command failed'}).encode() + b'\n']))
    with pytest.raises(host.MpvUnavailableError, match='command failed'):
        client.pause()


def test_ipc_eof_before_matching_reply_is_an_error():
    client = host.MpvClient('socket', socket_factory=lambda: ReplySocket(
        lambda _: [b'{"event":"idle"}\n']))
    result = client._send(['stop'])
    assert 'closed' in result['error']


def test_ipc_ignores_unmatched_reply_before_eof():
    client = host.MpvClient('socket', socket_factory=lambda: ReplySocket(
        lambda _: [b'{"request_id":22,"error":"success"}\n']))
    assert 'closed' in client._send(['stop'])['error']


def test_failed_pause_does_not_change_playback_state(monkeypatch):
    monkeypatch.setitem(host._state, 'playback_state', 'playing')
    mpv = MagicMock()
    mpv.pause.side_effect = host.MpvUnavailableError('rejected')
    monkeypatch.setattr(host, '_ensure_mpv', lambda: mpv)
    data, error = host.playback_pause()
    assert data is None and error == 'MPV_UNAVAILABLE'
    assert host._state['playback_state'] == 'playing'


def test_failed_reset_resume_does_not_report_playing(monkeypatch):
    monkeypatch.setitem(host._state, 'playback_state', 'paused')
    monkeypatch.setattr(host, '_real_adapter', None)
    mpv = MagicMock()
    mpv.resume.side_effect = host.MpvUnavailableError('rejected')
    monkeypatch.setattr(host, '_mpv', mpv)
    data, error = host.playback_reset()
    assert data is None and error == 'MPV_UNAVAILABLE'
    assert host._state['playback_state'] == 'paused'


def test_play_preserves_manual_ownership_if_old_engine_cannot_stop(monkeypatch):
    monkeypatch.setattr(host, '_find_show', lambda _: {'duration_ms': 1000, 'media_path': 'movie.mp4'})
    monkeypatch.setattr(host, '_refresh_wled_profile', lambda **_: None)
    from host_services.control_preferences import ControlPreferences
    prefs = ControlPreferences(None)
    prefs.data.update(intent="manual", targets={"strip": {"target_id": "strip"}})
    monkeypatch.setattr(host, "_preferences", prefs)
    real = MagicMock()
    real.on_playback_stop.side_effect = RuntimeError('cannot stop')
    monkeypatch.setattr(host, '_real_adapter', real)
    data, error = host.playback_play('show', None)
    assert data is None and error == 'ENGINE_UNAVAILABLE'
    assert prefs.data["targets"] == {'strip': {'target_id': 'strip'}}


def test_stale_socket_is_not_removed_if_owned_mpv_cannot_stop(monkeypatch):
    monkeypatch.setattr(host.socket, 'AF_UNIX', 123, raising=False)
    probe = MagicMock()
    probe.connect.side_effect = ConnectionRefusedError('stale')
    monkeypatch.setattr(host.socket, 'socket', lambda *_: probe)
    monkeypatch.setattr(host.os.path, 'exists', lambda _: True)
    unlink = MagicMock()
    monkeypatch.setattr(host.os, 'unlink', unlink)
    proc = MagicMock()
    proc.poll.return_value = None
    proc.terminate.side_effect = OSError('denied')
    monkeypatch.setattr(host, '_mpv_proc', proc)
    with pytest.raises(host.MpvUnavailableError):
        host._ensure_mpv()
    unlink.assert_not_called()


def test_missing_socket_does_not_start_second_mpv_when_old_process_will_not_stop(monkeypatch):
    monkeypatch.setattr(host.os.path, 'exists', lambda _: False)
    monkeypatch.setattr(host.os, 'makedirs', MagicMock())
    monkeypatch.setattr(host, '_wait_until', lambda *_args, **_kwargs: True)
    monkeypatch.setattr(host, 'MpvClient', lambda _path: MagicMock())
    proc = MagicMock()
    proc.poll.return_value = None
    proc.terminate.side_effect = OSError('denied')
    monkeypatch.setattr(host, '_mpv_proc', proc)
    popen = MagicMock()
    monkeypatch.setattr(host.subprocess, 'Popen', popen)
    with pytest.raises(host.MpvUnavailableError):
        host._ensure_mpv()
    popen.assert_not_called()


def test_play_failure_does_not_report_playing(monkeypatch):
    monkeypatch.setitem(host._state, 'playback_state', 'stopped')
    monkeypatch.setattr(host, '_find_show', lambda _: {'media_path': 'movie.mp4', 'duration_ms': 1000})
    monkeypatch.setattr(host, '_real_adapter', None)
    mpv = MagicMock()
    mpv.play_file.side_effect = host.MpvUnavailableError('load rejected')
    monkeypatch.setattr(host, '_ensure_mpv', lambda: mpv)
    data, error = host.playback_play('show', None)
    assert data is None and error == 'MPV_UNAVAILABLE'
    assert host._state['playback_state'] == 'stopped'


def test_new_mpv_replays_desired_audio(monkeypatch):
    monkeypatch.setitem(host._state, 'volume', 0.17)
    monkeypatch.setitem(host._state, 'muted', True)
    monkeypatch.setattr(host, '_mpv', None)
    monkeypatch.setattr(host.os.path, 'exists', lambda _: True)
    probe = MagicMock()
    monkeypatch.setattr(host.socket, 'AF_UNIX', 123, raising=False)
    monkeypatch.setattr(host.socket, 'socket', lambda *_: probe)
    client = MagicMock()
    client._send.return_value = {"error": "success", "data": True}
    monkeypatch.setattr(host, 'MpvClient', lambda _: client)
    assert host._ensure_mpv() is client
    client.set_volume.assert_called_once_with(0.17)
    client.set_mute.assert_called_once_with(True)


def test_audio_rejection_reports_error_and_retains_desired_value(monkeypatch):
    client = MagicMock()
    client.set_volume.side_effect = host.MpvUnavailableError('rejected')
    monkeypatch.setattr(host, '_mpv', client)
    data, error = host.audio_set(0.17, None, 0)
    assert data is None and error == 'MPV_UNAVAILABLE'
    assert host._state['volume'] == 0.17


def test_play_reports_engine_launch_failure_without_playing_state(monkeypatch):
    monkeypatch.setitem(host._state, 'playback_state', 'stopped')
    monkeypatch.setattr(host, '_find_show', lambda _: {'media_path': None, 'duration_ms': 1000})
    monkeypatch.setattr(host, '_mpv', None)
    monkeypatch.setattr(host, '_refresh_wled_profile', lambda **_: None)
    real = MagicMock()
    real.on_playback_start.side_effect = RuntimeError('engine launch failed')
    monkeypatch.setattr(host, '_real_adapter', real)
    data, error = host.playback_play('show', None)
    assert data is None and error == 'ENGINE_UNAVAILABLE'
    assert host._state['playback_state'] == 'stopped'


def test_stale_watchdog_result_does_not_stop_new_session(monkeypatch):
    monkeypatch.setitem(host._state, 'playback_state', 'playing')
    monkeypatch.setitem(host._state, 'show_id', 'new')
    monkeypatch.setattr(host, '_session_generation', 2)
    host._finalize_natural_end(expected_generation=1)
    assert host._state['show_id'] == 'new'
    assert host._state['playback_state'] == 'playing'


def test_real_play_rejects_missing_media_before_replacing_session(monkeypatch, tmp_path):
    monkeypatch.setattr(host, 'ENGINE_ADAPTER', 'real')
    monkeypatch.setitem(host._state, 'playback_state', 'playing')
    monkeypatch.setattr(host, '_find_show', lambda _: {
        'show_id': 'bad', 'duration_ms': 1000, 'media_path': str(tmp_path / 'missing.mp4')})
    real = MagicMock()
    monkeypatch.setattr(host, '_real_adapter', real)
    data, error = host.playback_play('bad', None)
    assert data is None and error == 'CONTENT_NOT_READY'
    real.on_playback_stop.assert_not_called()
    assert host._state['playback_state'] == 'playing'


@pytest.mark.parametrize(('result', 'diagnostic'), [
    (FileNotFoundError(), 'ffprobe executable not found'),
    (subprocess.TimeoutExpired('ffprobe', 10), 'ffprobe timed out'),
    (subprocess.CompletedProcess('ffprobe', 1, stdout=''), 'ffprobe could not probe media'),
    (subprocess.CompletedProcess('ffprobe', 0, stdout='{"format":{"duration":"N/A"}}'),
     'ffprobe returned no usable duration'),
])
def test_media_probe_failure_is_logged_before_replacing_session(
    monkeypatch, tmp_path, caplog, result, diagnostic,
):
    from host_services import shows_loader

    def probe(*args, **kwargs):
        if isinstance(result, Exception):
            raise result
        return result

    media = tmp_path / 'new.mp4'
    media.touch()
    monkeypatch.setattr(shows_loader.subprocess, 'run', probe)
    monkeypatch.setattr(host, 'ENGINE_ADAPTER', 'real')
    monkeypatch.setitem(host._state, 'playback_state', 'playing')
    monkeypatch.setattr(host, '_find_show', lambda _: {'media_path': str(media), 'duration_ms': 1000})
    adapter = MagicMock()
    monkeypatch.setattr(host, '_real_adapter', adapter)

    assert host.playback_play('new', None) == (None, 'CONTENT_NOT_READY')
    assert diagnostic in caplog.text
    adapter.on_playback_stop.assert_not_called()
    assert host._state['playback_state'] == 'playing'


def test_discovery_keeps_the_show_when_ffprobe_is_missing(monkeypatch, tmp_path, caplog):
    from host_services import shows_loader

    def missing(*args, **kwargs):
        raise FileNotFoundError()

    media = tmp_path / 'demo' / 'new.mp4'
    media.parent.mkdir()
    media.touch()
    monkeypatch.setattr(shows_loader.subprocess, 'run', missing)

    [show] = shows_loader.load_shows(tmp_path, tmp_path / 'no-manifest.json')
    assert show['media_path'] == str(media)
    assert show['duration_ms'] == 0
    assert 'ffprobe executable not found' in caplog.text


def test_real_yaml_only_is_rejected_before_replacing_session(monkeypatch):
    monkeypatch.setattr(host, 'ENGINE_ADAPTER', 'real')
    monkeypatch.setitem(host._state, 'playback_state', 'playing')
    monkeypatch.setattr(host, '_find_show', lambda _: {
        'show_id': 'yaml-only', 'duration_ms': 0, 'show_yaml': 'show.yaml'})
    real = MagicMock()
    monkeypatch.setattr(host, '_real_adapter', real)
    data, error = host.playback_play('yaml-only', None)
    assert data is None and error == 'CONTENT_NOT_READY'
    real.on_playback_stop.assert_not_called()
    assert host._state['playback_state'] == 'playing'


@pytest.fixture
def video_file(tmp_path):
    media = tmp_path / "video.mp4"
    subprocess.run(["ffmpeg", "-nostdin", "-v", "error", "-f", "lavfi", "-i",
                    "color=black:s=32x32:r=10:d=1", str(media)], check=True)
    return media


def test_content_validation_accepts_video_only_and_rejects_invalid_yaml(video_file, tmp_path):
    show = {"media_path": str(video_file)}
    assert host._validate_playback_content(show) is None
    bad_yaml = tmp_path / "bad.yaml"
    bad_yaml.write_text("schema_version: [", encoding="utf-8")
    assert "invalid show" in host._validate_playback_content(dict(show, show_yaml=str(bad_yaml)))


def test_media_is_stopped_when_post_load_command_fails(monkeypatch):
    monkeypatch.setattr(host, 'ENGINE_ADAPTER', 'mock')
    monkeypatch.setattr(host, '_find_show', lambda _: {
        'duration_ms': 1000, 'media_path': 'movie.mp4', 'audio_path': 'track.wav'})
    monkeypatch.setattr(host, '_real_adapter', None)
    monkeypatch.setattr(host, '_wait_until', lambda *_args, **_kwargs: True)
    mpv = MagicMock()
    mpv.add_audio_track.side_effect = host.MpvUnavailableError('rejected')
    monkeypatch.setattr(host, '_ensure_mpv', lambda: mpv)
    data, error = host.playback_play('show', None)
    assert data is None and error == 'MPV_UNAVAILABLE'
    mpv.stop.assert_called_once()


def test_replay_failure_during_switch_stops_previous_media(monkeypatch):
    monkeypatch.setattr(host, 'ENGINE_ADAPTER', 'mock')
    monkeypatch.setattr(host, '_find_show', lambda _: {'duration_ms': 1000, 'media_path': 'new.mp4'})
    monkeypatch.setattr(host, '_real_adapter', None)
    old_mpv = MagicMock()
    monkeypatch.setattr(host, '_mpv', old_mpv)
    def fail_replay():
        raise host.MpvUnavailableError('volume rejected')
    monkeypatch.setattr(host, '_ensure_mpv', fail_replay)
    data, error = host.playback_play('new', None)
    assert data is None and error == 'MPV_UNAVAILABLE'
    old_mpv.stop.assert_called_once()


def test_ensure_failure_cleans_client_created_during_attempt(monkeypatch):
    monkeypatch.setattr(host, 'ENGINE_ADAPTER', 'mock')
    monkeypatch.setattr(host, '_find_show', lambda _: {'duration_ms': 1000, 'media_path': 'new.mp4'})
    monkeypatch.setattr(host, '_real_adapter', None)
    monkeypatch.setattr(host, '_mpv', None)
    created = MagicMock()
    def fail_replay():
        host._mpv = created
        raise host.MpvUnavailableError('volume rejected')
    monkeypatch.setattr(host, '_ensure_mpv', fail_replay)
    data, error = host.playback_play('new', None)
    assert data is None and error == 'MPV_UNAVAILABLE'
    created.stop.assert_called_once()


def test_shutdown_still_stops_owned_mpv_if_engine_cleanup_fails(monkeypatch):
    monkeypatch.setattr(host, '_watchdog_thread', None)
    monkeypatch.setattr(host, '_watchdog_stop', threading.Event())
    monkeypatch.setattr(host, '_mpv_observer', None)
    real = MagicMock()
    real.shutdown.side_effect = RuntimeError('engine did not stop')
    monkeypatch.setattr(host, '_real_adapter', real)
    proc = MagicMock()
    proc.poll.return_value = None
    monkeypatch.setattr(host, '_mpv_proc', proc)
    with pytest.raises(RuntimeError, match='engine did not stop'):
        host.shutdown()
    proc.terminate.assert_called_once()


def test_active_session_does_not_recreate_missing_mpv(monkeypatch):
    monkeypatch.setattr(host, 'ENGINE_ADAPTER', 'real')
    monkeypatch.setattr(host, '_mpv', None)
    monkeypatch.setitem(host._state, 'playback_state', 'playing')
    ensure = MagicMock()
    monkeypatch.setattr(host, '_ensure_mpv', ensure)
    data, error = host.playback_pause()
    assert data is None and error == 'MPV_UNAVAILABLE'
    assert host._state['playback_state'] == 'error'
    ensure.assert_not_called()


def test_failed_v1_play_preserves_manual_lights_on_disk(monkeypatch, tmp_path, video_file):
    import yaml
    from light_engine.config import Config

    from host_services import config
    from host_services.control_preferences import ControlPreferences
    from host_services.managed_adapter import ManagedAdapter
    from host_services.wled_brightness import WledManagement

    # 无显示器允许起播。用真实的 IPC 目录冲突触发播放器失败。
    blocked = tmp_path / "not-a-directory"
    blocked.write_text("occupied", encoding="utf-8")
    endpoint = str(blocked / "mpv.sock")
    monkeypatch.setenv("MPV_GPU_CONTEXT", "wayland")
    monkeypatch.setenv("XDG_RUNTIME_DIR", str(tmp_path))
    monkeypatch.setattr(config, "MPV_SOCKET_PATH", endpoint)
    receiver = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    receiver.bind(("127.0.0.1", 0))
    receiver.settimeout(10)
    address, port = receiver.getsockname()
    profile = Config(host.WLED_TEMPLATE_PROFILE).to_dict()
    profile["outputs"]["ddp"]["port"] = port
    path = tmp_path / "profile.yaml"
    path.write_text(yaml.safe_dump(profile), encoding="utf-8")
    adapter = ManagedAdapter(str(path), endpoint)
    from host_services.layout_vocab import derive_device_list
    from light_engine.mapping import Layout

    devices = [dict(device, host=address) for device in derive_device_list(
        Layout.from_config(Config(path)), device_type=host.WLED_DEVICE_TYPE
    ) if device["device_id"] == "node_8"]
    prefs = ControlPreferences(tmp_path)
    show = {"show_id": "track", "duration_ms": 1000, "media_path": str(video_file)}
    for key, value in {
        "ENGINE_ADAPTER": "real", "_real_adapter": adapter, "_preferences": prefs,
        "_mpv": None, "_mpv_proc": None, "_mpv_observer": None, "_devices": devices, "_audio_system": None,
        "_wled_management": WledManagement(1), "_valid_target_ids": {"strip_11"},
        "_shows": [show], "_state": dict(host._state), "_session_show": None,
        "_playback_operation": None, "_session_generation": 0, "_media_output_phase": None,
    }.items():
        monkeypatch.setattr(host, key, value)
    host._set_manual_target("strip_11", "static", [1.0, 0.0, 0.0])
    prefs.save(brightness=0.23)
    initial = prefs.data.copy()
    try:
        assert host.playback_play("track", None) == (None, "MPV_UNAVAILABLE")
        assert ControlPreferences(tmp_path).data == prefs.data == initial
        assert adapter.wait_applied((adapter.number, None, "manual"))
        packet = receiver.recv(256)
        assert len(packet) == 40
        assert all(red > 0 and green == blue == 0 for red, green, blue in zip(
            packet[10::3], packet[11::3], packet[12::3]
        ))
        assert host.get_playback_state()["playback_state"] == "stopped"
    finally:
        receiver.close()
        adapter.shutdown()


def test_real_start_waits_for_seek_before_starting_engine(monkeypatch):
    monkeypatch.setattr(host, 'ENGINE_ADAPTER', 'real')
    monkeypatch.setattr(host, '_find_show', lambda _: {'duration_ms': 10000, 'media_path': 'movie.mp4'})
    monkeypatch.setattr(host, '_validate_playback_content', lambda _: None)
    monkeypatch.setattr(host, '_refresh_wled_profile', lambda **_: None)
    calls = []
    real = MagicMock()
    real.on_playback_start.side_effect = lambda *_: calls.append('engine')
    monkeypatch.setattr(host, '_real_adapter', real)
    mpv = MagicMock()
    mpv.pause.side_effect = lambda: calls.append('pause')
    mpv.seek.side_effect = lambda _: calls.append('seek')
    mpv.resume.side_effect = lambda: calls.append('resume')
    mpv.get_duration.return_value = 10
    mpv._send.return_value = {'error': 'success', 'data': 2.0}
    monkeypatch.setattr(host, '_ensure_mpv', lambda: mpv)
    ready = MagicMock()
    ready.wait.return_value = True
    observer = {'loaded': ready, 'load_error': None, 'stop': MagicMock(), 'socket': MagicMock()}
    monkeypatch.setattr(host, '_start_mpv_observer', lambda *_: setattr(host, '_mpv_observer', observer))
    data, error = host.playback_play('show', 2000)
    assert error is None and data['playback_state'] == 'playing'
    assert calls == ['pause', 'seek', 'engine', 'resume']
    host._close_mpv_observer()


def test_mpv_end_error_is_reported_only_for_current_entry(monkeypatch):
    events = []
    import host_services.ws as ws
    monkeypatch.setattr(ws, 'publish_error', events.append, raising=False)
    monkeypatch.setattr(host, '_session_generation', 3)
    monkeypatch.setitem(host._state, 'playback_state', 'playing')
    monkeypatch.setitem(host._state, 'show_id', 'new')
    monkeypatch.setattr(host, '_real_adapter', None)
    monkeypatch.setattr(host, '_mpv_proc', None)
    monkeypatch.setattr(host, '_mpv', None)
    observer = {'entry_id': None}
    host._handle_mpv_event({'event': 'start-file', 'playlist_entry_id': 8}, 3, observer)
    host._handle_mpv_event({'event': 'end-file', 'playlist_entry_id': 7, 'reason': 'error'}, 3, observer)
    assert host._state['playback_state'] == 'playing'
    host._handle_mpv_event({'event': 'end-file', 'playlist_entry_id': 8, 'reason': 'error', 'file_error': 'decode failed'}, 3, observer)
    assert host._state['playback_state'] == 'error'
    assert events and events[0]['code'] == 'MEDIA_ERROR'


def test_observer_reads_fragmented_events_and_reports_async_error(monkeypatch):
    import host_services.ws as ws
    delivered = threading.Event()
    messages = []
    monkeypatch.setattr(ws, 'publish_error', lambda value: (messages.append(value), delivered.set()))
    monkeypatch.setattr(host, '_session_generation', 31)
    monkeypatch.setitem(host._state, 'playback_state', 'playing')
    monkeypatch.setattr(host, '_real_adapter', None)
    monkeypatch.setattr(host, '_mpv_proc', None)
    monkeypatch.setattr(host, '_mpv', None)
    monkeypatch.setattr(host.socket, 'AF_UNIX', 123, raising=False)
    sock = ReplySocket(lambda _: [])
    sock.chunks = iter([b'{"event":"start-file","playlist_entry_id":8}\n{"event":"file-',
                        b'loaded"}\n{"event":"end-file","playlist_entry_id":8,"reason":"error","file_error":"decode"}\n'])
    monkeypatch.setattr(host.socket, 'socket', lambda *_: sock)
    observer = host._start_mpv_observer('socket', 31)
    assert observer['loaded'].wait(2)
    assert delivered.wait(2)
    assert messages[0]['message'] == 'decode'
    assert host._state['playback_state'] == 'error'
    host._close_mpv_observer()
    observer['thread'].join(2)


def test_replacement_observer_drains_old_events_while_play_holds_session_lock(monkeypatch):
    monkeypatch.setattr(host, '_preferences', None)
    monkeypatch.setattr(host, '_mpv_observer', None)
    monkeypatch.setattr(host, 'ENGINE_ADAPTER', 'mock')
    monkeypatch.setattr(host.socket, 'AF_UNIX', 123, raising=False)
    sock = ReplySocket(lambda _: [])
    sock.chunks = iter([
        b'{"event":"end-file","playlist_entry_id":7,"reason":"stop"}\n',
        b'{"event":"idle"}\n{"event":"start-file","playlist_entry_id":8}\n',
        b'{"event":"file-loaded"}\n',
    ])
    monkeypatch.setattr(host.socket, 'socket', lambda *_: sock)
    with host._session_lock:
        observer = host._start_mpv_observer('socket', host._session_generation)
        try:
            assert observer['loaded'].wait(1)
            assert observer['entry_id'] == 8
        finally:
            observer['stop'].set()
    host._close_mpv_observer()


def test_real_play_does_not_report_ready_without_file_loaded(monkeypatch):
    monkeypatch.setattr(host, 'ENGINE_ADAPTER', 'real')
    monkeypatch.setitem(host._state, 'playback_state', 'stopped')
    monkeypatch.setattr(host, '_find_show', lambda _: {'duration_ms': 1000, 'media_path': 'movie.mp4'})
    monkeypatch.setattr(host, '_validate_playback_content', lambda _: None)
    monkeypatch.setattr(host, '_refresh_wled_profile', lambda **_: None)
    monkeypatch.setattr(host, '_real_adapter', MagicMock())
    monkeypatch.setattr(host, '_ensure_mpv', lambda: MagicMock())
    ready = MagicMock()
    ready.wait.return_value = False
    observer = {'loaded': ready, 'load_error': None, 'stop': MagicMock(), 'socket': MagicMock()}
    monkeypatch.setattr(host, '_start_mpv_observer', lambda *_: setattr(host, '_mpv_observer', observer))
    data, error = host.playback_play('show', None)
    assert data is None and error == 'MEDIA_NOT_READY'
    assert host._state['playback_state'] == 'stopped'


@pytest.mark.parametrize("intent,show_yaml", [("off", "show.yaml"), ("manual", "show.yaml"),
                                               ("music", "show.yaml"), ("follow", None)])
def test_media_play_does_not_wait_for_an_unrequested_show(monkeypatch, intent, show_yaml):
    from host_services.control_preferences import ControlPreferences

    monkeypatch.setattr(host, "ENGINE_ADAPTER", "real")
    monkeypatch.setattr(host, "_state", dict(host._state, playback_state="stopped"))
    monkeypatch.setattr(host, "_find_show", lambda _: {"duration_ms": 5000, "media_path": "movie.mp4",
                                                       "show_yaml": show_yaml})
    monkeypatch.setattr(host, "_validate_playback_content", lambda _: None)
    player = MagicMock()
    monkeypatch.setattr(host, "_ensure_mpv", lambda: player)
    adapter = MagicMock()
    adapter.wait_applied.side_effect = AssertionError("a media-only operation waited for lights")
    monkeypatch.setattr(host, "_real_adapter", adapter)
    prefs = ControlPreferences(None)
    prefs.data["intent"] = intent
    monkeypatch.setattr(host, "_preferences", prefs)
    ready = threading.Event()
    ready.set()
    observer = {"loaded": ready, "load_error": None, "stop": threading.Event(), "socket": MagicMock()}
    monkeypatch.setattr(host, "_start_mpv_observer", lambda *_: observer)
    assert host.playback_play("new", None)[1] is None
    player.resume.assert_called_once()
    adapter.wait_applied.assert_not_called()


def test_stop_can_cancel_play_while_waiting_for_file_loaded(monkeypatch):
    from concurrent.futures import ThreadPoolExecutor

    monkeypatch.setattr(host, "ENGINE_ADAPTER", "real")
    monkeypatch.setattr(host, "_state", dict(host._state, playback_state="stopped"))
    monkeypatch.setattr(host, "_find_show", lambda _: {"duration_ms": 5000, "media_path": "movie.mp4"})
    monkeypatch.setattr(host, "_validate_playback_content", lambda _: None)
    monkeypatch.setattr(host, "_preferences", None)
    monkeypatch.setattr(host, "_real_adapter", MagicMock())
    player = MagicMock()
    monkeypatch.setattr(host, "_mpv", player)
    monkeypatch.setattr(host, "_mpv_proc", None)
    monkeypatch.setattr(host, "_mpv_observer", None)
    monkeypatch.setattr(host, "_ensure_mpv", lambda: player)
    loading = threading.Event()
    player.play_file.side_effect = lambda _: loading.set()
    observer = {"loaded": threading.Event(), "load_error": None,
                "stop": threading.Event(), "socket": MagicMock()}

    def create_observer(*_):
        host._mpv_observer = observer
        return observer

    monkeypatch.setattr(host, "_start_mpv_observer", create_observer)
    with ThreadPoolExecutor(max_workers=2) as pool:
        play = pool.submit(host.playback_play, "new", None)
        assert loading.wait(2)
        try:
            stop = pool.submit(host.playback_stop)
            assert stop.result(timeout=1)[1] is None
        finally:
            observer["loaded"].set()
        assert play.result(timeout=1)[1] == "PLAYBACK_SUPERSEDED"
    player.stop.assert_called_once()
    player.resume.assert_not_called()


def test_stop_reports_failure_when_engine_does_not_exit(monkeypatch):
    monkeypatch.setattr(host, '_state', dict(host._state, playback_state='playing', show_id='show'))
    player = MagicMock()
    monkeypatch.setattr(host, '_mpv', player)
    monkeypatch.setattr(host, '_mpv_proc', None)
    real = MagicMock()
    real.on_playback_stop.side_effect = RuntimeError('cannot stop')
    monkeypatch.setattr(host, '_real_adapter', real)
    data, error = host.playback_stop()
    assert data is None and error == 'ENGINE_UNAVAILABLE'
    assert host._state['playback_state'] == 'error'
    assert host._state['show_id'] is None
    player.stop.assert_called_once()


def test_stop_still_stops_media_after_revoking_a_failed_sender(monkeypatch):
    monkeypatch.setattr(host, '_state', dict(host._state, playback_state='playing', show_id='show'))
    player = MagicMock()
    monkeypatch.setattr(host, '_mpv', player)
    monkeypatch.setattr(host, '_mpv_proc', None)
    adapter = MagicMock()
    monkeypatch.setattr(host, '_real_adapter', adapter)
    monkeypatch.setattr(host, '_preferences', object())

    def fail_sender(**_):
        player.stop.assert_not_called()
        assert host._session_show is None
        raise OSError('cannot stop sender')

    monkeypatch.setattr(host, '_sync_lighting', fail_sender)
    data, error = host.playback_stop()

    assert data is None and error == 'ENGINE_UNAVAILABLE'
    assert host._state['playback_state'] == 'error'
    player.stop.assert_called_once()
    adapter.on_playback_stop.assert_called_once()

    monkeypatch.setattr(host, '_sync_lighting', lambda **_: None)
    assert host.playback_stop()[0]['playback_state'] == 'stopped'


def test_stop_media_failure_preserves_error_state_for_retry(monkeypatch):
    monkeypatch.setitem(host._state, 'playback_state', 'playing')
    monkeypatch.setitem(host._state, 'show_id', 'show')
    real = MagicMock()
    monkeypatch.setattr(host, '_real_adapter', real)
    mpv = MagicMock()
    mpv.stop.side_effect = host.MpvUnavailableError('rejected')
    monkeypatch.setattr(host, '_mpv', mpv)
    data, error = host.playback_stop()
    assert data is None and error == 'MPV_UNAVAILABLE'
    assert host._state['playback_state'] == 'error'
    assert host._state['show_id'] == 'show'


def test_seek_pauses_and_restarts_lighting_around_media_seek(monkeypatch):
    monkeypatch.setitem(host._state, 'playback_state', 'playing')
    calls = []
    mpv = MagicMock()
    mpv.pause.side_effect = lambda: calls.append('pause')
    mpv.seek.side_effect = lambda _: calls.append('seek')
    mpv.resume.side_effect = lambda: calls.append('resume')
    mpv._send.return_value = {'error': 'success', 'data': 1.234}
    monkeypatch.setattr(host, '_ensure_mpv', lambda: mpv)
    real = MagicMock()
    real.on_playback_seek_prepare.side_effect = lambda: calls.append('stop-engine')
    real.resume_aux.side_effect = lambda show: calls.append('start-engine') or True
    monkeypatch.setattr(host, '_real_adapter', real)
    data, error = host.playback_seek(1234)
    assert error is None and data['position_ms'] == 1234
    assert calls == ['pause', 'stop-engine', 'seek', 'start-engine', 'resume']


def test_scene_audio_failure_does_not_report_scene_applied(monkeypatch):
    monkeypatch.setitem(host._state, 'playback_state', 'stopped')
    monkeypatch.setattr(host, '_scenes', {'scene': {'entries': [], 'audio': {'volume': 0.17}}})
    client = MagicMock()
    client.set_volume.side_effect = host.MpvUnavailableError('rejected')
    monkeypatch.setattr(host, '_mpv', client)
    data, error = host.scene_apply('scene', None)
    assert data is None and error == 'MPV_UNAVAILABLE'
    assert host._state['scene_id'] != 'scene'


def test_invalid_external_audio_does_not_block_valid_video(video_file, tmp_path):
    show = {"media_path": str(video_file), "audio_path": str(tmp_path / "missing.flac")}

    assert host._validate_playback_content(show) is None
    assert show["audio_path"] is None
    assert "missing.flac" in show["audio_selection_error"]
    assert "not a local file" in show["audio_selection_error"]


def test_mpv_restores_embedded_track_when_external_selection_is_not_confirmed(monkeypatch):
    client = host.MpvClient("unused")
    commands = []

    def ipc(command):
        commands.append(command)
        if command == ["get_property", "current-tracks/audio/id"]:
            return {"error": "success", "data": 2}
        if command == ["get_property", "current-tracks/audio/external-filename"]:
            return {"error": "success", "data": "other.flac"}
        return {"error": "success"}

    monkeypatch.setattr(client, "_send", ipc)
    error = client.select_external_audio("intended.flac")
    assert "intended.flac" in error
    assert ["set_property", "aid", 2] in commands


def test_mpv_keeps_its_track_when_the_previous_audio_id_cannot_be_read(monkeypatch):
    client = host.MpvClient("test")
    commands = []

    def send(command):
        commands.append(command)
        return {"error": "injected read failure"}

    monkeypatch.setattr(client, "_send", send)
    assert "injected read failure" in client.select_external_audio("external.wav")
    assert commands == [["get_property", "current-tracks/audio/id"]]


def test_mpv_load_resets_a_previous_programs_disabled_audio_selection(monkeypatch):
    client = host.MpvClient("unused")
    selected = {"aid": "no"}

    def ipc(command):
        if command[:2] == ["set_property", "aid"]:
            selected["aid"] = command[2]
        if command[0] == "loadfile":
            selected["at_load"] = selected["aid"]
        return {"error": "success"}

    monkeypatch.setattr(client, "_send", ipc)
    client.play_file("next-program.mp4")

    assert selected["at_load"] == "auto"
