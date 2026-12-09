"""Target-scoped show rendering and deterministic frame composition."""

from __future__ import annotations

import math
import random
from dataclasses import dataclass, replace
from hashlib import sha256
from types import MappingProxyType
from typing import Any, Callable, Iterable, Mapping, Sequence

from light_engine.color import evaluate_rgb_linear_timeline, rgb_to_rgbcct
from light_engine.effects.base import BaseEffect, create_effect, get_effect_registration
from light_engine.mapping import Layout, ZoneDef
from light_engine.mapping.virtual import VirtualPath
from light_engine.motion import CueMotionClock
from light_engine.models import (
    ColorRGB,
    DigitalStrip,
    EffectContext,
    PixelFrame,
    RGBCCTColor,
    ZoneOutput,
)
from light_engine.show.adaptive_selector import AdaptiveEffectSelector, fixed_decision
from light_engine.show.audio_modulation import CueAudioModulator
from light_engine.show.color_source import ColorSampler
from light_engine.show.parameter_modulation import CueParameterModulator
from light_engine.show.models import (
    BrightnessTrackSpec,
    Cue,
    ShowDefinition,
    TargetSelector,
    VirtualPathSpec,
)


@dataclass(frozen=True)
class ResolvedTarget:
    """Immutable selected target view for one authored cue."""

    selector: TargetSelector
    analog_zones: tuple[ZoneDef, ...] = ()
    digital_strips: tuple[ZoneDef, ...] = ()
    virtual_path: VirtualPath | None = None
    authored_path: VirtualPathSpec | None = None


@dataclass(frozen=True)
class DigitalContribution:
    """Sparse digital contribution.

    ``None`` pixels are absent/no contribution. RGB tuples, including
    ``(0, 0, 0)``, are explicit participating values.
    """

    strip_id: str
    source_start: int
    pixels: tuple[ColorRGB | None, ...]


@dataclass(frozen=True)
class AnalogContribution:
    """Explicit analog RGB+CCT contribution for one zone."""

    zone_id: str
    color: RGBCCTColor


@dataclass(frozen=True)
class FrameContribution:
    """Typed contribution emitted by one cue/effect render."""

    cue_id: str
    priority: int
    declaration_index: int
    blend: str
    timestamp: float
    sequence: int
    weight: float = 1.0
    digital: tuple[DigitalContribution, ...] = ()
    analog: tuple[AnalogContribution, ...] = ()


@dataclass(frozen=True)
class _BranchRenderJob:
    """One bounded branch plus its visibility and simulation policy."""

    release_progress: float
    lifecycle: str
    job: "CueRenderJob"


@dataclass(frozen=True)
class ResolvedBrightnessTrack:
    """One brightness track expanded to concrete logical target IDs."""

    spec: BrightnessTrackSpec
    analog_zone_ids: tuple[str, ...] = ()
    digital_strip_ids: tuple[str, ...] = ()


