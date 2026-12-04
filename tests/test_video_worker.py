"""Native video resources belong to their worker until actual cleanup."""

from threading import Event, get_ident
import pytest

from light_engine.media.latest_work import LatestWorker
from light_engine.media.video_worker import VideoWorker


def test_latest_waiter_is_cancelled_and_close_terminates_every_future():
    entered, release, finalized = Event(), Event(), Event()
    worker = LatestWorker("test-latest", finalize=finalized.set)
    def block():
        entered.set()
        release.wait(3)
        return 1
    running = worker.submit(block)
    assert entered.wait(1)
    cancelled = worker.submit(lambda: 2)
    newest = worker.submit(lambda: 3)
    assert cancelled.cancelled()
    assert worker.close() is False
    assert newest.cancelled() and not running.done()
    assert worker.submit(lambda: 4) is None
    release.set()
    assert finalized.wait(1)
    assert running.result(timeout=1) == 1
    assert worker.close()


@pytest.fixture
def native(monkeypatch):
    from light_engine.media import video_worker as module
    records = []
    entered, release = Event(), Event()
    class Reader:
        total_frames = 30
        duration = 1
        def __init__(self, path, *, stream_index=None): self.path = path
        def open(self):
            records.append(("open", self.path, get_ident()))
            if self.path == "slow":
                entered.set()
                assert release.wait(3)
            return self
        def read_frame(self, position, *, continuous=False):
            self.frame_pts = self.frame_position = position
            records.append(("read", self.path, get_ident(), continuous))
            return position
        def close(self): records.append(("close", self.path, get_ident()))
    class Analyzer:
        def __init__(self, config): pass
        def analyze(self, data, position):
            records.append(("analyze", position, get_ident()))
            return (position, data)
    monkeypatch.setattr(module, "VideoReader", Reader)
    monkeypatch.setattr(module, "VideoAnalyzer", Analyzer)
    return records, entered, release


def test_retired_open_cannot_deliver_and_new_identity_closes_old_on_owner_thread(native):
    records, entered, release = native
    caller = get_ident()
    worker = VideoWorker(object())
    old = worker.submit_frame("slow", (1, 0), .1)
    assert entered.wait(1)
    worker.retire((1, 0))
    new = worker.submit_frame("new", (2, 0), .2)
    release.set()
    with pytest.raises(RuntimeError, match="superseded"):
        old.result(timeout=1)
    sample = new.result(timeout=1)
    assert sample.position == .2 and sample.features == (.2, .2)
    assert sample.sampled_at > 0 and not sample.ended
    assert worker.close()
    assert len({r[2] for r in records}) == 1
    assert all(r[2] != caller for r in records)
    assert records.index(next(r for r in records if r[:2] == ("close", "slow"))) < records.index(next(r for r in records if r[:2] == ("open", "new")))


def test_video_end_and_waiting_replacement_have_explicit_results(native):
    records, entered, release = native
    worker = VideoWorker(object())
    old = worker.submit_frame("slow", (1, 0), .1)
    assert entered.wait(1)
    waiting = worker.submit_frame("unused", (2, 0), .2)
    end = worker.submit_frame("new", (3, 0), 1.1)
    assert waiting.cancelled()
    release.set()
    with pytest.raises(RuntimeError): old.result(timeout=1)
    sample = end.result(timeout=1)
    assert sample.ended and sample.features is None
    assert worker.close()
    assert not any(r[:2] == ("open", "unused") for r in records)


def test_submission_after_close_cannot_restore_a_revoked_decode(native):
    _, entered, release = native
    worker = VideoWorker(object())
    running = worker.submit_frame("slow", (1, 0), .1)
    assert entered.wait(1)
    try:
        assert not worker.close()
        assert worker.submit_frame("slow", (1, 0), .2) is None
    finally:
        release.set()
    with pytest.raises(RuntimeError, match="superseded"):
        running.result(timeout=1)
    assert worker.close()
