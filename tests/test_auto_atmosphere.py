from dataclasses import replace
from pathlib import Path

from light_engine.config import Config
from light_engine.mapping import Layout, ZoneDef
from light_engine.models import AudioFeatures, AudioInputFrame, AudioObservation, EffectContext, VideoFeatures


def _renderer():
    from light_engine.auto_atmosphere import AutoAtmosphere

    return AutoAtmosphere(Layout(strips=[
        ZoneDef("strip_11", pixel_count=10, video_zone="top"),
        ZoneDef("strip_21", pixel_count=10, video_zone="bottom"),
        ZoneDef("strip_31", pixel_count=10, video_zone="left"),
        ZoneDef("strip_41", pixel_count=10, video_zone="right"),
        ZoneDef("strip_12", pixel_count=75, video_zone="top"),
        ZoneDef("strip_43", pixel_count=35, video_zone="right"),
    ]))


def _render(renderer, context, *, paused=False, audio=False):
    return {
        strip.strip_id: strip.pixels
        for strip in renderer.render(context, video_paused=paused, audio_active=audio).strips
    }


def test_four_tv_edges_and_continuously_moving_cabin():
    colors = {"top": (1, 0, 0), "bottom": (0, 1, 0), "left": (0, 0, 1), "right": (1, 0, 1)}
    video = VideoFeatures(timestamp=0, zone_colors=colors, average_rgb=(0.2, 0.4, 0.7), dominant_rgb=(0.2, 0.4, 0.7))
    context = EffectContext(10, 1 / 30, video_features=video)
    renderer = _renderer()
    first = _render(renderer, context)
    later = _render(renderer, replace(context, timestamp=10.34, delta_time=0.34))
    for ident, side in zip(("11", "21", "31", "41"), colors):
        pixels = first["strip_" + ident]
        assert len(pixels) == 10
        for pixel in pixels:
            assert max(pixel) > 0
            assert tuple(channel > 0 for channel in pixel) == tuple(channel > 0 for channel in colors[side])
        assert pixels == later["strip_" + ident]
    assert len(first["strip_12"]) == 75
    assert len(first["strip_43"]) == 35
    assert first["strip_12"] != later["strip_12"]
    assert all(max(pixel) > 0 for pixel in later["strip_12"])


def test_real_single_beat_affects_right_wall_and_does_not_repeat():
    renderer, control = _renderer(), _renderer()
    video = VideoFeatures(timestamp=0, average_rgb=(0.12, 0.22, 0.75), dominant_rgb=(0.12, 0.22, 0.75))
    audio = AudioFeatures(timestamp=103, rms=0.8, bass=0.9, silence=False)
    beat = AudioObservation(audio, source_epoch=1, sample_seq=2, media_time_s=103,
                            beat_event=True, event_id="beat-2", event_strength=1)
    for index in range(121):
        elapsed = index / 30
        timestamp = 17 + elapsed
        feed = AudioInputFrame(observation=beat, features=audio, events=(beat,) if index >= 1 else ())
        context = EffectContext(timestamp, 1 / 30, video_features=video, audio_input=feed,
                                mode_parameters={"media_position": 103 + elapsed - 1 / 30})
        actual = _render(renderer, context, audio=True)
        baseline = _render(control, replace(context, audio_input=replace(feed, events=())), audio=True)
        assert actual["strip_12"] == baseline["strip_12"]
        if index == 1:
            changed = sum(a != b for a, b in zip(actual["strip_43"], baseline["strip_43"]))
            assert 0 < changed < 18
        if index == 120:
            assert actual == baseline


def test_paused_video_is_static_and_live_audio_can_drive_it():
    renderer = _renderer()
    context = EffectContext(3.0, 1 / 30, video_features=VideoFeatures(timestamp=0, average_rgb=(0.1, 0.2, 0.8), dominant_rgb=(0.1, 0.2, 0.8)))
    paused = _render(renderer, context, paused=True)
    later = replace(context, timestamp=4.0, delta_time=1.0)
    assert _render(renderer, later, paused=True) == paused
    audio = AudioFeatures(timestamp=0, rms=0.7, bass=0.8, silence=False)
    assert _render(renderer, replace(later, timestamp=5.0, audio_input=AudioInputFrame(features=audio)),
                   paused=True, audio=True)["strip_12"] != paused["strip_12"]


def test_audio_only_uses_measured_spectral_balance():
    bass = AudioFeatures(timestamp=0, rms=0.6, bass=0.9, silence=False)
    treble = AudioFeatures(timestamp=0, rms=0.6, treble=0.9, silence=False)
    context = EffectContext(0, 1 / 30, audio_input=AudioInputFrame(features=bass))
    a = _render(_renderer(), context, audio=True)
    b = _render(_renderer(), replace(context, audio_input=AudioInputFrame(features=treble)), audio=True)
    assert a["strip_11"] != b["strip_11"]
    assert max(a["strip_11"][0]) > 0


