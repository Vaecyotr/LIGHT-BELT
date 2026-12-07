"""Data models for the lighting engine.

All public data models have type annotations, validate required fields,
prevent NaN/Inf propagation, and use explicit timestamp units (seconds).
"""

from __future__ import annotations

import math
from copy import copy
from dataclasses import FrozenInstanceError, dataclass, field
from typing import Any, Optional, Tuple

import numpy as np

from light_engine.motion import MotionInterval

def _validate_float(
    value: float, name: str, min_val: float = 0.0, max_val: float = 1.0
) -> float:
    """Validate a float value is within bounds and not NaN/Inf."""
    if math.isnan(value) or math.isinf(value):
        raise ValueError(f"{name} must be a finite number, got {value}")
    if value < min_val or value > max_val:
        raise ValueError(
            f"{name} must be in [{min_val}, {max_val}], got {value}"
        )
    return value


def _validate_bool(value: Any, name: str) -> bool:
    """Accept native and NumPy booleans, returning a native ``bool``."""
    if not isinstance(value, (bool, np.bool_)):
        raise ValueError(f"{name} must be a bool, got {value!r}")
    return bool(value)


def _validate_rgb(r: float, g: float, b: float) -> Tuple[float, float, float]:
    """Validate RGB channels are in [0, 1] and finite."""
    return (
        _validate_float(r, "r"),
        _validate_float(g, "g"),
        _validate_float(b, "b"),
    )


def clamp_rgb(r: float, g: float, b: float) -> Tuple[float, float, float]:
    """Clamp RGB values to [0, 1] without raising."""
    return (
        max(0.0, min(1.0, r)),
        max(0.0, min(1.0, g)),
        max(0.0, min(1.0, b)),
    )


def is_valid_rgb(r: float, g: float, b: float) -> bool:
    """Check if RGB values are finite and within [0, 1]."""
    for v in (r, g, b):
        if math.isnan(v) or math.isinf(v) or v < 0.0 or v > 1.0:
            return False
    return True


@dataclass
class VideoFeatures:
    """Per-frame video analysis features.

    Attributes:
        timestamp: Time in seconds since media start.
        average_rgb: (r,g,b) tuple in [0,1] range.
        dominant_rgb: (r,g,b) dominant color in [0,1] range.
        zone_colors: Dict mapping zone name to (r,g,b) tuple.
        brightness: Overall brightness in [0,1].
        saturation: Overall saturation in [0,1].
        scene_change: Scene change intensity in [0,1].
    """

    timestamp: float
    average_rgb: Tuple[float, float, float]
    dominant_rgb: Tuple[float, float, float]
    zone_colors: dict[str, Tuple[float, float, float]] = field(default_factory=dict)
    brightness: float = 0.0
    saturation: float = 0.0
    scene_change: float = 0.0
    # Ordered RGB samples along the active picture, independent of strip count or wiring.
    edge_profiles: dict[str, tuple[Tuple[float, float, float], ...]] = field(default_factory=dict)

    def __post_init__(self) -> None:
        if math.isnan(self.timestamp) or math.isinf(self.timestamp):
            raise ValueError(f"timestamp must be finite, got {self.timestamp}")
        self.average_rgb = clamp_rgb(*self.average_rgb)
        self.dominant_rgb = clamp_rgb(*self.dominant_rgb)
        self.zone_colors = {
            k: clamp_rgb(*v) for k, v in self.zone_colors.items()
        }
        self.brightness = _validate_float(self.brightness, "brightness")
        self.saturation = _validate_float(self.saturation, "saturation")
        self.scene_change = _validate_float(self.scene_change, "scene_change")
        self.edge_profiles = {
            edge: tuple(clamp_rgb(*rgb) for rgb in colors)
            for edge, colors in self.edge_profiles.items()
        }


