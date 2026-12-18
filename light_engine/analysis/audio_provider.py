"""File and live audio owners publish observations without blocking the renderer."""

from collections import deque
from dataclasses import replace
from math import ceil
from threading import Lock
import time

from light_engine.analysis.audio_delivery import (
    AudioBatch, AudioTransition, event_window, file_hold_seconds, pcm_timing, project_audio,
)
from light_engine.analysis.managed_audio_input import ManagedAudioInput
from light_engine.analysis.wled_audio_sync import WLED_AUDIO_SYNC_DRAIN_BUDGET
from light_engine.media.latest_work import LatestWorker
from light_engine.models import AudioInputFrame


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
        frame = self._source.sample(position)
        return frame, self._source.status()

    def retire(self):
        if self._source is not None:
            self._source.configure("none", {"kind": "none"})

    def _close(self):
        if self._source is not None and self._source.close() is False:
            raise TimeoutError("PulseAudio capture is still active")


class AudioProvider:
    """Latest continuous observation and a bounded batch of discrete events."""

    def __init__(self, config, *, factory=None, clock_ns=time.monotonic_ns):
        if factory is None:
            factory = lambda config: ManagedAudioInput(config, clock_ns=clock_ns)
        self._owners = {name: _AudioOwner(f"managed-audio-{name}", config, factory) for name in ("file", "live")}
        stale_ms = config.get("system.audio.source.stale_after_ms", 250)
        self._stale_ns = round(stale_ms * 1_000_000)
        window_s, hop_s = pcm_timing(config)
        self._media_hold_s = file_hold_seconds(config, window_s)
        # Keep a freshness interval of pending analysis plus the batch that
        # crosses its edge. A repeated media position may delay consumption.
        fps = config.get("system.output_fps", 30)
        self._window_capacity = max(
            WLED_AUDIO_SYNC_DRAIN_BUDGET * (ceil(stale_ms * fps / 1000) + 1),
            ceil(stale_ms / (hop_s * 1000)) + 1,
        )
        self._clock_ns = clock_ns
        self._lock = Lock()
        self._selection = "none", {"kind": "none"}
        self._owner = None
        self._closed = False
        self._revision = 0
        self._epoch = 0
        self._backend_epoch = None
        self._latest = AudioBatch()
        self._file_position_valid = False
        self._last_delivered_seq = None
        self._pending = deque()
        self._expired_events = 0
        self._overload_events = 0
        self._overload_windows = 0
        self._accept_events = True
        self._event_cutoff_ns = None
        self._transition = AudioTransition()
        self._status = self._waiting("unavailable")
        self._diagnostic = self._status

    def _waiting(self, quality, reason=None):
        mode, target = self._selection
        return {"mode": mode, "target": {k: v for k, v in target.items() if k != "pa_cookie"},
                "source_epoch": self._epoch, "source_kind": target["kind"], "quality": quality,
                "phase": {"warming": "preparing", "fault": "fault", "stale": "fault"}.get(quality, "waiting"),
                "effective": None, "reason": reason, "silent": None,
                "sample_seq": None, "event_id": None, "capabilities": []}

    def _clear(self):
        self._latest = AudioBatch()
        self._last_delivered_seq = None
        self._pending.clear()

    def configure(self, mode, target):
        kind = target.get("kind", "none")
        with self._lock:
            if self._closed or self._selection == (mode, target):
                return
            previous = self._owner
            self._owner = None if kind == "none" else self._owners["file" if kind == "file" else "live"]
            self._selection = mode, dict(target, kind=kind)
            self._transition.source_changed(self._status["effective"] is not None)
            self._backend_epoch = None
            self._revision += 1
            self._epoch += 1
            self._file_position_valid = False
            self._clear()
            self._status = self._waiting("warming" if self._owner is not None else "unavailable")
            self._diagnostic = self._status
            if previous is not None and previous is not self._owner:
                previous.work.submit(previous.retire)

    def _enqueue_windows(self, windows):
        for window in windows:
            if len(self._pending) == self._window_capacity:
                self._overload_windows += 1
                self._overload_events += int(self._pending.popleft().beat_event)
            self._pending.append(window)

    def _observe(self, owner, revision, selection, position):
        try:
            frame, diagnostic = owner.read(selection, position)
        except Exception as exc:
            frame = AudioBatch()
            # Preserve attribution so the output consumer can distinguish a
            # failed current source from diagnostics for a superseded target.
            mode, target = selection
            diagnostic = {"quality": "fault", "phase": "fault", "effective": None,
                          "mode": mode, "reason": str(exc),
                          "target": {k: v for k, v in target.items() if k != "pa_cookie"}}
        with self._lock:
            if revision != self._revision or self._closed:
                return
            self._diagnostic = diagnostic
            observation = frame.observation
            if observation is not None:
                epoch = observation.source_epoch
                if self._backend_epoch is not None and self._backend_epoch != epoch:
                    self._epoch += 1
                    self._clear()
                self._backend_epoch = epoch
                observation = self._published(observation)
            if self._accept_events:
                self._enqueue_windows(self._published(window) for window in frame.windows)
            self._latest = AudioBatch(observation, frame.music)

    def _published(self, window):
        published = replace(window, source_epoch=self._epoch)
        return event_window(published, window.event_strength) if window.beat_event else published

    def poll(self, media_time_s, *, accept_events=True, render=True, content_started_ns=None) -> AudioInputFrame:
        with self._lock:
            now_ns = self._clock_ns()
            if accept_events != self._accept_events:
                self._accept_events = accept_events
                self._pending.clear()
                if accept_events:
                    self._event_cutoff_ns = now_ns
            if self._owner is None or self._closed:
                return AudioInputFrame(polled_ns=now_ns)
            if self._selection[1]["kind"] == "file":
                if media_time_s is None:
                    if self._file_position_valid:
                        self._revision += 1
                        self._epoch += 1
                        self._file_position_valid = False
                        self._clear()
                    self._status = self._waiting("unavailable", "current media position is unavailable")
                    return AudioInputFrame(polled_ns=now_ns)
                self._file_position_valid = True

            self._owner.work.submit(self._observe, self._owner, self._revision, self._selection, media_time_s)
            observation = self._latest.observation
            if observation is None:
                self._status = dict(self._diagnostic, source_epoch=self._epoch, event_id=None)
                return AudioInputFrame(polled_ns=now_ns)
            windows = tuple(self._pending) if render else ()
            if render:
                self._pending.clear()
            fresh = observation.sample_seq != self._last_delivered_seq
            if render:
                self._last_delivered_seq = observation.sample_seq
            cutoff = max(value for value in (0, self._event_cutoff_ns, content_started_ns)
                         if value is not None)
            frame = project_audio(
                AudioBatch(observation, self._latest.music, windows),
                now_ns, media_time_s, self._stale_ns, self._media_hold_s,
                fresh=fresh, cutoff_ns=cutoff, eligible=accept_events and render, transition=self._transition,
            )
            self._expired_events += sum(window.beat_event for window in windows) - len(frame.events)
            if frame.observation.quality == "stale":
                self._status = self._waiting("stale", "audio observation is stale")
                self._status["analysis_time_s"] = frame.observation.analysis_time_s
            else:
                self._status = dict(self._diagnostic, source_epoch=self._epoch)
            self._status.update(quality=frame.observation.quality, age_ms=frame.observation.age_ms,
                                event_id=frame.events[-1].event_id if frame.events else None)
            return frame

    def status(self):
        with self._lock:
            return dict(self._status, expired_events=self._expired_events,
                        overloaded_events=self._overload_events,
                        overloaded_windows=self._overload_windows,
                        pending_events=sum(window.beat_event for window in self._pending))

    def close(self):
        with self._lock:
            self._closed = True
            self._clear()
            self._status = self._waiting("unavailable")
        outcomes = [owner.work.close() for owner in self._owners.values()]
        return all(outcomes)
