"""Spatial lighting for Follow sessions without an authored Show."""

from dataclasses import replace
from math import exp, sin, tau

from light_engine.color import rgb_to_rgbcct
from light_engine.effects.base import apply_common_intensity
from light_engine.effects.coherent_noise import coherent_noise_2d
from light_engine.effects.onset_ripple import OnsetRippleEffect
from light_engine.mapping import Layout
from light_engine.mapping.resolve import resolve_video_color, sample_edge_pixels
from light_engine.models import AudioInputFrame, AudioObservation, DigitalStrip, EffectContext, PixelFrame, ZoneOutput
from light_engine.show.compositor import DigitalContribution, FrameContribution, compose_frame


_TV_EDGES = {"strip_11", "strip_21", "strip_31", "strip_41"}
_CABIN_PHASE = {"strip_12": 0.0, "strip_32": 0.24, "strip_43": 0.58, "strip_44": 0.77}
_RIPPLE_STRIPS = ("strip_43", "strip_44")
_BLACK = (0.0, 0.0, 0.0)


def _on_visual_timeline(frame: AudioInputFrame, now: float, position: float | None) -> AudioInputFrame:
    def project(window: AudioObservation) -> AudioObservation:
        if window.clock_domain != "media" or window.media_time_s is None:
            return window
        return replace(window, media_time_s=None if position is None else now + (window.media_time_s - position))

    return replace(frame, events=tuple(map(project, frame.events)),
                   event_windows=tuple(map(project, frame.event_windows)))


class AutoAtmosphere:
    """Keep picture edges legible, cabin motion continuous and beats local."""

    def __init__(self, layout: Layout):
        self._layout = layout
        self._ripple_targets = tuple(
            {"id": strip.id, "pixel_count": strip.pixel_count}
            for strip in layout.strips if strip.id in _RIPPLE_STRIPS
        )
        self._ripple = OnsetRippleEffect(seed=0)
        self._audio_identity = None
        self._visual_start = None
        self._phase = 0.0
        self._energy = 0.0
        self._balance = 0.0
        self._music_color = (0.36, 0.39, 0.46)

    def continue_motion_from(self, previous):
        """Carry only continuous phone motion across a new video timeline."""
        self._phase = previous._phase
        self._energy = previous._energy
        self._balance = previous._balance
        self._music_color = previous._music_color

    def render(self, ctx: EffectContext, *, video_paused: bool, audio_active: bool) -> PixelFrame:
        audio = ctx.audio_features if audio_active else None
        audible = audio is not None and not audio.silence
        energy_target = audio.rms if audible else 0.0
        response = 1.0 - exp(-ctx.delta_time / 0.5)
        self._energy += (energy_target - self._energy) * response
        balance = audio.treble - audio.bass if audible else 0.0
        self._balance += (balance - self._balance) * response
        video = ctx.video_features
        weight = ctx.video_color_weight if video is not None else 0.0
        moving = audio_active or (weight > 0.0 and not video_paused)
        if moving:
            self._phase += (0.13 + 0.42 * self._energy) * ctx.delta_time

        music_rgb = _BLACK
        if audio_active:
            bass, mid, treble = (audio.bass, audio.mid, audio.treble) if audible else (0.0, 0.0, 0.0)
            level = 0.40 + 0.20 * self._energy
            target_color = (0.36 + 0.03 * bass,
                            0.39 + 0.03 * mid,
                            0.46 + 0.03 * treble)
            color_response = 1.0 - exp(-ctx.delta_time / 1.5)
            self._music_color = tuple(
                current + (target - current) * color_response
                for current, target in zip(self._music_color, target_color)
            )
            music_rgb = tuple(level * channel for channel in self._music_color)

        def color_for(rgb):
            return tuple(music + weight * (picture - music) for music, picture in zip(music_rgb, rgb))

        strips = []
        for strip in self._layout.strips:
            count = strip.pixel_count
            region = resolve_video_color(strip.video_zone, video, strip.id) if weight else _BLACK
            if strip.id in _TV_EDGES:
                profile = video.edge_profiles.get(strip.video_zone) if weight else None
                colors = sample_edge_pixels(profile, count) if profile else (region,) * count
                pixels = [tuple(0.55 * value for value in color_for(pixel)) for pixel in colors]
            else:
                rgb = color_for(region)
                offset = _CABIN_PHASE.get(strip.id, 0.0)
                depth = (0.02 + 0.05 * self._energy) if moving else 0.0
                if strip.id == "strip_12":
                    depth *= 1 + 0.5 * self._balance
                elif strip.id == "strip_22":
                    depth *= 1 - 0.5 * self._balance
                pixels = []
                for index in range(count):
                    if strip.id == "strip_22":
                        # A diffuse floor texture under the moving ceiling band.
                        wave = 2 * coherent_noise_2d((index + 0.5) / 8, self._phase) - 1
                    else:
                        wave = sin(tau * (index / count + offset - self._phase))
                    pixels.append(tuple(channel * (0.43 + depth * wave) for channel in rgb))
            strips.append(DigitalStrip(strip.id, count, pixels))

        zones = [
            ZoneOutput(zone.id, rgb_to_rgbcct(*(
                0.43 * value for value in color_for(resolve_video_color(zone.video_zone, video, zone.id))
            )))
            for zone in self._layout.zones
        ]
        base = PixelFrame(ctx.timestamp, ctx.sequence, strips, zones)

        if not self._ripple_targets:
            return apply_common_intensity(base, ctx.intensity)

        if self._visual_start is None:
            self._visual_start = ctx.timestamp
        frame = ctx.audio_input if audio_active else None
        if frame is not None and frame.observation is not None:
            observed = frame.observation
            identity = (observed.source_kind, observed.source_id, observed.source_epoch)
            if identity != self._audio_identity:
                self._ripple.reset()
                self._audio_identity = identity
            frame = _on_visual_timeline(frame, ctx.timestamp, ctx.mode_parameters.get("media_position"))
        accent_rgb = color_for(resolve_video_color("right", video))
        accent = self._ripple.process(replace(
            ctx, audio_input=frame, intensity=1.0, speed=1.0, motion=None,
            mode_parameters={
                "cue_local_time": ctx.timestamp - self._visual_start,
                "strip_defs": self._ripple_targets,
                "color": accent_rgb,
                "wave_speed_pps": 50.0,
                "wave_width_px": 3.0,
                "decay_seconds": 0.27,
                "propagation": "one_way",
            },
        ))
        contribution = FrameContribution(
            "auto-atmosphere-ripple", 0, 0, "add", ctx.timestamp, ctx.sequence,
            weight=0.20,
            digital=tuple(
                DigitalContribution(strip.strip_id, 0, tuple(strip.pixels))
                for strip in accent.strips
            ),
        )
        return apply_common_intensity(compose_frame(base, (contribution,)), ctx.intensity)
