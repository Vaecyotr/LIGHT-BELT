"""History slots follow their due time and the input owner's validity interval."""
from types import SimpleNamespace

import pytest

from light_engine.effects.history_stream import HistoryStreamEffect
from light_engine.media.video_presentation import VideoPresentation
from light_engine.media.video_worker import VideoSample
from light_engine.models import AudioFeatures, AudioInputFrame, AudioObservation, EffectContext, VideoColorInput, VideoFeatures
from light_engine.show.color_source import ColorSampler
from light_engine.show.models import ColorSourceSpec

RED = (1.0, 0.0, 0.0)
BLUE = (0.0, 0.0, 1.0)
GREEN = (0.0, 1.0, 0.0)
BLACK = (0.0, 0.0, 0.0)


def context(at, video_color=None, *, metadata=None, audio=None, count=10, sampler=None, **params):
    if sampler is None and video_color is not None:
        sampler = ColorSampler(ColorSourceSpec(type="video_average", fallback=BLACK))
    ctx = EffectContext(at, .05, video_features=VideoFeatures(at, video_color, video_color) if video_color is not None else None,
                        audio_input=audio,
                        mode_parameters={"cue_local_time": at, "strip_defs": ({"id": "line", "pixel_count": count},),
                                         "steps_per_second": 10, "color_sampler": sampler, **params})
    ctx.video_input = metadata
    return ctx


def window(start, hold=1.0, end=1.2):
    return VideoColorInput(start, hold, end)


def test_new_video_between_due_steps_never_backwrites_even_the_last_due_slot():
    effect = HistoryStreamEffect()
    effect.process(context(0, RED))
    frame = effect.process(context(.15, BLUE))
    assert effect._histories["line"][:2] == [None, RED]
    assert frame.strips[0].pixels[:2] == [BLACK, RED]


def test_new_video_preserves_previous_owner_valid_hold_at_last_due_slot():
    effect = HistoryStreamEffect()
    effect.process(context(0, RED, metadata=window(0, .2, .4)))
    effect.process(context(.15, BLUE, metadata=window(.15, .5, .7)))
    assert effect._histories["line"][:2] == [RED, RED]
    effect.process(context(.25, GREEN, metadata=window(.25, .6, .8)))
    assert effect._histories["line"][:3] == [BLUE, RED, RED]


def test_old_video_fade_is_evaluated_at_due_time_and_unknown_is_not_black():
    effect = HistoryStreamEffect()
    effect.process(context(0, RED, metadata=window(0, .1, .3)))
    effect.process(context(.4, BLACK, metadata=window(.4, .6, .8)))
    assert effect._histories["line"][:2] == [BLACK, None]
    assert effect._histories["line"][2] == pytest.approx((.5, 0, 0))
    assert effect._histories["line"][3:5] == [RED, RED]


def audio_frame(at, loudness, *, epoch=1, valid_until=.5):
    features = AudioFeatures(at, loudness=loudness)
    observation = AudioObservation(features, source_kind="program_pcm", source_epoch=epoch,
                                   sample_seq=round(at * 100) + 1, clock_domain="monotonic",
                                   received_ns=round(at * 1e9))
    return AudioInputFrame(observation, features, polled_ns=round(at * 1e9),
                           event_max_age_s=valid_until - at)


def test_authored_timeline_and_live_gain_use_independent_due_time_evidence():
    timeline = {"interpolation": "rgb_linear", "keyframes": (
        {"time": 0, "color": RED}, {"time": 1, "color": BLUE})}
    effect = HistoryStreamEffect()
    effect.process(context(0, audio=audio_frame(0, .2), color_timeline=timeline,
                           sample_gain_source="audio.loudness"))
    effect.process(context(.15, audio=audio_frame(.15, .8), color_timeline=timeline,
                           sample_gain_source="audio.loudness"))
    assert effect._histories["line"][0] == pytest.approx((.18, 0, .02))


def test_expired_audio_hold_cannot_be_resurrected_when_media_resumes():
    effect = HistoryStreamEffect()
    first = audio_frame(0, .5, valid_until=.2)
    effect.process(context(0, audio=first, sample_gain_source="audio.loudness"))
    expired = AudioInputFrame(polled_ns=1_000_000_000)
    effect.process(context(.1, audio=expired, sample_gain_source="audio.loudness"))
    assert effect._histories["line"][0] is None


