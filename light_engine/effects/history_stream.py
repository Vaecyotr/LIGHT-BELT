"""Fixed-rate color samples advected through one-dimensional logical paths."""

from __future__ import annotations

import math
from collections.abc import Mapping
from dataclasses import replace
from typing import Any

from light_engine.color import evaluate_rgb_linear_timeline
from light_engine.effects.base import (
    BaseEffect,
    apply_common_intensity,
    runtime_float,
    runtime_motion_interval,
    runtime_param,
    runtime_rgb,
    runtime_str,
)
from light_engine.effects.scalar_source import ScalarSource, validate_scalar_source
from light_engine.models import DigitalStrip, EffectContext, PixelFrame, RGBCCTColor, ZoneOutput
from light_engine.motion import MotionInterval


_BLACK = (0.0, 0.0, 0.0)


def _finite_number(
    values: Mapping[str, Any],
    key: str,
    *,
    minimum: float,
    maximum: float,
) -> None:
    value = values.get(key)
    if value is None:
        return
    if type(value) not in {int, float} or not math.isfinite(float(value)):
        raise ValueError(f"{key} must be a finite number")
    if not minimum <= float(value) <= maximum:
        raise ValueError(f"{key} must be in [{minimum}, {maximum}]")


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


def validate_history_stream_params(values: Mapping[str, Any]) -> Mapping[str, Any]:
    """Validate the small authored contract of the native history primitive."""

    _finite_number(values, "steps_per_second", minimum=0.001, maximum=1000.0)
    direction = values.get("direction")
    if direction is not None and direction not in {"forward", "reverse"}:
        raise ValueError("direction must be 'forward' or 'reverse'")
    source = values.get("sample_gain_source")
    if source is not None:
        validate_scalar_source(source, field_name="sample_gain_source")
    _validate_color(values)
    return dict(values)


