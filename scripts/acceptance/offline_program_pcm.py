"""Original-media PCM injection into the unchanged production audio owner.

The capture boundary models unity-gain, no-drop 48kHz stereo s16 PulseAudio
blocks. Actual PA transport latency, volume/resampler and device behavior are
not claimed. DSP/windowing/source selection remain ManagedAudioInput's code.
"""

import math

import soundfile as sf

from light_engine.analysis.managed_audio_input import ManagedAudioInput
from light_engine.analysis.pulse_capture import PCMChunk


class OfflineCapture:
    def __init__(self, *, samples, clock, sample_rate=48000, block_ms=20, **_):
        self.samples = samples
        self.clock = clock
        self.sample_rate = sample_rate
        self.block_size = round(sample_rate * block_ms / 1000)
        self.cursor = 0

    def start(self):
        return self

    def read_latest(self):
        end = min(len(self.samples), math.floor((self.clock() + 1e-9) * self.sample_rate
                                               / self.block_size) * self.block_size)
        if end <= self.cursor:
            return None
        chunk = PCMChunk(self.samples[self.cursor:end], end // self.block_size,
                         round(end / self.sample_rate * 1e9))
        self.cursor = end
        return chunk

    def status(self):
        return {"running": True, "phase": "running", "error": None,
                "sample_seq": self.cursor // self.block_size}

    def close(self):
        if hasattr(self.samples, "close"):
            self.samples.close()
        return True


class OfflineProgramPCM:
    def __init__(self, config, audio_path, clock):
        samples = _PCMFile(audio_path)
        rate = samples.file.samplerate
        if rate != 48000 or samples.file.channels != 2:
            samples.close()
            raise ValueError("Production PCM replay requires decoded48kHz stereo input")
        self.clock = clock
        self.music = None
        self.frame = None
        self.owner = ManagedAudioInput(
            config, clock_ns=lambda: round(clock() * 1e9),
            capture_factory=lambda **kwargs: OfflineCapture(samples=samples, clock=clock, **kwargs))
        self.owner.configure("auto", {"kind": "program_pcm", "device": "offline-original-media",
                                      "monitor_stream": 0, "sample_rate": rate,
                                      "channels": 2, "block_ms": 20})

    def read(self):
        return self.read_frame().features

    def read_frame(self, *, acquire=True, accept_events=True):
        self.frame = self.owner.read(self.clock(), acquire=acquire, accept_events=accept_events)
        self.music = self.frame.music
        status = self.owner.status()
        if status["quality"] == "fault":
            raise RuntimeError(f"Production PCM analysis failed: {status['reason']}")
        return self.frame

    def close(self):
        self.owner.close()


class _PCMFile:
    """Read only released PCM blocks instead of retaining a complete soundtrack."""

    def __init__(self, path):
        self.file = sf.SoundFile(path)

    def __len__(self):
        return len(self.file)

    def __getitem__(self, interval):
        self.file.seek(interval.start)
        return self.file.read(interval.stop - interval.start, dtype="float32", always_2d=True)

    def close(self):
        self.file.close()
