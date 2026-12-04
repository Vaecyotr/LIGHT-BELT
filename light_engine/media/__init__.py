"""Media I/O: video and audio file reading, frame sampling, audio windowing."""

from __future__ import annotations

import logging
from pathlib import Path
from typing import Optional, Tuple

import numpy as np

from light_engine.media.mpv_adapter import MpvIPCAdapter, MpvIPCError, MpvState
from light_engine.media.video_reader import VideoReader

logger = logging.getLogger(__name__)


def _soundfile():
    import soundfile as sf

    return sf

__all__ = [
    "AudioReader",
    "MpvIPCAdapter",
    "MpvIPCError",
    "MpvState",
    "VideoReader",
]


class AudioReader:
    """Read audio files and provide windowed sample access."""

    def __init__(self, path: str):
        if not Path(path).exists():
            raise FileNotFoundError(f"Audio file not found: {path}")
        self._path = path
        self._file = None
        self._block = np.empty(0, dtype=np.float32)
        self._block_start = 0
        self._sample_rate: int = 44100
        self._channels: int = 1
        self._duration: float = 0.0

    @property
    def sample_rate(self) -> int:
        return self._sample_rate

    @property
    def duration(self) -> float:
        return self._duration

    @property
    def channels(self) -> int:
        return self._channels

    def open(self) -> AudioReader:
        if self._file is not None:
            return self
        try:
            sf = _soundfile()
            self._file = sf.SoundFile(self._path)
        except Exception as e:
            raise RuntimeError(f"Cannot open audio: {self._path}") from e
        self._sample_rate = self._file.samplerate
        self._channels = self._file.channels
        self._duration = len(self._file) / self._sample_rate
        logger.info(
            "Audio opened: %s (%.1f Hz, %d ch, %.1f s)",
            self._path, self._sample_rate, self._channels, self._duration,
        )
        return self

    def get_window(
        self, center_time: float, window_size: float
    ) -> Optional[np.ndarray]:
        """Get audio samples centered at center_time with given window size.

        Args:
            center_time: Center time in seconds.
            window_size: Window size in seconds.

        Returns:
            1D numpy array of samples, or None if outside audio range.
        """
        half = window_size / 2
        start = int((center_time - half) * self._sample_rate)
        end = int((center_time + half) * self._sample_rate)
        return self._read_samples(max(0, start), end)

    def get_window_at(
        self, start_time: float, window_size: float
    ) -> Optional[np.ndarray]:
        """Get audio samples starting at start_time.

        Uses round() for start and a fixed integer window_sample count
        to guarantee consistent window length for every call except
        the final truncated window at end-of-file.
        """
        window_samples = round(window_size * self._sample_rate)
        start = max(0, round(start_time * self._sample_rate))
        return self._read_samples(start, start + window_samples)

    def _read_samples(self, start: int, end: int) -> Optional[np.ndarray]:
        if self._file is None:
            return None
        end = min(end, len(self._file))
        if start >= end:
            return None
        if start < self._block_start or end > self._block_start + len(self._block):
            self._file.seek(start)
            # Amortize compressed-file seeks across overlapping FFT windows.
            block = self._file.read(max(self._sample_rate, end - start), dtype="float32")
            self._block = block.mean(axis=1) if block.ndim == 2 else block
            self._block_start = start
        offset = start - self._block_start
        return self._block[offset:offset + end - start].copy()

    def close(self) -> None:
        if self._file is not None:
            self._file.close()
            self._file = None
        self._block = np.empty(0, dtype=np.float32)

    def __enter__(self):
        return self.open()

    def __exit__(self, *args):
        self.close()
