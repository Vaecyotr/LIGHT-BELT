"""A resource owner can finish its running call and keep just the latest request."""

from concurrent.futures import Future
import logging
from threading import Condition, Thread


class LatestWorker:
    def __init__(self, name, *, finalize=None):
        self._name = name
        self._finalize = finalize
        self._changed = Condition()
        self._pending = None
        self._closed = False
        self._thread = None
        self._cleanup_failed = False

    def submit(self, function, *args):
        result = Future()
        with self._changed:
            if self._closed:
                return None
            previous = self._pending
            self._pending = result, function, args
            if self._thread is None:
                self._thread = Thread(target=self._run, name=self._name, daemon=True)
                self._thread.start()
            self._changed.notify()
        if previous is not None:
            previous[0].cancel()
        return result

    def _run(self):
        try:
            while True:
                with self._changed:
                    self._changed.wait_for(lambda: self._pending is not None or self._closed)
                    if self._closed:
                        return
                    result, function, args = self._pending
                    self._pending = None
                if result.set_running_or_notify_cancel():
                    try:
                        result.set_result(function(*args))
                    except Exception as exc:
                        result.set_exception(exc)
        finally:
            if self._finalize is not None:
                try:
                    self._finalize()
                except Exception:
                    self._cleanup_failed = True
                    logging.getLogger(__name__).exception("Could not close %s resources", self._name)

    def close(self):
        with self._changed:
            self._closed = True
            pending, self._pending = self._pending, None
            thread = self._thread
            self._changed.notify_all()
        if pending is not None:
            pending[0].cancel()
        if thread is None:
            return True
        thread.join(timeout=1)
        return not thread.is_alive() and not self._cleanup_failed
