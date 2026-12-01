"""Cancellation ownership for one branch and its active resources."""

import threading
from concurrent.futures import ThreadPoolExecutor


class BranchCancelled(RuntimeError):
    """Work stopped because its owning branch was discarded."""


class BranchCancellation:
    def __init__(self):
        self._event = threading.Event()
        self._lock = threading.RLock()
        self._callbacks = set()
        self._inflight = {}
        self._cancel_done = threading.Event()

    def check(self):
        if self._event.is_set():
            raise BranchCancelled("owning branch was cancelled")

    def register(self, callback):
        with self._lock:
            self.check()
            self._callbacks.add(callback)

    def unregister(self, callback, *, wait=True):
        # The callback owns its resource until it returns. Scheduler cleanup
        # may release the consumer without blocking the dispatch loop; the
        # worker that owns the request still finishes the callback itself.
        with self._lock:
            self._callbacks.discard(callback)
            finished = self._inflight.get(callback)
        if finished is not None and wait:
            finished.wait()

    def wait(self, seconds):
        if self._event.wait(seconds):
            self.check()

    def cancel(self):
        with self._lock:
            already_cancelled = self._event.is_set()
            if not already_cancelled:
                self._event.set()
                callbacks = tuple(self._callbacks)
                self._inflight = {callback: threading.Event() for callback in callbacks}
        if already_cancelled:
            self._cancel_done.wait()
            return
        # Cancellation callbacks are control-plane requests.  Sending them
        # serially makes the scheduler wait for one network round trip per
        # discarded LLM request, even though the requests are independent.
        # Dispatch them together and still wait for every callback so the
        # branch does not become visible as stopped before its resources have
        # received the cancellation signal.
        errors = []
        def invoke(callback):
            try:
                callback()
            finally:
                with self._lock:
                    self._inflight.pop(callback).set()
        try:
            if callbacks:
                with ThreadPoolExecutor(max_workers=len(callbacks), thread_name_prefix="triprep-cancel") as pool:
                    futures = [pool.submit(invoke, callback) for callback in callbacks]
                    for future in futures:
                        try:
                            future.result()
                        except Exception as exc:
                            errors.append(exc)
        finally:
            self._cancel_done.set()
        if errors:
            raise ExceptionGroup("branch resources could not all be cancelled", errors)
