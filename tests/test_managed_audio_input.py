import threading
import time

import numpy as np
import pytest
from scipy.io import wavfile

from light_engine.analysis.managed_audio_input import ManagedAudioInput
from light_engine.analysis.pulse_capture import PCMChunk, ParecCapture
from light_engine.analysis.wled_audio_sync import WledAudioWindow
from light_engine.config import Config
from light_engine.models import AudioFeatures


@pytest.mark.parametrize("rate", [44100, 48000])
@pytest.mark.parametrize("bpm", [60, 90, 120, 180])
def test_labelled_pcm_clicks_at_supported_tempos(rate, bpm, tmp_path, record_property):
    duration = 14
    beats = np.arange(0.5, duration - 0.3, 60 / bpm)
    samples = np.zeros(rate * duration, dtype=np.float32)
    t = np.arange(round(0.075 * rate)) / rate
    click = 0.5 * np.sin(2 * np.pi * 100 * t) * np.exp(-t / 0.016)
    for beat in beats:
        i = round(beat * rate)
        samples[i:i + len(click)] += click
    path = tmp_path / "clicks.wav"
    wavfile.write(path, rate, samples)
    source = ManagedAudioInput(Config())
    events, tempos, phases, confidences = [], [], [], []
    try:
        source.configure("auto", {"kind":"file","path":str(path)})
        for sec in np.arange(0, duration, 0.025):
            music = source.read(sec).music
            if 4 <= sec < duration - 0.3 and source.status()["event_id"]:
                events.append(sec)
            if sec >= 8 and music and music.tempo_confidence >= 0.18:
                tempos.append(music.tempo_bpm)
                confidences.append(music.tempo_confidence)
                ideal = ((sec - 0.5) * bpm / 60) % 1
                phases.append(abs((music.beat_phase - ideal + 0.5) % 1 - 0.5))
    finally:
        source.close()
    expected = beats[beats >= 4]
    assert len(events) == len(expected)
    assert np.max(np.abs(expected - events)) < 0.08
    assert tempos and np.median(tempos) == pytest.approx(bpm, abs=3)
    assert np.median(phases) < 0.08
    record_property("median_bpm", float(np.median(tempos)))
    record_property("median_confidence_after_lock", float(np.median(confidences)))
    record_property("median_phase_error_cycles", float(np.median(phases)))
    record_property("max_event_error_ms", float(np.max(np.abs(expected - events)) * 1000))


def test_managed_file_input_returns_legacy_features_and_music_state(tmp_path):
    sample_rate = 44100
    t = np.arange(sample_rate, dtype=np.float32) / sample_rate
    audio = (0.25 * np.sin(2 * np.pi * 110 * t) * 32767).astype(np.int16)
    path = tmp_path / "tone.wav"
    wavfile.write(path, sample_rate, audio)
    source = ManagedAudioInput(Config())
    source.configure("device", {"kind": "file", "path": str(path)})

    frame = source.read(0.5)
    features, state = frame.features, frame.music

    assert features is not None
    assert state is not None
    assert features.timestamp == 0.5
    assert source.status()["source_kind"] == "file"
    source.close()


def test_finished_sidecar_is_silent_while_program_clock_continues(tmp_path):
    rate = 48000
    path = tmp_path / "short.wav"
    wavfile.write(path, rate, (.3 * np.sin(2 * np.pi * 300 * np.arange(rate) / rate)).astype("float32"))
    source = ManagedAudioInput(Config())
    try:
        source.configure("auto", {"kind": "file", "path": str(path)})
        assert not source.read(.5).features.silence
        for position in (1.1, 2.0):
            features = source.read(position).features
            assert features is not None and features.silence and not features.beat
            assert source.status()["effective"] == "file"
            assert source.status()["silent"] is True
    finally:
        source.close()


