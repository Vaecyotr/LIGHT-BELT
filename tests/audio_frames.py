"""Deterministic media-domain input for tests that render without a source."""

from light_engine.models import AudioInputFrame, AudioObservation


def sampled_audio(at, features, *, music=None):
    if features is None:
        return AudioInputFrame(music=music)
    seq = round(at * 1_000_000_000) + 1
    peak = bool(features.peak and not features.silence)
    observation = AudioObservation(features, source_kind="synthetic", sample_seq=seq,
                                   media_time_s=at, beat_event=peak,
                                   event_id=f"0:{seq}" if peak else None)
    return AudioInputFrame(observation, features, music, (observation,) if peak else (),
                           windows=(observation,), event_windows=(observation,))
