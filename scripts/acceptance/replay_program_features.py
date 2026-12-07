"""Stream authenticated, unchanged AV observations into another Show render."""

from dataclasses import asdict
import gzip
import json
from pathlib import Path

from light_engine.analysis.audio_delivery import eligible_event_windows
from light_engine.models import AudioFeatures, AudioInputFrame, AudioObservation, MusicControlState, VideoFeatures


AUDIO_ANALYSIS = "ManagedAudioInput program_pcm; configured causal PCM windows; shared stereo DSP and audio delivery"
_ARCHIVED_PCM_ANALYSIS = "ManagedAudioInput program_pcm; causal50ms window/25ms hop; actual stereo managed-spectrum DSP"


class StoredProgramFeatures:
    def __init__(self, source, expected, end, clock):
        source = Path(source)
        manifest = json.loads((source / "manifest.json").read_text(encoding="utf-8"))
        self.audio_analysis = manifest.get("audio_analysis")
        for key, value in expected.items():
            actual = manifest.get(key)
            if actual == json.loads(json.dumps(value)):
                continue
            # The documented pre-migration captures use the same recorded
            # PCM observations. Keep their provenance and check all source hashes.
            if key == "audio_analysis" and value == AUDIO_ANALYSIS and actual == _ARCHIVED_PCM_ANALYSIS:
                continue
            raise ValueError(f"Stored analysis requires identical {key}")
        if manifest["start"] != 0 or manifest["end_exclusive"] < end:
            raise ValueError("Stored analysis must cover the complete replay prefix from zero")
        self.stream = gzip.open(source / "features.jsonl.gz", "rt", encoding="utf-8")
        self.clock = clock
        self.index = -1
        self.record = None
        self.music = None
        self.owner = self

    def _current(self):
        desired = round(self.clock() * 30)
        if desired < self.index:
            raise ValueError("Stored analysis cannot replay a backward clock")
        while self.index < desired:
            line = self.stream.readline()
            if not line:
                raise ValueError("Stored analysis ended before the requested output frame")
            self.record = json.loads(line)
            self.index += 1
            if (abs(self.record["timestamp"] - self.index / 30) > 1e-9
                    or self.record["sequence"] != self.index + 1):
                raise ValueError("Stored analysis timestamp/sequence grid is incomplete")
        return self.record

    def video(self):
        data = self._current()["video"]
        return VideoFeatures(**data) if data else None

    def read(self):
        return self.read_frame().features

    @staticmethod
    def _observation(data):
        return AudioObservation(**dict(data, features=AudioFeatures(**data["features"]),
                                       capabilities=tuple(data.get("capabilities", ())))) if data else None

    def read_frame(self, *, acquire=True, accept_events=True):
        record = self._current()
        self.music = MusicControlState(**record["music_control"]) if record["music_control"] else None
        features = AudioFeatures(**record["audio"]) if record["audio"] else None
        # Rehydration must preserve the actual producer values, including held
        # transient flags and native spectrum bands.
        if features is not None:
            restored = asdict(features)
            if "_bands_from_spectrum" not in record["audio"]:
                restored.pop("_bands_from_spectrum")
            if json.dumps(restored, sort_keys=True) != json.dumps(record["audio"], sort_keys=True):
                raise ValueError("Audio observation changed while loading stored analysis")
        evidence = record.get("audio_input") or {}
        observation = self._observation(evidence.get("observation"))
        events = tuple(self._observation(item) for item in evidence.get("events", ()))
        windows = tuple(self._observation(item) for item in evidence.get("windows", ()))
        polled_ns = evidence.get("polled_ns")
        eligible = evidence.get("events_eligible", True)
        max_age = evidence.get("event_max_age_s", .25)
        media_hold = evidence.get("media_hold_s", .05)
        if "event_windows" in evidence:
            event_windows = tuple(self._observation(item) for item in evidence["event_windows"])
        elif eligible and polled_ns is not None:
            # Older records stored observed windows for both consumers. Keep
            # all of them for history and apply the shared transient lifetime.
            candidates = windows
            if observation is not None and observation.quality == "fresh" and not any(
                (window.source_epoch, window.sample_seq) == (observation.source_epoch, observation.sample_seq)
                for window in windows
            ):
                candidates += (observation,)
            event_windows = eligible_event_windows(
                candidates, polled_ns, record["timestamp"], round(max_age * 1e9), media_hold)
        else:
            event_windows = ()
        return AudioInputFrame(observation, features, self.music, events, polled_ns, eligible, max_age,
                               windows=windows, media_hold_s=media_hold, event_windows=event_windows)

    def status(self):
        return self._current()["audio_source"]

    def close(self):
        self.stream.close()