def test_managed_none_source_does_not_manufacture_silence_state():
    source = ManagedAudioInput(Config())
    source.configure("none", {"kind": "none"})

    assert source.read(0.0).features is None
    assert source.status()["quality"] == "unavailable"
    source.close()


def test_hot_switch_fades_new_continuous_levels_without_altering_measurement(tmp_path):
    rate = 44100
    t = np.arange(rate) / rate
    now = [1_000_000_000]
    source = ManagedAudioInput(Config(), clock_ns=lambda: now[0])
    try:
        for name in ("first", "second"):
            path = tmp_path / (name + ".wav")
            wavfile.write(path, rate, (0.2*np.sin(2*np.pi*100*t)).astype("float32"))
            source.configure("auto", {"kind":"file","path":str(path)})
            feature = source.read(.3).features
            if name == "first":
                assert feature.rms > .9
        assert feature.rms == 0 and not feature.silence
        assert source.status()["event_id"] is None
        now[0] += 75_000_000
        middle = source.read(.375).features
        assert middle.rms == pytest.approx(.5, abs=.02)
        now[0] += 75_000_000
        final = source.read(.45).features
        assert final.rms > .9
    finally:
        source.close()


def test_managed_pcm_input_uses_capture_and_stereo_analyzer():
    class Capture:
        sample_rate = 48000

        def __init__(self, **_kwargs):
            self.chunk = PCMChunk(
                samples=np.tile(
                    np.array([[0.0, 0.0], [0.4, -0.4]], dtype=np.float32), (1200, 1)
                ),
                sample_seq=1,
                received_ns=1_000_000_000,
            )

        def start(self):
            return self

        def read_latest(self):
            chunk, self.chunk = self.chunk, None
            return chunk

        def status(self):
            return {"running": True}

        def close(self):
            pass

    source = ManagedAudioInput(
        Config(), capture_factory=Capture, clock_ns=lambda: 1_000_000_000
    )
    source.configure(
        "device",
        {
            "kind": "phone_pcm",
            "device": "source-a",
            "monitor_stream": 19,
            "source_id": "phone-a",
        },
    )

    frame = source.read(0.0)
    features, state = frame.features, frame.music

    assert features is not None and features.silence is False
    assert state is not None
    assert source.status()["source_id"] == "phone-a"
    source.close()


def test_managed_configure_same_target_is_idempotent():
    calls = []

    class Capture:
        sample_rate = 48000

        def __init__(self, **kwargs):
            calls.append(kwargs)

        def start(self):
            return self

        def close(self):
            pass

        def read_latest(self):
            return None

        def status(self):
            return {"running": True}

    source = ManagedAudioInput(Config(), capture_factory=Capture)
    target = {
        "kind": "phone_pcm",
        "device": "source-a",
        "monitor_stream": 19,
        "source_id": "phone-a",
    }
    first = source.configure("device", target)
    second = source.configure("device", target)

    assert first == second
    assert len(calls) == 1
    source.close()


def test_managed_pcm_rebinds_when_pulse_server_generation_changes():
    calls = []

    class Capture:
        sample_rate = 48000

        def __init__(self, **kwargs):
            calls.append(kwargs)

        def start(self):
            return self

        def close(self):
            pass

        def read_latest(self):
            return None

        def status(self):
            return {"running": True}

    source = ManagedAudioInput(Config(), capture_factory=Capture)
    target = {
        "kind": "phone_pcm", "device": "bluez_source.phone.monitor",
        "monitor_stream": 19, "source_id": "phone-a", "pa_generation": "pa-1",
    }
    first = source.configure("device", target)
    target["pa_generation"] = "pa-2"
    second = source.configure("device", target)

    assert second > first
    assert len(calls) == 2
    source.close()


