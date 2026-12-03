"""File and live audio owners publish observations without blocking the renderer."""

from dataclasses import replace
from threading import Lock
import time

from light_engine.analysis.managed_audio_input import ManagedAudioInput, project_audio_transition
from light_engine.media.latest_work import LatestWorker


class _AudioOwner:
    def __init__(self, name, config, factory):
        self._source = None
        self._config = config
        self._factory = factory
        self.work = LatestWorker(name, finalize=self._close)

    def read(self, selection, position):
        if self._source is None:
            self._source = self._factory(self._config)
        self._source.configure(*selection)
        return (*self._source.poll(position), self._source.status())

    def retire(self):
        if self._source is not None:
            self._source.configure("none", {"kind": "none"})

    def _close(self):
        if self._source is not None and self._source.close() is False:
            raise TimeoutError("PulseAudio capture is still active")


class AudioProvider:
    """Latest analysis for the selected source; obsolete work cannot publish."""

    def __init__(self, config, *, factory=None):
        if factory is None:
            factory = lambda config: ManagedAudioInput(config, render_fade=False)
        self._owners = {name: _AudioOwner(f"managed-audio-{name}", config, factory) for name in ("file", "live")}
        self._stale_ms = config.get("system.audio.source.stale_after_ms", 250)
        self._lock = Lock()
        self._selection = "none", {"kind": "none"}
        self._owner = None
        self._closed = False
        self._revision = 0
        self._epoch = 0
        self._backend_epoch = None
        self._latest = None
        self._file_position_valid = False
        self._last_sample = None
        self._transients = None
        self._fade = False
        self._fade_start = None
        self._status = self._waiting("unavailable")

    def _waiting(self, quality, reason=None):
        mode, target = self._selection
        return {"mode": mode, "target": {k: v for k, v in target.items() if k != "pa_cookie"},
                "source_epoch": self._epoch, "source_kind": target["kind"], "quality": quality,
                "phase": {"warming": "preparing", "fault": "fault", "stale": "fault"}.get(quality, "waiting"),
                "effective": None, "reason": reason, "silent": None,
                "sample_seq": None, "event_id": None, "capabilities": []}

    def _clear(self):
        self._latest = self._last_sample = self._transients = None

    def configure(self, mode, target):
        kind = target.get("kind", "none")
        with self._lock:
            if self._closed or self._selection == (mode, target):
                return
            previous = self._owner
            self._owner = None if kind == "none" else self._owners["file" if kind == "file" else "live"]
            self._selection = mode, dict(target, kind=kind)
            self._fade = self._status["effective"] is not None or self._fade
            self._fade_start = self._backend_epoch = None
            self._revision += 1
            self._epoch += 1
            self._file_position_valid = False
            self._clear()
            self._status = self._waiting("warming" if self._owner is not None else "unavailable")
            if previous is not None and previous is not self._owner:
                previous.work.submit(previous.retire)

    def _observe(self, owner, revision, selection, position):
        try:
            features, music, status = owner.read(selection, position)
            status = dict(status)
        except Exception as exc:
            features = music = None
            status = {"quality": "fault", "phase": "fault", "effective": None, "reason": str(exc)}
        now = time.monotonic()
        with self._lock:
            if revision != self._revision or self._closed:
                return
            backend_epoch = status.get("source_epoch")
            if self._backend_epoch is not None and self._backend_epoch != backend_epoch:
                self._epoch += 1
                self._clear()
            self._backend_epoch = backend_epoch
            seq = status.get("sample_seq")
            if features is None:
                self._transients = None
            elif seq != self._last_sample or (seq is None and status.get("quality") == "fresh"):
                self._last_sample = seq
                if features.beat or features.onset or features.spectral_flux:
                    previous = self._transients or (False, 0.0, 0.0, None, now)
                    event = status.get("event_id")
                    self._transients = (previous[0] or features.beat, max(previous[1], features.onset),
                                        max(previous[2], features.spectral_flux),
                                        f"{self._epoch}:{event}" if event else previous[3], previous[4])
            status.update(source_epoch=self._epoch, event_id=None)
            self._latest = now, features, music, status

    def poll(self, media_time_s):
        now = time.monotonic()
        with self._lock:
            if self._owner is None or self._closed:
                return None, None
            if self._selection[1]["kind"] == "file":
                if media_time_s is None:
                    if self._file_position_valid:
                        self._revision += 1
                        self._epoch += 1
                        self._file_position_valid = False
                        self._clear()
                    self._status = self._waiting("unavailable", "current media position is unavailable")
                    return None, None
                self._file_position_valid = True
            self._owner.work.submit(self._observe, self._owner, self._revision, self._selection, media_time_s)
            if self._latest is None:
                return None, None
            observed, features, music, status = self._latest
            age_ms = max(0.0, (now - observed) * 1000) + (status.get("age_ms") or 0)
            if features is not None and age_ms >= self._stale_ms:
                self._transients = None
                self._status = self._waiting("stale", "audio observation is stale")
                return None, None
            self._status = dict(status, age_ms=age_ms if status.get("age_ms") is not None else None)
            if features is None:
                return None, None
            pending = self._transients
            self._transients = None
            if pending is not None and (now - pending[4]) * 1000 >= self._stale_ms:
                pending = None
            beat, onset, flux, event, _ = pending or (False, 0.0, 0.0, None, now)
            self._status["event_id"] = event
            features = replace(features, beat=beat, peak=beat, onset=onset, spectral_flux=flux)
            if self._fade:
                if self._fade_start is None:
                    self._fade_start = now
                gain = min(1.0, (now - self._fade_start) / 0.150)
                features, music = project_audio_transition(features, music, gain)
                self._fade = gain < 1.0
            return features, music

    def status(self):
        with self._lock:
            return dict(self._status)

    def close(self):
        with self._lock:
            self._closed = True
            self._clear()
            self._status = self._waiting("unavailable")
        outcomes = [owner.work.close() for owner in self._owners.values()]
        return all(outcomes)
