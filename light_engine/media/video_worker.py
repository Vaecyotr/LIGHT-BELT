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
    position: float
    features: VideoFeatures | None
    ended: bool
    sampled_at: float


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

    def submit_frame(self, path, identity, position):
        with self._lock:
            if self._closed:
                return None
            request = path, identity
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
            path, _ = request
            reader = VideoReader(path)
            try:
                reader.open()
                self._require_current(request)
                if reader.total_frames <= 0:
                    raise RuntimeError(f"Video contains no decodable frames: {path}")
                analyzer = VideoAnalyzer(self._config)
            except Exception:
                reader.close()
                raise
            self._loaded, self._reader, self._analyzer = request, reader, analyzer

        ended = position >= self._reader.duration
        features = None
        if not ended:
            image = self._reader.read_frame(position, continuous=True)
            if image is None:
                raise RuntimeError(f"Video frame decoding failed at {position:.3f}s")
            features = self._analyzer.analyze(image, position)
        self._require_current(request)
        return VideoSample(position, features, ended, time.monotonic())

    def close(self):
        with self._lock:
            self._closed = True
            self._wanted = None
        return self._work.close()