def test_managed_program_pcm_rebinds_when_media_timeline_changes():
    calls = []

    class Capture:
        sample_rate = 48000

        def __init__(self, **kwargs):
            calls.append(kwargs)

        def start(self):
            return self

        def close(self):
            pass

        def read_latest(self):
            return None

        def status(self):
            return {"running": True}

    source = ManagedAudioInput(Config(), capture_factory=Capture)
    from light_engine.managed import audio_target

    target = {
        "kind": "program_pcm", "device": "sink.monitor",
        "monitor_stream": 19, "pa_generation": 1,
    }
    command = {"mode": "device", "target": target, "video_generation": 7, "seek_generation": 0}
    first = source.configure("device", audio_target(command))
    second = source.configure("device", audio_target(dict(command, seek_generation=1)))

    assert second > first
    assert len(calls) == 2
    source.close()


def test_managed_phone_pcm_keeps_capture_across_media_timeline_changes():
    calls = []

    class Capture:
        sample_rate = 48000

        def __init__(self, **kwargs):
            calls.append(kwargs)

        def start(self):
            return self

        def close(self):
            pass

        def read_latest(self):
            return None

        def status(self):
            return {"running": True}

    source = ManagedAudioInput(Config(), capture_factory=Capture)
    from light_engine.managed import audio_target

    target = {"kind": "phone_pcm", "device": "phone.monitor", "monitor_stream": 19}
    command = {"mode": "device", "target": target, "video_generation": 7, "seek_generation": 0}
    first = source.configure("device", audio_target(command))
    second = source.configure("device", audio_target(dict(command, seek_generation=1)))

    assert second == first
    assert len(calls) == 1
    source.close()


def test_pcm_fault_clears_last_accepted_window_immediately():
    now = [1_000_000_000]

    class Capture:
        sample_rate = 48000

        def __init__(self, **kwargs):
            self.failed = False

        def start(self):
            return self

        def close(self):
            pass

        def read_latest(self):
            if self.failed:
                return None
            self.failed = True
            return PCMChunk(
                np.ones((4800, 2), dtype=np.float32) * 0.1,
                sample_seq=1,
                received_ns=now[0],
            )

        def status(self):
            return {"running": not self.failed, "phase": "fault" if self.failed else "running",
                    "error": "parec exited" if self.failed else None}

    source = ManagedAudioInput(Config(), capture_factory=Capture, clock_ns=lambda: now[0])
    source.configure("device", {"kind": "phone_pcm", "device": "phone.monitor", "monitor_stream": 19})
    try:
        first = source.read(0.0).features
        assert first is not None and source.status()["quality"] == "fresh"

        assert source.read(0.0).features is None
        source._capture_cleanup.result(timeout=1)
        assert source.read(0.0).features is None
        assert source.status()["quality"] == "fault"
        assert source.status()["effective"] is None
        assert source.status()["sample_seq"] is None
    finally:
        source.close()


def test_switching_pcm_source_does_not_wait_for_retired_capture_close():
    close_started = threading.Event()
    allow_close = threading.Event()
    captures = []

    class Capture:
        sample_rate = 48000

        def __init__(self, **kwargs):
            self.kwargs = kwargs
            captures.append(self)

        def start(self):
            return self

        def close(self):
            close_started.set()
            assert allow_close.wait(2)

        def read_latest(self):
            return None

        def status(self):
            return {"running": True}

    source = ManagedAudioInput(Config(), capture_factory=Capture)
    source.configure("device", {"kind": "phone_pcm", "device": "source-a", "monitor_stream": 1})

    started = time.monotonic()
    source.configure("device", {"kind": "phone_pcm", "device": "source-b", "monitor_stream": 2})
    assert time.monotonic() - started < 0.2
    assert close_started.wait(1)
    assert source.read(0.0).features is None
    assert len(captures) == 1

    allow_close.set()
    deadline = time.monotonic() + 1
    while len(captures) == 1 and time.monotonic() < deadline:
        source.read(0.0)
        time.sleep(0.005)
    try:
        assert len(captures) == 2
        assert source._capture is captures[1]
    finally:
        source.close()


