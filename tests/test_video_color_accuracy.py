"""Independent encoded-RGB references for video color analysis."""

import math

import cv2
import numpy as np
import pytest

from light_engine.analysis.video import VideoAnalyzer
from light_engine.config import Config
from light_engine.mapping.resolve import sample_edge_pixels
from light_engine.models import VideoFeatures


def _analyzer(size=(160, 90)):
    config = Config()
    config._data["system"]["video"]["analysis_size"] = list(size)
    config._data["system"]["smoothing"]["color_smoothing"] = 0
    return VideoAnalyzer(config)


def _integral_reference(profile, count):
    # Fractional interval overlap is calculated independently per destination.
    length = len(profile)
    result = []
    for target in range(count):
        start, stop = target * length / count, (target + 1) * length / count
        color = np.zeros(3)
        for source, sample in enumerate(profile):
            overlap = max(0, min(stop, source + 1) - max(start, source))
            color += overlap * np.asarray(sample)
        result.append(color / (stop - start))
    return np.asarray(result)


def test_saturated_letterboxed_frame_has_finite_bounded_metrics():
    frame = np.zeros((90, 160, 3), dtype=np.uint8)
    frame[15:75] = (0, 255, 0)
    frame[15:22] = (0, 0, 255)
    analyzer = _analyzer()
    for index in range(20):
        features = analyzer.analyze(frame, index * 0.1)
        for value in (features.brightness, features.saturation, features.scene_change):
            assert math.isfinite(value) and 0 <= value <= 1


@pytest.mark.parametrize("color", [(0, 0, 0), (255, 255, 255), (70, 70, 70),
    (255, 0, 0), (0, 255, 0), (0, 0, 255)])
@pytest.mark.parametrize("height", [30, 60, 90])
def test_metric_bounds_for_different_picture_areas(color, height):
    frame = np.zeros((90, 160, 3), dtype=np.uint8)
    start = (90 - height) // 2
    frame[start:start + height] = color
    features = _analyzer().analyze(frame, 0)
    for value in (features.brightness, features.saturation, features.scene_change):
        assert math.isfinite(value) and 0 <= value <= 1


@pytest.mark.parametrize("field", ["brightness", "saturation", "scene_change"])
@pytest.mark.parametrize("invalid", [-0.01, 1.01, float("nan"), float("inf")])
def test_illegal_feature_metrics_keep_failing_validation(field, invalid):
    with pytest.raises(ValueError):
        VideoFeatures(0, (0, 0, 0), (0, 0, 0), **{field: invalid})


@pytest.mark.parametrize("kind,want", [
    ("white_row", (1 / 15, 1 / 15, 1)),
    ("green_blue", (0, 7 / 15, 8 / 15)),
])
def test_edge_depth_uses_encoded_rgb_area(kind, want):
    frame = np.full((90, 160, 3), (255, 0, 0), dtype=np.uint8)
    if kind == "white_row":
        frame[0] = 255
    else:
        frame[:7] = (0, 255, 0)
    features = _analyzer().analyze(frame, 0)
    pixels = sample_edge_pixels(features.edge_profiles["top"], 75)
    np.testing.assert_allclose(pixels, np.tile(want, (75, 1)), atol=1e-6)


@pytest.mark.parametrize("length,count", [(160, 1), (160, 10), (160, 19),
    (160, 35), (160, 75), (160, 97), (90, 19), (90, 75), (5, 3)])
def test_resampling_matches_independent_area_integral(length, count):
    profile = tuple((float(i % 2), i / (length - 1), float((i + 1) % 2))
                    for i in range(length))
    actual = sample_edge_pixels(profile, count)
    np.testing.assert_allclose(actual, _integral_reference(profile, count), atol=1e-6)


def test_upsampling_uses_source_and_target_cell_centers():
    profile = ((1., 0., 0.), (0., 0., 1.))
    # Centers in source-cell coordinates are -0.25, 0.25, 0.75, 1.25.
    want = [(1, 0, 0), (.75, 0, .25), (.25, 0, .75), (0, 0, 1)]
    np.testing.assert_allclose(sample_edge_pixels(profile, 4), want, atol=1e-7)


