"""Decode a selected file soundtrack close to the renderer's media position."""

from collections import deque
from queue import Empty, Full, Queue
import subprocess
from threading import Event, Thread

import numpy as np


_PCM_FORMAT = np.dtype("<f4")
_CHUNK_BYTES = 8192
# Local file playback needs a responding decoder. This bounds a stalled pipe,
# independently of how much of the soundtrack remains.
_DECODER_TIMEOUT = 3.0


class FFmpegPCM:
    """One bounded decode pipe, owned by the current renderer."""

    def __init__(self, path: str, stream_index: int, sample_rate: int):
        self._path = path
        self._stream_index = stream_index
        self._rate = sample_rate
        self._proc = None
        self._first_sample = 0
        self._buffer = b""
        self._end_sample = None

    @property
    def duration(self) -> float:
        return float("inf") if self._end_sample is None else self._end_sample / self._rate

    def _start(self, sample: int) -> None:
        self._stop_decoder()
        command = [
            "ffmpeg", "-nostdin", "-loglevel", "error", "-xerror",
            "-ss", f"{sample / self._rate:.9f}", "-i", self._path,
            "-map", f"0:{self._stream_index}", "-vn", "-sn", "-dn", "-ac", "1",
            "-af", f"aresample={self._rate}:async=1:min_hard_comp=0.02:first_pts=0",
            "-f", "f32le", "pipe:1",
        ]
        try:
            proc = subprocess.Popen(command, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
        except OSError as exc:
            raise RuntimeError(f"Cannot run FFmpeg for {self._path}: {exc}") from exc

        self._first_sample = sample
        self._buffer = b""
        self._end_sample = None
        self._stop = Event()
        self._chunks: Queue[bytes | None] = Queue(maxsize=3)
        self._errors: deque[bytes] = deque(maxlen=8)
        self._proc = proc
        self._stdout_reader = Thread(target=self._read_stdout, name="ffmpeg-pcm", daemon=True)
        self._stderr_reader = Thread(target=self._read_stderr, name="ffmpeg-errors", daemon=True)
        self._stderr_reader.start()
        self._stdout_reader.start()

    def _read_stdout(self) -> None:
        proc = self._proc
        while not self._stop.is_set():
            chunk = proc.stdout.read(_CHUNK_BYTES)
            while not self._stop.is_set():
                try:
                    self._chunks.put(chunk or None, timeout=0.05)
                    break
                except Full:
                    continue
            if not chunk:
                return

    def _read_stderr(self) -> None:
        for line in self._proc.stderr:
            self._errors.append(line)

    def _stop_decoder(self) -> None:
        proc = self._proc
        if proc is None:
            return
        self._stop.set()
        if proc.poll() is None:
            proc.terminate()
            try:
                proc.wait(timeout=1)
            except subprocess.TimeoutExpired:
                proc.kill()
                proc.wait(timeout=1)
        self._stdout_reader.join()
        self._stderr_reader.join()
        proc.stdout.close()
        proc.stderr.close()
        self._proc = None

    def _next_chunk(self) -> bool:
        try:
            chunk = self._chunks.get(timeout=_DECODER_TIMEOUT)
            if chunk is None:
                code = self._proc.wait(timeout=_DECODER_TIMEOUT)
                self._stop_decoder()
                if code or len(self._buffer) % _PCM_FORMAT.itemsize:
                    details = b"".join(self._errors).decode(errors="replace").strip()
                    raise RuntimeError(f"FFmpeg could not decode stream {self._stream_index} of {self._path}: {details or code}")
                self._end_sample = self._buffer_end
                return False
        except (Empty, subprocess.TimeoutExpired) as exc:
            self._stop_decoder()
            raise RuntimeError(f"FFmpeg stopped providing audio for {self._path}") from exc

        self._buffer += chunk
        return True

    @property
    def _buffer_end(self) -> int:
        return self._first_sample + len(self._buffer) // _PCM_FORMAT.itemsize

    def _discard_before(self, sample: int) -> None:
        discard = min(sample, self._buffer_end) - self._first_sample
        self._buffer = self._buffer[discard * _PCM_FORMAT.itemsize:]
        self._first_sample += discard

    def read(self, start: int, end: int) -> np.ndarray | None:
        if start >= end:
            return None
        if self._end_sample is not None and start >= self._end_sample:
            return None
        # A long clock jump benefits from seeking, while overlapping windows
        # and ordinary frame-to-frame reads share the same running decoder.
        if (start < self._first_sample or start > self._buffer_end + self._rate
                or (self._proc is None and self._end_sample is None)):
            self._start(start)

        while end > self._buffer_end and self._proc is not None:
            if not self._next_chunk():
                break
            self._discard_before(start)
        self._discard_before(start)
        length = min(end, self._buffer_end) - self._first_sample
        if length <= 0:
            return None
        return np.frombuffer(self._buffer, dtype=_PCM_FORMAT, count=length).copy()

    def close(self) -> None:
        self._stop_decoder()
        self._first_sample = 0
        self._buffer = b""
        self._end_sample = None
