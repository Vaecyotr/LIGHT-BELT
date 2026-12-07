"""Video contribution fades once at the consumer without delaying its deadline."""

import colorsys
from dataclasses import replace

import numpy as np
import pytest

from light_engine.effects import create_effect
from light_engine.config import Config
from light_engine.mapping import Layout
from light_engine.media.video_presentation import VideoPresentation
from light_engine.media.video_worker import VideoSample
from light_engine.models import AudioInputFrame, AudioFeatures, EffectContext, VideoFeatures
from light_engine.show import ShowRuntime, TargetCatalog, load_show
from light_engine.show.compositor import black_base_frame


FALLBACK = np.array([0.02, 0.02, 0.05])
PARAMETERS = {
    "strip_defs": [{"id": "strip_11", "pixel_count": 10, "video_zone": "top"}],
    "smoothing": 0.2,
    "video_weight": 1.0,
    "audio_weight": 0.0,
    "bass_boost": 0.0,
    "treble_limit": 0.0,
}


def features(rgb=(0.0, 0.0, 1.0), *, edges=True):
    return VideoFeatures(
        0.0, rgb, rgb, zone_colors={"top": rgb},
        edge_profiles={"top": (rgb,) * 10} if edges else {},
    )


def context(video, weight=1.0, *, timestamp=0.0, delta=1 / 30, mid=0.0, params=None):
    return EffectContext(
        timestamp, delta, video_features=video, video_color_weight=weight,
        audio_input=AudioInputFrame(features=AudioFeatures(timestamp, rms=0.4, mid=mid, silence=False)),
        mode_parameters={**PARAMETERS, **(params or {})},
    )


def steady(effect_id, video, weight=1.0, *, mid=0.0):
    effect = create_effect(effect_id)
    for index in range(90):
        frame = effect.process(context(video, weight, timestamp=index / 30, mid=mid))
    return np.asarray(frame.strips[0].pixels)


@pytest.mark.parametrize("effect_id", ["video_ambient", "video_audio_fusion"])
@pytest.mark.parametrize("weight", [1.0, 0.5, 0.01, 0.0])
@pytest.mark.parametrize("edges", [True, False])
def test_video_consumers_blend_each_color_once_toward_fallback(effect_id, weight, edges):
    actual = np.array([0.0, 0.0, 1.0])
    pixels = steady(effect_id, features(tuple(actual), edges=edges), weight)
    expected = FALLBACK + weight * (actual - FALLBACK)
    np.testing.assert_allclose(pixels, np.tile(expected, (10, 1)), atol=1e-10)
    if weight == 0:
        np.testing.assert_allclose(pixels, steady(effect_id, None, 0), atol=1e-10)


@pytest.mark.parametrize("effect_id", ["video_ambient", "video_audio_fusion"])
def test_degradation_keeps_spatial_colors_and_reaches_fallback_deadline(effect_id):
    video = features()
    video.edge_profiles["top"] = ((1.0, 0.0, 0.0),) * 5 + ((0.0, 0.0, 1.0),) * 5
    effect = create_effect(effect_id)
    for index in range(60):
        effect.process(context(video, timestamp=index / 30))
    presentation = VideoPresentation(0.1)
    presentation.update(0.0, VideoSample(0.0, video, False, 0.0))
    for index in range(24):
        timestamp = index / 30
        presentation.update(timestamp)
        frame = effect.process(context(presentation.features, presentation.weight, timestamp=timestamp))
        expected = FALLBACK + presentation.weight * (
            np.asarray(video.edge_profiles["top"]) - FALLBACK
        )
        np.testing.assert_allclose(frame.strips[0].pixels, expected, atol=1e-9)
    recovered = effect.process(context(video, timestamp=0.8))
    assert recovered.strips[0].pixels[0][0] > 0.7
    assert recovered.strips[0].pixels[-1][2] > 0.7


def test_legacy_video_chase_consumes_weight_without_changing_motion_envelope():
    params = {"color_source": "video", "speed": 0.0, "width": 10, "gap": 0}
    actual = np.array([0.0, 0.0, 1.0])
    fallback = np.array([1.0, 0.6, 0.0])
    baseline = create_effect("chase").process(context(features(), params=params))
    envelope = np.asarray(baseline.strips[0].pixels)[:, 2]
    for weight in (1.0, 0.5, 0.01, 0.0):
        frame = create_effect("chase").process(context(features(), weight, params=params))
        expected = envelope[:, None] * (fallback + weight * (actual - fallback))
        np.testing.assert_allclose(frame.strips[0].pixels, expected, atol=1e-12)


