"""One managed video owner, outside the render and output threads."""

from dataclasses import dataclass
from threading import RLock
import time

from light_engine.analysis.video import VideoAnalyzer
from light_engine.media import VideoReader
from light_engine.media.latest_work import LatestWorker
from light_engine.models import VideoFeatures


@dataclass(frozen=True)
class VideoSample:
    # The request position is the time the picture was selected for. It can be
    # later than the picture PTS, notably when VFR holds one picture a long time.
    position: float
    features: VideoFeatures | None
    ended: bool
    sampled_at: float
    frame_pts: float | None = None


class VideoWorker:
    def __init__(self, config):
        self._config = config
        self._lock = RLock()
        self._wanted = None
        self._closed = False
        self._loaded = None
        self._reader = None
        self._analyzer = None
        self._work = LatestWorker("managed-video", finalize=self._release_reader)

    def submit_frame(self, path, identity, position, *, stream_index=None):
        with self._lock:
            if self._closed:
                return None
            request = path, identity, stream_index
            self._wanted = request
            return self._work.submit(self._read, request, position)

    def retire(self, identity):
        with self._lock:
            if self._wanted is not None and self._wanted[1] == identity:
                request, self._wanted = self._wanted, None
                self._work.submit(self._release_if_loaded, request)

    def _release_if_loaded(self, request):
        if self._loaded == request:
            self._release_reader()

    def _release_reader(self):
        reader, self._reader = self._reader, None
        self._loaded = self._analyzer = None
        if reader is not None:
            reader.close()

    def _require_current(self, request):
        with self._lock:
            if self._wanted != request:
                raise RuntimeError("video observation superseded")

    def _read(self, request, position):
        self._require_current(request)
        if self._loaded != request:
            self._release_reader()
            path, _, stream_index = request
            reader = VideoReader(path, stream_index=stream_index)
            try:
                reader.open()
                self._require_current(request)
                analyzer = VideoAnalyzer(self._config)
            except Exception:
                reader.close()
                raise
            self._loaded, self._reader, self._analyzer = request, reader, analyzer

        reader = self._reader
        image = reader.read_frame(position, continuous=True) if position < reader.duration else None
        ended = position >= reader.duration
        features = None
        if image is not None:
            features = self._analyzer.analyze(image, reader.frame_position)
        elif not ended:
            raise RuntimeError(f"Video frame decoding failed at {position:.3f}s")
        self._require_current(request)
        return VideoSample(position, features, ended, time.monotonic(),
                           reader.frame_pts if features is not None else None)

    def close(self):
        with self._lock:
            self._closed = True
            self._wanted = None
        return self._work.close()
