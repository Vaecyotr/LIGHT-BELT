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
from light_engine.models import AudioInputFrame, DigitalStrip, EffectContext, PixelFrame, RGBCCTColor, ZoneOutput
from light_engine.motion import LocalPhase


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
        self._phase = LocalPhase()
        self._last_window = None

    def process(self, ctx: EffectContext) -> PixelFrame:
        rate = runtime_float(ctx, "steps_per_second", 10.0)
        direction = runtime_str(ctx, "direction", "forward")
        validate_history_stream_params({
            "steps_per_second": rate, "direction": direction,
            "sample_gain_source": runtime_param(ctx, "sample_gain_source", None),
            "color": runtime_rgb(ctx, "color", (1.0, 1.0, 1.0)),
        })
        cue_time = max(0.0, float(ctx.mode_parameters.get("cue_local_time", ctx.timestamp)))
        cue_duration = ctx.mode_parameters.get("cue_duration")
        if self._last_cue_time is not None and cue_time < self._last_cue_time:
            self.reset()
        motion = runtime_motion_interval(ctx, cue_time)
        before = self._phase.value
        position = self._phase.advance(motion.motion_time, rate)
        current_step = math.floor(position + 1e-12)
        previous_time = 0.0 if self._last_cue_time is None else self._last_cue_time
        previous = self._last_context
        offset = ctx.timestamp - cue_time
        audio_windows = self._audio_windows(ctx)
        windows = iter(audio_windows)
        upcoming = next(windows, None)
        audio = None

        def sample(step):
            nonlocal upcoming, audio
            fraction = min(1.0, max(0.0, (step - before) / (position - before))) if position > before else 0.0
            due = round(previous_time + fraction * (cue_time - previous_time), 12)
            while upcoming is not None and upcoming[0] <= due + offset + 1e-12:
                audio = upcoming
                upcoming = next(windows, None)
            sample_ctx = previous if previous is not None and due < cue_time - 1e-12 else ctx
            gain_source = runtime_param(sample_ctx, "sample_gain_source", None)
            timeline = runtime_param(sample_ctx, "color_timeline", None)
            if ctx.motion is None and ctx.speed == 0.0:
                timeline = None
            sampler = sample_ctx.mode_parameters.get("color_sampler")
            source = sampler.spec.type if sampler is not None else None
            if source in {"video_average", "video_dominant"}:
                video = self._video_at(due, cue_time, ctx, previous)
                if video is None:
                    return None
                sample_ctx = replace(sample_ctx, video_features=video.video_features,
                                     video_color_weight=video.video_color_weight)
            if source in {"audio_spectrum_palette", "dominant_frequency_palette"} or gain_source not in {None, "cue_progress"}:
                if audio is not None and due + offset < audio[1] - 1e-12:
                    sample_ctx = replace(sample_ctx, audio_input=AudioInputFrame(features=audio[2].features))
                elif (abs(due - cue_time) > 1e-12 or not ctx.audio_input
                      or ctx.audio_input.observation is not None or ctx.audio_features is None):
                    return None
            if sampler is not None:
                sample_ctx = replace(sample_ctx, mode_parameters=dict(sample_ctx.mode_parameters, cue_local_time=due))
                rgb = sampler.sample_position(sample_ctx, 0.0 if direction == "forward" else 1.0)
            elif timeline is not None:
                rgb = evaluate_rgb_linear_timeline(timeline, due)
            else:
                rgb = runtime_rgb(sample_ctx, "color", (1.0, 1.0, 1.0))
            if gain_source == "cue_progress" and cue_duration is not None:
                step_gain = max(0.0, min(1.0, due / cue_duration))
            else:
                step_gain = 1.0 if gain_source is None else ScalarSource(gain_source).sample_optional(sample_ctx)
                if step_gain is None:
                    return None
                # Without a Show cue, use the progress supplied by the caller.
                if gain_source == "cue_progress" and cue_time > 0.0:
                    step_gain *= due / cue_time
            return tuple(channel * step_gain for channel in rgb)

        targets = ctx.mode_parameters.get("strip_defs", ())
        first_retained = min(
            (max(self._last_steps.get(str(target["id"]), -1) + 1,
                 current_step - int(target["pixel_count"]) + 1) for target in targets),
            default=current_step + 1,
        )
        samples = {step: sample(step) for step in range(first_retained, current_step + 1)}
        strips = []
        active_ids = set()
        for strip_def in targets:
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
                new_samples = [samples[step] for step in range(first_step, current_step + 1)]
                retained = count - len(new_samples)
                if direction == "forward":
                    history = list(reversed(new_samples)) + history[:retained]
                else:
                    history = history[len(new_samples):] + new_samples
                self._last_steps[strip_id] = current_step
            self._histories[strip_id] = history
            strips.append(DigitalStrip(strip_id, count, [rgb if rgb is not None else _BLACK for rgb in history]))

        for stale_id in set(self._histories) - active_ids:
            self._histories.pop(stale_id)
            self._last_steps.pop(stale_id, None)
        self._last_cue_time = cue_time
        # Only the preceding render's inputs are needed: every intervening due
        # slot is consumed now, and path storage bounds even a very large gap.
        self._last_context = replace(ctx, audio_input=None, mode_parameters=dict(ctx.mode_parameters))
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

    def _audio_windows(self, ctx):
        frame = ctx.audio_input
        if frame is None:
            self._last_window = None
            return ()
        latest = frame.observation
        windows = {(item.source_epoch, item.sample_seq): item for item in frame.windows}
        if latest is not None and latest.quality in {"fresh", "held"} and frame.features is not None:
            windows.setdefault((latest.source_epoch, latest.sample_seq), latest)
        timed = []
        for item in windows.values():
            if latest is not None and item.source_epoch != latest.source_epoch:
                continue
            validity = frame.timeline_interval(item, ctx.timestamp)
            if validity is not None:
                timed.append((*validity, item))
        timed.sort(key=lambda item: (item[0], item[2].sample_seq))
        previous = self._last_window
        self._last_window = timed[-1][2] if timed else None
        if previous is not None and (previous.source_epoch, previous.sample_seq) not in windows:
            validity = frame.timeline_interval(previous, ctx.timestamp)
            if validity is not None:
                start, end = validity
                if latest is None or latest.source_epoch != previous.source_epoch:
                    end = min(end, timed[0][0] if timed else ctx.timestamp)
                if end > start:
                    timed.append((start, end, previous))
                    timed.sort(key=lambda item: (item[0], item[2].sample_seq))
                    if self._last_window is None and end > ctx.timestamp:
                        self._last_window = previous
        return timed

    def reset(self) -> None:
        self._histories.clear()
        self._last_steps.clear()
        self._last_cue_time = None
        self._last_context = None
        self._last_window = None
        self._phase.reset()
