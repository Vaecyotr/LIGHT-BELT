"""Unit tests for host_services/real_engine_adapter.py.

All subprocess and socket calls are monkeypatched.  No real processes start.
"""

import threading
import subprocess
from unittest.mock import MagicMock, patch, call

import pytest

from host_services.real_engine_adapter import RealEngineAdapter


_PROFILE = "/fake/profile.yaml"
_SOCKET = "/fake/mpv.sock"


@pytest.fixture
def adapter(monkeypatch):
    monkeypatch.setattr("host_services.real_engine_adapter._await_engine_ready", lambda *_args, **_kwargs: True)
    return RealEngineAdapter(
        profile_path=_PROFILE,
        mpv_socket_path=_SOCKET,
        python_executable="python",
        strip_ids=frozenset({"strip_11", "strip_12", "strip_21", "strip_22"}),
    )


_SHOW_WITH_YAML = {
    "show_id": "test-show",
    "name": "Test",
    "duration_ms": 60000,
    "media_path": "/fake/show.mp4",
    "show_yaml": "/fake/show.yaml",
}

_SHOW_WITH_AUDIO = {
    "show_id": "test-show-audio",
    "name": "Audio Show",
    "duration_ms": 60000,
    "media_path": "/fake/track.mp3",
    "show_yaml": "/fake/show.yaml",
}

_SHOW_NO_YAML = {
    "show_id": "test-show-no-yaml",
    "name": "No YAML",
    "duration_ms": 30000,
    "media_path": "/fake/audio.mp3",
    "show_yaml": None,
}


def _make_mock_proc():
    m = MagicMock()
    m.poll.return_value = None
    m.stderr = iter([])
    return m


# ── on_playback_start ─────────────────────────────────────────────────────────

def test_playback_start_launches_subprocess(adapter):
    with patch("host_services.real_engine_adapter.subprocess.Popen",
               return_value=_make_mock_proc()) as mock_popen:
        adapter.on_playback_start(_SHOW_WITH_YAML, None)

    cmd = mock_popen.call_args[0][0]
    assert "-m" in cmd
    assert "light_engine" in cmd
    assert "--show" in cmd
    assert "/fake/show.yaml" in cmd
    assert "--clock" in cmd
    assert "mpv" in cmd
    assert "--ready-stdout" in cmd
    assert mock_popen.call_args.kwargs["stdout"] == subprocess.PIPE


def test_playback_start_with_audio_file_adds_audio_flag(adapter):
    """mp3 media → --audio flag must be present in the command."""
    with patch("host_services.real_engine_adapter.subprocess.Popen",
               return_value=_make_mock_proc()) as mock_popen:
        adapter.on_playback_start(_SHOW_WITH_AUDIO, None)

    cmd = mock_popen.call_args[0][0]
    assert "--audio" in cmd
    assert "/fake/track.mp3" in cmd


def test_playback_start_no_yaml_skips_subprocess(adapter):
    with patch("host_services.real_engine_adapter.subprocess.Popen") as mock_popen:
        adapter.on_playback_start(_SHOW_NO_YAML, None)
    mock_popen.assert_not_called()


def test_video_without_a_selected_audio_stream_keeps_the_profile_source(adapter):
    with patch("host_services.real_engine_adapter.subprocess.Popen",
               return_value=_make_mock_proc()) as mock_popen:
        adapter.on_playback_start(_SHOW_WITH_YAML, None)

    cmd = mock_popen.call_args[0][0]
    assert "--audio" not in cmd


@pytest.mark.parametrize("path,index", [("/fake/show.mp4", 2), ("/fake/score.wav", 0)])
def test_selected_audio_input_is_kept_when_restarting_the_renderer(adapter, path, index):
    show = {**_SHOW_WITH_YAML, "_video_audio_input": (path, index)}
    with patch("host_services.real_engine_adapter.subprocess.Popen",
               side_effect=[_make_mock_proc(), _make_mock_proc()]) as popen:
        adapter.on_playback_start(show, None)
        adapter.on_playback_seek_prepare()
        assert adapter.on_playback_resume_yaml()

    for call in popen.call_args_list:
        cmd = call.args[0]
        assert cmd[cmd.index("--video") + 1] == show["media_path"]
        assert cmd[cmd.index("--audio") + 1] == path
        assert cmd[cmd.index("--audio-stream-index") + 1] == str(index)


def test_playback_start_wav_case_insensitive(adapter):
    """WAV (uppercase) is an audio suffix — --audio must be added."""
    show = {**_SHOW_WITH_YAML, "media_path": "/fake/track.WAV"}
    with patch("host_services.real_engine_adapter.subprocess.Popen",
               return_value=_make_mock_proc()) as mock_popen:
        adapter.on_playback_start(show, None)

    cmd = mock_popen.call_args[0][0]
    assert "--audio" in cmd
    assert "/fake/track.WAV" in cmd


# ── on_playback_stop ──────────────────────────────────────────────────────────

