"""Consumer checks for the offline score preview, independent of artwork."""

import numpy as np
import json
import pytest
import soundfile as sf
import gzip
from pathlib import Path

from scripts.acceptance.render_program import ZeroOriginClock, strip_panel
from scripts.acceptance.assemble_program import compare
from scripts.acceptance.offline_program_pcm import OfflineCapture, OfflineProgramPCM
from light_engine.config import Config
from scripts.acceptance.replay_program_features import StoredProgramFeatures


ARCHIVED_PCM_ANALYSIS = "ManagedAudioInput program_pcm; causal50ms window/25ms hop; actual stereo managed-spectrum DSP"


@pytest.mark.parametrize("archived", [False, True])
def test_audio_only_replay_preserves_new_video_analysis(tmp_path, archived):
    """Stored audio must not replace independently recomputed video facts."""
    import argparse
    from dataclasses import asdict
    import hashlib
    import shutil
    import subprocess

    import cv2

    from light_engine.models import AudioFeatures
    from scripts.acceptance.render_program import AUDIO_ANALYSIS, PCM_MODEL, SAMPLING, render

    if shutil.which("ffmpeg") is None:
        pytest.skip("Real media replay requires FFmpeg")
    video = tmp_path / "blue.avi"
    writer = cv2.VideoWriter(str(video), cv2.VideoWriter_fourcc(*"FFV1"), 30, (160, 90))
    assert writer.isOpened()
    for _ in range(6):
        writer.write(np.full((90, 160, 3), (255, 0, 0), dtype=np.uint8))
    writer.release()
    audio = tmp_path / "audio.wav"
    sf.write(audio, np.zeros((9600, 2)), 48000, subtype="PCM_16")
    normalized = tmp_path / "normalized.wav"
    subprocess.run(["ffmpeg", "-hide_banner", "-loglevel", "error", "-nostdin", "-n",
        "-i", str(audio), "-map", "0:a:0", "-vn", "-ar", "48000", "-ac", "2",
        "-c:a", "pcm_s16le", str(normalized)], check=True)
    profile = Path("config/profiles/rk3588-host-service.yaml")
    config = Config(profile)
    archive = tmp_path / "archive"
    archive.mkdir()
    def digest(path):
        return hashlib.sha256(path.read_bytes()).hexdigest()
    (archive / "manifest.json").write_text(json.dumps({
        "video_sha256": digest(video), "audio_sha256": digest(normalized),
        "effective_config": config.to_dict(), "fps": 30.0, "sampling": SAMPLING,
        "audio_analysis": ARCHIVED_PCM_ANALYSIS if archived else AUDIO_ANALYSIS,
        "pcm_capture_model": PCM_MODEL,
        "start": 0, "end_exclusive": .1,
    }))
    with gzip.open(archive / "features.jsonl.gz", "wt") as stream:
        for i in range(3):
            stream.write(json.dumps({"timestamp": i/30, "sequence": i+1,
                "audio": asdict(AudioFeatures(i/30, rms=.7, silence=False)),
                "music_control": None, "audio_source": {"effective": "program_pcm"},
                "video": {"timestamp": i/30, "average_rgb": [1, 0, 0],
                          "dominant_rgb": [1, 0, 0]}}) + "\n")
    output = tmp_path / "render"
    render(argparse.Namespace(show=Path("assets/energy-wakeup/energy-wakeup.yaml"),
        video=video, audio=audio, profile=profile, output=output, label="hybrid",
        seed=0, features_from=None, audio_features_from=archive,
        start=0, end=.1, no_preview=True))
    with gzip.open(output / "features.jsonl.gz", "rt") as stream:
        trace = [json.loads(line) for line in stream]
    assert all(row["audio"] is not None and row["audio"]["rms"] == .7 for row in trace)
    assert trace[-1]["video"]["average_rgb"][2] > .8
    assert trace[-1]["video"]["average_rgb"][0] == 0
    manifest = json.loads((output / "manifest.json").read_text(encoding="utf-8"))
    assert manifest["audio_analysis"] == (ARCHIVED_PCM_ANALYSIS if archived else AUDIO_ANALYSIS)
    assert all(row["audio_input"]["observation"] is None for row in trace)


def test_offline_sample_grid_starts_at_zero_and_has_exact_305_seconds():
    clock = ZeroOriginClock(30)
    times = []
    for _ in range(9150):
        assert clock.tick() == 1 / 30
        times.append(clock.now())
    assert times[0] == 0
    assert times[-1] == 9149 / 30
    clock.reset()
    clock.tick()
    assert clock.now() == 0


