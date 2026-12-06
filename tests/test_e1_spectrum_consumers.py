"""Independent PCM power references and production consumer regressions for E1-A."""

import numpy as np
import pytest
from scipy.signal import periodogram

from light_engine.analysis.audio import AudioAnalyzer
from light_engine.analysis.music_control import MusicControlAnalyzer
from light_engine.effects.scalar_source import ScalarSource
from light_engine.mapping import ZoneDef
from light_engine.mapping.physical import DigitalNodeFrame, PhysicalFrame
from light_engine.models import AudioFeatures, EffectContext, MusicControlState
from light_engine.outputs.ddp_output import DdpOutput
from light_engine.outputs.transform import OutputTransform
from light_engine.show import (
    AudioModulationChannelSpec, AudioModulationSpec, ColorSourceSpec, Cue,
    EffectSpec, ParameterModulationBindingSpec, ParameterModulationSpec,
    ShowDefinition, ShowRuntime, TargetResolver, TargetSelector, black_base_frame,
)
from light_engine.show.audio_modulation import CueAudioModulator
from light_engine.show.color_source import ColorSampler
from light_engine.show.parameter_modulation import CueParameterModulator


# Published nominal WLED-derived band boundaries, in Hz; independent of cache.
_EDGES = np.array((1, 2, 3, 5, 7, 10, 13, 19, 26, 33, 44, 56, 70, 86, 104, 165, 215)) * 22050 / 512
_PALETTE = ((1.0, 0.0, 0.0), (0.0, 0.0, 1.0))
_FALLBACK = (0.0, 1.0, 0.0)


def _tone(hz, sr=44100, n=2205, amplitude=0.05):
    return amplitude * np.sin(2 * np.pi * hz * np.arange(n) / sr)


def _reference(samples, sr):
    """SciPy's PSD normalization supplies an independent power-density oracle."""
    n = len(samples)
    frequencies, density = periodogram(samples, fs=sr, window=np.hanning(n),
                                       detrend="constant", scaling="density")
    step = sr / n
    result = []
    for low, high in zip(_EDGES, _EDGES[1:]):
        overlap = np.maximum(0.0, np.minimum(frequencies + step / 2, high + 22050 / 1024)
                             - np.maximum(frequencies - step / 2, low - 22050 / 1024))
        overlap[0] = 0.0
        if high > sr / 2 or high - low + 22050 / 512 < step:
            result.append(None)
        else:
            amplitude = np.sqrt(2.0 * np.dot(density, overlap))
            result.append(float(np.clip((20 * np.log10(max(amplitude, .001)) + 60) / 60, 0, 1)))
    return result


def _ctx(audio):
    return EffectContext(timestamp=0, delta_time=1 / 30, audio_features=audio)


def _audio(valid, value=.6):
    return AudioFeatures(timestamp=0, spectrum=tuple(value if flag else 0 for flag in valid),
                         spectrum_valid=tuple(valid), silence=False)


@pytest.mark.parametrize("kind", ["off_bin", "equal_mix", "noise"])
def test_managed_power_matches_independent_scipy_psd(kind):
    sr, n = 48000, 2400
    samples = (_tone(6837, sr, n) if kind == "off_bin" else
               _tone(237, sr, n) + _tone(6837, sr, n) if kind == "equal_mix" else
               np.random.default_rng(7).normal(0, .05, n))
    features = AudioAnalyzer(managed_spectrum=True).analyze(samples, .05, sr)
    for actual, expected in zip(features.spectrum, _reference(samples, sr)):
        if expected is not None:
            assert actual == pytest.approx(expected, abs=1e-10)
    if kind == "equal_mix":
        for hz, band in ((237, 3), (6837, 14)):
            isolated = AudioAnalyzer(managed_spectrum=True).analyze(_tone(hz, sr, n), .05, sr)
            assert features.spectrum[band] == pytest.approx(isolated.spectrum[band], abs=.001)


