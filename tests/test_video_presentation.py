"""Video lateness changes its cue contribution without changing cue geometry."""

import pytest

from light_engine.media.video_presentation import VideoPresentation
from light_engine.media.video_worker import VideoSample
from light_engine.models import EffectContext, VideoFeatures
from light_engine.show.color_source import ColorSampler
from light_engine.show.models import ColorSourceSpec


def sample(at, color=(1.0, 0.0, 0.0)):
    return VideoSample(at, VideoFeatures(timestamp=at, average_rgb=color, dominant_rgb=color), False, at)


def test_diagnostics_hold_and_decay_are_separate_and_recovery_is_immediate():
    video = VideoPresentation(0.1)
    video.update(1.0, sample(1.0))
    assert video.weight == 1.0 and video.phase == "fresh"
    video.update(1.28)
    assert video.phase == "stale" and video.weight == 1.0
    video.update(1.5)
    assert video.weight == pytest.approx(0.5)
    assert video.features.average_rgb == (1.0, 0.0, 0.0)
    video.update(1.51, sample(1.5, color=(0.0, 1.0, 0.0)))
    assert video.phase == "fresh" and video.weight == 1.0
    assert video.features.average_rgb == (0.0, 1.0, 0.0)


def test_stale_arrivals_cannot_revive_a_fully_degraded_video_contribution():
    video = VideoPresentation(0.1)
    video.update(1.0, sample(1.0))
    video.update(1.61)
    assert video.features is None and video.weight == 0
    video.update(1.62, sample(1.3))
    assert video.phase == "stale" and video.features is None
    video.update(1.63, sample(1.61, color=(0.0, 1.0, 0.0)))
    assert video.features.average_rgb == (0.0, 1.0, 0.0) and video.weight == 1.0
    video.reset()
    assert video.features is None and video.position is None


def test_fallback_deadline_applies_even_when_the_render_tick_misses_it():
    video = VideoPresentation(0.1)
    video.update(1.0, sample(1.0))
    video.update(1.5)
    assert video.weight == pytest.approx(0.5)
    video.update(1.7, sample(1.3))
    assert video.phase == "stale" and video.features is None and video.weight == 0
    video.update(1.72, sample(1.71, color=(0.0, 1.0, 0.0)))
    assert video.features.average_rgb == (0.0, 1.0, 0.0) and video.weight == 1.0


def test_confirmed_video_end_revokes_color_without_waiting_for_age():
    video = VideoPresentation(0.1)
    video.update(1.0, sample(1.0))
    video.update(1.1, VideoSample(1.1, None, True, 1.1))
    assert video.phase == "ended" and video.ended
    assert video.features is None and video.weight == 0


def test_only_video_color_source_blends_toward_its_own_fallback():
    video = sample(1.0).features
    ctx = EffectContext(1, 1 / 30, video_features=video, video_color_weight=0.25)
    cool = ColorSampler(ColorSourceSpec(type="video_average", fallback=(0.0, 0.0, 1.0)))
    warm = ColorSampler(ColorSourceSpec(type="video_dominant", fallback=(0.0, 1.0, 0.0)))
    assert cool.sample_current(ctx) == (0.25, 0.0, 0.75)
    assert warm.sample_current(ctx) == (0.25, 0.75, 0.0)
    assert video.average_rgb == (1.0, 0.0, 0.0)
