"""Audio-feature-driven bounded ripple waves."""

from __future__ import annotations

import math
import hashlib
import random
from collections.abc import Mapping
from collections import deque
from dataclasses import replace
from typing import Any

import numpy as np

from light_engine.effects.base import BaseEffect, runtime_float, runtime_motion_interval, runtime_rgb
from light_engine.motion import LocalPhase
from light_engine.models import AudioFeatures, AudioInputFrame, DigitalStrip, EffectContext, PixelFrame, RGBCCTColor, ZoneOutput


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


_WAVE_DTYPE = np.dtype([
    ("born", "f8"), ("born_distance", "f8"), ("origin", "f8"),
    ("width", "f8"), ("decay", "f8"), ("amplitude", "f8", (3,)),
])


def _triangle_field(count, centers, travel, widths, amplitudes, wrap, bidirectional):
    """Sum triangles by their linear segments over pixel centers.

    Each front only owns its nearest-front interval. On a ring the interval
    also ends halfway to the neighboring periodic images.
    """
    if len(centers) == 0:
        return np.zeros((count, 3))
    positive = centers + travel
    if wrap:
        positive -= count * np.floor(positive / count)
    if bidirectional:
        negative = centers - travel
        if wrap:
            negative -= count * np.floor(negative / count)
        first = np.minimum(negative, positive)
        second = np.maximum(negative, positive)
        middle = (first + second) / 2
        first_left = middle - count / 2 if wrap else np.full_like(first, -np.inf)
        second_right = middle + count / 2 if wrap else np.full_like(second, np.inf)
        cells = ((first, first_left, middle), (second, middle, second_right))
    else:
        left = positive - count / 2 if wrap else np.full_like(positive, -np.inf)
        right = positive + count / 2 if wrap else np.full_like(positive, np.inf)
        cells = ((positive, left, right),)

    ranges = []
    for front, cell_left, cell_right in cells:
        left = np.maximum(cell_left, front - widths)
        right = np.minimum(cell_right, front + widths)
        ranges.append((front, left, right, widths, amplitudes))
        if wrap:
            for shift, crosses in ((count, left <= -.5), (-count, right > count + .5)):
                if np.any(crosses):
                    ranges.append((front[crosses] + shift, left[crosses] + shift, right[crosses] + shift,
                                   widths[crosses], amplitudes[crosses]))
    if len(ranges) == 1:
        front, left, right, support, levels = ranges[0]
    else:
        front, left, right, support, levels = (np.concatenate(items) for items in zip(*ranges))

    start = np.ceil(np.clip(left - .5, 0, count)).astype(np.intp)
    pivot = np.ceil(np.clip(front - .5, 0, count)).astype(np.intp)
    end = np.ceil(np.clip(right - .5, 0, count)).astype(np.intp)
    active = start < end
    # A clipped triangle changes its slope at the start, front and end.
    # The clip preserves their order, including coincident breakpoints.
    begin, center, finish = start[active], pivot[active], end[active]
    indices = np.concatenate((begin, center, finish))
    inverse_width = 1 / support[active]
    front = front[active]
    levels = levels[active]
    pixels = np.arange(count) + .5
    values = np.empty((count, 3))
    # Consume the slope and constant changes before reusing the same buffer.
    changes = np.empty((3, len(front)))
    for channel, weights in enumerate(levels.T):
        slope_weight = weights * inverse_width
        changes[0] = changes[2] = slope_weight
        changes[1] = -2 * slope_weight
        slope = np.bincount(indices, weights=changes.ravel(), minlength=count + 1)
        offset = front * slope_weight
        changes[0] = weights - offset
        changes[1] = 2 * offset
        changes[2] = -weights - offset
        constant = np.bincount(indices, weights=changes.ravel(), minlength=count + 1)
        values[:, channel] = slope[:-1].cumsum() * pixels + constant[:-1].cumsum()

    # Finite support gives exact black outside the sum even if a floating-point
    # cancellation leaves a residual at a breakpoint.
    coverage = np.bincount(begin, minlength=count + 1) - np.bincount(finish, minlength=count + 1)
    values[coverage[:-1].cumsum() == 0] = 0
    return np.maximum(0.0, values)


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
        self._waves = np.empty(0, dtype=_WAVE_DTYPE)
        self._last_time: float | None = None
        self._event_index = 0
        self._input_epoch = None
        self._input_sample = -1
        self._observed_onset: float | None = None
        self._motion_history = deque()
        self._distance_phase = LocalPhase()
        self._birth_config = None
        self._propagation = None

    @staticmethod
    def _bands(audio: AudioFeatures) -> tuple[float, float]:
        bass = max(audio.bass, audio.mean_spectrum(0, 3) or 0.0)
        high = max(audio.treble, audio.mean_spectrum(10, 16) or 0.0)
        return bass, high

    def _births(self, ctx, threshold, cue_time):
        frame = ctx.audio_input
        if frame is None:
            self._observed_onset = None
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
        windows = {window.sample_seq: window for window in frame.event_windows
                   if window.source_epoch == self._input_epoch}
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

    def process(self, ctx: EffectContext) -> PixelFrame:
        cue_time = max(0.0, float(ctx.mode_parameters.get("cue_local_time", 0.0)))
        motion = runtime_motion_interval(ctx, cue_time)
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
        structure = propagation, wrap
        if self._propagation != structure:
            self._waves = np.empty(0, dtype=_WAVE_DTYPE)
            self._propagation = structure
        initial_distance = self._distance_phase.value
        distance = self._distance_phase.advance(motion.motion_time, speed)
        birth_config = (replace(ctx, audio_input=None), width, decay, color)
        if self._last_time is None or cue_time > self._last_time:
            interval_start = self._last_time if self._last_time is not None else motion.previous_cue_time
            self._motion_history.append((interval_start, cue_time, initial_distance, distance,
                                         self._birth_config or birth_config))
            max_age = ctx.audio_input.event_max_age_s if ctx.audio_input is not None else 0.0
            while len(self._motion_history) > 1 and self._motion_history[0][1] < cue_time - max_age:
                self._motion_history.popleft()
            born_waves = []
            for audio, event_strength, born, identity in self._births(ctx, threshold, cue_time):
                interval = next((item for item in reversed(self._motion_history)
                                 if item[0] - 1e-9 <= born <= item[1] + 1e-9), None)
                if interval is None:
                    continue
                start, end, previous_distance, end_distance, prior_config = interval
                sample_ctx, birth_width, birth_decay, event_color = (
                    birth_config if born >= cue_time - 1e-9 else prior_config)
                bass, high = self._bands(audio)
                loudness = audio.loudness or 0.0
                strength = min(1.0, event_strength * (0.35 + 0.35 * loudness + 0.2 * bass + 0.1 * high))
                self._event_index += 1
                event_sampler = sample_ctx.mode_parameters.get("color_sampler")
                if event_sampler is not None:
                    event_ctx = replace(sample_ctx, audio_input=AudioInputFrame(features=audio),
                                        mode_parameters=dict(sample_ctx.mode_parameters, cue_local_time=born))
                    event_color = event_sampler.sample_event(event_ctx, ("onset_ripple", identity or self._event_index))
                fraction = min(1.0, max(0.0, (born - start) / (end - start))) if end > start else 1.0
                born_distance = previous_distance + fraction * (end_distance - previous_distance)
                tint = (.5 + .5 * bass, .5 + .5 * loudness, .5 + .5 * high)
                amplitude = tuple(channel * strength * weight for channel, weight in zip(event_color, tint))
                born_waves.append((born, born_distance, self._event_origin(sample_ctx, self._event_index),
                                   birth_width, birth_decay, amplitude))
            if born_waves:
                self._waves = np.concatenate((self._waves, np.array(born_waves, dtype=_WAVE_DTYPE)))
        self._birth_config = birth_config
        self._last_time = cue_time
        targets = ctx.mode_parameters.get("strip_defs", ())
        max_length = max((target["pixel_count"] for target in targets), default=0)
        travel = distance - self._waves["born_distance"]
        age = cue_time - self._waves["born"]
        active = age <= self._waves["decay"] * 8.0
        if not wrap:
            origin = self._waves["origin"]
            furthest = np.maximum(origin, 1.0 - origin) if propagation == "bidirectional" else 1.0 - origin
            active &= travel < self._waves["width"] + max_length * furthest
        if not np.all(active):
            self._waves = self._waves[active]
            travel, age = travel[active], age[active]
        ages = np.maximum(age, 0.0)
        amplitudes = self._waves["amplitude"] * np.exp(-ages / self._waves["decay"])[:, None]
        strips = []
        rendered = {}
        for strip_def in targets:
            count = strip_def["pixel_count"]
            if count not in rendered:
                value = _triangle_field(count, self._waves["origin"] * count, travel, self._waves["width"], amplitudes,
                                        wrap, propagation == "bidirectional")
                value += np.asarray(floor_color) * floor
                np.minimum(1, value * ctx.intensity, out=value)
                rendered[count] = [tuple(rgb) for rgb in value.tolist()]
            strips.append(DigitalStrip(strip_def["id"], count, list(rendered[count])))
        zones = [ZoneOutput(zone["id"], RGBCCTColor()) for zone in ctx.mode_parameters.get("zone_defs", ())]
        return PixelFrame(ctx.timestamp, ctx.sequence, strips, zones)

    def reset(self) -> None:
        self._waves = np.empty(0, dtype=_WAVE_DTYPE)
        self._last_time = None
        self._event_index = 0
        self._input_epoch = None
        self._input_sample = -1
        self._observed_onset = None
        self._motion_history.clear()
        self._distance_phase.reset()
        self._birth_config = None
        self._propagation = None
