"""Decode the same encoded samples through the real reader and FFmpeg CLI."""

import shutil
import subprocess

import numpy as np
import pytest

from light_engine.media import VideoReader


ffmpeg = pytest.mark.skipif(shutil.which("ffmpeg") is None, reason="FFmpeg fixture encoder required")


def run_ffmpeg(*args, data=None):
    return subprocess.run(
        ["ffmpeg", "-nostdin", "-v", "error", "-y", *map(str, args)],
        input=data, stdout=subprocess.PIPE, stderr=subprocess.PIPE, check=True,
    ).stdout


@ffmpeg
@pytest.mark.parametrize("space", ["bt709", "smpte170m"])
@pytest.mark.parametrize("range_name", ["tv", "pc"])
@pytest.mark.parametrize("bits", [8, 10])
def test_encoded_color_matrix_and_range(tmp_path, space, range_name, bits):
    path = tmp_path / "colors.mp4"
    colors = [[255, 0, 0], [0, 255, 0], [0, 0, 255], [0, 0, 0],
              [255, 255, 255], [128, 128, 128], [40, 40, 40], [230, 180, 130],
              [250, 120, 0], [0, 255, 255], [255, 0, 255]]
    rgb = np.repeat(np.array(colors, dtype=np.uint8)[:, None, None, :], 32 * 32, axis=1)
    pix_fmt = "yuv420p10le" if bits == 10 else "yuv420p"
    run_ffmpeg(
        "-f", "rawvideo", "-pixel_format", "rgb24", "-video_size", "32x32", "-framerate", 10,
        "-i", "-", "-vf", f"scale=out_color_matrix={space}:out_range={range_name}",
        "-pix_fmt", pix_fmt, "-c:v", "libx264", "-qp", 0, "-colorspace", space,
        "-color_range", range_name, path, data=rgb.tobytes(),
    )
    reference = run_ffmpeg(
        "-i", path, "-vf", f"scale=in_color_matrix={space}:in_range={range_name}:out_range=pc",
        "-f", "rawvideo", "-pix_fmt", "bgr24", "-",
    )
    reference = np.frombuffer(reference, dtype=np.uint8).reshape(-1, 32, 32, 3)
    with VideoReader(str(path)) as reader:
        found = np.stack([reader.read_frame() for _ in colors])
    assert np.abs(found.astype(int) - reference).max() <= 2


@ffmpeg
def test_stream_selection_and_media_position_are_explicit(tmp_path):
    path = tmp_path / "selected.mp4"
    run_ffmpeg(
        "-f", "lavfi", "-i", "color=red:s=64x32:r=5:d=2",
        "-f", "lavfi", "-i", "color=blue:s=64x32:r=5:d=2",
        "-map", "0:v", "-map", "1:v", "-c:v", "libx264",
        "-disposition:v:0", "0", "-disposition:v:1", "default", "-output_ts_offset", "4", path,
    )
    for stream, channel in [(0, 2), (1, 0)]:
        with VideoReader(str(path), stream_index=stream) as reader:
            frame = reader.read_frame(0.31)
            assert frame[0, 0, channel] >= 250
            assert reader.frame_pts == pytest.approx(4.2)
            assert reader.frame_position == pytest.approx(0.2)
            assert reader.read_frame(1.99) is not None
            assert reader.read_frame(2.0) is None