class HistoryStreamEffect(BaseEffect):
    """Store RGB at insertion time and distinguish unknown slots from sampled black."""

    def __init__(self, name: str = "history_stream"):
        super().__init__(name)
        self._histories: dict[str, list[tuple[float, float, float] | None]] = {}
        self._last_steps: dict[str, int] = {}
        self._last_cue_time: float | None = None
        self._last_context: EffectContext | None = None
        self._last_audio_key = None
        self._audio_known_from: float | None = None
        self._last_audio_known_from: float | None = None
        self._last_color = None

    def process(self, ctx: EffectContext) -> PixelFrame:
        steps_per_second = runtime_float(ctx, "steps_per_second", 10.0)
        direction = runtime_str(ctx, "direction", "forward")
        gain_source = runtime_param(ctx, "sample_gain_source", None)
        color_timeline = runtime_param(ctx, "color_timeline", None)
        if ctx.motion is None and ctx.speed == 0.0:
            color_timeline = None
        color = runtime_rgb(ctx, "color", (1.0, 1.0, 1.0))
        validate_history_stream_params({"steps_per_second": steps_per_second, "direction": direction,
                                        "sample_gain_source": gain_source, "color": color})
        cue_time = float(ctx.mode_parameters.get("cue_local_time", ctx.timestamp))
        if not math.isfinite(cue_time):
            raise ValueError("history_stream cue_local_time must be finite")
        cue_time = max(0.0, cue_time)
        if self._last_cue_time is not None and cue_time < self._last_cue_time:
            self.reset()
        motion = runtime_motion_interval(ctx, cue_time)
        position = motion.motion_time * steps_per_second
        if not math.isfinite(position):
            raise ValueError("history_stream step position must be finite")
        current_step = math.floor(position + 1e-12)

        sampler = ctx.mode_parameters.get("color_sampler")
        source = sampler.spec.type if sampler is not None else None
        video_live = source in {"video_average", "video_dominant"}
        audio_color = source in {"audio_spectrum_palette", "dominant_frequency_palette"}
        audio_gain = gain_source not in {None, "cue_progress"}
        observation = ctx.audio_input.observation if ctx.audio_input is not None else None
        audio_key = ((observation.source_epoch, observation.sample_seq) if observation is not None
                     else id(ctx.audio_features))
        if audio_key != self._last_audio_key:
            observed_at = (ctx.audio_input.timeline_time(observation, ctx.timestamp)
                           if observation is not None else None)
            offset = ctx.timestamp - cue_time
            self._audio_known_from = max(cue_time, observed_at - offset) if observed_at is not None else cue_time
        previous = self._last_context
        color_changed = (sampler is None and color_timeline is None and self._last_color is not None
                         and color != self._last_color)

        def sample(step):
            due = self._step_time(step, steps_per_second, motion)
            if color_changed and due < cue_time - 1e-12:
                return None
            sample_ctx = ctx
            if video_live:
                sample_ctx = self._video_at(due, cue_time, ctx, previous)
                if sample_ctx is None:
                    return None
            audio_ctx = None
            if audio_color or audio_gain:
                audio_ctx = self._audio_at(due, cue_time, ctx, previous)
                if audio_ctx is None:
                    return None
                if audio_color:
                    sample_ctx = replace(sample_ctx, audio_features=audio_ctx.audio_features)
            if sampler is not None:
                if source == "timeline":
                    sample_ctx = replace(sample_ctx, mode_parameters=dict(ctx.mode_parameters, cue_local_time=due))
                rgb = sampler.sample_position(sample_ctx, 0.0 if direction == "forward" else 1.0)
            elif color_timeline is not None:
                rgb = evaluate_rgb_linear_timeline(color_timeline, due)
            else:
                rgb = color
            step_gain = (1.0 if gain_source is None else
                         ScalarSource(gain_source).sample_optional(audio_ctx if audio_gain else ctx))
            if step_gain is None:
                return None
            if gain_source == "cue_progress" and cue_time > 0.0:
                step_gain *= due / cue_time
            return tuple(channel * step_gain for channel in rgb)

        strips = []
        active_ids = set()
        for strip_def in ctx.mode_parameters.get("strip_defs", ()):
            strip_id = str(strip_def["id"])
            count = int(strip_def["pixel_count"])
            if count <= 0:
                raise ValueError("history_stream requires every logical path to be non-empty")
            active_ids.add(strip_id)
            history = self._histories.get(strip_id, [])
            if len(history) != count:
                if direction == "forward":
                    history = (history[:count] + [None] * count)[:count]
                else:
                    history = ([None] * count + history[-count:])[-count:]
            last_step = self._last_steps.get(strip_id, -1)
            if current_step > last_step:
                first_step = max(last_step + 1, current_step - count + 1)
                samples = [sample(step) for step in range(first_step, current_step + 1)]
                retained = count - len(samples)
                if direction == "forward":
                    history = list(reversed(samples)) + history[:retained]
                else:
                    history = history[len(samples):] + samples
                self._last_steps[strip_id] = current_step
            self._histories[strip_id] = history
            strips.append(DigitalStrip(strip_id, count, [rgb if rgb is not None else _BLACK for rgb in history]))

        for stale_id in set(self._histories) - active_ids:
            self._histories.pop(stale_id)
            self._last_steps.pop(stale_id, None)
        self._last_cue_time = cue_time
        # Only the preceding render's inputs are needed: every intervening due
        # slot is consumed now, and path storage bounds even a very large gap.
        self._last_context = replace(ctx, mode_parameters=dict(ctx.mode_parameters))
        self._last_audio_key = audio_key
        self._last_audio_known_from = self._audio_known_from
        self._last_color = color
        zones = [ZoneOutput(zone_id=zone["id"], color=RGBCCTColor())
                 for zone in ctx.mode_parameters.get("zone_defs", ())]
        return apply_common_intensity(PixelFrame(ctx.timestamp, ctx.sequence, strips, zones), ctx.intensity)

    @staticmethod
    def _video_at(due, cue_time, ctx, previous):
        global_due = due + ctx.timestamp - cue_time
        for candidate in (ctx, previous):
            if candidate is None or candidate.video_features is None:
                continue
            if candidate is previous and ctx.video_features is None and due >= cue_time - 1e-12:
                continue
            window = candidate.video_input
            if window is None:
                # Direct callers without owner evidence know only this instant.
                if candidate is ctx and abs(due - cue_time) <= 1e-12 and candidate.video_color_weight > 0:
                    return candidate
                continue
            if global_due < window.valid_from_s - 1e-12 or global_due >= window.valid_until_s - 1e-12:
                continue
            return replace(candidate, video_color_weight=window.weight_at(max(global_due, window.valid_from_s)))
        return None

    def _audio_at(self, due, cue_time, ctx, previous):
        for candidate in (ctx, previous):
            if candidate is None or candidate.audio_features is None:
                continue
            frame = candidate.audio_input
            observation = frame.observation if frame is not None else None
            if observation is None:
                if candidate is ctx and abs(due - cue_time) <= 1e-12:
                    return candidate
                continue
            if observation.quality not in {"fresh", "held"}:
                continue
            if candidate is previous:
                current = ctx.audio_input.observation if ctx.audio_input is not None else None
                changed = (current is not None and
                           (current.source_epoch, current.sample_seq) !=
                           (observation.source_epoch, observation.sample_seq))
                # A source replacement or explicit loss revokes the old hold
                # from the transition onward, while earlier due slots remain valid.
                if changed and due >= self._audio_known_from - 1e-12:
                    continue
                if ctx.audio_features is None and due >= cue_time - 1e-12:
                    continue
            start = (self._audio_known_from if candidate is ctx else
                     self._last_audio_known_from)
            if start is None or due < start - 1e-12:
                continue
            # Use the current monotonic anchor for old snapshots too. A media
            # pause must not turn an expired real-time observation fresh again.
            now = ctx.audio_input.polled_ns if ctx.audio_input is not None else None
            if frame.valid_until_ns is not None and now is not None:
                until = cue_time + (frame.valid_until_ns - now) / 1e9
                if due < until - 1e-12:
                    return candidate
            elif candidate is ctx and abs(due - cue_time) <= 1e-12:
                return candidate
        return None

    @staticmethod
    def _step_time(step: int, rate: float, motion: MotionInterval) -> float:
        if motion.motion_delta <= 0.0:
            return motion.previous_cue_time
        fraction = (step / rate - motion.previous_motion_time) / motion.motion_delta
        return motion.previous_cue_time + min(1.0, max(0.0, fraction)) * motion.cue_delta

    def reset(self) -> None:
        self._histories.clear()
        self._last_steps.clear()
        self._last_cue_time = None
        self._last_context = None
        self._last_audio_key = None
        self._audio_known_from = None
        self._last_audio_known_from = None
        self._last_color = None
