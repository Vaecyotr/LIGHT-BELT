"""Audio-feature-driven bounded ripple waves."""

from __future__ import annotations

import math
import hashlib
import random
from collections.abc import Mapping
from collections import deque
from dataclasses import dataclass, replace
from typing import Any

import numpy as np

from light_engine.effects.base import BaseEffect, runtime_float, runtime_motion_interval, runtime_rgb
from light_engine.models import AudioFeatures, DigitalStrip, EffectContext, PixelFrame, RGBCCTColor, ZoneOutput


def _bounded(values: Mapping[str, Any], key: str, lower: float, upper: float) -> None:
    value = values.get(key)
    if value is None:
        return
    if type(value) not in {int, float} or not math.isfinite(float(value)):
        raise ValueError(f"{key} must be a finite number")
    if not lower <= float(value) <= upper:
        raise ValueError(f"{key} must be in [{lower}, {upper}]")


def validate_onset_ripple_params(values: Mapping[str, Any]) -> Mapping[str, Any]:
    for key, lower, upper in (
        ("onset_threshold", 0.0, 1.0),
        ("wave_speed_pps", 0.0, 1000.0),
        ("wave_width_px", 0.1, 1000.0),
        ("decay_seconds", 0.01, 60.0),
        ("floor_gain", 0.0, 1.0),
    ):
        _bounded(values, key, lower, upper)
    _validate_color(values)
    event_origin = values.get("event_origin")
    if event_origin is not None and event_origin not in {"fixed", "random"}:
        raise ValueError("event_origin must be 'fixed' or 'random'")
    propagation = values.get("propagation")
    if propagation is not None and propagation not in {"one_way", "bidirectional"}:
        raise ValueError("propagation must be 'one_way' or 'bidirectional'")
    wrap = values.get("wrap")
    if wrap is not None and type(wrap) is not bool:
        raise ValueError("wrap must be a boolean")
    return dict(values)


def _validate_color(values: Mapping[str, Any]) -> None:
    color = values.get("color")
    if color is None:
        return
    if not isinstance(color, (list, tuple)) or len(color) != 3:
        raise ValueError("color must contain exactly 3 RGB channels")
    if any(
        type(channel) not in {int, float}
        or not math.isfinite(float(channel))
        or not 0.0 <= float(channel) <= 1.0
        for channel in color
    ):
        raise ValueError("color channels must be finite numbers in [0, 1]")


@dataclass(frozen=True)
class _Wave:
    born: float
    born_motion: float
    strength: float
    origin: float
    bass: float
    high: float
    loudness: float
    color: tuple[float, float, float]
    event_id: str | None = None