class TargetResolver:
    """Resolve Phase 11 target selectors into concrete logical definitions."""

    def __init__(
        self,
        analog_zones: Iterable[ZoneDef],
        digital_strips: Iterable[ZoneDef],
        *,
        analog_groups: Mapping[str, Iterable[str]] | None = None,
        digital_groups: Mapping[str, Iterable[str]] | None = None,
        virtual_paths: Iterable[VirtualPath] = (),
    ):
        self._analog_order = tuple(analog_zones)
        self._digital_order = tuple(digital_strips)
        self._analog_by_id = {zone.id: zone for zone in self._analog_order}
        self._digital_by_id = {strip.id: strip for strip in self._digital_order}
        self._analog_groups = {
            group_id: tuple(member_ids)
            for group_id, member_ids in (analog_groups or {}).items()
        }
        self._digital_groups = {
            group_id: tuple(member_ids)
            for group_id, member_ids in (digital_groups or {}).items()
        }
        self._virtual_by_id = {path.id: path for path in virtual_paths}
        self._authored_virtual_by_id: dict[str, VirtualPathSpec] = {}

    def register_authored_paths(self, paths: Iterable[VirtualPathSpec]) -> None:
        """Attach validated logical paths from one Show v2 definition."""
        self._authored_virtual_by_id = {path.id: path for path in paths}

    @classmethod
    def from_layout(
        cls,
        layout: Layout,
        *,
        analog_groups: Mapping[str, Iterable[str]] | None = None,
        digital_groups: Mapping[str, Iterable[str]] | None = None,
    ) -> "TargetResolver":
        return cls(
            layout.zones,
            layout.strips,
            analog_groups=analog_groups,
            digital_groups=digital_groups,
            virtual_paths=layout.virtual_paths,
        )

    def resolve(self, selector: TargetSelector) -> ResolvedTarget:
        kind = selector.kind
        if kind == "analog_zone":
            return ResolvedTarget(selector, analog_zones=(self._analog(selector.id),))
        if kind == "digital_strip":
            return ResolvedTarget(selector, digital_strips=(self._digital(selector.id),))
        if kind == "digital_set":
            return ResolvedTarget(
                selector,
                digital_strips=tuple(self._digital(strip_id) for strip_id in selector.ids),
            )
        if kind == "analog_group":
            return ResolvedTarget(selector, analog_zones=self._resolve_analog_group(selector))
        if kind == "digital_group":
            return ResolvedTarget(selector, digital_strips=self._resolve_digital_group(selector))
        if kind == "virtual_path":
            if selector.id in self._authored_virtual_by_id:
                authored = self._authored_virtual_by_id[selector.id]
                zones = tuple(
                    self._analog(member.id)
                    for member in authored.targets
                    if member.kind == "analog_zone"
                )
                strips = tuple(
                    self._digital(member.id)
                    for member in authored.targets
                    if member.kind == "digital_strip"
                )
                return ResolvedTarget(
                    selector,
                    analog_zones=zones,
                    digital_strips=strips,
                    authored_path=authored,
                )
            path = self._virtual(selector.id)
            strip_ids = tuple(dict.fromkeys(segment.strip_id for segment in path.segments))
            strips = tuple(self._digital(strip_id) for strip_id in strip_ids)
            return ResolvedTarget(selector, digital_strips=strips, virtual_path=path)
        if kind == "all_analog":
            return ResolvedTarget(selector, analog_zones=self._analog_order)
        if kind == "all_digital":
            return ResolvedTarget(selector, digital_strips=self._digital_order)
        if kind == "all":
            return ResolvedTarget(
                selector,
                analog_zones=self._analog_order,
                digital_strips=self._digital_order,
            )
        raise ValueError(f"unknown target kind {kind!r}")

    def release_progress(self, path_id: str, target_id: str) -> float:
        """Return deterministic cue progress when one logical member completes."""
        path = self._authored_virtual_by_id.get(path_id)
        if path is None:
            raise KeyError(f"unknown authored virtual path {path_id!r}")
        weights: list[int] = []
        for member in path.targets:
            if member.kind == "digital_strip":
                weights.append(self._digital(member.id).pixel_count)
            else:
                weights.append(1)
        total = sum(weights)
        cursor = 0
        for member, weight in zip(path.targets, weights):
            start = cursor
            cursor += weight
            if member.id == target_id:
                end = cursor
                if path.origin == "start":
                    return end / total
                if path.origin == "end":
                    return (total - start) / total
                midpoint = total / 2.0
                if path.origin == "center":
                    return max(abs(start - midpoint), abs(end - midpoint)) / midpoint
                # edges: both ends advance inward; a member completes when
                # its point farthest from either edge has been reached.
                if start <= midpoint <= end:
                    return 1.0
                inner_distance = min(end, total - start)
                return inner_distance / midpoint
        raise KeyError(f"target {target_id!r} is not a member of path {path_id!r}")

    def _analog(self, zone_id: str | None) -> ZoneDef:
        if zone_id not in self._analog_by_id:
            raise KeyError(f"unknown analog zone {zone_id!r}")
        return self._analog_by_id[zone_id]

    def _digital(self, strip_id: str | None) -> ZoneDef:
        if strip_id not in self._digital_by_id:
            raise KeyError(f"unknown digital strip {strip_id!r}")
        return self._digital_by_id[strip_id]

    def _virtual(self, path_id: str | None) -> VirtualPath:
        if path_id not in self._virtual_by_id:
            raise KeyError(f"unknown virtual path {path_id!r}")
        return self._virtual_by_id[path_id]

    def _resolve_analog_group(self, selector: TargetSelector) -> tuple[ZoneDef, ...]:
        ids = selector.ids or self._analog_groups.get(selector.id or "", ())
        return tuple(self._analog(zone_id) for zone_id in ids)

    def _resolve_digital_group(self, selector: TargetSelector) -> tuple[ZoneDef, ...]:
        ids = selector.ids or self._digital_groups.get(selector.id or "", ())
        return tuple(self._digital(strip_id) for strip_id in ids)


def black_base_frame(
    *,
    timestamp: float,
    sequence: int,
    analog_zones: Iterable[ZoneDef],
    digital_strips: Iterable[ZoneDef],
    metadata: Mapping[str, Any] | None = None,
) -> PixelFrame:
    """Create the explicit black base frame used by show composition."""

    return PixelFrame(
        timestamp=timestamp,
        sequence=sequence,
        strips=[
            DigitalStrip(
                strip_id=strip.id,
                pixel_count=strip.pixel_count,
                pixels=[(0.0, 0.0, 0.0)] * strip.pixel_count,
            )
            for strip in digital_strips
        ],
        zones=[
            ZoneOutput(zone_id=zone.id, color=RGBCCTColor())
            for zone in analog_zones
        ],
        metadata=dict(metadata or {}),
    )


