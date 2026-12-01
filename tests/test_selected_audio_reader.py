"""Regression tests for position-based decoding of a selected soundtrack."""

import subprocess
import sys

import numpy as np
import pytest

from light_engine.media import AudioReader


def test_selected_track_can_read_and_close_before_decoder_reaches_eof(tmp_path, monkeypatch):
    media = tmp_path / "track.mp4"
    media.touch()
    launch = subprocess.Popen
    children = []

    def substitute_decoder(cmd, **kwargs):
        position = float(cmd[cmd.index("-ss") + 1]) if "-ss" in cmd else 0
        # Supply position-specific PCM and stay alive like a decoder with
        # arbitrarily much of a valid media file still left to decode.
        proc = launch([
            sys.executable, "-u", "-c",
            "import struct, sys, time;"
            "sys.stdout.buffer.write(struct.pack('<f', float(sys.argv[1])) * 8192);"
            "time.sleep(3)",
            str(position),
        ], **kwargs)
        children.append(proc)
        return proc

    monkeypatch.setattr(subprocess, "Popen", substitute_decoder)
    reader = AudioReader(str(media), stream_index=1)
    try:
        reader.open()
        samples = reader.get_window_at(240.0, 0.04)
        assert samples is not None
        assert samples.size == 1764
        assert np.all(samples == 240.0)
        assert children[0].poll() is None
        overlapping = reader.get_window_at(240.02, 0.04)
        assert np.all(overlapping == 240.0)
        assert len(children) == 1

        previous = reader.get_window_at(12.0, 0.04)
        assert np.all(previous == 12.0)
        assert len(children) == 2
        assert children[0].poll() is not None
    finally:
        reader.close()
    assert all(proc.poll() is not None for proc in children)


def test_selected_track_reports_ffmpeg_failure(tmp_path, monkeypatch):
    media = tmp_path / "track.mp4"
    media.touch()
    launch = subprocess.Popen

    def failed_decoder(cmd, **kwargs):
        return launch([
            sys.executable, "-u", "-c",
            "import sys; print('invalid audio', file=sys.stderr); sys.exit(7)",
        ], **kwargs)

    monkeypatch.setattr(subprocess, "Popen", failed_decoder)
    with AudioReader(str(media), stream_index=1) as reader:
        with pytest.raises(RuntimeError, match="invalid audio"):
            reader.get_window_at(0, 0.05)
