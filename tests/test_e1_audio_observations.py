"""Audio time and event identity through the real managed audio owners."""

from collections import deque
from dataclasses import FrozenInstanceError
import struct
import time

import numpy as np
import pytest
from scipy.io import wavfile

from light_engine.analysis.audio_provider import AudioProvider
from light_engine.analysis.managed_audio_input import ManagedAudioInput
from light_engine.analysis.wled_audio_sync import WledAudioSyncV2Source
from light_engine.config import Config
from light_engine.models import AudioFeatures, AudioInputFrame, AudioObservation


def test_file_position_reuses_observation_even_during_a_long_pause(tmp_path):
    rate = 48_000
    path = tmp_path / "tone.wav"
    samples = (0.1 * np.sin(2 * np.pi * 440 * np.arange(rate) / rate)).astype(np.float32)
    wavfile.write(path, rate, samples)
    now = [1_000_000_000]
    source = ManagedAudioInput(Config(), clock_ns=lambda: now[0])
    try:
        source.configure("auto", {"kind": "file", "path": str(path)})
        source.read(0.3)
        original = source.status()
        now[0] += 900_000_000
        held = source.read(0.3).features
        status = source.status()
        assert held is not None
        assert status["quality"] == "held"
        assert status["sample_seq"] == original["sample_seq"]
        assert status["event_id"] is None

        current = source.read(0.4)
        assert current.observation.quality == "fresh"
        assert current.observation.media_time_s == 0.4
        assert current.observation.received_ns == now[0]
        assert current.observation.sample_seq == original["sample_seq"] + 1
    finally:
        source.close()


class _DatagramInput:
    def __init__(self):
        self.pending = deque()

    def setsockopt(self, *_args):
        pass

    def bind(self, *_args):
        pass

    def setblocking(self, *_args):
        pass

    def recvfrom(self, _size):
        if not self.pending:
            raise BlockingIOError
        return self.pending.popleft(), ("192.0.2.4", 11988)

    def close(self):
        pass


def _packet(level, peak):
    return struct.pack("<6s2sffBB16sHff", b"00002\0", b"\0\0", level, level,
                       peak, 0, bytes([level] * 16), 0, 0.5, 120.0)


def _wait_until_render_audio(provider, sample_seq=None, **options):
    deadline = time.monotonic() + 2
    while time.monotonic() < deadline:
        frame = provider.poll(0.6, **options)
        status = provider.status()
        if status.get("effective") == "wled" and (sample_seq is None or status.get("sample_seq") == sample_seq):
            return frame
        time.sleep(0.005)
    raise AssertionError(f"audio provider never published WLED: {provider.status()}")


def test_provider_keeps_two_wled_peaks_before_one_render_and_does_not_replay():
    udp = _DatagramInput()
    udp.pending.extend([_packet(130, 1), _packet(25, 0), _packet(152, 1), _packet(70, 0)])

    def backend(config):
        return ManagedAudioInput(
            config,
            wled_factory=lambda **options: WledAudioSyncV2Source(udp_socket=udp, **options),
        )

    provider = AudioProvider(Config(), factory=backend)
    try:
        provider.configure("mic", {"kind": "wled", "source_id": "192.0.2.4"})
        first = _wait_until_render_audio(provider)
        assert len(getattr(first, "events", ())) == 2
        assert [event.sample_seq for event in first.events] == [1, 3]
        assert all(event.beat_event and event.clock_domain == "monotonic" for event in first.events)
        assert len({event.event_id for event in first.events}) == 2
        assert all(event.received_ns <= first.observation.received_ns for event in first.events)
        assert first.observation.sample_seq == 4
        assert first.observation.quality == "fresh"
        assert first.observation.features.loudness == 70 / 255

        for _ in range(3):
            repeat = provider.poll(0.6)
            assert repeat.events == ()
            assert repeat.observation.quality == "held"
            assert repeat.observation.received_ns == first.observation.received_ns
    finally:
        assert provider.close()


def test_wled_retains_an_intermediate_unflagged_onset_and_its_actual_window():
    udp = _DatagramInput()
    udp.pending.extend([_packet(20, 0), _packet(200, 0), _packet(20, 0)])
    source = ManagedAudioInput(
        Config(),
        wled_factory=lambda **options: WledAudioSyncV2Source(udp_socket=udp, **options),
    )
    try:
        source.configure("mic", {"kind": "wled", "source_id": "192.0.2.4"})
        frame = source.read(0.6)
        assert frame.features.onset == frame.features.spectral_flux
        assert frame.features.onset > 0.70
        assert frame.observation.features.onset == 0.0
        assert frame.events == ()
        assert [window.sample_seq for window in frame.windows] == [1, 2, 3]
        assert frame.windows[1].features.onset == frame.features.onset
    finally:
        source.close()


def test_published_observation_and_projection_are_immutable_snapshots():
    features = AudioFeatures(1.1, onset=.3, silence=False)
    observation = AudioObservation(features, sample_seq=1, media_time_s=1.1)
    frame = AudioInputFrame(observation, features)
    features.onset = .9
    assert frame.observation.features.onset == frame.features.onset == .3
    with pytest.raises(FrozenInstanceError):
        frame.observation.features.timestamp = 9.0
    with pytest.raises(FrozenInstanceError):
        frame.features.onset = .7