@dataclass
class AudioFeatures:
    """Per-window audio analysis features.

    Attributes:
        timestamp: Time in seconds since media start.
        rms: Root mean square energy in [0,1] (normalized).
        bass: Low frequency energy (20-200Hz) in [0,1].
        mid: Mid frequency energy (200-2000Hz) in [0,1].
        treble: High frequency energy (2000-12000Hz) in [0,1].
        spectral_flux: Spectral flux / transient intensity in [0,1].
        beat: Boolean beat detection flag.
        onset: Onset detection strength in [0,1].
        silence: Boolean silence flag.
        raw_level: Generic non-negative raw input level. This is source data,
            not a normalized loudness alias.
        pcm_rms: Unnormalized PCM window RMS, or None for non-PCM sources.
        loudness: Generic normalized loudness in [0,1]. When provided, this
            is also exposed through the legacy ``rms`` field.
        spectrum: Immutable 16-band normalized spectrum. When provided, the
            legacy bass/mid/treble values are derived from bins 0-2, 3-9,
            and 10-15 respectively.
        peak: Generic peak flag. When provided, this is also exposed through
            the legacy ``beat`` flag.
        dominant_frequency: Measured dominant frequency in Hz. Effects decide
            how, or whether, this audio fact affects a visual parameter.
        dominant_magnitude: Non-negative dominant-frequency magnitude.
    """

    timestamp: float
    rms: float = 0.0
    bass: float = 0.0
    mid: float = 0.0
    treble: float = 0.0
    spectral_flux: float = 0.0
    beat: bool = False
    onset: float = 0.0
    silence: bool = True
    raw_level: float = 0.0
    loudness: Optional[float] = None
    spectrum: Optional[Tuple[float, ...]] = None
    peak: Optional[bool] = None
    dominant_frequency: float = 0.0
    dominant_magnitude: float = 0.0
    pcm_rms: Optional[float] = None
    native_pcm_bands: bool = False
    spectrum_valid: Optional[Tuple[bool, ...]] = None
    _bands_from_spectrum: Optional[bool] = field(default=None, repr=False, compare=False)

    def __setattr__(self, name: str, value: Any) -> None:
        if getattr(self, "_read_only", False):
            raise FrozenInstanceError(f"Cannot change published audio feature {name!r}")
        object.__setattr__(self, name, value)

    def __delattr__(self, name: str) -> None:
        if getattr(self, "_read_only", False):
            raise FrozenInstanceError(f"Cannot delete published audio feature {name!r}")
        object.__delattr__(self, name)

    def snapshot(self) -> AudioFeatures:
        """Seal a published copy without changing the analyzer's working value."""
        if getattr(self, "_read_only", False):
            return self
        snapshot = copy(self)
        snapshot._read_only = True
        return snapshot

    def __post_init__(self) -> None:
        if math.isnan(self.timestamp) or math.isinf(self.timestamp):
            raise ValueError(f"timestamp must be finite, got {self.timestamp}")
        self.rms = _validate_float(self.rms, "rms")
        self.bass = _validate_float(self.bass, "bass")
        self.mid = _validate_float(self.mid, "mid")
        self.treble = _validate_float(self.treble, "treble")
        self.spectral_flux = _validate_float(self.spectral_flux, "spectral_flux")
        self.onset = _validate_float(self.onset, "onset")
        self.raw_level = _validate_float(
            self.raw_level,
            "raw_level",
            min_val=0.0,
            max_val=float("inf"),
        )
        if self.pcm_rms is not None:
            self.pcm_rms = _validate_float(self.pcm_rms, "pcm_rms", min_val=0.0, max_val=float("inf"))
        if self.loudness is None:
            self.loudness = self.rms
        else:
            self.loudness = _validate_float(self.loudness, "loudness")
            self.rms = self.loudness

        supplied_spectrum = self.spectrum is not None
        if self.spectrum_valid is None:
            self.spectrum_valid = (supplied_spectrum,) * 16
        elif len(self.spectrum_valid) != 16 or not all(type(v) is bool for v in self.spectrum_valid):
            raise ValueError("spectrum_valid requires 16 boolean flags")
        else:
            self.spectrum_valid = tuple(self.spectrum_valid)
        spectrum = (0.0,) * 16 if self.spectrum is None else tuple(self.spectrum)
        if len(spectrum) != 16:
            raise ValueError(f"spectrum must contain exactly 16 bands, got {len(spectrum)}")
        self.spectrum = tuple(
            _validate_float(value, f"spectrum[{index}]")
            for index, value in enumerate(spectrum)
        )
        if self._bands_from_spectrum is None:
            self._bands_from_spectrum = supplied_spectrum and not self.native_pcm_bands
        if self._bands_from_spectrum:
            self.bass = self.mean_spectrum(0, 3) or 0.0
            self.mid = self.mean_spectrum(3, 10) or 0.0
            self.treble = self.mean_spectrum(10, 16) or 0.0

        self.beat = _validate_bool(self.beat, "beat")
        self.silence = _validate_bool(self.silence, "silence")
        if self.peak is None:
            self.peak = self.beat
        else:
            self.peak = _validate_bool(self.peak, "peak")
            self.beat = self.peak
        self.dominant_frequency = _validate_float(
            self.dominant_frequency,
            "dominant_frequency",
            min_val=0.0,
            max_val=float("inf"),
        )
        self.dominant_magnitude = _validate_float(
            self.dominant_magnitude,
            "dominant_magnitude",
            min_val=0.0,
            max_val=float("inf"),
        )


    def spectrum_band(self, index: int) -> float | None:
        """Return one measured band, preserving the difference between absence and zero."""
        return self.spectrum[index] if self.spectrum_valid[index] else None

    def mean_spectrum(self, start: int = 0, stop: int = 16) -> float | None:
        values = [value for index in range(start, stop)
                  if (value := self.spectrum_band(index)) is not None]
        return sum(values) / len(values) if values else None

    def band_level(self, name: str) -> float | None:
        """Read a native or legacy level, or the available bands of a derived group."""
        start, stop = {"bass": (0, 3), "mid": (3, 10), "treble": (10, 16)}[name]
        if self._bands_from_spectrum and not any(self.spectrum_valid[start:stop]):
            return None
        return getattr(self, name)