def make_scoped_context(
    ctx: EffectContext,
    resolved: ResolvedTarget,
    *,
    cue: Cue | None = None,
    declaration_index: int | None = None,
) -> EffectContext:
    """Return an immutable per-target context view for one effect render."""

    if resolved.authored_path is not None:
        pixel_count = 0
        for member in resolved.authored_path.targets:
            if member.kind == "digital_strip":
                pixel_count += next(strip.pixel_count for strip in resolved.digital_strips if strip.id == member.id)
            else:
                pixel_count += 1
        strip_defs = (
            MappingProxyType(
                {
                    "id": _virtual_strip_id(resolved.authored_path.id),
                    "pixel_count": pixel_count,
                    "video_zone": "center",
                    "direction": "forward",
                }
            ),
        )
        zone_defs = ()
    elif resolved.virtual_path is None:
        strip_defs = tuple(_strip_def(strip) for strip in resolved.digital_strips)
        zone_defs = tuple(_zone_def(zone) for zone in resolved.analog_zones)
    else:
        strip_defs = (
            MappingProxyType(
                {
                    "id": _virtual_strip_id(resolved.virtual_path.id),
                    "pixel_count": resolved.virtual_path.total_length,
                    "video_zone": "center",
                    "direction": "forward",
                }
            ),
        )
        zone_defs = tuple(_zone_def(zone) for zone in resolved.analog_zones)
    mode_parameters = dict(ctx.mode_parameters)
    mode_parameters.update(
        {
            "strip_defs": strip_defs,
            "zone_defs": zone_defs,
            "target": resolved.selector,
        }
    )
    if cue is not None:
        mode_parameters.update(dict(cue.effect.parameters))
        mode_parameters["origin"] = cue.origin
        mode_parameters["cue_id"] = cue.id
        mode_parameters["priority"] = cue.priority
        mode_parameters["blend"] = cue.transition.blend
        mode_parameters["show_time"] = ctx.timestamp
        cue_time = ctx.timestamp - cue.start
        cue_duration = cue.end - cue.start
        mode_parameters["cue_local_time"] = cue_time
        mode_parameters["cue_duration"] = cue_duration
        mode_parameters["cue_progress"] = max(0.0, min(1.0, cue_time / cue_duration))
        if cue.color.mode == "solid":
            mode_parameters["color"] = cue.color.color
        elif cue.color.mode == "palette":
            elapsed = max(0.0, ctx.timestamp - cue.start)
            mode_parameters["color"] = cue.color.palette[int(elapsed) % len(cue.color.palette)]
            mode_parameters["palette"] = cue.color.palette
    if declaration_index is not None:
        mode_parameters["declaration_index"] = declaration_index
    return replace(ctx, mode_parameters=MappingProxyType(mode_parameters))


def frame_to_contribution(
    frame: PixelFrame,
    *,
    resolved: ResolvedTarget,
    cue_id: str,
    priority: int,
    declaration_index: int,
    blend: str,
    weight: float = 1.0,
) -> FrameContribution:
    """Convert an effect frame into target-scoped typed contributions."""

    if blend not in {"replace", "add"}:
        raise ValueError(f"unsupported V1 blend mode {blend!r}")
    weight = _validate_weight(weight)
    if resolved.authored_path is not None:
        digital, analog = _authored_path_contributions(frame, resolved)
    elif resolved.virtual_path is None:
        digital = tuple(
            DigitalContribution(
                strip_id=strip.strip_id,
                source_start=0,
                pixels=tuple(_validate_rgb(pixel, "digital contribution") for pixel in strip.pixels),
            )
            for strip in frame.strips
        )
        analog = tuple(
            AnalogContribution(zone_id=zone.zone_id, color=_copy_rgbcct(zone.color))
            for zone in frame.zones
        )
    else:
        digital = _virtual_frame_to_digital(frame, resolved.virtual_path)
        analog = tuple(
            AnalogContribution(zone_id=zone.zone_id, color=_copy_rgbcct(zone.color))
            for zone in frame.zones
        )
    return FrameContribution(
        cue_id=cue_id,
        priority=priority,
        declaration_index=declaration_index,
        blend=blend,
        timestamp=frame.timestamp,
        sequence=frame.sequence,
        weight=weight,
        digital=digital,
        analog=analog,
    )


def compose_frame(base: PixelFrame, contributions: Iterable[FrameContribution]) -> PixelFrame:
    """Compose contributions over ``base`` without mutating any input values."""

    strips = {
        strip.strip_id: [tuple(_validate_rgb(pixel, "base pixel")) for pixel in strip.pixels]
        for strip in base.strips
    }
    strip_order = [strip.strip_id for strip in base.strips]
    zones = {
        zone.zone_id: _copy_rgbcct(zone.color)
        for zone in base.zones
    }
    zone_order = [zone.zone_id for zone in base.zones]

    ordered = sorted(contributions, key=lambda item: (item.priority, item.declaration_index))
    for contribution in ordered:
        _validate_frame_identity(base, contribution)
        if contribution.blend not in {"replace", "add"}:
            raise ValueError(f"unsupported V1 blend mode {contribution.blend!r}")
        for digital in contribution.digital:
            if digital.strip_id not in strips:
                continue
            pixels = list(strips[digital.strip_id])
            for offset, incoming in enumerate(digital.pixels):
                if incoming is None:
                    continue
                index = digital.source_start + offset
                if index < 0 or index >= len(pixels):
                    continue
                incoming_rgb = _validate_rgb(incoming, "incoming pixel")
                if contribution.blend == "replace":
                    pixels[index] = _replace_rgb(pixels[index], incoming_rgb, contribution.weight)
                else:
                    pixels[index] = _add_rgb(pixels[index], incoming_rgb, contribution.weight)
            strips[digital.strip_id] = pixels
        for analog in contribution.analog:
            if analog.zone_id not in zones:
                continue
            incoming_color = _copy_rgbcct(analog.color)
            if contribution.blend == "replace":
                zones[analog.zone_id] = _replace_rgbcct(
                    zones[analog.zone_id], incoming_color, contribution.weight
                )
            else:
                zones[analog.zone_id] = _add_rgbcct(
                    zones[analog.zone_id], incoming_color, contribution.weight
                )

    return PixelFrame(
        timestamp=base.timestamp,
        sequence=base.sequence,
        strips=[
            DigitalStrip(strip_id=strip_id, pixel_count=len(strips[strip_id]), pixels=list(strips[strip_id]))
            for strip_id in strip_order
        ],
        zones=[
            ZoneOutput(zone_id=zone_id, color=_copy_rgbcct(zones[zone_id]))
            for zone_id in zone_order
        ],
        metadata=dict(base.metadata),
    )