def test_managed_pcm_capture_failure_is_reported_and_does_not_escape_poll():
    now = [1_000_000_000]
    calls = []

    def broken_capture(**_kwargs):
        calls.append(True)
        raise OSError("capture unavailable")

    source = ManagedAudioInput(
        Config(), capture_factory=broken_capture, clock_ns=lambda: now[0]
    )
    source.configure(
        "device", {"kind": "phone_pcm", "device": "source-a", "monitor_stream": 19}
    )

    assert source.read(0.0).features is None
    assert source.status()["phase"] == "fault"
    assert "capture unavailable" in source.status()["reason"]
    assert len(calls) == 1
    now[0] += 250_000_000
    assert source.read(0.0).features is None
    assert len(calls) == 2


def test_managed_wled_requires_valid_sender_and_monitor_requires_index():
    wled_calls = []
    capture_calls = []

    def wled_factory(**kwargs):
        wled_calls.append(kwargs)
        raise AssertionError("must fail closed before opening WLED")

    def capture_factory(**kwargs):
        capture_calls.append(kwargs)
        raise AssertionError("must fail closed before starting capture")

    source = ManagedAudioInput(
        Config(), wled_factory=wled_factory, capture_factory=capture_factory
    )
    source.configure("mic", {"kind": "wled"})
    assert source.read(0.0).features is None
    assert "IPv4" in source.status()["reason"]
    assert wled_calls == []

    source.configure("device", {"kind": "monitor", "device": "default.monitor"})
    assert source.read(0.0).features is None
    assert "monitor_stream" in source.status()["reason"]
    assert capture_calls == []
    source.close()


def test_production_pcm_rejects_target_without_verified_pa_identity():
    capture_calls = []

    def capture_factory(**kwargs):
        capture_calls.append(kwargs)
        raise AssertionError("unverified production target reached capture")

    source = ManagedAudioInput(Config(), capture_factory=ParecCapture)
    source.configure(
        "device",
        {"kind": "phone_pcm", "device": "rt5616.monitor", "monitor_stream": 19},
    )
    assert source.read(0.0).features is None
    assert "verified PulseAudio PCM target" in source.status()["reason"]
    source.close()


def test_managed_pcm_uses_50ms_windows_25ms_hop_and_does_not_repeat_events():
    class Capture:
        sample_rate = 48000

        def __init__(self, **_kwargs):
            self.blocks = [
                PCMChunk(np.ones((960, 2), dtype=np.float32) * 0.1, i, i * 20_000_000)
                for i in (1, 2, 3)
            ] + [
                None,
                PCMChunk(np.ones((960, 2), dtype=np.float32) * 0.1, 4, 80_000_000),
            ]

        def start(self):
            return self

        def close(self):
            pass

        def status(self):
            return {"running": True}

        def read_latest(self):
            return self.blocks.pop(0) if self.blocks else None

    source = ManagedAudioInput(
        Config(), capture_factory=Capture, clock_ns=lambda: 100_000_000
    )
    source.configure(
        "device",
        {
            "kind": "phone_pcm",
            "device": "source-a",
            "monitor_stream": 19,
            "source_id": "phone-a",
        },
    )
    source._music._is_beat_event = lambda timestamp, strength: True
    source._audio_analyzer.analyze_stereo = (
        lambda samples, timestamp, sample_rate: AudioFeatures(
            timestamp=timestamp,
            rms=0.5,
            loudness=0.5,
            beat=False,
            silence=False,
        )
    )

    assert source.read(0.0).features is None
    assert source.read(0.0).features is None
    first = source.read(0.0).features
    first_status = source.status()
    held = source.read(0.0).features
    held_status = source.status()
    next_window = source.read(0.0).features
    next_status = source.status()

    assert first is not None and first.beat is False
    assert first_status["sample_seq"] == 1
    assert first_status["event_id"] is None
    assert held is not None and held.beat is False
    assert held_status["sample_seq"] == first_status["sample_seq"]
    assert held_status["event_id"] is None
    assert next_window is not None and next_window.beat is False
    assert next_status["sample_seq"] == 2
    assert next_status["event_id"] != first_status["event_id"]
    source.close()