def test_preview_uses_same_cell_width_without_color_interpolation():
    for counts in ([3, 103], [11] * 13 + [86]):
        strips = {str(i): np.tile([255, 0, 0], (count, 1)).astype(np.uint8)
                  for i, count in enumerate(counts)}
        strips[str(len(counts)-1)][-1] = [0, 255, 0]
        panel = strip_panel(strips, 0, "C", None, None)
        width = (panel.shape[1] - 210) // max(counts)
        for i, count in enumerate(counts):
            y = 425 + i * min(29, (panel.shape[0] - 425) // len(counts))
            ribbon = np.repeat(strips[str(i)][:, ::-1], width, axis=0)
            np.testing.assert_array_equal(panel[y, 210:210 + count * width], ribbon)
            assert np.all(panel[y, 210 + count * width:] == 8)


def test_comparison_rejects_different_source_video_before_encoding(tmp_path):
    left, right = tmp_path / "A", tmp_path / "C"
    left.mkdir()
    right.mkdir()
    (left / "manifest.json").write_text(json.dumps({"video_sha256": "one"}))
    (right / "manifest.json").write_text(json.dumps({"video_sha256": "another"}))
    with pytest.raises(ValueError, match="video_sha256"):
        compare(left, right, tmp_path / "compare.mp4", 0, 1)


def test_pcm_capture_releases_only_complete_causal_twenty_ms_blocks():
    now = [0.019]
    samples = np.arange(4800 * 2, dtype=np.float32).reshape(-1, 2)
    capture = OfflineCapture(samples=samples, clock=lambda: now[0], sample_rate=48000)
    assert capture.read_latest() is None
    now[0] = 0.020
    first = capture.read_latest()
    assert first.received_ns == 20_000_000
    assert np.array_equal(first.samples, samples[:960])
    now[0] = 0.059
    second = capture.read_latest()
    assert second.received_ns == 40_000_000
    assert np.array_equal(second.samples, samples[960:1920])
    now[0] = 0.060
    third = capture.read_latest()
    assert np.array_equal(third.samples, samples[1920:2880])


def test_pcm_replay_preserves_real_stereo_energy_and_first_window_policy(tmp_path):
    # A mean-to-mono file reader would cancel this source to exact silence.
    tone = 0.1 * np.sin(2 * np.pi * 440 * np.arange(9600) / 48000)
    path = tmp_path / "antiphase.wav"
    sf.write(path, np.column_stack((tone, -tone)), 48000, subtype="PCM_16")
    config = Config(Path("config/profiles/rk3588-host-service.yaml"))
    now = [0.0]
    replay = OfflineProgramPCM(config, path, lambda: now[0])
    try:
        assert replay.read() is None
        now[0] = 2 / 30
        features = replay.read()
        assert features.timestamp == pytest.approx(0.025)
        assert features.pcm_rms > 0.05
        assert features.silence is False
        assert features.onset == 0
        assert features.beat is False
        assert all(features.spectrum_valid)
        assert replay.owner.status()["effective"] == "program_pcm"
    finally:
        replay.close()


def test_feature_replay_rejects_a_missing_media_tick(tmp_path):
    (tmp_path / "manifest.json").write_text(json.dumps({"start": 0, "end_exclusive": 1}))
    with gzip.open(tmp_path / "features.jsonl.gz", "wt") as trace:
        for timestamp, sequence in [(0, 1), (0.1, 2)]:
            trace.write(json.dumps({"timestamp": timestamp, "sequence": sequence}) + "\n")
    replay = StoredProgramFeatures(tmp_path, {}, 1, lambda: 1 / 30)
    try:
        with pytest.raises(ValueError, match="grid"):
            replay.read()
    finally:
        replay.close()


def test_replay_archived_windows_keeps_history_and_restores_onset_eligibility(tmp_path):
    from dataclasses import asdict
    from light_engine.models import AudioFeatures, AudioObservation
    from scripts.acceptance.render_program import AUDIO_ANALYSIS

    expired = AudioObservation(AudioFeatures(.5, rms=.3), source_kind="program_pcm",
                               sample_seq=1, clock_domain="monotonic", captured_ns=500_000_000)
    admitted = AudioObservation(AudioFeatures(.8, rms=.4, peak=True), source_kind="program_pcm",
                                sample_seq=2, clock_domain="monotonic", captured_ns=800_000_000,
                                beat_event=True, event_id="0:2")
    onset = AudioObservation(AudioFeatures(.95, rms=.5, onset=.8), source_kind="program_pcm",
                             sample_seq=3, clock_domain="monotonic", captured_ns=950_000_000)
    (tmp_path / "manifest.json").write_text(json.dumps({
        "start": 0, "end_exclusive": .1, "audio_analysis": ARCHIVED_PCM_ANALYSIS,
    }))
    with gzip.open(tmp_path / "features.jsonl.gz", "wt") as trace:
        for seq, usable in ((1, True), (2, False)):
            trace.write(json.dumps({
                "timestamp": (seq - 1) / 30, "sequence": seq, "audio": asdict(onset.features),
                "music_control": None, "audio_input": {
                    "observation": asdict(onset), "events": [asdict(admitted)] if usable else [],
                    "windows": [asdict(x) for x in (expired, admitted, onset)],
                    "polled_ns": 1_000_000_000, "events_eligible": usable, "event_max_age_s": .25,
                    "valid_until_ns": 1_200_000_000,
                },
            }) + "\n")
    now = [0.]
    replay = StoredProgramFeatures(tmp_path, {"audio_analysis": AUDIO_ANALYSIS}, .1, lambda: now[0])
    try:
        frame = replay.read_frame()
        assert frame.features == onset.features
        assert frame.observation == onset
        assert frame.windows == (expired, admitted, onset)
        assert frame.events == (admitted,)
        assert frame.event_windows == (admitted, onset)
        now[0] = 1 / 30
        held = replay.read_frame()
        assert held.windows == frame.windows and held.events == held.event_windows == ()
    finally:
        replay.close()


@pytest.mark.parametrize("mismatch", ["audio_analysis", "audio_sha256"])
def test_feature_replay_rejects_unknown_analysis_and_mismatched_content(tmp_path, mismatch):
    from scripts.acceptance.render_program import AUDIO_ANALYSIS

    manifest = {"start": 0, "end_exclusive": .1, "audio_analysis": ARCHIVED_PCM_ANALYSIS,
                "audio_sha256": "expected-source"}
    manifest[mismatch] = "different"
    (tmp_path / "manifest.json").write_text(json.dumps(manifest))
    with pytest.raises(ValueError, match=mismatch):
        StoredProgramFeatures(tmp_path, {"audio_analysis": AUDIO_ANALYSIS, "audio_sha256": "expected-source"},
                              .1, lambda: 0.)