class CueRenderJob:
    """One cue with its own effect instance and mutable state."""

    def __init__(
        self,
        cue: Cue,
        declaration_index: int,
        resolver: TargetResolver,
        *,
        effect: BaseEffect | None = None,
        effect_factory: Callable[[str], BaseEffect] = create_effect,
        cue_seed: int = 0,
        motion_clock: CueMotionClock | None = None,
    ):
        if cue.effect.mode == "fixed" and cue.effect.name is None:
            raise ValueError("fixed effect cue requires an effect name")
        if cue.effect.mode == "adaptive" and cue.effect.fallback is None:
            raise ValueError("adaptive effect cue requires an explicit fallback")
        self.cue = cue
        self.declaration_index = declaration_index
        self.resolved = resolver.resolve(cue.target)
        self.origin = (
            cue.origin
            if cue.origin is not None
            else (
                self.resolved.authored_path.origin
                if self.resolved.authored_path is not None
                else "start"
            )
        )
        self._effect_factory = effect_factory
        self._injected_effect = effect is not None
        self._cue_seed = cue_seed
        self._motion_clock = motion_clock if motion_clock is not None else CueMotionClock()
        self._owns_motion_clock = motion_clock is None
        self._selector = (
            AdaptiveEffectSelector(cue) if cue.effect.mode == "adaptive" else None
        )
        self._audio_modulator = CueAudioModulator(cue.audio_modulation)
        if cue.effect.mode != "fixed" and cue.parameter_modulation is not None:
            raise ValueError("parameter modulation requires a fixed effect")
        if cue.effect.mode != "fixed" and cue.color_source is not None:
            raise ValueError("ColorSource requires a fixed effect")
        parameter_effect_id = cue.effect.id or cue.effect.fallback
        if parameter_effect_id is None:
            raise ValueError("cue requires an effect ID for parameter modulation")
        self._parameter_modulator = CueParameterModulator(
            parameter_effect_id,
            cue.effect.params,
            cue.parameter_modulation,
        )
        self._color_sampler = (
            None
            if cue.color_source is None
            else ColorSampler(cue.color_source, cue_seed=cue_seed)
        )
        self._explicit_video = self._color_sampler is not None and self._color_sampler.spec.type in {
            "video_average", "video_dominant",
        }
        if (
            cue.color_source is not None
            and get_effect_registration(parameter_effect_id).color_source_support
            == "NOT_APPLICABLE"
        ):
            raise ValueError(
                f"effect {parameter_effect_id!r} does not have meaningful ColorSource semantics"
            )
        self.effect = effect if effect is not None else self._create_effect()
        self._last_contribution: FrameContribution | None = None
        self._video_refresh: tuple[EffectContext, PixelFrame | None, float] | None = None
        self._branch_jobs: tuple[_BranchRenderJob, ...] = tuple(
            _BranchRenderJob(
                release_progress=resolver.release_progress(
                    branch.path_id, branch.after_target_id
                ),
                lifecycle=branch.lifecycle,
                job=CueRenderJob(
                    replace(
                        cue,
                        id=f"{cue.id}:branch:{index}",
                        target=branch.target,
                        origin=branch.origin,
                        branches=(),
                    ),
                    declaration_index + index + 1,
                    resolver,
                    effect_factory=effect_factory,
                    cue_seed=cue_seed + index + 1,
                    motion_clock=self._motion_clock,
                ),
            )
            for index, branch in enumerate(cue.branches)
        )

    def render(self, ctx: EffectContext, *, refresh_video: bool = False) -> FrameContribution:
        effect = self.effect
        if refresh_video:
            if self._video_refresh is None:
                assert self._last_contribution is not None
                return self._last_contribution
            previous, uncolored, brightness = self._video_refresh
            scoped = replace(previous, delta_time=0.0, motion=None,
                             video_features=ctx.video_features, video_color_weight=ctx.video_color_weight)
            assert effect is not None
            frame = self._process_effect(effect, scoped) if uncolored is None else uncolored
            return self._finish_render(scoped, effect, frame, brightness)
        decision = None
        speed = ctx.speed
        if self._selector is not None:
            decision = self._selector.evaluate(ctx.timestamp, ctx.music_control_state)
            speed = decision.speed
            if effect is None or effect.name != decision.selected_effect:
                effect = self._create_effect(decision.selected_effect)
                self.effect = effect
        else:
            decision = fixed_decision(self.cue, ctx.timestamp)
        if effect is None:
            raise RuntimeError(f"cue {self.cue.id!r} has no active effect")
        render_cue = self.cue if self.cue.origin is not None else replace(
            self.cue, origin=self.origin
        )
        scoped = make_scoped_context(
            ctx,
            self.resolved,
            cue=render_cue,
            declaration_index=self.declaration_index,
        )
        multipliers = self._audio_modulator.multipliers(ctx)
        scoped_params = dict(scoped.mode_parameters)
        scoped_params.update(
            {
                "selection_decision": decision,
                "music_state": decision.music_state,
                "sync_mode": decision.sync_mode,
                "tempo_period": decision.tempo_period,
                "audio_modulation_multipliers": multipliers,
            }
        )
        if self._color_sampler is not None:
            # Private runtime hand-off for EVENT renderers.  This deliberately
            # does not use the existing effect parameter key ``color_source``.
            scoped_params["color_sampler"] = self._color_sampler
        if "color_timeline" in scoped_params:
            local_time = float(scoped_params["cue_local_time"])
            scoped_params["color"] = evaluate_rgb_linear_timeline(
                scoped_params["color_timeline"],
                local_time,
            )
        if (
            self.cue.parameter_modulation is not None
            and self.cue.effect.mode == "fixed"
            and self.cue.effect.id is not None
        ):
            registration = get_effect_registration(self.cue.effect.id)
            effect_params = {
                key: scoped_params[key]
                for key in registration.parameter_keys
                if key in scoped_params
            }
            parameter_result = self._parameter_modulator.apply(scoped, effect_params)
            scoped_params.update(parameter_result.values)
        speed = _compose_common_control(
            speed,
            self.cue.effect.speed,
            multipliers.speed,
        )
        intensity = _compose_common_control(
            ctx.intensity,
            self.cue.effect.intensity,
            multipliers.intensity,
        )
        motion = self._motion_clock.advance(
            float(scoped_params["cue_local_time"]),
            speed,
        )
        scoped = replace(
            scoped,
            speed=speed,
            intensity=intensity,
            motion=motion,
            mode_parameters=MappingProxyType(scoped_params),
        )
        frame = self._process_effect(effect, scoped)
        native_video = effect.name in {"video_ambient", "video_audio_fusion", "chase"}
        explicit_video = (
            self._explicit_video
            and get_effect_registration(effect.name).color_source_support in {"GLOBAL", "POSITIONAL"}
        )
        self._video_refresh = (
            (scoped, None if native_video else frame, multipliers.brightness)
            if native_video or explicit_video else None
        )
        return self._finish_render(scoped, effect, frame, multipliers.brightness)

    def _process_effect(self, effect: BaseEffect, scoped: EffectContext) -> PixelFrame:
        if self._explicit_video and effect.name == "chase":
            # ColorSampler owns the fade for this combination. Keep the
            # renderer's unweighted RGB amplitude for its existing envelope.
            scoped = replace(scoped, video_color_weight=1.0)
        return effect.process(scoped)

    def _finish_render(self, scoped, effect, frame, brightness):
        if self._color_sampler is not None:
            frame = self._color_sampler.apply_to_frame(
                scoped,
                frame,
                get_effect_registration(effect.name).color_source_support,
            )
        frame = _apply_origin(frame, self.origin)
        frame = _scale_frame_brightness(frame, brightness)
        self._last_contribution = frame_to_contribution(
            frame,
            resolved=self.resolved,
            cue_id=self.cue.id,
            priority=self.cue.priority,
            declaration_index=self.declaration_index,
            blend=self.cue.transition.blend,
            weight=transition_weight(self.cue, scoped.timestamp),
        )
        return self._last_contribution

    def forget_frame(self):
        self._last_contribution = self._video_refresh = None
        for branch in self._branch_jobs:
            branch.job.forget_frame()

    def reset(self) -> None:
        self.forget_frame()
        if self._owns_motion_clock:
            self._motion_clock.reset()
        if self._selector is not None:
            self._selector.reset()
        self._audio_modulator.reset()
        self._parameter_modulator.reset()
        if self._injected_effect:
            self.effect.reset()
        else:
            self.effect = self._create_effect()
        for branch in self._branch_jobs:
            branch.job.reset()

    def render_branches(self, ctx: EffectContext, *, refresh_video: bool = False) -> tuple[FrameContribution, ...]:
        """Advance bounded branches and return only those released this frame.

        ``pre_roll`` jobs render once on every active cue frame so they receive
        the same live inputs and cue motion interval as the parent.  Their
        contributions are intentionally discarded until the existing release
        predicate becomes true.  ``start_on_release`` retains the historical
        behavior and does not render while hidden.
        """
        duration = self.cue.end - self.cue.start
        progress = (ctx.timestamp - self.cue.start) / duration
        visible: list[FrameContribution] = []
        for branch in self._branch_jobs:
            released = progress > branch.release_progress or math.isclose(
                progress,
                branch.release_progress,
                rel_tol=0.0,
                abs_tol=1e-12,
            )
            if branch.lifecycle == "pre_roll" or released:
                contribution = branch.job.render(ctx, refresh_video=refresh_video)
                if released:
                    visible.append(contribution)
        return tuple(visible)

    def _create_effect(self, name: str | None = None) -> BaseEffect | None:
        if name is None:
            name = self.cue.effect.name
        if name is None:
            return None
        state = random.getstate()
        try:
            random.seed(self._cue_seed)
            return self._effect_factory(name)
        finally:
            random.setstate(state)