def test_managed_wled_preserves_sixteen_bands_frequency_and_single_beat_event():
    class Wled:
        def __init__(self, **kwargs):
            assert kwargs["expected_sender"] == "192.0.2.10"
            self.count = 0

        def open(self):
            return self

        def close(self):
            pass

        def diagnostics(self):
            return {
                "stale": False,
                "packets_valid": self.count,
                "packet_age_seconds": 0.005,
            }

        def read(self):
            if self.count:
                return ()
            self.count += 1
            features = AudioFeatures(
                timestamp=0.995,
                rms=0.5,
                loudness=0.5,
                spectrum=tuple(i / 15 for i in range(16)),
                dominant_frequency=880.0,
                beat=True,
                silence=False,
            )
            latest = WledAudioWindow(features, self.count, 995_000_000)
            return (latest,)

    source = ManagedAudioInput(
        Config(), wled_factory=Wled, clock_ns=lambda: 1_000_000_000
    )
    source.configure("mic", {"kind": "wled", "source_id": "192.0.2.10"})

    first = source.read(1.0).features
    assert first is not None
    status = source.status()
    held = source.read(1.0).features

    assert len(first.spectrum) == 16
    assert first.bass == pytest.approx(sum(first.spectrum[:3]) / 3)
    assert first.mid == pytest.approx(sum(first.spectrum[3:10]) / 7)
    assert first.treble == pytest.approx(sum(first.spectrum[10:]) / 6)
    assert first.dominant_frequency == 880.0
    assert status["capabilities"] == [
        "loudness",
        "raw_level",
        "spectrum16",
        "dominant_frequency",
        "beat_event",
    ]
    assert status["event_id"] == "1:1"
    assert held is not None and held.beat is False
    assert source.status()["event_id"] is None
    source.close()


def test_managed_microphone_waits_recovers_and_keeps_selected_sender():
    class Receiver:
        def __init__(self, *, expected_sender, **_kwargs):
            assert expected_sender == "192.0.2.10"
            self.received = 0
            self.delivered = 0
            self.closed = False

        def open(self):
            return self

        def read(self):
            if no_packets or self.delivered == self.received:
                return ()
            self.delivered = self.received
            features = AudioFeatures(timestamp=now / 1e9, loudness=0.6, beat=True)
            latest = WledAudioWindow(features, self.received, now)
            return (latest,)

        def diagnostics(self):
            return {"stale": no_packets, "packets_valid": self.received, "packet_age_seconds": 0}

        def close(self):
            self.closed = True

    now = 1_000_000_000
    no_packets = True
    source = ManagedAudioInput(Config(), wled_factory=Receiver, clock_ns=lambda: now)
    target = {"kind": "wled", "source_id": "192.0.2.10"}
    source.configure("mic", target)
    receiver = source._wled
    try:
        assert source.read(0.0).features is None
        no_packets = False
        receiver.received += 1
        source.read(0.0)
        assert source.status()["effective"] == "wled"

        now += 1_000_000_000
        no_packets = True
        source.read(1.0)
        assert source.status()["quality"] == "stale"
        assert source.status()["effective"] is None
        assert source.status()["target"] == target

        no_packets = False
        receiver.received += 1
        fresh = source.read(1.0).features
        assert fresh is not None and not fresh.beat
        assert source.status()["effective"] == "wled"
        assert source.status()["mode"] == "mic"
    finally:
        source.close()
    assert receiver.closed