def test_explicit_video_source_on_legacy_chase_fades_once_at_fixed_time(tmp_path):
    show = tmp_path / "chase.yaml"
    show.write_text("""schema_version: 2
show:
  id: dual_video_sources
  duration: 2
  cues:
    - id: chase
      start: 0
      end: 2
      target: {type: digital_strip, id: strip_11}
      effect:
        mode: fixed
        id: chase
        params: {color_source: video, speed: 0, width: 1, gap: 0}
      color_source: {type: video_average, fallback: [0, 0.25, 0]}
""", encoding="utf-8")
    layout = Layout.from_config(Config("config/profiles/rk3588-host-service.yaml"))
    runtime = ShowRuntime.from_layout(load_show(show, TargetCatalog.from_layout(layout)), layout)
    base = black_base_frame(timestamp=0, sequence=0, analog_zones=layout.zones, digital_strips=layout.strips)
    for index, weight in enumerate((1, 0.5, 0.01, 0, 1)):
        actual = (0, 0, 1)
        frame = runtime.render(context(features(actual) if weight else None, weight), base,
                               refresh_video=index != 0)
        strip = next(strip for strip in frame.strips if strip.strip_id == "strip_11")
        assert strip.pixels[0] == pytest.approx((0.0, (1 - weight) * 0.25, weight))


@pytest.mark.parametrize("rgb", [(120 / 255, 100 / 255, 90 / 255), (0.4, 0.4, 0.4), (1.0, 0.0, 0.0)])
@pytest.mark.parametrize("edges", [True, False])
def test_fusion_mid_saturation_uses_actual_pixels_and_preserves_hue_and_value(rgb, edges):
    neutral = steady("video_audio_fusion", features(rgb, edges=edges), mid=0.0)[0]
    boosted = steady("video_audio_fusion", features(rgb, edges=edges), mid=1.0)[0]
    hue, saturation, value = colorsys.rgb_to_hsv(*neutral)
    expected = colorsys.hsv_to_rgb(hue, min(1.0, saturation * 1.2), value)
    np.testing.assert_allclose(boosted, expected, atol=1e-12)


@pytest.mark.parametrize("effect_id", ["video_ambient", "video_audio_fusion"])
def test_paused_analysis_refresh_changes_color_without_advancing_audio_envelopes(effect_id):
    effect = create_effect(effect_id)
    for index in range(30):
        previous = effect.process(context(features((1.0, 0.0, 0.0)), timestamp=1.0))
    paused = effect.process(context(features(), timestamp=1.0, delta=0.0))
    np.testing.assert_allclose(paused.strips[0].pixels, np.tile((0.0, 0.0, 1.0), (10, 1)), atol=1e-10)
    assert paused.timestamp == previous.timestamp == 1.0


def test_ambient_color_response_depends_on_elapsed_time_at_reasonable_render_rates():
    frames = []
    for rate in (15, 30, 60):
        effect = create_effect("video_ambient")
        for _ in range(90):
            effect.process(context(features((1.0, 0.0, 0.0))))
        for index in range(rate // 5):
            frame = effect.process(context(features(), timestamp=(index + 1) / rate,
                                           delta=1 / rate, params={"smoothing": 0.9}))
        frames.append(np.asarray(frame.strips[0].pixels))
    for frame in frames:
        np.testing.assert_allclose(frame, np.tile((0.9 ** 6, 0.0, 1 - 0.9 ** 6), (10, 1)), atol=1e-12)


def test_video_global_brightness_is_not_multiplied_into_fusion_rgb_again():
    dark = features((0.1, 0.04, 0.02))
    bright = replace(dark, brightness=1.0)
    np.testing.assert_allclose(steady("video_audio_fusion", dark),
                               steady("video_audio_fusion", bright), atol=1e-12)


def test_fusion_audio_and_silence_keep_their_independent_response_without_video():
    outputs = []
    for rms, bass, treble, silent in ((0.0, 0.0, 0.0, True), (0.8, 0.0, 0.0, False),
                                      (0.8, 1.0, 0.0, False), (0.8, 0.0, 1.0, False)):
        effect = create_effect("video_audio_fusion")
        for index in range(60):
            ctx = context(None, 0.0, timestamp=index / 30,
                          params={"audio_weight": 0.35, "video_weight": 0.65,
                                  "bass_boost": 1.5, "treble_limit": 0.4})
            ctx.audio_input = AudioInputFrame(features=AudioFeatures(ctx.timestamp, rms=rms, bass=bass,
                                               treble=treble, silence=silent))
            frame = effect.process(ctx)
        outputs.append(np.asarray(frame.strips[0].pixels))
    silent, loud, bass, treble = outputs
    assert 0 < silent.max() < 0.05
    assert loud.mean() > silent.mean()
    assert bass.mean() > loud.mean()
    assert np.ptp(treble[:, 2]) > 0


def test_fusion_local_mid_response_keeps_edge_color_without_global_color_mix():
    video = features((0.0, 1.0, 0.0))
    video.edge_profiles["top"] = ((120 / 255, 100 / 255, 90 / 255),) * 10
    output = steady("video_audio_fusion", video, mid=1.0)[0]
    hue, saturation, value = colorsys.rgb_to_hsv(120 / 255, 100 / 255, 90 / 255)
    np.testing.assert_allclose(output, colorsys.hsv_to_rgb(hue, saturation * 1.2, value), atol=1e-12)
