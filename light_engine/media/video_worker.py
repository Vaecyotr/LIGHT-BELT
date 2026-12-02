"""Bounded, output-free video analysis for the managed runtime."""

from concurrent.futures import Future
from queue import Full, Queue
from threading import Event, Thread


class VideoWorker:
    """One running decode and at most one pending request for an entire sender."""

    def __init__(self):
        self._jobs = Queue(maxsize=1)
        self._closed = Event()
        self._thread = None

    def submit(self, decode, position, epoch):
        if self._closed.is_set():
            return None
        result = Future()
        try:
            self._jobs.put_nowait((decode, position, epoch, result))
        except Full:
            return None
        if self._thread is None:
            # A backend blocked in native code cannot retain output ownership
            # or prevent a stopped sender process from exiting.
            self._thread = Thread(target=self._run, name="managed-video", daemon=True)
            self._thread.start()
        return result

    def _run(self):
        while not self._closed.is_set():
            work = self._jobs.get()
            if work is None:
                return
            decode, position, epoch, result = work
            if result.set_running_or_notify_cancel():
                try:
                    result.set_result(decode(position, epoch))
                except Exception as exc:
                    result.set_exception(exc)

    def close(self):
        self._closed.set()
        try:
            self._jobs.put_nowait(None)
        except Full:
            pass
        if self._thread is None:
            return True
        self._thread.join(timeout=1.0)
        return not self._thread.is_alive()