def test_audio_only_loudness_modulates_short_band_without_a_beat():
    quiet = AudioFeatures(timestamp=0, rms=0.2, bass=0.3, silence=False)
    loud = replace(quiet, loudness=0.9)
    ctx = EffectContext(1, 0.4, audio_input=AudioInputFrame(features=quiet))
    a = _render(_renderer(), ctx, audio=True)
    b = _render(_renderer(), replace(ctx, audio_input=AudioInputFrame(features=loud)), audio=True)
    assert max(b["strip_11"][0]) > max(a["strip_11"][0])


def test_pause_keeps_picture_after_accent_and_resuming_does_not_repeat_it():
    renderer = _renderer()
    color = (0.12, 0.22, 0.75)
    video = VideoFeatures(timestamp=103, average_rgb=color, dominant_rgb=color)
    audio = AudioFeatures(timestamp=0, rms=0.8, bass=0.9, silence=False)
    beat = AudioObservation(audio, source_kind="phone_pcm", source_epoch=1, sample_seq=2,
                            clock_domain="monotonic", captured_ns=2_000_000_000,
                            beat_event=True, event_id="beat-2", event_strength=1)
    feed = AudioInputFrame(observation=beat, features=audio, polled_ns=1_970_000_000)
    ctx = EffectContext(17, 0.03, video_features=video, audio_input=feed)
    _render(renderer, ctx, paused=True, audio=True)
    ctx = replace(ctx, timestamp=17.03, audio_input=replace(feed, events=(beat,), polled_ns=2_000_000_000))
    accented = _render(renderer, ctx, paused=True, audio=True)
    paused = _render(renderer, replace(ctx, timestamp=17.06), paused=True)
    assert len(set(accented["strip_43"])) > 1
    assert len(set(paused["strip_43"])) > 1
    settled = _render(renderer, replace(ctx, timestamp=19.06, delta_time=2), paused=True)
    assert len(set(settled["strip_43"])) == 1
    assert all(max(rgb) > 0 for rgb in settled["strip_43"])
    resumed = _render(renderer, replace(ctx, timestamp=19.09), paused=True, audio=True)
    ref = _renderer()
    _render(ref, EffectContext(17, 0.03, video_features=video, audio_input=feed), paused=True, audio=True)
    _render(ref, replace(ctx, audio_input=replace(ctx.audio_input, events=())), paused=True, audio=True)
    _render(ref, replace(ctx, timestamp=17.06), paused=True)
    _render(ref, replace(ctx, timestamp=19.06, delta_time=2), paused=True)
    assert resumed == _render(ref, replace(ctx, timestamp=19.09, audio_input=feed), paused=True, audio=True)


def test_valid_black_picture_stays_black_even_with_audio():
    audio = AudioFeatures(timestamp=0, rms=1, bass=1, treble=1, silence=False)
    video = VideoFeatures(timestamp=0, average_rgb=(0, 0, 0), dominant_rgb=(0, 0, 0))
    ctx = EffectContext(1, 0.03, video_features=video, audio_input=AudioInputFrame(features=audio))
    frame = _render(_renderer(), ctx, audio=True)
    assert {pixel for pixels in frame.values() for pixel in pixels} == {(0, 0, 0)}


def test_bass_redistributes_motion_towards_the_floor_without_recoloring_picture():
    from light_engine.auto_atmosphere import AutoAtmosphere

    profile = Path(__file__).resolve().parents[1] / "config/profiles/rk3588-host-service.yaml"
    layout = Layout.from_config(Config(profile))
    red = (1, 0, 0)
    video = VideoFeatures(0, red, red)
    def contrast(bass, treble):
        audio = AudioFeatures(0, rms=0.5, bass=bass, treble=treble, silence=False)
        ctx = EffectContext(1, 0.3, video_features=video, audio_input=AudioInputFrame(features=audio))
        frame = _render(AutoAtmosphere(layout), ctx, audio=True)
        assert all(g == b == 0 for pixels in frame.values() for _, g, b in pixels)
        return {k: max(c[0] for c in v) - min(c[0] for c in v) for k, v in frame.items()}

    low, high = contrast(1, 0), contrast(0, 1)
    assert low["strip_22"] > high["strip_22"]
    assert high["strip_12"] > low["strip_12"]


def test_production_layout_is_complete_and_keeps_picture_edge_order():
    from light_engine.auto_atmosphere import AutoAtmosphere

    profile = Path(__file__).resolve().parents[1] / "config/profiles/rk3588-host-service.yaml"
    layout = Layout.from_config(Config(profile))
    renderer = AutoAtmosphere(layout)
    red, blue = (1, 0, 0), (0, 0, 1)
    video = VideoFeatures(0, (0.5, 0, 0.5), red, edge_profiles={"right": (red, blue)})
    frame = _render(renderer, EffectContext(1, 0.03, video_features=video))
    assert {key: len(value) for key, value in frame.items()} == {
        strip.id: strip.pixel_count for strip in layout.strips
    }
    edge = next(strip.id for strip in layout.strips if strip.video_zone == "right" and strip.pixel_count > 1)
    first, last = frame[edge][0], frame[edge][-1]
    assert first[0] > first[2] and last[2] > last[0]