def _compose_common_control(
    base: float,
    authored: float,
    audio: float,
) -> float:
    """Compose one common control and clamp it once for ``EffectContext``."""
    value = float(base) * float(authored) * float(audio)
    if not math.isfinite(value):
        raise ValueError("effect common control composition must be finite")
    return max(0.0, min(10.0, value))


class ShowRuntime:
    """Render active cue jobs and compose a deterministic logical frame."""

    def __init__(
        self,
        show: ShowDefinition,
        resolver: TargetResolver,
        *,
        seed: int = 0,
        effect_factory: Callable[[str], BaseEffect] = create_effect,
    ):
        self.show = show
        self._resolver = resolver
        resolver.register_authored_paths(show.virtual_paths)
        self._seed = seed
        self._effect_factory = effect_factory
        self._brightness_tracks = _resolve_brightness_tracks(
            show.brightness_tracks, resolver
        )
        self._jobs = tuple(
            CueRenderJob(
                cue,
                index,
                resolver,
                effect_factory=effect_factory,
                cue_seed=_cue_seed(show.id, cue.id, seed),
            )
            for index, cue in enumerate(show.cues)
        )
        self._last_timestamp: float | None = None
        self._last_frame: PixelFrame | None = None
        self._active_jobs: tuple[CueRenderJob, ...] = ()

    @classmethod
    def from_layout(
        cls,
        show: ShowDefinition,
        layout: Layout,
        *,
        seed: int = 0,
        effect_factory: Callable[[str], BaseEffect] = create_effect,
    ) -> "ShowRuntime":
        return cls(
            show,
            TargetResolver.from_layout(layout),
            seed=seed,
            effect_factory=effect_factory,
        )

    @property
    def jobs(self) -> tuple[CueRenderJob, ...]:
        return self._jobs

    def render(self, ctx: EffectContext, base: PixelFrame, *, refresh_video: bool = False) -> PixelFrame:
        if ctx.timestamp < 0.0 or ctx.timestamp >= self.show.duration:
            return base
        if self._last_timestamp is not None and ctx.timestamp < self._last_timestamp:
            raise RuntimeError(
                "show runtime received backward timestamp; call reset() and replay from the beginning"
            )
        repeat = self._last_timestamp == ctx.timestamp
        if repeat and self._last_frame is not None and not refresh_video:
            return _copy_frame_with_identity(self._last_frame, base)
        if not repeat:
            for job in self._active_jobs:
                if job.cue.end <= ctx.timestamp:
                    job.forget_frame()
            self._active_jobs = tuple(job for job in self._jobs if job.cue.start <= ctx.timestamp < job.cue.end)
        active: list[FrameContribution] = []
        for job in self._active_jobs:
            active.append(job.render(ctx, refresh_video=repeat))
            active.extend(job.render_branches(ctx, refresh_video=repeat))
        frame = compose_frame(base, active)
        frame = apply_brightness_tracks(
            frame, self._brightness_tracks, ctx.timestamp
        )
        self._last_timestamp = ctx.timestamp
        self._last_frame = frame
        return frame

    def reset(self) -> None:
        self._jobs = tuple(
            CueRenderJob(
                job.cue,
                job.declaration_index,
                self._resolver,
                effect_factory=self._effect_factory,
                cue_seed=_cue_seed(self.show.id, job.cue.id, self._seed),
            )
            for job in self._jobs
        )
        self._last_timestamp = None
        self._last_frame = None
        self._active_jobs = ()


