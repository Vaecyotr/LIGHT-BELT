"""Shared historical-campaign evidence, generated once per test session."""

import json
import math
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

    def compare(generated_path, recorded_path, *, revised_video_colors=False):
        actual = json.loads(generated_path.read_text(encoding="utf-8"))
        expected = json.loads(recorded_path.read_text(encoding="utf-8"))
        assert actual.pop("generated_from_head") == head
        historical_head = expected.pop("generated_from_head")
        assert len(historical_head) == 40
        assert all(c in "0123456789abcdef" for c in historical_head)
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
        assert actual == expected

    return compare