def test_playback_stop_terminates_process(adapter):
    mock_proc = MagicMock()
    mock_proc.poll.return_value = None
    adapter._playback_proc = mock_proc

    with patch("host_services.starry_sky.ensure_off"):
        adapter.on_playback_stop()

    mock_proc.terminate.assert_called_once()


def test_playback_stop_calls_ensure_off(adapter):
    with patch("host_services.real_engine_adapter.subprocess.Popen", return_value=MagicMock()):
        adapter.on_playback_start(_SHOW_WITH_YAML, None)

    with patch("host_services.starry_sky.ensure_off") as mock_off:
        adapter.on_playback_stop()

    mock_off.assert_called_once()


# ── on_manual_command ─────────────────────────────────────────────────────────

def test_manual_command_launches_subprocess(adapter):
    states = [{"target_id": "strip_11", "effect_type": "static", "color": [1.0, 0.0, 0.0]}]
    with patch("host_services.real_engine_adapter.subprocess.Popen") as mock_popen:
        mock_popen.return_value = MagicMock()
        adapter.on_manual_command(states)

    cmd = mock_popen.call_args[0][0]
    assert "--clock" in cmd
    assert "internal" in cmd


def test_manual_command_replaces_previous_manual(adapter):
    states = [{"target_id": "strip_11", "effect_type": "static", "color": [1.0, 1.0, 1.0]}]
    mock_proc1 = MagicMock()
    mock_proc1.poll.return_value = None
    adapter._manual_proc = mock_proc1

    with patch("host_services.real_engine_adapter.subprocess.Popen", return_value=MagicMock()):
        adapter.on_manual_command(states)

    mock_proc1.terminate.assert_called_once()


def test_manual_command_skips_all_target(adapter):
    states = [{"target_id": "all", "effect_type": "static", "color": [1.0, 1.0, 1.0]}]
    with patch("host_services.real_engine_adapter.subprocess.Popen") as mock_popen:
        adapter.on_manual_command(states)
    # No cues generated for "all"; subprocess should not launch.
    mock_popen.assert_not_called()


# ── shutdown ──────────────────────────────────────────────────────────────────

def test_shutdown_stops_both_procs(adapter):
    p1 = MagicMock()
    p1.poll.return_value = None
    p2 = MagicMock()
    p2.poll.return_value = None
    adapter._playback_proc = p1
    adapter._manual_proc = p2

    with patch("host_services.starry_sky.ensure_off"):
        adapter.shutdown()

    p1.terminate.assert_called_once()
    p2.terminate.assert_called_once()


def test_shutdown_calls_ensure_off(adapter):
    with patch("host_services.starry_sky.ensure_off") as mock_off:
        adapter.shutdown()
    mock_off.assert_called_once()


# ── Problem 4: stderr=PIPE on subprocesses ───────────────────────────────────

def test_playback_popen_uses_stderr_pipe(adapter):
    """on_playback_start must open the subprocess with stderr=PIPE (not DEVNULL)."""
    mock_proc = MagicMock()
    mock_proc.poll.return_value = None
    mock_proc.stderr = iter([])
    with patch("host_services.real_engine_adapter.subprocess.Popen",
               return_value=mock_proc) as mock_popen:
        adapter.on_playback_start(_SHOW_WITH_YAML, None)

    _, kwargs = mock_popen.call_args
    assert kwargs.get("stderr") == -1, "stderr must be subprocess.PIPE (-1)"


def test_manual_popen_uses_stderr_pipe(adapter):
    """on_manual_command must open the subprocess with stderr=PIPE (not DEVNULL)."""
    mock_proc = MagicMock()
    mock_proc.poll.return_value = None
    mock_proc.stderr = iter([])
    states = [{"target_id": "strip_11", "effect_type": "static", "color": [1.0, 0.0, 0.0]}]
    with patch("host_services.real_engine_adapter.subprocess.Popen",
               return_value=mock_proc) as mock_popen:
        adapter.on_manual_command(states)

    _, kwargs = mock_popen.call_args
    assert kwargs.get("stderr") == -1, "stderr must be subprocess.PIPE (-1)"


# ── Problem 5: _build_manual_show target filtering ───────────────────────────

def test_build_manual_show_filters_unknown_target():
    """With non-empty strip_ids, targets not in the set are silently skipped."""
    a = RealEngineAdapter(
        profile_path=_PROFILE,
        mpv_socket_path=_SOCKET,
        strip_ids=frozenset({"strip_11"}),
    )
    result = a._build_manual_show([
        {"target_id": "strip_99", "effect_type": "static", "color": [1.0, 1.0, 1.0]},
    ])
    assert result is None, "No known targets → no cues → should return None"