def transition_weight(cue: Cue, t: float) -> float:
    """Return the exact V1 linear transition weight for ``cue`` at show time ``t``."""

    fade_in = cue.transition.fade_in
    fade_out = cue.transition.fade_out
    fade_in_factor = 1.0 if fade_in == 0.0 else _clamp01((t - cue.start) / fade_in)
    fade_out_factor = 1.0 if fade_out == 0.0 else _clamp01((cue.end - t) / fade_out)
    return min(fade_in_factor, fade_out_factor)


def evaluate_brightness_track(
    track: BrightnessTrackSpec, t: float
) -> float | None:
    """Evaluate one bounded show-time track, or return the neutral gap marker."""

    keyframes = track.keyframes
    if t < track.start or t >= track.end:
        return None
    if t <= keyframes[0].time:
        return keyframes[0].value
    for index, current in enumerate(keyframes):
        if math.isclose(t, current.time, rel_tol=0.0, abs_tol=1e-12):
            return current.value
        if t < current.time:
            previous = keyframes[index - 1]
            if track.interpolation == "step":
                return previous.value
            progress = (t - previous.time) / (current.time - previous.time)
            return previous.value + (current.value - previous.value) * progress
    return keyframes[-1].value


def apply_brightness_tracks(
    frame: PixelFrame,
    tracks: Sequence[ResolvedBrightnessTrack],
    t: float,
) -> PixelFrame:
    """Apply active target-level tracks after show composition.

    Targets and time ranges with no active track retain the neutral level 1.0.
    Global output brightness remains owned by ``OutputTransform``.
    """

    digital_levels: dict[str, float] = {}
    analog_levels: dict[str, float] = {}
    for track in tracks:
        value = evaluate_brightness_track(track.spec, t)
        if value is None:
            continue
        digital_levels.update(
            (strip_id, value) for strip_id in track.digital_strip_ids
        )
        analog_levels.update(
            (zone_id, value) for zone_id in track.analog_zone_ids
        )
    if not digital_levels and not analog_levels:
        return frame

    def scale(channel: float, level: float) -> float:
        return _clamp01(channel * level)

    return PixelFrame(
        timestamp=frame.timestamp,
        sequence=frame.sequence,
        strips=[
            DigitalStrip(
                strip_id=strip.strip_id,
                pixel_count=strip.pixel_count,
                pixels=[
                    tuple(
                        scale(channel, digital_levels.get(strip.strip_id, 1.0))
                        for channel in pixel
                    )
                    for pixel in strip.pixels
                ],
            )
            for strip in frame.strips
        ],
        zones=[
            ZoneOutput(
                zone_id=zone.zone_id,
                color=RGBCCTColor(
                    r=scale(zone.color.r, analog_levels.get(zone.zone_id, 1.0)),
                    g=scale(zone.color.g, analog_levels.get(zone.zone_id, 1.0)),
                    b=scale(zone.color.b, analog_levels.get(zone.zone_id, 1.0)),
                    warm_white=scale(
                        zone.color.warm_white, analog_levels.get(zone.zone_id, 1.0)
                    ),
                    cool_white=scale(
                        zone.color.cool_white, analog_levels.get(zone.zone_id, 1.0)
                    ),
                ),
            )
            for zone in frame.zones
        ],
        metadata=dict(frame.metadata),
    )