@dataclass(frozen=True)
class AudioObservation:
    """Audio features with explicit source identity, time domain, and quality.

    ``AudioFeatures.timestamp`` remains the legacy consumer-facing timeline.
    The additional clocks are descriptive and must never be subtracted across
    clock domains.
    """

    features: AudioFeatures
    source_kind: str = "unknown"
    source_id: Optional[str] = None
    source_epoch: int = 0
    sample_seq: int = 0
    clock_domain: str = "media"
    analysis_time_s: Optional[float] = None
    media_time_s: Optional[float] = None
    captured_ns: Optional[int] = None
    received_ns: Optional[int] = None
    estimated_present_ns: Optional[int] = None
    uncertainty_ms: Optional[float] = None
    age_ms: Optional[float] = None
    quality: str = "fresh"
    discontinuity: bool = False
    capabilities: Tuple[str, ...] = ()
    beat_event: bool = False
    event_id: Optional[str] = None
    event_strength: Optional[float] = None

    @property
    def observed_ns(self) -> int | None:
        """Estimated PCM capture time, or the local observation time when unavailable."""
        return self.captured_ns if self.captured_ns is not None else self.received_ns

    def __post_init__(self) -> None:
        if not isinstance(self.features, AudioFeatures):
            raise ValueError("features must be AudioFeatures")
        object.__setattr__(self, "features", self.features.snapshot())
        if self.source_kind not in {
            "unknown", "file", "phone_pcm", "program_pcm", "wled", "synthetic"
        }:
            raise ValueError(f"source_kind is unsupported: {self.source_kind!r}")
        if self.clock_domain not in {"media", "monotonic"}:
            raise ValueError("clock_domain must be 'media' or 'monotonic'")
        if self.quality not in {"fresh", "held", "stale", "unavailable", "warming"}:
            raise ValueError(f"quality is unsupported: {self.quality!r}")
        if not isinstance(self.beat_event, bool):
            raise ValueError("beat_event must be a bool")
        if self.beat_event and not self.event_id:
            raise ValueError("event_id is required for a beat_event")
        if self.event_id is not None and not isinstance(self.event_id, str):
            raise ValueError("event_id must be a string when provided")
        if self.event_strength is not None:
            _validate_float(self.event_strength, "event_strength")
        if len(set(self.capabilities)) != len(self.capabilities):
            raise ValueError("capabilities must not contain duplicates")
        if any(not isinstance(value, str) or not value for value in self.capabilities):
            raise ValueError("capabilities must contain non-empty strings")
        for name in ("source_epoch", "sample_seq"):
            value = getattr(self, name)
            if not isinstance(value, int) or value < 0:
                raise ValueError(f"{name} must be a non-negative integer")
        for name in ("analysis_time_s", "media_time_s"):
            value = getattr(self, name)
            if value is not None and not math.isfinite(value):
                raise ValueError(f"{name} must be finite when provided")
        for name in ("captured_ns", "received_ns", "estimated_present_ns"):
            value = getattr(self, name)
            if value is not None and (not isinstance(value, int) or value < 0):
                raise ValueError(f"{name} must be a non-negative integer when provided")
        for name in ("uncertainty_ms", "age_ms"):
            value = getattr(self, name)
            if value is not None and (not math.isfinite(value) or value < 0.0):
                raise ValueError(f"{name} must be finite and non-negative when provided")
        if self.captured_ns is not None and self.received_ns is not None:
            if self.received_ns < self.captured_ns:
                raise ValueError("received_ns cannot precede captured_ns")


