"""File and live audio owners publish observations without blocking the renderer."""

from collections import deque
from dataclasses import replace
from math import ceil
from threading import Lock
import time

from light_engine.analysis.managed_audio_input import ManagedAudioInput, project_audio_transition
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
        frame = self._source.read(position)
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
            factory = lambda config: ManagedAudioInput(config, render_fade=False, clock_ns=clock_ns)
        self._owners = {name: _AudioOwner(f"managed-audio-{name}", config, factory) for name in ("file", "live")}
        stale_ms = config.get("system.audio.source.stale_after_ms", 250)
        self._stale_ns = round(stale_ms * 1_000_000)
        # At most one accepted event per 25 ms PCM hop. A full managed WLED
        # socket drain can yield up to 64 windows. Reserve room for either.
        self._window_capacity = 64 + ceil(stale_ms / 25) + 1
        self._clock_ns = clock_ns
        self._lock = Lock()
        self._selection = "none", {"kind": "none"}
        self._owner = None
        self._closed = False
        self._revision = 0
        self._epoch = 0
        self._backend_epoch = None
        self._latest = AudioInputFrame()
        self._file_position_valid = False
        self._last_delivered_seq = None
        self._last_window_seq = -1
        self._pending = deque()
        self._expired_events = 0
        self._overload_events = 0
        self._overload_windows = 0
        self._accept_events = True
        self._event_cutoff_ns = None
        self._fade = False
        self._fade_start_ns = None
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
        self._latest = AudioInputFrame()
        self._last_delivered_seq = None
        self._last_window_seq = -1
        self._pending.clear()

    def configure(self, mode, target):
        kind = target.get("kind", "none")
        with self._lock:
            if self._closed or self._selection == (mode, target):
                return
            previous = self._owner
            self._owner = None if kind == "none" else self._owners["file" if kind == "file" else "live"]
            self._selection = mode, dict(target, kind=kind)
            self._fade = self._status["effective"] is not None or self._fade
            self._fade_start_ns = self._backend_epoch = None
            self._revision += 1
            self._epoch += 1
            self._file_position_valid = False
            self._clear()
            self._status = self._waiting("warming" if self._owner is not None else "unavailable")
            self._diagnostic = self._status
            if previous is not None and previous is not self._owner:
                previous.work.submit(previous.retire)

    @staticmethod
    def _event_time_ns(event):
        return event.captured_ns if event.captured_ns is not None else event.received_ns

    def _expire_events(self, now_ns):
        while self._pending:
            received_ns = self._event_time_ns(self._pending[0])
            if received_ns is None or now_ns - received_ns < self._stale_ns:
                return
            self._expired_events += int(self._pending.popleft().beat_event)

    def _enqueue_windows(self, frame, now_ns):
        self._expire_events(now_ns)
        windows = {window.sample_seq: window for window in frame.windows}
        if frame.observation is not None and frame.observation.quality == "fresh":
            windows.setdefault(frame.observation.sample_seq, frame.observation)
        accepted = {event.sample_seq: event for event in frame.events}
        windows.update(accepted)
        for seq in sorted(windows):
            if seq <= self._last_window_seq:
                continue
            self._last_window_seq = seq
            window = windows[seq]
            event = seq in accepted
            at = self._event_time_ns(window)
            if at is not None and (now_ns - at >= self._stale_ns or
                    (self._event_cutoff_ns is not None and at < self._event_cutoff_ns)):
                self._expired_events += int(event)
                continue
            if len(self._pending) == self._window_capacity:
                self._overload_windows += 1
                self._overload_events += int(self._pending.popleft().beat_event)
            self._pending.append(replace(window, source_epoch=self._epoch, beat_event=event,
                                        event_id=f"{self._epoch}:{seq}" if event else None,
                                        event_strength=window.event_strength if event else None))

    def _observe(self, owner, revision, selection, position):
        try:
            frame, diagnostic = owner.read(selection, position)
        except Exception as exc:
            frame = AudioInputFrame()
            diagnostic = {"quality": "fault", "phase": "fault", "effective": None, "reason": str(exc)}
        now_ns = self._clock_ns()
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
                observation = replace(observation, source_epoch=self._epoch)
            if frame.features is None:
                self._pending.clear()
            elif self._accept_events:
                self._enqueue_windows(frame, now_ns)
            previous = self._latest.observation
            same_held = (
                previous is not None and observation is not None
                and observation.quality == "held"
                and previous.source_epoch == observation.source_epoch
                and previous.sample_seq == observation.sample_seq
            )
            if not same_held:
                self._latest = AudioInputFrame(observation, frame.features, frame.music)

    def poll(self, media_time_s, *, accept_events=True, render=True, content_started_ns=None) -> AudioInputFrame:
        now_ns = self._clock_ns()
        with self._lock:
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
            features, music = self._latest.features, self._latest.music
            self._status = dict(self._diagnostic, source_epoch=self._epoch, event_id=None)
            if features is None or observation is None:
                return AudioInputFrame(observation=observation, polled_ns=now_ns)
            received_ns = observation.received_ns
            age_ns = max(0, now_ns - received_ns) if received_ns is not None else None
            exact_file_position = (observation.source_kind == "file" and
                                   observation.media_time_s == media_time_s)
            if age_ns is not None and age_ns >= self._stale_ns and not exact_file_position:
                self._expire_events(now_ns)
                self._status = self._waiting("stale", "audio observation is stale")
                return AudioInputFrame(observation=replace(observation, quality="stale", beat_event=False,
                                                          event_id=None, age_ms=age_ns / 1e6),
                                       polled_ns=now_ns)

            self._expire_events(now_ns)
            # Live audio may be shared by two consecutive content roles. A
            # queued pulse from before this content existed belongs to neither
            # its new Show cues nor its newly created independent effects.
            if content_started_ns is not None:
                while self._pending:
                    event_time = self._event_time_ns(self._pending[0])
                    if event_time is None or event_time >= content_started_ns:
                        break
                    self._expired_events += int(self._pending.popleft().beat_event)
            windows = tuple(self._pending) if render else ()
            events = tuple(window for window in windows if window.beat_event)
            if render:
                self._pending.clear()
            fresh = observation.sample_seq != self._last_delivered_seq
            if render:
                self._last_delivered_seq = observation.sample_seq
            accepted = next((event for event in reversed(events)
                             if event.sample_seq == observation.sample_seq), None)
            source_event = accepted is not None
            age_ms = age_ns / 1e6 if age_ns is not None else None
            observation = replace(observation, quality="fresh" if fresh else "held",
                                  age_ms=age_ms, beat_event=source_event,
                                  event_id=accepted.event_id if source_event else None,
                                  event_strength=accepted.event_strength if source_event else None)
            self._status.update(quality=observation.quality, age_ms=age_ms,
                                event_id=events[-1].event_id if events else None)
            # Older continuous consumers keep one frame-local transient
            # projection. Event consumers read the independent observations.
            observed_ns = self._event_time_ns(observation)
            cutoff = max(value for value in (0, self._event_cutoff_ns, content_started_ns) if value is not None)
            eligible = accept_events and render and (observed_ns is None or observed_ns >= cutoff)
            peak = any(window.features.peak and not window.features.silence for window in windows)
            onset = max((window.features.onset for window in windows), default=0.0)
            flux = max((window.features.spectral_flux for window in windows), default=0.0)
            if fresh and eligible:
                peak |= bool(observation.features.peak and not observation.features.silence)
                onset = max(onset, observation.features.onset)
                flux = max(flux, observation.features.spectral_flux)
            features = replace(features, peak=bool(peak), beat=bool(peak), onset=onset, spectral_flux=flux)
            if self._fade:
                if self._fade_start_ns is None:
                    self._fade_start_ns = now_ns
                gain = min(1.0, (now_ns - self._fade_start_ns) / 150_000_000)
                features, music = project_audio_transition(features, music, gain)
                self._fade = gain < 1.0
            expiry = received_ns + self._stale_ns if received_ns is not None else None
            return AudioInputFrame(observation, features, music, events, now_ns, eligible,
                                   self._stale_ns / 1e9, expiry, windows)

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
