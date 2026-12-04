"""Video analysis frames in display orientation, with FFmpeg timestamps and SDR RGB."""

from __future__ import annotations

from math import floor, inf
from pathlib import Path

import numpy as np


VIDEO_DECODE_THREADS = 4


class VideoReader:
    """Own one demuxer, one video stream and at most one frame of lookahead."""

    def __init__(self, path: str, *, stream_index: int | None = None):
        if not Path(path).is_file():
            raise FileNotFoundError(f"Video file not found: {path}")
        self._path = path
        self._stream_index = stream_index
        self._container = None
        self._stream = None
        self._decoder = None
        self._conversion = None
        self._conversion_format = None
        self._current = self._next = None
        self._image = None
        self._origin = 0.0
        self._duration = inf
        self._decoded_end = inf
        self._decoder_eof = False
        self._resolution = (0, 0)
        self.frame_pts: float | None = None
        self.frame_position: float | None = None

    def open(self) -> VideoReader:
        if self._container is not None:
            return self
        import av

        try:
            self._container = av.open(self._path)
        except av.FFmpegError as exc:
            raise RuntimeError(f"Cannot open video: {self._path}: {exc}") from exc
        try:
            self._stream = next(
                (stream for stream in self._container.streams.video
                 if self._stream_index is None or stream.index == self._stream_index),
                None,
            )
            if self._stream is None:
                raise RuntimeError(f"Video stream {self._stream_index} is unavailable: {self._path}")
            # The player has its own decoder. Bound the independently owned
            # analysis decoder's threads even on hosts with many CPU cores.
            self._stream.codec_context.thread_count = VIDEO_DECODE_THREADS
            self._stream.codec_context.thread_type = "AUTO"
            start = self._stream.start_time
            base = self._stream.time_base
            stream_start = float(start * base) if start is not None else 0.0
            origin = self._container.start_time
            self._origin = origin / av.time_base if origin is not None else stream_start
            self._duration = self._decoded_end = inf
            if self._stream.duration is not None:
                self._duration = stream_start + float(self._stream.duration * base) - self._origin
            elif self._container.duration is not None:
                self._duration = self._container.duration / av.time_base
            self._resolution = self._stream.width, self._stream.height
            self._decoder = self._container.decode(self._stream)
        except Exception:
            self.close()
            raise
        return self

    @property
    def fps(self) -> float:
        return float(self._stream.average_rate or 0) if self._stream is not None else 0.0

    @property
    def total_frames(self) -> int:
        """Container metadata. Zero means the frame count is unknown."""
        return self._stream.frames if self._stream is not None else 0

    @property
    def decoder_threads(self) -> int:
        return self._stream.codec_context.thread_count if self._stream is not None else 0

    @property
    def duration(self) -> float:
        return min(self._duration, self._decoded_end)

    @property
    def resolution(self) -> tuple[int, int]:
        return self._resolution

    @staticmethod
    def _pts(frame) -> float:
        return float(frame.pts * frame.time_base)

    def _decode_next(self):
        if not self._decoder_eof:
            for frame in self._decoder:
                if frame.pts is not None:
                    return frame
            self._decoder_eof = True
            if self._current is not None:
                duration = float((self._current.duration or 0) * self._current.time_base)
                self._decoded_end = self._pts(self._current) - self._origin + (
                    duration or 1 / (self.fps or 30)
                )
        return None

    def _display_image(self, frame) -> np.ndarray:
        import av

        format_key = (frame.width, frame.height, frame.format.name,
                      frame.colorspace, frame.color_range)
        if self._conversion_format != format_key:
            # FFmpeg's scale filter handles matrix selection for both limited
            # and full range, including legacy yuvj formats.
            graph = av.filter.Graph()
            source = graph.add_buffer(template=frame)
            scale = graph.add("scale", "out_range=pc:threads=2")
            pixel_format = graph.add("format", "pix_fmts=bgr24")
            sink = graph.add("buffersink")
            source.link_to(scale)
            scale.link_to(pixel_format)
            pixel_format.link_to(sink)
            graph.configure()
            self._conversion, self._conversion_format = graph, format_key
        self._conversion.push(frame)
        rgb = self._conversion.pull().to_ndarray()
        aspect = self._stream.sample_aspect_ratio
        if aspect and aspect != 1:
            import cv2

            if aspect > 1:
                size = frame.width, max(1, round(frame.height / aspect))
            else:
                size = max(1, round(frame.width * aspect)), frame.height
            rgb = cv2.resize(rgb, size, interpolation=cv2.INTER_AREA)
        turns = (frame.rotation // 90) % 4 if frame.rotation % 90 == 0 else 0
        return np.ascontiguousarray(np.rot90(rgb, turns)) if turns else rgb

    def _select(self, frame) -> np.ndarray:
        self.frame_pts = self._pts(frame)
        self.frame_position = self.frame_pts - self._origin
        if self._image is None:
            self._image = self._display_image(frame)
            self._resolution = self._image.shape[1], self._image.shape[0]
        return self._image

    def read_frame(self, timestamp: float | None = None, *, continuous: bool = False) -> np.ndarray | None:
        """Read the next frame or the picture displayed at the given media position.

        frame_pts is in the container time domain. frame_position subtracts the
        container's start time, like mpv's default rebased playback-time.
        """
        self.frame_pts = self.frame_position = None
        if self._container is None:
            return None
        if timestamp is None:
            self._current, self._next = self._next or self._decode_next(), None
            self._image = None
            return self._select(self._current) if self._current is not None else None
        if timestamp >= self.duration:
            return None
        target = max(0.0, timestamp) + self._origin
        # The continuous caller fences seeks independently. A slow sample
        # should resume the decoder instead of taking the same keyframe again.
        forward_window = inf if continuous else 12 / (self.fps or 30)
        if self._current is None or not -1e-8 <= target - self._pts(self._current) <= forward_window:
            if not self.seek(timestamp):
                return None
            self._current = self._decode_next()
        if self._current is None or self._pts(self._current) > target + 1e-8:
            return None
        while self._pts(self._current) < target - 1e-8:
            if self._next is None:
                self._next = self._decode_next()
            if self._next is None or self._pts(self._next) > target + 1e-8:
                break
            self._current, self._next = self._next, None
            self._image = None
        if timestamp >= self.duration:
            return None
        return self._select(self._current)

    def seek(self, timestamp: float) -> bool:
        if self._container is None:
            return False
        base = self._stream.time_base
        ticks = floor((max(0.0, timestamp) + self._origin) / base + 1e-7)
        self._container.seek(ticks, stream=self._stream, backward=True)
        self._current = self._next = self._image = None
        self.frame_pts = self.frame_position = None
        self._decoder_eof = False
        self._decoder = self._container.decode(self._stream)
        return True

    def close(self) -> None:
        container, self._container = self._container, None
        self._stream = self._decoder = None
        self._conversion = self._conversion_format = None
        self._current = self._next = self._image = None
        self.frame_pts = self.frame_position = None
        self._decoder_eof = False
        if container is not None:
            container.close()

    def __enter__(self):
        return self.open()

    def __exit__(self, *args):
        self.close()
