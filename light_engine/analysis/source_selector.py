"""Bounded, epoch-aware selection of the active audio feature source."""

from __future__ import annotations

from light_engine.models import AudioFeatures, AudioObservation


class AudioSourceSelector:
    """Accept only current-source windows in increasing sequence order."""

    def __init__(self) -> None:
        self._epoch = 0
        self._kind = "unknown"
        self._source_id: str | None = None
        self._latest: AudioObservation | None = None
        self._quality = "unavailable"

    def select(self, source_kind: str, source_id: str | None = None) -> int:
        """Select a source, incrementing epoch and discarding old windows."""
        if source_kind not in {
            "none",
            "file",
            "phone_pcm",
            "program_pcm",
            "wled",
            "synthetic",
        }:
            raise ValueError(f"unsupported audio source kind: {source_kind!r}")
        self._epoch += 1
        self._kind = "unknown" if source_kind == "none" else source_kind
        self._source_id = source_id
        self._latest = None
        self._quality = "unavailable" if source_kind == "none" else "warming"
        return self._epoch

    def publish(self, observation: AudioObservation) -> bool:
        """Publish a window only if source, epoch and sequence are current."""
        if observation.source_epoch != self._epoch:
            return False
        if (
            observation.source_kind != self._kind
            or observation.source_id != self._source_id
        ):
            return False
        if self._latest is not None and observation.sample_seq <= self._latest.sample_seq:
            return False
        self._latest = observation
        return True

    @property
    def observation(self) -> AudioObservation:
        if self._latest is not None:
            return self._latest
        return AudioObservation(
            features=AudioFeatures(timestamp=0.0),
            source_kind=self._kind,
            source_id=self._source_id,
            source_epoch=self._epoch,
            clock_domain="monotonic",
            quality=self._quality,
        )
