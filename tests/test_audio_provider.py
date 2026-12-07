"""Analysis I/O is optional for output and independent across input kinds."""

from threading import Event, get_ident
import time

from light_engine.analysis.audio_delivery import AudioBatch
from light_engine.analysis.audio_provider import AudioProvider
from light_engine.models import AudioFeatures, AudioObservation


class Config:
    def get(self, name, default=None):
        return default


def test_blocked_file_cannot_gate_live_source_or_publish_late_events():
    opening, unblock = Event(), Event()
    owner = get_ident()
    calls = []

    class Input:
        def __init__(self, config):
            self.kind = "none"
            self.seq = 0

        def configure(self, mode, target):
            self.kind = target["kind"]
            calls.append((self.kind, get_ident()))
            if self.kind == "file":
                opening.set()
                assert unblock.wait(4)

        def sample(self, at):
            self.seq += 1
            features = AudioFeatures(timestamp=at, rms=0.8 if self.kind == "file" else 0.2,
                                     beat=self.seq == 1, silence=False)
            observation = AudioObservation(
                features, source_kind=self.kind, source_epoch=1, sample_seq=self.seq,
                received_ns=time.monotonic_ns(), beat_event=self.seq == 1,
                event_id=str(self.seq) if self.seq == 1 else None,
            )
            return AudioBatch(observation, windows=(observation,))

        def status(self):
            return {"effective": self.kind, "phase": "applied", "quality": "fresh",
                    "source_epoch": 1, "sample_seq": self.seq,
                    "event_id": str(self.seq) if self.seq == 1 else None}

        def close(self):
            pass

    provider = AudioProvider(Config(), factory=Input)
    try:
        provider.configure("auto", {"kind": "file", "path": "slow"})
        assert provider.poll(1).features is None
        assert opening.wait(1)
        provider.configure("auto", {"kind": "phone_pcm", "device": "phone"})
        deadline = time.monotonic() + 2
        while time.monotonic() < deadline:
            frame = provider.poll(1)
            features = frame.features
            if features is not None:
                break
            time.sleep(0.01)
        assert features is not None and features.rms == 0.2
        assert frame.observation.source_kind == "phone_pcm"
        assert all(event.source_kind == "phone_pcm" for event in frame.events)
        assert provider.status()["effective"] == "phone_pcm"
        assert not unblock.is_set()
        assert len({thread for kind, thread in calls if kind in ("file", "phone_pcm")}) == 2
        assert all(thread != owner for _, thread in calls)
        unblock.set()
        for _ in range(5):
            frame = provider.poll(1)
            features = frame.features
            assert features is None or (features.rms == 0.2 and not features.beat)
            assert frame.events == ()
            time.sleep(0.01)
        assert provider.status()["effective"] == "phone_pcm"
    finally:
        unblock.set()
        assert provider.close()


def test_audio_close_reports_live_validation_thread_until_capture_has_really_stopped():
    from light_engine.analysis.managed_audio_input import ManagedAudioInput
    from light_engine.analysis.pulse_capture import ParecCapture

    validating, release = Event(), Event()
    captures = []

    def validate(_target):
        validating.set()
        return release.wait(6)

    def capture_factory(**options):
        capture = ParecCapture(**options, target_validator=validate)
        captures.append(capture)
        return capture

    provider = AudioProvider(Config(), factory=lambda config: ManagedAudioInput(
        config, capture_factory=capture_factory))
    try:
        provider.configure("auto", {"kind": "phone_pcm", "device": "phone", "monitor_stream": 0,
                                    "pa_sink_index": 1})
        provider.poll(0)
        assert validating.wait(2)
        assert not provider.close()
        provider._owners["live"].work._thread.join(timeout=3)
        assert captures[0]._thread.is_alive()
        assert not provider.close()
    finally:
        release.set()
        if captures:
            captures[0].close()
            thread = captures[0]._thread
            assert thread is None or not thread.is_alive()
