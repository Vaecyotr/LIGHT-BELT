"""Output authorization is independent of per-frame delivery receipts."""

from dataclasses import FrozenInstanceError

import pytest

from light_engine.managed import FrameFeedTimeout, FrameSlot
from light_engine.models import DigitalStrip, PixelFrame


def command(number=1, role="show", **changes):
    value = {
        "n": number, "role": role, "video_generation": 1,
        "seek_generation": 0, "role_on_video_end": "none",
        "show": {"show_yaml": "one.yaml", "media_path": "one.mp4"},
        "targets": [{"target_id": "strip_12", "color": [1, 0, 0]}],
    }
    return dict(value, **changes)


def frame(color=(1, 0, 0), timestamp=10):
    return PixelFrame(timestamp, strips=[DigitalStrip("strip_12", 1, [color])])


def test_latest_frame_overwrites_without_receipt_and_accepts_same_identity_delay():
    slot = FrameSlot()
    cfg = command()
    slot.request(cfg)
    assert slot.publish(cfg, "show", frame(), {}, 1.0)
    first = slot.sample(1.0)
    assert slot.publish(cfg, "show", frame((0, 1, 0)), {}, 1.02)
    slot.tick(1.5)
    assert slot.sample(1.5).frame.strips[0].pixels == [(0, 1, 0)]
    assert slot.authorize(first, slot.output_policy(), 1.5)


def test_publication_owns_a_snapshot_and_same_content_refresh_does_not_revoke_it():
    slot = FrameSlot()
    cfg = command()
    slot.request(cfg)
    original = frame()
    status = {"runtime": {"media_phase": "playing"}}
    slot.publish(cfg, "show", original, status, 1.0)
    published = slot.sample(1.0)
    original.strips[0].pixels[0] = (0, 0, 1)
    status["runtime"]["media_phase"] = "unavailable"
    slot.request(command(2, target={"kind": "none"}))
    assert slot.authorize(published, slot.output_policy(), 1.1)
    assert published.frame.strips[0].pixels == [(1, 0, 0)]
    assert published.source["runtime"]["media_phase"] == "playing"
    with pytest.raises(FrozenInstanceError):
        published.number = 9


def test_off_new_timeline_and_output_epoch_revoke_old_frames():
    slot = FrameSlot()
    cfg = command()
    slot.request(cfg)
    slot.publish(cfg, "show", frame(), {}, 1)
    old = slot.sample(1)
    slot.request(command(2, "none"))
    assert slot.sample(1.1) is None
    assert not slot.authorize(old, slot.output_policy(), 1.1)
    slot.request(command(3, output_epoch=1))
    assert not slot.publish(cfg, "show", frame(), {}, 1.2)
    assert not slot.authorize(old, slot.output_policy(), 1.2)
    assert slot.publish(command(3, output_epoch=1), "show", frame((0, 0, 1)), {}, 1.2)


def test_confirmed_mpv_entry_replacement_fences_an_in_progress_frame():
    slot = FrameSlot()
    old = command(media_pid=40, media_entry_id=7)
    slot.request(old)
    assert slot.publish(old, "show", frame(), {}, 1)
    previous = slot.sample(1)

    slot.request(command(2, media_pid=41, media_entry_id=8))

    assert slot.sample(1.1) is None
    assert not slot.authorize(previous, slot.output_policy(), 1.1)
    assert not slot.publish(old, "show", frame(), {}, 1.1)


def test_seek_uses_only_last_authorized_snapshot_and_never_renews_its_deadline():
    slot = FrameSlot()
    cfg = command()
    slot.request(cfg)
    slot.publish(cfg, "show", frame(), {}, 1)
    old = slot.sample(1)
    assert slot.authorize(old, slot.output_policy(), 1)
    seeking = command(2, seek_generation=1, media_phase="seeking", seek_hold_until=1.6)
    slot.request(seeking)
    slot.tick(1.2)
    assert slot.sample(1.2) is old
    assert slot.authorize(old, slot.output_policy(), 1.2)
    ready = command(3, seek_generation=1, seek_hold_until=2.5)
    slot.request(ready)
    slot.tick(1.5)
    assert slot.sample(1.5) is old
    slot.tick(1.61)
    assert slot.sample(1.61) is None
    assert not slot.authorize(old, slot.output_policy(), 1.61)
    assert slot.publish(ready, "show", frame((0, 0, 1), 20), {}, 1.62)
    assert slot.sample(1.62).frame.timestamp == 20