@dataclass(frozen=True)
class MusicControlState:
    """Deterministic bounded music-control state.

    Tempo is reported for the supported 60-180 BPM range. Confidence,
    beat phase, beat strength, beat regularity, energy, transient,
    bass ambience/pulse, and spectral motion are finite values in [0,1].
    Energy trend is finite in [-1,1], where positive values indicate rising
    energy over the bounded medium window.
    """

    timestamp: float
    tempo_bpm: float = 0.0
    tempo_confidence: float = 0.0
    beat_phase: float = 0.0
    beat_strength: float = 0.0
    beat_regularity: float = 0.0
    energy: float = 0.0
    energy_trend: float = 0.0
    transient: float = 0.0
    bass_ambient: float = 0.0
    bass_pulse: float = 0.0
    spectral_motion: float = 0.0

    def __post_init__(self) -> None:
        if math.isnan(self.timestamp) or math.isinf(self.timestamp):
            raise ValueError(f"timestamp must be finite, got {self.timestamp}")
        object.__setattr__(
            self, "tempo_bpm", _validate_float(self.tempo_bpm, "tempo_bpm", 0.0, 240.0)
        )
        for field_name in (
            "tempo_confidence",
            "beat_phase",
            "beat_strength",
            "beat_regularity",
            "energy",
            "transient",
            "bass_ambient",
            "bass_pulse",
            "spectral_motion",
        ):
            object.__setattr__(
                self,
                field_name,
                _validate_float(getattr(self, field_name), field_name),
            )
        object.__setattr__(
            self,
            "energy_trend",
            _validate_float(self.energy_trend, "energy_trend", -1.0, 1.0),
        )


