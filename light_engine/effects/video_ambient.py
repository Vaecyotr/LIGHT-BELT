"""VIDEO_AMBIENT effect - strip colors follow video zone colors."""

from light_engine.config import Config
from light_engine.color import rgb_to_rgbcct
from light_engine.effects.base import BaseEffect, apply_common_intensity, runtime_float
from light_engine.mapping.resolve import resolve_video_color, sample_edge_pixels
from light_engine.models import (
    DigitalStrip,
    EffectContext,
    PixelFrame,
    ZoneOutput,
)
from light_engine.util import ColorSmoother


class VideoAmbientEffect(BaseEffect):
    """Strip and zone colors follow video region colors with smoothing.

    Each strip/zone uses its own video_zone (top/left/right/center/bottom)
    to select a different region of the video frame.
    """

    def __init__(self, name: str = "video_ambient"):
        super().__init__(name)
        config = Config.get_instance()
        smooth_alpha = config.get("effects.video_ambient.smoothing", 0.15)
        self._smoothers: dict[str | tuple[str, int], ColorSmoother] = {}
        self._alpha = smooth_alpha

    def _get_smoother(self, key: str | tuple[str, int], alpha: float) -> ColorSmoother:
        if key not in self._smoothers:
            self._smoothers[key] = ColorSmoother(alpha=alpha)
        smoother = self._smoothers[key]
        smoother._r.alpha = alpha
        smoother._g.alpha = alpha
        smoother._b.alpha = alpha
        return smoother

    def process(self, ctx: EffectContext) -> PixelFrame:
        alpha = runtime_float(ctx, "smoothing", self._alpha)
        # Authored retention is calibrated at the 30 Hz output cadence.
        # A paused refresh consumes a new picture without advancing motion.
        alpha = max(0.0, min(1.0, alpha)) ** (ctx.delta_time * 30) if ctx.delta_time > 0 else 0.0
        vf = ctx.video_features
        weight = ctx.video_color_weight if vf is not None else 0.0
        fallback = resolve_video_color("average", None)

        def presented_color(key, rgb):
            smoothed = self._get_smoother(key, alpha).update(*rgb)
            if weight >= 1.0:
                return smoothed
            if weight <= 0.0:
                return fallback
            # Presentation owns lateness. Its fade must not acquire another EMA tail.
            return tuple(base + weight * (actual - base)
                         for base, actual in zip(fallback, smoothed))

        # --- Digital strips ---
        strips = []
        for sd in ctx.mode_parameters.get("strip_defs", []):
            sid = sd["id"]
            n = sd["pixel_count"]
            video_zone = sd.get("video_zone", "center")
            direction = sd.get("direction", "forward")

            profile = vf.edge_profiles.get(video_zone) if vf else None
            colors = sample_edge_pixels(profile, n) if profile and n else [
                resolve_video_color(video_zone, vf, sid)
            ] * n
            pixels = [presented_color((sid, i), rgb) for i, rgb in enumerate(colors)]
            # Direction reverse: only for digital strips
            if direction == "reverse":
                pixels = list(reversed(pixels))

            strips.append(DigitalStrip(strip_id=sid, pixel_count=n, pixels=pixels))

        # --- RGB+CCT zones ---
        zones = []
        for zd in ctx.mode_parameters.get("zone_defs", []):
            zid = zd["id"]
            video_zone = zd.get("video_zone", "center")

            base_rgb = resolve_video_color(video_zone, vf, zid)
            r, g, b = presented_color(zid, base_rgb)

            zones.append(ZoneOutput(
                zone_id=zid,
                color=rgb_to_rgbcct(r, g, b),
            ))

        zone_mapping = {}
        for sd in ctx.mode_parameters.get("strip_defs", []):
            zone_mapping[sd["id"]] = sd.get("video_zone", "center")
        for zd in ctx.mode_parameters.get("zone_defs", []):
            zone_mapping[zd["id"]] = zd.get("video_zone", "center")

        return apply_common_intensity(
            PixelFrame(
                timestamp=ctx.timestamp,
                sequence=ctx.sequence,
                strips=strips,
                zones=zones,
                metadata={"effect": "video_ambient", "zone_mapping": zone_mapping},
            ),
            ctx.intensity,
        )

    def reset(self) -> None:
        self._smoothers.clear()