def test_live_pcm_uses_configured_window_and_hop():
    from light_engine.analysis.pulse_capture import PCMChunk

    rate = 48000
    now = 2_000_000_000
    seconds = np.arange(round(rate * .120)) / rate
    values = .05 * np.sin(2 * np.pi * 1000 * seconds)
    stereo = np.column_stack([values, values]).astype(np.float32)

    class Capture:
        sample_rate = rate

        def __init__(self, **_):
            self.chunk = PCMChunk(stereo, 6, now)

        def start(self):
            return self

        def read_latest(self):
            chunk, self.chunk = self.chunk, None
            return chunk

        def status(self):
            return {"running": True, "phase": "running"}

        def close(self):
            return True

    Config.reset()
    config = Config()
    config._data["system"]["audio"].update(window_size=.06, hop_size=.02)
    source = ManagedAudioInput(config, capture_factory=Capture, clock_ns=lambda: now)
    try:
        source.configure("auto", {"kind": "phone_pcm", "device": "phone", "monitor_stream": 2})
        frame = source.read(2)
        assert [window.captured_ns for window in frame.windows] == [
            1_910_000_000, 1_930_000_000, 1_950_000_000, 1_970_000_000]
        assert [window.sample_seq for window in frame.windows] == [1, 2, 3, 4]
        assert frame.features.dominant_frequency == pytest.approx(1000)
    finally:
        source.close()


@pytest.mark.parametrize("hop_s", [.1, .32])
def test_sparse_pcm_reads_complete_windows_before_the_next_hop(hop_s):
    from light_engine.analysis.pulse_capture import PCMChunk

    rate = 48000
    now = [2_000_000_000]
    batches = []
    start = now[0]
    offset = 0
    count = 960

    class Capture:
        sample_rate = rate

        def __init__(self, **_):
            pass

        def start(self):
            return self

        def read_latest(self):
            return batches.pop(0) if batches else None

        def status(self):
            return {"running": True, "phase": "running"}

        def close(self):
            return True

    def capture_chunk():
        nonlocal offset
        samples = .05 * np.sin(2 * np.pi * 1000 * np.arange(offset, offset + count) / rate)
        offset += count
        now[0] = start + round(offset * 1e9 / rate)
        batches.append(PCMChunk(np.column_stack([samples, samples]).astype(np.float32),
                                offset // count, now[0]))
        return source.read(now[0] / 1e9)

    Config.reset()
    config = Config()
    config._data["system"]["audio"].update(window_size=.025, hop_size=hop_s)
    source = ManagedAudioInput(config, capture_factory=Capture, clock_ns=lambda: now[0])
    try:
        source.configure("auto", {"kind": "phone_pcm", "device": "phone", "monitor_stream": 2})
        assert not capture_chunk().windows
        first = capture_chunk()
        assert first.features is not None
        assert [window.captured_ns for window in first.windows] == [start + 12_500_000]
        frames = [capture_chunk() for _ in range(round(2 * hop_s / .02))]
        windows = [window for frame in frames for window in frame.windows]
        assert [window.captured_ns for window in windows] == [
            start + 12_500_000 + round(n * hop_s * 1e9) for n in (1, 2)]
        assert [window.sample_seq for window in windows] == [2, 3]
        assert all(window.source_epoch == first.observation.source_epoch for window in windows)
        assert all(window.features.dominant_frequency == pytest.approx(1000) for window in windows)

        # Delivery expires in an intentional long gap, while the sample stride
        # stays anchored as long as real capture chunks are still arriving.
        if hop_s > .25:
            assert any(frame.observation.quality == "stale" and frame.features is None
                       for frame in frames)

        # An actual receipt gap starts a new capture interval.
        start += 800_000_000
        resumed_start = start + round(offset * 1e9 / rate)
        assert not capture_chunk().windows
        resumed = capture_chunk()
        assert resumed.features is not None
        assert [window.captured_ns for window in resumed.windows] == [resumed_start + 12_500_000]
        assert resumed.observation.source_epoch > first.observation.source_epoch
        assert resumed.observation.sample_seq == 1
    finally:
        source.close()