def _resolve_brightness_tracks(
    tracks: Sequence[BrightnessTrackSpec],
    resolver: TargetResolver,
) -> tuple[ResolvedBrightnessTrack, ...]:
    def resolve(track: BrightnessTrackSpec) -> ResolvedBrightnessTrack:
        target = resolver.resolve(track.target)
        return ResolvedBrightnessTrack(
            spec=track,
            analog_zone_ids=tuple(zone.id for zone in target.analog_zones),
            digital_strip_ids=tuple(strip.id for strip in target.digital_strips),
        )

    resolved_tracks = tuple(resolve(track) for track in tracks)
    for index, current in enumerate(resolved_tracks):
        current_start = current.spec.start
        current_end = current.spec.end
        for previous in resolved_tracks[:index]:
            previous_start = previous.spec.start
            previous_end = previous.spec.end
            if max(current_start, previous_start) >= min(current_end, previous_end):
                continue
            overlapping = (
                set(current.analog_zone_ids) & set(previous.analog_zone_ids)
            ) | (
                set(current.digital_strip_ids) & set(previous.digital_strip_ids)
            )
            if overlapping:
                targets = ", ".join(sorted(overlapping))
                raise ValueError(
                    f"brightness tracks {previous.spec.id!r} and {current.spec.id!r} "
                    f"overlap for target(s): {targets}"
                )
    return resolved_tracks


def _strip_def(strip: ZoneDef) -> Mapping[str, Any]:
    return MappingProxyType(
        {
            "id": strip.id,
            "pixel_count": strip.pixel_count,
            "video_zone": strip.video_zone,
            "direction": strip.direction,
        }
    )


def _zone_def(zone: ZoneDef) -> Mapping[str, Any]:
    return MappingProxyType(
        {
            "id": zone.id,
            "video_zone": zone.video_zone,
            "direction": zone.direction,
        }
    )


def _virtual_strip_id(path_id: str) -> str:
    return f"__virtual_path__:{path_id}"


def _scale_frame_brightness(frame: PixelFrame, multiplier: float) -> PixelFrame:
    """Scale one cue's effect output before transition and blend composition."""

    def scale(value: float) -> float:
        return _clamp01(value * multiplier)

    return PixelFrame(
        timestamp=frame.timestamp,
        sequence=frame.sequence,
        strips=[
            DigitalStrip(
                strip_id=strip.strip_id,
                pixel_count=strip.pixel_count,
                pixels=[tuple(scale(channel) for channel in pixel) for pixel in strip.pixels],
            )
            for strip in frame.strips
        ],
        zones=[
            ZoneOutput(
                zone_id=zone.zone_id,
                color=RGBCCTColor(
                    r=scale(zone.color.r),
                    g=scale(zone.color.g),
                    b=scale(zone.color.b),
                    warm_white=scale(zone.color.warm_white),
                    cool_white=scale(zone.color.cool_white),
                ),
            )
            for zone in frame.zones
        ],
        metadata=dict(frame.metadata),
    )


def _apply_origin(frame: PixelFrame, origin: str) -> PixelFrame:
    """Apply one deterministic logical-coordinate origin to effect pixels."""
    if origin not in {"start", "end", "center", "edges"}:
        raise ValueError(f"unknown origin {origin!r}")
    if origin == "start":
        return frame

    def remap(pixels: Sequence[ColorRGB]) -> list[ColorRGB]:
        count = len(pixels)
        if origin == "end":
            return list(reversed(pixels))
        if count <= 1:
            return list(pixels)
        if origin == "center":
            indexes = [min(count - 1, int(abs(index - (count - 1) / 2.0) * 2.0)) for index in range(count)]
        else:  # edges move inward with a shared phase at both physical ends.
            indexes = [min(count - 1, min(index, count - 1 - index) * 2) for index in range(count)]
        return [pixels[index] for index in indexes]

    return PixelFrame(
        timestamp=frame.timestamp,
        sequence=frame.sequence,
        strips=[
            DigitalStrip(
                strip_id=strip.strip_id,
                pixel_count=strip.pixel_count,
                pixels=remap(strip.pixels),
            )
            for strip in frame.strips
        ],
        zones=list(frame.zones),
        metadata=dict(frame.metadata),
    )


def _virtual_frame_to_digital(
    frame: PixelFrame, virtual_path: VirtualPath
) -> tuple[DigitalContribution, ...]:
    strip_id = _virtual_strip_id(virtual_path.id)
    path_strip = next((strip for strip in frame.strips if strip.strip_id == strip_id), None)
    if path_strip is None:
        return ()
    ranges = virtual_path.split(tuple(_validate_rgb(pixel, "virtual path pixel") for pixel in path_strip.pixels))
    return tuple(
        DigitalContribution(
            strip_id=item.strip_id,
            source_start=item.source_start,
            pixels=tuple(item.pixels),
        )
        for item in ranges
    )


