"""Shared source-time validity and projection for synchronous and worker audio."""

from dataclasses import dataclass, replace
from math import isfinite

from light_engine.models import AudioFeatures, AudioInputFrame, AudioObservation, MusicControlState


@dataclass(frozen=True)
class AudioBatch:
    """The owner's latest evidence and observations produced by this read."""

    observation: AudioObservation | None = None
    music: MusicControlState | None = None
    windows: tuple[AudioObservation, ...] = ()


class AudioTransition:
    """Apply the source-switch fade from the first usable projection."""

    def __init__(self) -> None:
        self._pending = False
        self._start_ns = None

    def source_changed(self, previous_available: bool) -> None:
        self._pending |= previous_available
        self._start_ns = None

    def gain(self, now_ns: int, observation: AudioObservation | None) -> float:
        if not self._pending or observation is None or observation.quality not in {"fresh", "held"}:
            return 1.0
        if self._start_ns is None:
            self._start_ns = now_ns
        gain = min(1.0, (now_ns - self._start_ns) / 150_000_000)
        self._pending = gain < 1.0
        return gain


def pcm_timing(config):
    window = config.get("system.audio.window_size", 0.05)
    hop = config.get("system.audio.hop_size", 0.025)
    if not (isfinite(hop) and isfinite(window) and hop > 0 and window > 0):
        raise ValueError("PCM window_size and hop_size must be finite and positive")
    return window, hop


def file_hold_seconds(config, window):
    """Cover one asynchronously sampled render interval in the media domain."""
    output_fps = config.get("system.output_fps", 30)
    audio_fps = config.get("system.audio_update_fps", 60)
    return max(window, 2 / output_fps, 1 / audio_fps if audio_fps > 0 else 0.016)


def observation_at(observation, now_ns, media_time_s, stale_ns, media_hold_s):
    """Classify an observation in its own domain at the point of use."""
    if observation is None or observation.quality not in {"fresh", "held"}:
        return observation
    if observation.clock_domain == "media" and observation.media_time_s is not None:
        if media_time_s is None:
            return replace(observation, quality="unavailable")
        age_s = media_time_s - observation.media_time_s
        if age_s < -1e-9 or age_s >= media_hold_s:
            return replace(observation, quality="stale")
        return observation
    observed_ns = observation.observed_ns
    if observed_ns is None:
        return observation
    age_ns = max(0, now_ns - observed_ns)
    return replace(observation, age_ms=age_ns / 1e6,
                   quality="stale" if age_ns >= stale_ns else observation.quality)


def event_window(window, strength=1.0):
    return replace(window, beat_event=True,
                   event_id=f"{window.source_epoch}:{window.sample_seq}", event_strength=strength)


def in_content(window, cutoff_ns):
    """File positions belong to the selected timeline, live windows to its wall interval."""
    return (window.clock_domain == "media" or cutoff_ns is None
            or (window.observed_ns is not None and window.observed_ns >= cutoff_ns))


def eligible_event_windows(windows, now_ns, media_time_s, stale_ns, media_hold_s):
    """Select windows that can still contribute a transient at the time of use."""
    return tuple(window for window in windows
                 if observation_at(window, now_ns, media_time_s, stale_ns, media_hold_s).quality
                 in {"fresh", "held"})


def project_audio(batch, now_ns, media_time_s, stale_ns, media_hold_s, *,
                  fresh, cutoff_ns=None, eligible=True, transition=None):
    """Project continuous values and admit events without discarding historical windows."""
    observation = observation_at(batch.observation, now_ns, media_time_s, stale_ns, media_hold_s)
    windows = tuple(window for window in batch.windows if in_content(window, cutoff_ns))
    eligible_windows = (eligible_event_windows(windows, now_ns, media_time_s, stale_ns, media_hold_s)
                        if eligible else ())
    events = tuple(window for window in eligible_windows if window.beat_event)
    features = music = None
    if observation is not None and observation.quality in {"fresh", "held"}:
        observation = replace(observation, quality="fresh" if fresh else "held")
        features = project_transients(observation.features, eligible_windows)
        music = batch.music
        gain = transition.gain(now_ns, observation) if transition is not None else 1.0
        if gain != 1.0:
            features = replace(features, loudness=features.loudness * gain,
                               bass=features.bass * gain, mid=features.mid * gain,
                               treble=features.treble * gain,
                               spectrum=tuple(value * gain for value in features.spectrum))
            if music is not None:
                music = replace(music, energy=music.energy * gain,
                                bass_ambient=music.bass_ambient * gain,
                                bass_pulse=music.bass_pulse * gain)
    return AudioInputFrame(observation, features, music, events, now_ns,
                           events_eligible=eligible and (
                               bool(eligible_windows) or observation is not None and in_content(observation, cutoff_ns)
                           ), event_max_age_s=stale_ns / 1e9,
                           windows=windows, media_hold_s=media_hold_s, event_windows=eligible_windows)


def project_transients(features: AudioFeatures, windows) -> AudioFeatures:
    peak = any(window.features.peak and not window.features.silence for window in windows)
    return replace(features, peak=peak, beat=peak,
                   onset=max((window.features.onset for window in windows), default=0.0),
                   spectral_flux=max((window.features.spectral_flux for window in windows), default=0.0))