@dataclass(frozen=True)
class AudioInputFrame:
    """One audio consumer read, with source evidence and its render projection.

    Events contain accepted discrete identities. Event windows can also supply
    threshold crossings to effects. History can use windows that are too old
    to trigger an event, if their validity interval covers a still-unwritten slot.
    ``polled_ns`` belongs to the same monotonic clock as live receive times.
    """

    observation: AudioObservation | None = None
    features: AudioFeatures | None = None
    music: MusicControlState | None = None
    events: tuple[AudioObservation, ...] = ()
    polled_ns: int | None = None
    events_eligible: bool = True
    event_max_age_s: float = 0.25
    windows: tuple[AudioObservation, ...] = ()
    media_hold_s: float = 0.05
    event_windows: tuple[AudioObservation, ...] = ()

    def __post_init__(self) -> None:
        if self.features is not None:
            object.__setattr__(self, "features", self.features.snapshot())

    def timeline_time(self, observation: AudioObservation, timeline_now: float) -> float | None:
        """Project a real observation onto this frame's timeline within its generation."""
        if observation.clock_domain == "media":
            return observation.media_time_s
        observed_ns = observation.observed_ns
        if observed_ns is None or self.polled_ns is None:
            return None
        return timeline_now - (self.polled_ns - observed_ns) / 1e9

    def timeline_interval(self, observation: AudioObservation, timeline_now: float) -> tuple[float, float] | None:
        start = self.timeline_time(observation, timeline_now)
        if start is None:
            return None
        hold = self.media_hold_s if observation.clock_domain == "media" else self.event_max_age_s
        return start, start + hold


@dataclass(frozen=True)
class VideoColorInput:
    """Presentation interval of the visible feature on the media timeline."""

    valid_from_s: float
    hold_until_s: float
    valid_until_s: float

    def weight_at(self, media_time_s: float) -> float:
        if media_time_s < self.valid_from_s or media_time_s >= self.valid_until_s:
            return 0.0
        if media_time_s <= self.hold_until_s:
            return 1.0
        return (self.valid_until_s - media_time_s) / (self.valid_until_s - self.hold_until_s)


@dataclass
class EffectContext:
    """Context passed to each effect's process() method.

    Attributes:
        timestamp: Current time in seconds.
        sequence: Engine-assigned logical frame sequence.
        delta_time: Elapsed media time in seconds. A color refresh can have zero elapsed time.
        video_features: Latest video analysis features (may be None).
        audio_features: Latest audio analysis features (may be None).
        speed: Global speed multiplier.
        intensity: Global intensity multiplier.
        motion: Cue-scoped integrated common-motion interval, when rendered by
            the Show runtime. This is internal runtime state, not authored data.
        mode_parameters: Effect-specific parameters dict.
    """

    timestamp: float
    delta_time: float
    sequence: int = 0
    video_features: Optional[VideoFeatures] = None
    speed: float = 1.0
    intensity: float = 1.0
    mode_parameters: dict[str, Any] = field(default_factory=dict)
    motion: Optional[MotionInterval] = None
    video_color_weight: float = 1.0
    audio_input: AudioInputFrame | None = None
    video_input: VideoColorInput | None = None
    realtime: bool = False

    @property
    def audio_features(self) -> AudioFeatures | None:
        return self.audio_input.features if self.audio_input is not None else None

    @property
    def music_control_state(self) -> MusicControlState | None:
        return self.audio_input.music if self.audio_input is not None else None

    def __post_init__(self) -> None:
        if math.isnan(self.timestamp) or math.isinf(self.timestamp):
            raise ValueError(f"timestamp must be finite, got {self.timestamp}")
        if not math.isfinite(self.delta_time) or self.delta_time < 0:
            raise ValueError(f"delta_time must be finite and nonnegative, got {self.delta_time}")
        if self.sequence < 0:
            raise ValueError(f"sequence must be >= 0, got {self.sequence}")
        self.speed = _validate_float(self.speed, "speed", min_val=0.0, max_val=10.0)
        self.intensity = _validate_float(
            self.intensity, "intensity", min_val=0.0, max_val=10.0
        )
        self.video_color_weight = _validate_float(self.video_color_weight, "video_color_weight")
        if self.motion is not None and not isinstance(self.motion, MotionInterval):
            raise TypeError("motion must be a MotionInterval or None")