def test_replacement_loading_and_independent_role_revoke_seek_preview():
    slot = FrameSlot()
    cfg = command()
    slot.request(cfg)
    slot.publish(cfg, "show", frame(), {}, 1)
    old = slot.sample(1)
    slot.authorize(old, slot.output_policy(), 1)
    slot.request(command(2, seek_generation=1, media_phase="seeking", seek_hold_until=2))
    slot.request(command(3, "manual"))
    assert slot.sample(1.1) is None
    assert not slot.authorize(old, slot.output_policy(), 1.1)
    slot.request(command(4, video_generation=2, media_phase="loading"))
    assert not slot.publish(command(4, video_generation=2), "show", frame(), {}, 1.2)


def test_media_loading_does_not_gate_independent_role():
    slot = FrameSlot()
    cfg = command(role="manual", media_phase="loading")
    slot.request(cfg)
    assert slot.publish(cfg, "manual", frame(), {}, 1)
    assert slot.authorize(slot.sample(1), slot.output_policy(), 1)


def test_same_content_control_refresh_accepts_in_progress_render():
    slot = FrameSlot()
    old = command()
    slot.request(old)
    slot.request(command(2, brightness_zero=True))
    assert slot.publish(old, "show", frame(), {}, 1)
    assert slot.sample(1).number == 2


def test_returning_from_independent_role_cannot_rebind_old_seek_preview():
    slot = FrameSlot()
    cfg = command()
    slot.request(cfg)
    slot.publish(cfg, "show", frame(), {}, 1)
    slot.authorize(slot.sample(1), slot.output_policy(), 1)
    slot.request(command(2, media_phase="seeking", seek_generation=1, seek_hold_until=3))
    assert slot.sample(1.1) is not None
    slot.request(command(3, "manual"))
    slot.request(command(4, media_phase="seeking", seek_generation=1, seek_hold_until=3))
    assert slot.sample(1.2) is None


def test_off_epoch_coalesced_into_same_seek_still_revokes_preview():
    slot = FrameSlot()
    cfg = command()
    slot.request(cfg)
    slot.publish(cfg, "show", frame(), {}, 1)
    old = slot.sample(1)
    slot.authorize(old, slot.output_policy(), 1)
    slot.request(command(2, media_phase="seeking", seek_generation=1, seek_hold_until=3))
    assert slot.sample(1.1) is old
    slot.request(command(4, media_phase="seeking", seek_generation=1,
                         seek_hold_until=3, output_epoch=1))
    assert slot.sample(1.2) is None
    assert not slot.authorize(old, slot.output_policy(), 1.2)


def test_route_revoke_and_zero_brightness_are_checked_after_mapping():
    slot = FrameSlot()
    cfg = command()
    slot.request(cfg)
    slot.set_destinations({1: "node-a"})
    slot.publish(cfg, "show", frame(), {}, 1)
    old = slot.sample(1)
    mapped = slot.output_policy()
    slot.set_destinations({1: "node-a", 2: "node-b"})
    assert slot.authorize(old, mapped, 1.1)
    slot.set_destinations({1: "node-c"})
    assert not slot.authorize(old, mapped, 1.1)
    mapped = slot.output_policy()
    slot.request(command(2, brightness_zero=True))
    assert not slot.authorize(old, mapped, 1.1)
    black_policy = slot.output_policy()
    slot.request(command(3))
    assert slot.authorize(old, black_policy, 1.1)


def test_only_real_producer_progress_controls_the_watchdog():
    slot = FrameSlot()
    cfg = command()
    slot.request(cfg)
    slot.publish(cfg, "show", frame(), {}, 1)
    slot.tick(1)
    slot.request(command(2))
    slot.authorize(slot.sample(1.4), slot.output_policy(), 1.4)
    with pytest.raises(FrameFeedTimeout, match="producer"):
        slot.sample(1.51)


def test_report_pipe_backpressure_does_not_block_output_publisher():
    from threading import Event
    import time
    from light_engine.managed import ReportWriter

    entered, release = Event(), Event()
    records = []

    def write(value):
        entered.set()
        assert release.wait(2)
        records.append(value)

    writer = ReportWriter(write)
    writer.publish({"n": 1, "role_phase": "applied"})
    try:
        assert entered.wait(1)
        begin = time.monotonic()
        for number in range(2, 80):
            writer.publish({"n": number, "role_phase": "applied"})
        writer.publish({"n": 80, "role_phase": "idle"})
        assert time.monotonic() - begin < 0.1
        assert len(writer.pending) <= 32
    finally:
        release.set()
        writer.close()
    assert records[-1]["role_phase"] == "idle"