def test_build_manual_show_no_strip_ids_passes_all():
    """With empty strip_ids (degraded mode) every target is included unchanged."""
    a = RealEngineAdapter(
        profile_path=_PROFILE,
        mpv_socket_path=_SOCKET,
        strip_ids=None,
    )
    import yaml, os
    result = a._build_manual_show([
        {"target_id": "anything", "effect_type": "static", "color": [1.0, 1.0, 1.0]},
    ])
    assert result is not None
    with open(result) as f:
        doc = yaml.safe_load(f)
    cue_targets = [c["target"]["id"] for c in doc["show"]["cues"]]
    assert "anything" in cue_targets
    os.unlink(result)


def test_build_manual_show_preserves_common_controls_and_effect_params(adapter):
    """Common speed and params.speed remain distinct in generated Show v2 YAML."""
    import yaml

    result = adapter._build_manual_show([
        {
            "target_id": "strip_11",
            "effect_type": "color_wipe",
            "color": [1.0, 0.5, 0.0],
            "speed": 0.5,
            "intensity": 0.75,
            "effect_params": {"speed": 25.0},
        },
    ])
    assert result is not None
    try:
        with open(result, encoding="utf-8") as stream:
            document = yaml.safe_load(stream)
        effect = document["show"]["cues"][0]["effect"]
        assert effect == {
            "mode": "fixed",
            "id": "color_wipe",
            "speed": 0.5,
            "intensity": 0.75,
            "params": {"speed": 25.0},
        }
    finally:
        adapter.stop_manual()


# ── on_playback_resume_yaml ───────────────────────────────────────────────────

def test_playback_resume_yaml_restarts_subprocess(adapter):
    """After playback → manual override, resume_yaml must spawn a new playback engine."""
    with patch("host_services.real_engine_adapter.subprocess.Popen",
               return_value=_make_mock_proc()):
        adapter.on_playback_start(_SHOW_WITH_YAML, None)

    states = [{"target_id": "strip_11", "effect_type": "static", "color": [1.0, 0.0, 0.0]}]
    with patch("host_services.real_engine_adapter.subprocess.Popen",
               return_value=_make_mock_proc()):
        adapter.on_manual_command(states)

    with patch("host_services.real_engine_adapter.subprocess.Popen",
               return_value=_make_mock_proc()) as mock_popen:
        result = adapter.on_playback_resume_yaml()

    assert result is True
    cmd = mock_popen.call_args[0][0]
    assert "--clock" in cmd
    assert "mpv" in cmd
    assert "--show" in cmd
    assert "/fake/show.yaml" in cmd


def test_playback_resume_yaml_kills_manual_engine(adapter):
    """resume_yaml must terminate the manual engine subprocess."""
    with patch("host_services.real_engine_adapter.subprocess.Popen",
               return_value=_make_mock_proc()):
        adapter.on_playback_start(_SHOW_WITH_YAML, None)

    mock_manual = MagicMock()
    mock_manual.poll.return_value = None
    adapter._manual_proc = mock_manual

    with patch("host_services.real_engine_adapter.subprocess.Popen",
               return_value=_make_mock_proc()):
        adapter.on_playback_resume_yaml()

    mock_manual.terminate.assert_called_once()


def test_playback_resume_yaml_without_active_show_returns_false(adapter):
    """Calling resume_yaml before any playback has started must return False."""
    result = adapter.on_playback_resume_yaml()
    assert result is False


def test_playback_stop_clears_active_show(adapter):
    """on_playback_stop must set _active_show to None."""
    with patch("host_services.real_engine_adapter.subprocess.Popen",
               return_value=_make_mock_proc()):
        adapter.on_playback_start(_SHOW_WITH_YAML, None)
    assert adapter._active_show is not None

    with patch("host_services.starry_sky.ensure_off"):
        adapter.on_playback_stop()

    assert adapter._active_show is None


def test_playback_start_caches_active_show(adapter):
    """on_playback_start must cache the show dict in _active_show."""
    with patch("host_services.real_engine_adapter.subprocess.Popen",
               return_value=_make_mock_proc()):
        adapter.on_playback_start(_SHOW_WITH_YAML, None)

    assert adapter._active_show == _SHOW_WITH_YAML

def test_replaced_media_path_is_not_used_for_an_active_playback_rebuild(adapter, tmp_path):
    audio = tmp_path / "soundtrack.wav"
    audio.write_bytes(b"first contents")
    stamp = audio.stat()
    show = {**_SHOW_WITH_YAML, "_video_audio_input": (str(audio), 0),
            "_media_identity": {str(audio): (stamp.st_dev, stamp.st_ino, stamp.st_size, stamp.st_mtime_ns)}}

    with patch("host_services.real_engine_adapter.subprocess.Popen", return_value=_make_mock_proc()) as popen:
        adapter.on_playback_start(show, None)
        adapter.on_playback_seek_prepare()
        replacement = tmp_path / "replacement.wav"
        replacement.write_bytes(b"different contents")
        replacement.replace(audio)
        with pytest.raises(RuntimeError, match="media changed"):
            adapter.on_playback_resume_yaml()
        popen.assert_called_once()