def test_provider_discards_pause_windows_but_delivers_a_genuinely_new_peak_after_resume():
    udp = _DatagramInput()
    now = [1_000_000_000]

    def backend(config):
        return ManagedAudioInput(config, clock_ns=lambda: now[0],
                                 wled_factory=lambda **options: WledAudioSyncV2Source(udp_socket=udp, **options))

    provider = AudioProvider(Config(), factory=backend, clock_ns=lambda: now[0])
    try:
        provider.configure("mic", {"kind": "wled", "source_id": "192.0.2.4"})
        udp.pending.append(_packet(20, 0))
        first = _wait_until_render_audio(provider, 1)
        assert first.observation.features.onset == 0.0

        provider.poll(.6, accept_events=False, render=False)
        now[0] += 20_000_000
        udp.pending.append(_packet(220, 1))
        during = _wait_until_render_audio(provider, 2, accept_events=False, render=False)
        assert during.observation.features.onset > .7
        now[0] += 20_000_000
        resume = provider.poll(.6)
        assert resume.observation.sample_seq == 2
        assert not resume.events and not resume.windows and not resume.events_eligible
        assert resume.features.onset == 0.0 and not resume.features.peak

        now[0] += 20_000_000
        udp.pending.append(_packet(230, 1))
        current = _wait_until_render_audio(provider, 3)
        assert current.events_eligible
        assert [event.sample_seq for event in current.events] == [3]
    finally:
        assert provider.close()


def test_cli_engine_discards_queued_wled_peak_on_short_pause(monkeypatch):
    from light_engine.engine import Engine
    from light_engine.outputs import NullOutput

    udp = _DatagramInput()
    incoming = WledAudioSyncV2Source(udp_socket=udp, drain_budget=64, stale_after=.25)

    class PlaybackClock:
        tick_index = -1
        ended = False

        @property
        def paused(self):
            return self.tick_index == 1

        def now(self):
            return (0, 1/30, 1/30, 2/30, 3/30, 4/30)[self.tick_index + 1]

        def tick(self):
            before = self.now()
            self.tick_index += 1
            if self.tick_index in (0, 1, 3):
                udp.pending.append(_packet(150 if self.tick_index else 20, int(self.tick_index != 0)))
            return self.now() - before

    clock = PlaybackClock()
    config = Config("config/profiles/rk3588-host-service.yaml")
    engine = Engine(config, clock=clock, live_audio_source=incoming)
    ripple = engine.set_effect("onset_ripple")
    output = NullOutput()
    output.open()
    engine._outputs = {"memory": output}
    monkeypatch.setattr("light_engine.engine.time.sleep", lambda _seconds: None)
    engine.run(max_frames=4)
    wave, = ripple._waves
    assert ripple._input_sample == 3
    assert wave["born"] > 2 / 30


def test_cli_and_worker_file_entrances_analyze_the_same_wav_windows(tmp_path, monkeypatch):
    import time
    import numpy as np
    import soundfile as sf
    from light_engine.engine import Engine
    from light_engine.outputs import NullOutput

    sample_rate = 44100
    t = np.arange(sample_rate) / sample_rate
    signal = (np.sin(2 * np.pi * 440 * t) * .08 + np.sin(2 * np.pi * 2000 * t) * .03)
    signal[:sample_rate // 10] = 0
    path = tmp_path / "windows.wav"
    sf.write(path, signal, sample_rate)
    config = Config("config/profiles/rk3588-host-service.yaml")
    engine = Engine(config)
    engine.load_audio(str(path))
    engine.set_effect("spectrum")
    output = NullOutput()
    engine._outputs = {"memory": output}
    offline = []
    output.send_frame = lambda frame: offline.append(engine._latest_audio_input) if not frame.metadata.get("SAFE_STATE") else None
    sleep = time.sleep
    with monkeypatch.context() as patch:
        patch.setattr("light_engine.engine.time.sleep", lambda _seconds: None)
        engine.run(max_frames=9)
    assert len(offline) == 9

    provider = AudioProvider(config)
    try:
        provider.configure("auto", {"kind": "file", "path": str(path)})
        for expected in offline:
            position = expected.observation.media_time_s
            deadline = time.monotonic() + 2
            while time.monotonic() < deadline:
                observed = provider.poll(position)
                if observed.features is not None and observed.observation.media_time_s == position:
                    break
                sleep(.001)
            assert observed.features == expected.features
            assert observed.observation.features == expected.observation.features
            assert observed.observation.sample_seq == expected.observation.sample_seq
            assert observed.music == expected.music
            assert [(e.sample_seq, e.event_strength) for e in observed.events] == [
                (e.sample_seq, e.event_strength) for e in expected.events]
            held = provider.poll(position)
            assert held.observation.quality == "held" and held.events == ()
    finally:
        assert provider.close()