def _authored_path_contributions(
    frame: PixelFrame, resolved: ResolvedTarget
) -> tuple[tuple[DigitalContribution, ...], tuple[AnalogContribution, ...]]:
    """Split one continuous Show v2 logical-path buffer back to its members."""
    path = resolved.authored_path
    if path is None:
        raise ValueError("authored path contribution requires an authored path")
    path_strip = next(
        (strip for strip in frame.strips if strip.strip_id == _virtual_strip_id(path.id)),
        None,
    )
    if path_strip is None:
        return (), ()
    pixels = tuple(
        _validate_rgb(pixel, "authored virtual path pixel")
        for pixel in path_strip.pixels
    )
    digital_by_id = {strip.id: strip for strip in resolved.digital_strips}
    cursor = 0
    digital: list[DigitalContribution] = []
    analog: list[AnalogContribution] = []
    for member in path.targets:
        if member.kind == "digital_strip":
            count = digital_by_id[member.id].pixel_count
            digital.append(
                DigitalContribution(
                    strip_id=member.id,
                    source_start=0,
                    pixels=pixels[cursor : cursor + count],
                )
            )
            cursor += count
        else:
            r, g, b = pixels[cursor]
            analog.append(
                AnalogContribution(zone_id=member.id, color=rgb_to_rgbcct(r, g, b))
            )
            cursor += 1
    if cursor != len(pixels):
        raise ValueError(
            f"authored virtual path {path.id!r} rendered {len(pixels)} pixels; expected {cursor}"
        )
    return tuple(digital), tuple(analog)


def _validate_frame_identity(base: PixelFrame, contribution: FrameContribution) -> None:
    if contribution.timestamp != base.timestamp:
        raise ValueError(
            f"contribution {contribution.cue_id!r} timestamp {contribution.timestamp} "
            f"does not match base timestamp {base.timestamp}"
        )
    if contribution.sequence != base.sequence:
        raise ValueError(
            f"contribution {contribution.cue_id!r} sequence {contribution.sequence} "
            f"does not match base sequence {base.sequence}"
        )
    _validate_weight(contribution.weight)


def _validate_weight(weight: float) -> float:
    value = float(weight)
    if not math.isfinite(value):
        raise ValueError(f"contribution weight must be finite, got {weight}")
    if value < 0.0 or value > 1.0:
        raise ValueError(f"contribution weight must be in [0, 1], got {weight}")
    return value


def _validate_rgb(pixel: Sequence[float], label: str) -> ColorRGB:
    if len(pixel) != 3:
        raise ValueError(f"{label} must have exactly 3 channels")
    r, g, b = (float(pixel[0]), float(pixel[1]), float(pixel[2]))
    for channel_name, value in (("r", r), ("g", g), ("b", b)):
        if not math.isfinite(value):
            raise ValueError(f"{label}.{channel_name} must be finite, got {value}")
        if value < 0.0 or value > 1.0:
            raise ValueError(f"{label}.{channel_name} must be in [0, 1], got {value}")
    return (r, g, b)


def _copy_rgbcct(color: RGBCCTColor) -> RGBCCTColor:
    return RGBCCTColor(
        r=color.r,
        g=color.g,
        b=color.b,
        warm_white=color.warm_white,
        cool_white=color.cool_white,
    )


def _replace_rgb(base: ColorRGB, incoming: ColorRGB, weight: float) -> ColorRGB:
    return tuple(base[index] * (1.0 - weight) + incoming[index] * weight for index in range(3))  # type: ignore[return-value]


def _add_rgb(base: ColorRGB, incoming: ColorRGB, weight: float) -> ColorRGB:
    return tuple(min(1.0, max(0.0, base[index] + incoming[index] * weight)) for index in range(3))  # type: ignore[return-value]


def _replace_rgbcct(base: RGBCCTColor, incoming: RGBCCTColor, weight: float) -> RGBCCTColor:
    return RGBCCTColor(
        r=base.r * (1.0 - weight) + incoming.r * weight,
        g=base.g * (1.0 - weight) + incoming.g * weight,
        b=base.b * (1.0 - weight) + incoming.b * weight,
        warm_white=base.warm_white * (1.0 - weight) + incoming.warm_white * weight,
        cool_white=base.cool_white * (1.0 - weight) + incoming.cool_white * weight,
    )


def _add_rgbcct(base: RGBCCTColor, incoming: RGBCCTColor, weight: float) -> RGBCCTColor:
    return RGBCCTColor(
        r=min(1.0, max(0.0, base.r + incoming.r * weight)),
        g=min(1.0, max(0.0, base.g + incoming.g * weight)),
        b=min(1.0, max(0.0, base.b + incoming.b * weight)),
        warm_white=min(1.0, max(0.0, base.warm_white + incoming.warm_white * weight)),
        cool_white=min(1.0, max(0.0, base.cool_white + incoming.cool_white * weight)),
    )


def _clamp01(value: float) -> float:
    return min(1.0, max(0.0, value))


def _cue_seed(show_id: str, cue_id: str, seed: int) -> int:
    digest = sha256(f"{seed}:{show_id}:{cue_id}".encode("utf-8")).digest()
    return int.from_bytes(digest[:8], "big")


def _copy_frame_with_identity(frame: PixelFrame, base: PixelFrame) -> PixelFrame:
    return PixelFrame(
        timestamp=base.timestamp,
        sequence=base.sequence,
        strips=[
            DigitalStrip(
                strip_id=strip.strip_id,
                pixel_count=strip.pixel_count,
                pixels=list(strip.pixels),
            )
            for strip in frame.strips
        ],
        zones=[
            ZoneOutput(zone_id=zone.zone_id, color=_copy_rgbcct(zone.color))
            for zone in frame.zones
        ],
        metadata=dict(frame.metadata),
    )