def test_real_presentation_first_arrival_is_not_the_requested_past_position():
    video = VideoPresentation(.1)
    features = VideoFeatures(.1, BLUE, BLUE)
    video.update(.15, VideoSample(.1, features, False, .15))
    assert video.color_input.valid_from_s == .15
    effect = HistoryStreamEffect()
    effect.process(context(.15, BLUE, metadata=video.color_input))
    assert effect._histories["line"][:2] == [None, None]
    video.update(.25)
    effect.process(context(.25, BLUE, metadata=video.color_input))
    assert effect._histories["line"][:3] == [BLUE, None, None]
    video.update(.71)
    assert video.color_input is None


def test_fixed_time_video_refresh_preserves_history_then_resumes_once():
    effect = HistoryStreamEffect()
    effect.process(context(0, RED, metadata=window(0)))
    effect.process(context(.1, BLUE, metadata=window(.1)))
    saved = list(effect._histories["line"])
    for color in (GREEN, RED, GREEN):
        effect.process(context(.1, color, metadata=window(.1)))
        assert effect._histories["line"] == saved
    effect.process(context(.2, GREEN, metadata=window(.2)))
    assert effect._histories["line"][:3] == [GREEN, BLUE, RED]


def test_source_epoch_change_preserves_old_rgb_but_new_gain_starts_on_time():
    effect = HistoryStreamEffect()
    effect.process(context(0, audio=audio_frame(0, .2), sample_gain_source="audio.loudness"))
    newer = audio_frame(.15, .8, epoch=2)
    effect.process(context(.15, audio=newer, sample_gain_source="audio.loudness"))
    effect.process(context(.2, audio=AudioInputFrame(newer.observation, newer.features,
                           polled_ns=200_000_000),
                           sample_gain_source="audio.loudness"))
    assert effect._histories["line"][:3] == [(.8, .8, .8), (.2, .2, .2), (.2, .2, .2)]


def test_source_loss_or_unavailable_replacement_does_not_revive_old_hold():
    for replacement in (None, audio_frame(.1, .8, epoch=2)):
        effect = HistoryStreamEffect()
        effect.process(context(0, audio=audio_frame(0, .2), sample_gain_source="audio.loudness"))
        missing = (AudioInputFrame(polled_ns=100_000_000) if replacement is None else
                   AudioInputFrame(replacement.observation, polled_ns=100_000_000))
        effect.process(context(.1, audio=missing, sample_gain_source="audio.loudness"))
        assert effect._histories["line"][:2] == [None, (.2, .2, .2)]


def test_future_dated_audio_cannot_contribute_before_its_source_time():
    future = audio_frame(.2, .8)
    from dataclasses import replace
    future = replace(future, polled_ns=100_000_000)
    effect = HistoryStreamEffect()
    effect.process(context(.1, audio=future, sample_gain_source="audio.loudness"))
    assert effect._histories["line"][:2] == [None, None]


def test_delivered_audio_windows_fill_all_unwritten_due_slots():
    from dataclasses import replace
    effect = HistoryStreamEffect()
    params = dict(color=RED, steps_per_second=40, sample_gain_source="audio.loudness")
    effect.process(context(0, audio=audio_frame(0, .1), **params))
    frames = [audio_frame(at, level) for at, level in
              ((.025, .3), (.050, .6), (.075, .8), (.100, .9))]
    batch = replace(frames[-1], windows=tuple(frame.observation for frame in frames))
    result = effect.process(context(.1, audio=batch, **params))
    assert [pixel[0] for pixel in result.strips[0].to_uint8()[:5]] == [230, 204, 153, 76, 26]


def test_slots_before_color_application_use_previously_applied_color():
    effect = HistoryStreamEffect()
    effect.process(context(0, color=RED))
    effect.process(context(.5, color=GREEN))
    assert effect._histories["line"][:6] == [GREEN] + [RED] * 5


@pytest.mark.parametrize("count", [10, 19, 35, 75])
def test_long_deterministic_gap_only_samples_spatially_retained_capacity(count):
    calls = []
    sampler = SimpleNamespace(spec=SimpleNamespace(type="timeline"),
                              sample_position=lambda ctx, _: calls.append(ctx.mode_parameters["cue_local_time"]) or RED)
    effect = HistoryStreamEffect()
    effect.process(context(0, count=count, sampler=sampler))
    calls.clear()
    effect.process(context(100_000, count=count, sampler=sampler))
    assert len(calls) == count
    assert calls[-1] == 100_000
    assert calls[0] == pytest.approx(100_000 - (count - 1) / 10)