class OnsetRippleEffect(BaseEffect):
    """Consume source events once and propagate independent visible waves.

    ``origin`` here is the birth point of an individual event in the logical
    path.  It is deliberately separate from the cue/compositor ``origin``
    transform, which remains responsible for orienting the completed frame.
    """

    def __init__(self, name: str = "onset_ripple", *, seed: int | None = None):
        super().__init__(name)
        # CueRenderJob seeds Python's module RNG while constructing a cue.  A
        # private seed sampled here therefore becomes cue-local and stable,
        # while direct callers can opt into an explicit seed for replay tests.
        self._seed = random.getrandbits(64) if seed is None else int(seed)
        self._waves: list[_Wave] = []
        self._previous_peak = False
        self._previous_onset = 0.0
        self._last_time: float | None = None
        self._event_index = 0
        self._input_epoch = None
        self._input_sample = -1
        self._observed_onset: float | None = None
        self._motion_history = deque()

    @staticmethod
    def _bands(audio: AudioFeatures) -> tuple[float, float]:
        bass = max(audio.bass, audio.mean_spectrum(0, 3) or 0.0)
        high = max(audio.treble, audio.mean_spectrum(10, 16) or 0.0)
        return bass, high

    def _births(self, ctx, threshold, cue_time):
        frame = ctx.audio_input
        if frame is None:
            audio = ctx.audio_features
            peak = bool(audio and audio.peak)
            onset = audio.onset if audio is not None else 0.0
            trigger = audio is not None and not audio.silence and (
                (peak and not self._previous_peak) or (onset >= threshold > self._previous_onset)
            )
            self._previous_peak, self._previous_onset = peak, onset
            if trigger:
                yield audio, max(onset, float(peak)), cue_time, None
            return

        observed = frame.observation
        if observed is None or observed.quality in {"stale", "warming", "unavailable"}:
            self._observed_onset = None
            return
        if not frame.events_eligible:
            self._observed_onset = None
            return
        if observed.source_epoch != self._input_epoch:
            self._input_epoch = observed.source_epoch
            self._input_sample = -1
            self._observed_onset = None
        cue_start = ctx.timestamp - cue_time
        earliest = 0.0 if self._last_time is not None else max(0.0, cue_time - ctx.delta_time)
        windows = {window.sample_seq: window for window in frame.windows
                   if window.source_epoch == self._input_epoch}
        if observed.quality == "fresh":
            windows.setdefault(observed.sample_seq, observed)
        accepted = {event.sample_seq: event for event in frame.events
                    if event.source_epoch == self._input_epoch}
        windows.update(accepted)
        for seq in sorted(windows):
            if seq <= self._input_sample:
                continue
            self._input_sample = seq
            window = windows[seq]
            audio = window.features
            previous = self._observed_onset
            self._observed_onset = 0.0 if audio.silence else audio.onset
            event = accepted.get(seq)
            onset = (not audio.silence and previous is not None
                     and self._observed_onset >= threshold > previous)
            if event is None and not onset:
                continue
            at = frame.timeline_time(window, ctx.timestamp)
            if at is None or not cue_start + earliest - 1e-9 <= at <= ctx.timestamp + 1e-9:
                continue
            strength = event.event_strength if event is not None else None
            if strength is None:
                strength = max(audio.onset, float(bool(event is not None and audio.peak)))
            identity = event.event_id if event is not None else f"onset:{self._input_epoch}:{seq}"
            yield audio, strength, max(0.0, at - cue_start), identity

    def _event_origin(
        self,
        ctx: EffectContext,
        event_index: int,
    ) -> float:
        """Return a deterministic event-local origin normalized to ``[0, 1)``."""

        event_origin = str(ctx.mode_parameters.get("event_origin", "fixed"))
        if event_origin == "fixed":
            return 0.0
        if event_origin != "random":
            # Validation normally catches this for authored parameters.  Keep
            # direct runtime contexts explicit rather than silently changing
            # the visual recipe.
            raise ValueError("event_origin must be 'fixed' or 'random'")
        cue_id = str(ctx.mode_parameters.get("cue_id", ""))
        digest = hashlib.sha256(
            f"{self._seed}:{cue_id}:{event_index}".encode("utf-8")
        ).digest()
        return int.from_bytes(digest[:8], "big") / float(1 << 64)

    @staticmethod
    def _distance(positions, fronts, length, wrap):
        distance = np.abs(positions - fronts[:, None])
        if wrap:
            distance %= length
            np.minimum(distance, length - distance, out=distance)
        return distance

    def process(self, ctx: EffectContext) -> PixelFrame:
        cue_time = max(0.0, float(ctx.mode_parameters.get("cue_local_time", 0.0)))
        motion = runtime_motion_interval(ctx, cue_time)
        motion_time = motion.motion_time
        if self._last_time is not None and cue_time < self._last_time:
            self.reset()
        threshold = runtime_float(ctx, "onset_threshold", 0.35)
        speed = runtime_float(ctx, "wave_speed_pps", 18.0)
        width = runtime_float(ctx, "wave_width_px", 2.0)
        decay = runtime_float(ctx, "decay_seconds", 1.5)
        floor = runtime_float(ctx, "floor_gain", 0.0)
        event_origin = str(ctx.mode_parameters.get("event_origin", "fixed"))
        propagation = str(ctx.mode_parameters.get("propagation", "one_way"))
        wrap = ctx.mode_parameters.get("wrap", False)
        if event_origin not in {"fixed", "random"}:
            raise ValueError("event_origin must be 'fixed' or 'random'")
        if propagation not in {"one_way", "bidirectional"}:
            raise ValueError("propagation must be 'one_way' or 'bidirectional'")
        if type(wrap) is not bool:
            raise ValueError("wrap must be a boolean")
        color = runtime_rgb(ctx, "color", (1.0, 0.35, 0.08))
        sampler = ctx.mode_parameters.get("color_sampler")
        floor_color = color if sampler is None else sampler.sample_current(ctx)
        if self._last_time is None or cue_time > self._last_time:
            if motion.cue_delta > 0.0 or not self._motion_history:
                self._motion_history.append(motion)
            max_age = ctx.audio_input.event_max_age_s if ctx.audio_input is not None else 0.0
            while len(self._motion_history) > 1 and self._motion_history[0].cue_time < cue_time - max_age:
                self._motion_history.popleft()
            for audio, event_strength, born, identity in self._births(ctx, threshold, cue_time):
                birth_motion = next((interval for interval in reversed(self._motion_history)
                                     if interval.previous_cue_time - 1e-9 <= born <= interval.cue_time + 1e-9), None)
                if birth_motion is None:
                    continue
                bass, high = self._bands(audio)
                loudness = audio.loudness or 0.0
                strength = min(1.0, event_strength * (0.35 + 0.35 * loudness + 0.2 * bass + 0.1 * high))
                self._event_index += 1
                event_color = color
                if sampler is not None:
                    event_ctx = replace(ctx, audio_features=audio,
                                        mode_parameters=dict(ctx.mode_parameters, cue_local_time=born))
                    event_color = sampler.sample_event(event_ctx, ("onset_ripple", identity or self._event_index))
                progress = ((born - birth_motion.previous_cue_time) / birth_motion.cue_delta
                            if birth_motion.cue_delta > 0.0 else 1.0)
                born_motion = (birth_motion.previous_motion_time
                               + max(0.0, min(1.0, progress)) * birth_motion.motion_delta)
                self._waves.append(_Wave(born, born_motion, strength,
                                         self._event_origin(ctx, self._event_index), bass, high,
                                         loudness, event_color, identity))
        self._last_time = cue_time
        targets = ctx.mode_parameters.get("strip_defs", ())
        max_length = max((target["pixel_count"] for target in targets), default=0)
        self._waves = [wave for wave in self._waves if
                       cue_time - wave.born <= decay * 8.0 and (
                           wrap or (motion_time - wave.born_motion) * speed < width + max_length * (
                               max(wave.origin, 1.0 - wave.origin) if propagation == "bidirectional"
                               else 1.0 - wave.origin
                           )
                       )]
        origins = np.array([wave.origin for wave in self._waves])
        travel = np.array([(motion_time - wave.born_motion) * speed for wave in self._waves])
        amplitudes = np.empty((len(origins), 3))
        for index, wave in enumerate(self._waves):
            decay_gain = wave.strength * math.exp(-max(0.0, cue_time - wave.born) / decay)
            amplitudes[index] = (wave.color[0] * decay_gain * (0.5 + 0.5 * wave.bass),
                                 wave.color[1] * decay_gain * (0.5 + 0.5 * wave.loudness),
                                 wave.color[2] * decay_gain * (0.5 + 0.5 * wave.high))
        strips = []
        rendered = {}
        for strip_def in targets:
            count = strip_def["pixel_count"]
            if count not in rendered:
                value = np.broadcast_to(np.asarray(floor_color) * floor, (count, 3)).copy()
                positions = np.arange(count) + 0.5
                # Bound temporary geometry arrays without truncating active waves.
                for first in range(0, len(origins), 256):
                    part = slice(first, first + 256)
                    centers = origins[part] * count
                    distance = self._distance(positions, centers + travel[part], count, wrap)
                    if propagation == "bidirectional":
                        minus = self._distance(positions, centers - travel[part], count, wrap)
                        np.minimum(distance, minus, out=distance)
                    shape = np.maximum(0, 1 - distance / width)
                    value += np.einsum("wp,wc->pc", shape, amplitudes[part])
                np.minimum(1, value * ctx.intensity, out=value)
                rendered[count] = [tuple(rgb) for rgb in value.tolist()]
            strips.append(DigitalStrip(strip_def["id"], count, list(rendered[count])))
        zones = [ZoneOutput(zone["id"], RGBCCTColor()) for zone in ctx.mode_parameters.get("zone_defs", ())]
        return PixelFrame(ctx.timestamp, ctx.sequence, strips, zones)

    def reset(self) -> None:
        self._waves.clear()
        self._previous_peak = False
        self._previous_onset = 0.0
        self._last_time = None
        self._event_index = 0
        self._input_epoch = None
        self._input_sample = -1
        self._observed_onset = None
        self._motion_history.clear()
