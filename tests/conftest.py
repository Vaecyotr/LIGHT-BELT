"""Shared historical-campaign evidence, generated once per test session."""

import json
import math
import re
import subprocess

import pytest


_REVISED_VIDEO_METRICS = {
    "ab_sequence_distances": {"video_ambient:smoothing", "video_audio_fusion:source_weight"},
    "cue_metrics": {
        "FX_video_ambient_CONTRAST_smoothing_high",
        "FX_video_ambient_IDENTITY",
        "FX_video_audio_fusion_CONTRAST_source_weight_high",
        "FX_video_audio_fusion_CONTRAST_source_weight_low",
        "FX_video_audio_fusion_IDENTITY",
        "VID_chase_internal_video",
        "VID_fusion_MOD_audio_weight",
        "VID_fusion_MOD_bass_boost",
        "VID_fusion_MOD_treble_limit",
        "VID_fusion_MOD_video_weight",
        "VID_fusion_treble_live_A",
        "VID_fusion_treble_live_B",
    },
}

_VECTORIZED_RIPPLE_CUES = (
    "AUD_onset_floor_modulation",
    "FX_onset_ripple_CONTRAST_wave_speed_high",
    "FX_onset_ripple_CONTRAST_wave_speed_low",
    "FX_onset_ripple_IDENTITY",
)


def _assert_rounding_equivalent(actual, expected, path):
    assert type(actual) is type(expected), path
    if isinstance(expected, dict):
        assert actual.keys() == expected.keys(), path
        for key, value in expected.items():
            _assert_rounding_equivalent(actual[key], value, (*path, key))
    elif isinstance(expected, list):
        assert len(actual) == len(expected), path
        for index, value in enumerate(expected):
            _assert_rounding_equivalent(actual[index], value, (*path, index))
    elif isinstance(expected, float):
        assert math.isclose(actual, expected, rel_tol=0.0, abs_tol=2e-14), path
    else:
        assert actual == expected, path


@pytest.fixture(scope="session")
def single_strip_regeneration(tmp_path_factory):
    from scripts.acceptance.generate_single_strip_acceptance_campaign import generate

    root = tmp_path_factory.mktemp("single-strip-evidence")
    output, baseline = root / "show", root / "baseline"
    generate(output, baseline)
    return output, baseline


@pytest.fixture(scope="session")
def assert_campaign_evidence():
    """Compare all behavior; separately validate generation provenance."""
    head = subprocess.check_output(["git", "rev-parse", "HEAD"], text=True).strip()

    def compare(generated_path, recorded_path, *, revised_video_colors=False,
                revised_history_capture=False, vectorized_ripple=False):
        actual = json.loads(generated_path.read_text(encoding="utf-8"))
        expected = json.loads(recorded_path.read_text(encoding="utf-8"))
        assert actual.pop("generated_from_head") == head
        historical_head = expected.pop("generated_from_head")
        assert len(historical_head) == 40
        assert all(c in "0123456789abcdef" for c in historical_head)
        if revised_history_capture:
            # The archived inventory used per-position output recoloring.
            # E1-A requires insertion-time RGB capture for this effect only.
            old_history = next(item for item in expected["effect_inventory"] if item["id"] == "history_stream")
            new_history = next(item for item in actual["effect_inventory"] if item["id"] == "history_stream")
            assert old_history["color_source_support"] == "POSITIONAL"
            assert new_history["color_source_support"] == "HISTORY"
            old_history["color_source_support"] = "HISTORY"
        if revised_video_colors:
            # The historical artifact predates the video RGB contract changes.
            # Scoped production tests assert current color mathematics.
            for group, keys in _REVISED_VIDEO_METRICS.items():
                for key in keys:
                    measure = actual[group].pop(key)
                    archived = expected[group].pop(key)
                    if group == "cue_metrics":
                        assert measure.keys() == archived.keys()
                        for contract in ("frame_count", "warmup_seconds_excluded", "finite",
                                         "lit_count_birth_steps", "lit_count_death_steps"):
                            assert measure[contract] == archived[contract], (key, contract)
                        assert measure["all_black_fraction"] < 1
                    else:
                        assert math.isfinite(measure) and measure > 0
        if vectorized_ripple:
            # Vector accumulation preserves the envelope but changes float64
            # rounding. The campaign still checks repeat generation byte for byte.
            for cue in _VECTORIZED_RIPPLE_CUES:
                measure = actual["cue_metrics"].pop(cue)
                archived = expected["cue_metrics"].pop(cue)
                for row in (measure, archived):
                    assert re.fullmatch(r"[0-9a-f]{64}", row.pop("digest_sha256")), cue
                _assert_rounding_equivalent(measure, archived, ("cue_metrics", cue))
        assert actual == expected

    return compare
