from dataclasses import replace

from light_engine.analysis.audio_delivery import AudioBatch, event_window, project_audio
from light_engine.analysis.source_selector import AudioSourceSelector
from light_engine.models import AudioFeatures, AudioObservation


def _observation(kind="phone_pcm", source_id="phone-a", epoch=1, seq=1, **kw):
    return AudioObservation(
        features=AudioFeatures(timestamp=0.0, rms=0.6, beat=True, onset=0.7),
        source_kind=kind,
        source_id=source_id,
        source_epoch=epoch,
        sample_seq=seq,
        clock_domain="monotonic",
        received_ns=kw.pop("received_ns", 100),
        **kw,
    )


def test_source_selector_rejects_old_source_epoch_and_out_of_order_windows() -> None:
    selector = AudioSourceSelector()
    epoch = selector.select("phone_pcm", "phone-a")
    assert selector.publish(_observation(epoch=epoch, seq=2))
    assert not selector.publish(_observation(epoch=epoch - 1, seq=3))
    assert not selector.publish(_observation(epoch=epoch, seq=1))
    assert selector.observation.features.rms == 0.6


def test_live_delivery_holds_continuous_values_and_expires_events_independently():
    previous = event_window(_observation(received_ns=10_000_000))
    latest = _observation(seq=2, received_ns=60_000_000)
    batch = AudioBatch(latest, windows=(previous, latest))

    frame = project_audio(batch, 70_000_000, .07, 50_000_000, .05, fresh=True)
    assert frame.features.rms == .6
    assert frame.windows == (previous, latest)
    assert frame.event_windows == (latest,)
    assert frame.events == ()

    hold = project_audio(AudioBatch(latest), 80_000_000, .08, 50_000_000, .05, fresh=False)
    assert hold.observation.quality == "held"
    assert hold.features.rms == .6 and not hold.features.peak and hold.features.onset == 0
    expired = project_audio(AudioBatch(latest), 110_000_000, .11, 50_000_000, .05, fresh=False)
    assert expired.observation.quality == "stale"
    assert expired.features is None


def test_source_selector_new_selection_invalidates_prior_snapshot() -> None:
    selector = AudioSourceSelector()
    old_epoch = selector.select("phone_pcm", "phone-a")
    selector.publish(_observation(epoch=old_epoch))
    new_epoch = selector.select("wled", "esp32-1")
    assert new_epoch > old_epoch
    assert selector.observation.quality in {"warming", "unavailable"}


def test_file_validity_uses_position_even_after_a_long_pause():
    observation = event_window(replace(_observation(kind="file"), clock_domain="media", media_time_s=1.0))
    arguments = (4_000_000_000, 1.0, 250_000_000, .05)
    fresh = project_audio(AudioBatch(observation, windows=(observation,)), *arguments, fresh=True)
    repeated = project_audio(AudioBatch(observation), *arguments, fresh=False)
    assert fresh.events == (observation,)
    assert repeated.observation.quality == "held"
    assert repeated.features.rms == .6
    assert repeated.events == ()
    assert not repeated.features.peak

    for wrong_position in (.9, 1.1):
        absent = project_audio(AudioBatch(observation), 4_000_000_000, wrong_position,
                               250_000_000, .05, fresh=False)
        assert absent.features is None
