"""Stream authenticated, unchanged AV observations into another Show render."""

from dataclasses import asdict
import gzip
import json
from pathlib import Path

from light_engine.models import AudioFeatures, AudioInputFrame, AudioObservation, MusicControlState, VideoFeatures


class StoredProgramFeatures:
    def __init__(self, source, expected, end, clock):
        source = Path(source)
        manifest = json.loads((source / "manifest.json").read_text(encoding="utf-8"))
        for key, value in expected.items():
            if manifest.get(key) != json.loads(json.dumps(value)):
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

    def read_frame(self):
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
        return AudioInputFrame(observation, features, self.music, events, evidence.get("polled_ns"),
                               evidence.get("events_eligible", True), evidence.get("event_max_age_s", 0.25),
                               evidence.get("valid_until_ns"), windows)

    def status(self):
        return self._current()["audio_source"]

    def close(self):
        self.stream.close()