@dataclass
class RGBCCTColor:
    """Color for analog RGB+CCT zones.

    Channels are [0,1] floats internally. Brightness is intentionally not
    stored here; OutputTransform is the only global brightness application
    point.
    """

    r: float = 0.0
    g: float = 0.0
    b: float = 0.0
    warm_white: float = 0.0
    cool_white: float = 0.0

    def __post_init__(self) -> None:
        self.r = _validate_float(self.r, "r")
        self.g = _validate_float(self.g, "g")
        self.b = _validate_float(self.b, "b")
        self.warm_white = _validate_float(self.warm_white, "warm_white")
        self.cool_white = _validate_float(self.cool_white, "cool_white")

    def to_uint8(self) -> dict[str, int]:
        """Convert to 0-255 integer representation."""
        return {
            "r": round(self.r * 255),
            "g": round(self.g * 255),
            "b": round(self.b * 255),
            "warm_white": round(self.warm_white * 255),
            "cool_white": round(self.cool_white * 255),
        }


@dataclass
class DigitalStrip:
    """Per-pixel colors for a digital addressable LED strip.

    Attributes:
        strip_id: Strip identifier.
        pixel_count: Number of pixels in this strip.
        pixels: List of (r,g,b) tuples in [0,1] range.
    """

    strip_id: str
    pixel_count: int
    pixels: list[Tuple[float, float, float]] = field(default_factory=list)

    def __post_init__(self) -> None:
        if self.pixel_count < 0:
            raise ValueError(f"pixel_count must be >= 0, got {self.pixel_count}")
        # Validate pixel values
        self.pixels = [clamp_rgb(*p) for p in self.pixels]
        if len(self.pixels) != self.pixel_count:
            # Pad or trim
            while len(self.pixels) < self.pixel_count:
                self.pixels.append((0.0, 0.0, 0.0))
            self.pixels = self.pixels[: self.pixel_count]

    def to_uint8(self) -> list[Tuple[int, int, int]]:
        """Convert pixels to 0-255 integer representation."""
        return [
            (round(r * 255), round(g * 255), round(b * 255))
            for r, g, b in self.pixels
        ]


@dataclass
class ZoneOutput:
    """Output for an analog RGB+CCT zone."""

    zone_id: str
    color: RGBCCTColor = field(default_factory=RGBCCTColor)


@dataclass
class PixelFrame:
    """Complete output frame with strips and zones.

    Attributes:
        timestamp: Frame time in seconds.
        sequence: Engine-assigned logical frame sequence.
        strips: List of DigitalStrip outputs.
        zones: List of ZoneOutput for analog zones.
        metadata: Arbitrary key-value metadata.
    """

    timestamp: float
    sequence: int = 0
    strips: list[DigitalStrip] = field(default_factory=list)
    zones: list[ZoneOutput] = field(default_factory=list)
    metadata: dict[str, Any] = field(default_factory=dict)

    def __post_init__(self) -> None:
        if math.isnan(self.timestamp) or math.isinf(self.timestamp):
            raise ValueError(f"timestamp must be finite, got {self.timestamp}")
        if self.sequence < 0:
            raise ValueError(f"sequence must be >= 0, got {self.sequence}")

    def all_pixels_valid(self) -> bool:
        """Check that all pixel values are finite and in [0,1]."""
        for strip in self.strips:
            for r, g, b in strip.pixels:
                if not is_valid_rgb(r, g, b):
                    return False
        for zone in self.zones:
            c = zone.color
            if (
                not is_valid_rgb(c.r, c.g, c.b)
                or not is_valid_rgb(c.warm_white, c.cool_white, 0.0)
            ):
                return False
        return True


# Type aliases
ColorRGB = Tuple[float, float, float]
ColorRGBA = Tuple[float, float, float, float]