@pytest.mark.parametrize("vertical", [False, True])
def test_source_edge_detail_survives_until_destination_area_sampling(vertical):
    length = 90 if vertical else 160
    source = np.asarray([(i % 3 * 100, i * 255 // (length - 1), (i + 1) % 2 * 255)
                         for i in range(length)], dtype=np.uint8)
    frame = (np.broadcast_to(source[:, None], (90, 160, 3)).copy() if vertical
             else np.broadcast_to(source[None], (90, 160, 3)).copy())
    profile = _analyzer().analyze(frame, 0).edge_profiles["left" if vertical else "top"]
    assert len(profile) == length
    np.testing.assert_allclose(sample_edge_pixels(profile, 75),
        _integral_reference(source[:, ::-1] / 255., 75), atol=1e-6)


def test_seventy_five_distinct_color_bands_reach_seventy_five_units():
    colors = np.asarray([((i * 73) % 256, (i * 151) % 256, (i * 47) % 256)
                         for i in range(75)], dtype=np.uint8)
    frame = np.broadcast_to(np.repeat(colors, 2, axis=0)[None], (90, 150, 3)).copy()
    profile = _analyzer((150, 90)).analyze(frame, 0).edge_profiles["top"]
    np.testing.assert_allclose(sample_edge_pixels(profile, 75), colors[:, ::-1]/255, atol=1e-6)


@pytest.mark.parametrize("start,stop,subtitle", [(23, 67, False), (7, 70, False),
    (10, 80, True)])
def test_thick_asymmetric_and_subtitled_mattes_share_active_coordinates(start, stop, subtitle):
    frame = np.zeros((90, 160, 3), dtype=np.uint8)
    frame[start:stop] = (180, 0, 0)
    if subtitle:
        frame[84:87, 45:115] = 255
    features = _analyzer().analyze(frame, 0)
    want = (0, 0, 180 / 255)
    assert features.average_rgb == pytest.approx(want)
    assert features.dominant_rgb == pytest.approx(want)
    for color in features.zone_colors.values():
        assert color == pytest.approx(want)
    for profile in features.edge_profiles.values():
        np.testing.assert_allclose(profile, np.tile(want, (len(profile), 1)), atol=1e-6)


def test_same_active_picture_has_same_zones_and_edges_inside_different_mattes():
    picture = np.full((60, 160, 3), (10, 220, 10), dtype=np.uint8)
    picture[:12] = (10, 10, 220)
    picture[:, :20] = (150, 50, 70)
    first = np.zeros((90, 160, 3), dtype=np.uint8)
    second = np.zeros((120, 160, 3), dtype=np.uint8)
    first[15:75] = second[30:90] = picture
    a = _analyzer((160, 90)).analyze(first, 0)
    b = _analyzer((160, 120)).analyze(second, 0)
    assert a.zone_colors == pytest.approx(b.zone_colors)
    for edge in a.edge_profiles:
        np.testing.assert_allclose(a.edge_profiles[edge], b.edge_profiles[edge], atol=1e-7)


def test_original_nearest_resized_matte_example_has_only_raster_quantization_error():
    picture = np.full((60, 160, 3), (10, 220, 10), dtype=np.uint8)
    picture[:7] = (10, 10, 220)
    padded = np.zeros((90, 160, 3), dtype=np.uint8)
    padded[15:75] = picture
    full = cv2.resize(picture, (160, 90), interpolation=cv2.INTER_NEAREST)
    a = _analyzer().analyze(padded, 0)
    b = _analyzer().analyze(full, 0)
    # One row of the 30-row full top cell accounts for at most 7 RGB8 codes.
    np.testing.assert_allclose(a.zone_colors["top"], b.zone_colors["top"], atol=7/255)
    np.testing.assert_allclose(a.edge_profiles["top"], b.edge_profiles["top"], atol=7/255)


@pytest.mark.parametrize("kind", ["dark_color", "single_side", "black", "gray"])
def test_ambiguous_dark_picture_is_preserved(kind):
    frame = np.full((90, 160, 3), (100, 80, 40), dtype=np.uint8)
    if kind == "dark_color":
        frame[:20] = frame[-20:] = (12, 2, 1)
    elif kind == "single_side":
        frame[:25] = 0
    elif kind == "black":
        frame[:] = 0
    else:
        frame[:] = 9
    analyzer = _analyzer()
    assert analyzer._black_border_mask(frame).all()
    features = analyzer.analyze(frame, 0)
    assert features.average_rgb == pytest.approx(tuple(frame.mean(axis=(0, 1))[::-1] / 255))


def test_border_detection_reacts_to_disappearance_and_reset():
    analyzer = _analyzer()
    frame = np.zeros((90, 160, 3), dtype=np.uint8)
    frame[23:67] = (180, 0, 0)
    assert analyzer.analyze(frame, 0).average_rgb == pytest.approx((0, 0, 180/255))
    frame[:] = (0, 180, 0)
    assert analyzer.analyze(frame, .1).average_rgb == pytest.approx((0, 180/255, 0))
    analyzer.reset()
    assert analyzer.analyze(np.zeros_like(frame), 0).average_rgb == (0, 0, 0)


def test_sparse_colored_scene_fading_to_black_retains_its_picture_bounds():
    frame = np.zeros((90, 160, 3), dtype=np.uint8)
    for column in range(30, 130):
        height = min(column - 29, 130 - column, 40)
        frame[45 - height:45 + height, column, 1] = 100
    assert _analyzer()._black_border_mask(frame).all()


def test_neighboring_color_cluster_wins_across_quantization_boundary():
    frame = np.empty((90, 160, 3), dtype=np.uint8)
    frame[:, :50] = (31, 31, 200)
    frame[:, 50:100] = (32, 32, 201)
    frame[:, 100:] = (180, 60, 30)
    actual = _analyzer().analyze(frame, 0).dominant_rgb
    assert actual == pytest.approx((200.5 / 255, 31.5 / 255, 31.5 / 255))


def test_nearly_equal_red_blue_competition_is_stable_and_true_cut_is_prompt():
    analyzer = _analyzer()
    values = []
    for index, blue_columns in enumerate((80, 79, 81, 79, 80, 78)):
        frame = np.full((90, 160, 3), (0, 0, 255), dtype=np.uint8)
        frame[:, :blue_columns] = (255, 0, 0)
        values.append(analyzer.analyze(frame, index * .1).dominant_rgb)
    np.testing.assert_allclose(values, np.tile(values[0], (len(values), 1)), atol=1e-7)
    for color in ((0, 0, 255), (255, 0, 0)):
        frame[:] = color
        assert analyzer.analyze(frame, 1).dominant_rgb == pytest.approx(tuple(np.array(color)[::-1]/255))


def test_slow_red_blue_area_change_eventually_adopts_new_dominant_color():
    analyzer = _analyzer()
    red = []
    for index, blue_columns in enumerate(range(120, 35, -5)):
        frame = np.full((90, 160, 3), (0, 0, 255), dtype=np.uint8)
        frame[:, :blue_columns] = (255, 0, 0)
        red.append(analyzer.analyze(frame, index*.1).dominant_rgb[0])
    assert red[0] == 0 and red[-1] == 1
    assert np.all(np.diff(red) >= 0)


@pytest.mark.parametrize("color", [(0, 0, 0), (18, 0, 0), (100, 100, 100)])
def test_uniform_black_dark_blue_and_gray_keep_actual_color(color):
    frame = np.full((90, 160, 3), color, dtype=np.uint8)
    assert _analyzer().analyze(frame, 0).dominant_rgb == pytest.approx(tuple(np.array(color)[::-1]/255))


def test_meaningful_color_subject_survives_near_black_background():
    frame = np.full((90, 160, 3), (8, 6, 10), dtype=np.uint8)
    frame[20:70, 45:115] = (20, 90, 200)
    assert _analyzer().analyze(frame, 0).dominant_rgb == pytest.approx((200/255, 90/255, 20/255))


def test_sparse_color_noise_does_not_replace_black_scene():
    frame = np.zeros((90, 160, 3), dtype=np.uint8)
    rng = np.random.default_rng(287)
    frame.reshape(-1, 3)[rng.choice(frame.shape[0]*frame.shape[1], 80, replace=False)] = rng.integers(30, 256, (80, 3))
    assert _analyzer().analyze(frame, 0).dominant_rgb == (0, 0, 0)