def test_boundary_sweep_shares_energy_without_a_discontinuity():
    # The 430.66 Hz boundary intentionally belongs to two nominal bands.
    values = []
    for hz in np.arange(400, 461, 2):
        features = AudioAnalyzer(managed_spectrum=True).analyze(_tone(hz), .05, 44100)
        expected = _reference(_tone(hz), 44100)
        assert features.spectrum[4:6] == pytest.approx(expected[4:6], abs=1e-10)
        values.append(features.spectrum[4:6])
    assert np.max(np.abs(np.diff(values, axis=0))) < .02
    assert min(values[len(values) // 2]) > .5


def test_fixed_frequency_response_is_monotonic_in_input_amplitude():
    levels = [.002, .005, .01, .02, .05, .1, .2]
    responses = [max(AudioAnalyzer(managed_spectrum=True).analyze(
        _tone(6837, amplitude=value), .05, 44100).spectrum) for value in levels]
    assert np.all(np.diff(responses) > 0)
    assert responses == pytest.approx([(20 * np.log10(v) + 60) / 60 for v in levels], abs=.015)


def test_nyquist_dominant_amplitude_has_no_double_sided_gain():
    samples = .05 * (-1.0) ** np.arange(400)
    features = AudioAnalyzer(managed_spectrum=True).analyze(samples, .05, 8000)
    assert features.dominant_frequency == 4000
    assert features.dominant_magnitude == pytest.approx(.05, abs=1e-8)
    assert not any(features.spectrum_valid[13:])
    near = AudioAnalyzer(managed_spectrum=True).analyze(_tone(3987, 8000, 400), .05, 8000)
    assert near.dominant_frequency == pytest.approx(3987, abs=20)
    assert all(np.isfinite(near.spectrum))


def test_cache_rebuild_silence_and_short_windows_report_actual_coverage():
    analyzer = AudioAnalyzer(managed_spectrum=True)
    for sr, n in ((44100, 2205), (8000, 400), (44100, 2), (44100, 1),
                  (48000, 1200), (48000, 2400), (22050, 1102)):
        for samples in (np.zeros(n), _tone(min(8500, sr / 3), sr, n)):
            features = analyzer.analyze(samples, .05, sr)
            # A fresh instance is an independent check against a stale cached key.
            reference = AudioAnalyzer(managed_spectrum=True).analyze(samples, .05, sr)
            assert features.spectrum == reference.spectrum
            assert features.spectrum_valid == reference.spectrum_valid
            if n <= 2:
                assert not any(features.spectrum_valid)
            assert all(valid or value == 0 for valid, value in zip(features.spectrum_valid, features.spectrum))
    dc = analyzer.analyze(np.ones(2205) * .2, .1, 44100)
    assert dc.silence and dc.spectrum == (0.0,) * 16
    assert any(dc.spectrum_valid)
    no_window_gain = analyzer.analyze(np.array([.05, -.05]), .2, 44100)
    assert no_window_gain.dominant_frequency == no_window_gain.dominant_magnitude == 0


@pytest.mark.parametrize("invalid", [np.nan, np.inf, -np.inf, 1j])
def test_illegal_pcm_is_rejected_before_arithmetic_and_state_mutation(invalid):
    analyzer = AudioAnalyzer(managed_spectrum=True)
    samples = np.full(400, invalid)
    with np.errstate(all="raise"), pytest.raises(ValueError, match="PCM|finite|real"):
        analyzer.analyze(samples, 0, 8000)
    expected = AudioAnalyzer(managed_spectrum=True).analyze(_tone(1000, 8000, 400), .05, 8000)
    assert analyzer.analyze(_tone(1000, 8000, 400), .05, 8000) == expected


def test_spectrum_palette_excludes_unavailable_values_and_preserves_valid_zero():
    sampler = ColorSampler(ColorSourceSpec(type="audio_spectrum_palette", palette=_PALETTE, fallback=_FALLBACK))
    valid = [False] * 16
    valid[0] = True
    ctx = _ctx(_audio(valid))
    assert sampler.sample_current(ctx) == pytest.approx((.4, 0, .6))
    assert sampler.sample_position(ctx, .5 / 15) == pytest.approx((.4, 0, .6))
    assert sampler.sample_position(ctx, 1 / 15) == _FALLBACK
    assert sampler.sample_current(_ctx(_audio([False] * 16))) == _FALLBACK
    assert sampler.sample_current(_ctx(_audio([True] * 16, 0))) == _PALETTE[0]


@pytest.mark.parametrize("valid,expected", [(False, 2.0), (True, 1.0)])
def test_actual_parameter_modulator_distinguishes_unavailable_and_zero(valid, expected):
    binding = ParameterModulationBindingSpec(target="contrast", mode="modulate", source="audio.spectrum[15]",
                                            output_min=.5, output_max=1.5)
    modulator = CueParameterModulator("coherent_noise_field", {"contrast": 2.0}, ParameterModulationSpec((binding,)))
    result = modulator.apply(_ctx(_audio([valid] * 16, 0)), {"contrast": 2.0})
    assert result.values["contrast"] == expected


def test_optional_group_bands_keep_missing_modulation_neutral_and_valid_silence_active():
    channel = AudioModulationChannelSpec(source="audio.treble", amount=.5, min_multiplier=.5,
                                         max_multiplier=1.5, smoothing_seconds=0)
    modulator = CueAudioModulator(AudioModulationSpec(brightness=channel, speed=channel))
    unavailable = _ctx(_audio([False] * 16, 0))
    assert ScalarSource("audio.treble").sample_optional(unavailable) is None
    assert modulator.multipliers(unavailable).brightness == 1
    assert modulator.multipliers(unavailable).speed == 1
    valid_zero = _ctx(_audio([True] * 16, 0))
    assert ScalarSource("audio.treble").sample_optional(valid_zero) == 0
    assert modulator.multipliers(valid_zero).brightness == .5
    music_channel = AudioModulationChannelSpec(source="music.bass_ambient", amount=.5,
                                               min_multiplier=.5, max_multiplier=1.5, smoothing_seconds=0)
    music_modulator = CueAudioModulator(AudioModulationSpec(brightness=music_channel))
    unavailable.music_control_state = MusicControlState(timestamp=0, bass_ambient=0)
    valid_zero.music_control_state = MusicControlState(timestamp=0, bass_ambient=0)
    assert music_modulator.multipliers(unavailable).brightness == 1
    assert music_modulator.multipliers(valid_zero).brightness == .5
    # Explicit old band-only input remains a legitimate source.
    assert ScalarSource("audio.treble").sample_optional(_ctx(AudioFeatures(timestamp=0, treble=.7))) == .7


def test_music_control_does_not_decay_bass_baseline_from_unknown_spectrum():
    analyzer = MusicControlAnalyzer()
    analyzer.update(_audio([True] * 16, .6))
    for i in range(1, 9):
        unknown = _audio([False] * 16, 0)
        unknown.timestamp = i * .025
        state = analyzer.update(unknown)
        assert state.bass_pulse == 0
    resumed = _audio([True] * 16, .6)
    resumed.timestamp = .25
    recovered = analyzer.update(resumed)
    assert recovered.bass_pulse == 0
    assert recovered.transient == 0
    assert recovered.energy_trend == 0
    unknown = _audio([False] * 16, 0)
    unknown.timestamp = .275
    analyzer.update(unknown)
    resumed.timestamp = .3
    resumed.rms = 1.0
    assert analyzer.update(resumed).transient > .5


def test_show_runtime_uses_valid_global_spectrum_and_authored_fallback_in_rgb():
    definition = ZoneDef(id="strip_a", pixel_count=10)
    cue = Cue(id="palette", start=0, end=2, target=TargetSelector("digital_strip", id="strip_a"),
              effect=EffectSpec(mode="fixed", id="static", params={"color": (1., 1., 1.)}),
              color_source=ColorSourceSpec(type="audio_spectrum_palette", palette=_PALETTE, fallback=_FALLBACK))
    show = ShowDefinition(2, "spectrum-consumer", 2, (cue,))
    for valid, expected in (([True] + [False] * 15, (.4, 0, .6)), ([False] * 16, _FALLBACK)):
        runtime = ShowRuntime(show, TargetResolver((), (definition,)), seed=9)
        base = black_base_frame(timestamp=0, sequence=0, analog_zones=(), digital_strips=(definition,))
        result = runtime.render(_ctx(_audio(valid)), base)
        assert all(pixel == pytest.approx(expected) for pixel in result.strips[0].pixels)
        transformed = OutputTransform(global_brightness=.65, gamma=1.3).apply_to_frame(result)
        output = DdpOutput(mode="memory")
        output.open()
        try:
            output.send_frame(PhysicalFrame(sequence=result.sequence, timestamp=result.timestamp,
                                           digital_frames=[DigitalNodeFrame(node_id=1, host="192.0.2.1", port=4048,
                                                                            pixels=transformed.strips[0].pixels)]))
            datagrams = output.get_sent_datagrams()
            expected_rgb = bytes(round((channel * .65) ** 1.3 * 255) for channel in expected)
            assert len(datagrams) == 1
            assert datagrams[0][0][10:] == expected_rgb * 10
        finally:
            output.close()
