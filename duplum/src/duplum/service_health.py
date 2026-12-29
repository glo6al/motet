"""Dormant readiness gate for an injected service worker and supervisor."""
from dataclasses import dataclass
import math
from threading import Lock
import time


@dataclass(frozen=True)
class WorkerSample:
    """A worker-owned deadline for its next progress, idle or in flight."""

    alive: bool
    failed: bool
    deadline: float


class ServiceHealth:
    """Refresh from a nonblocking worker sample on requests or supervisor ticks.

    The injected shutdown callback signals the supervisor to tear down on its
    own thread. It never joins handlers on the thread checking readiness.
    """

    def __init__(self, read_worker, request_shutdown, *, clock=time.monotonic):
        self._read_worker = read_worker
        self._request_shutdown = request_shutdown
        self._clock = clock
        self._lock = Lock()
        self._state = 'starting'
        self._startup_finished = False
        self._saw_worker = False

    def startup_complete(self):
        """The caller has checked records, recovered and started discovery and the worker."""
        return self._refresh(started=True)

    def ready(self):
        return self.snapshot()['ready']

    def snapshot(self):
        return self._refresh()

    def stop(self):
        """Close admission for normal supervisory shutdown."""
        return self._refresh(stopping=True)

    def _healthy(self):
        try:
            worker = self._read_worker()
            if worker is None:
                return not self._startup_finished and not self._saw_worker
            self._saw_worker = True
            return (isinstance(worker, WorkerSample) and worker.alive is True and worker.failed is False
                    and type(worker.deadline) in (int, float) and math.isfinite(worker.deadline)
                    and self._clock() < worker.deadline)
        except Exception:
            return False

    def _refresh(self, *, started=False, stopping=False):
        exit_code = None
        with self._lock:
            if self._state in ('starting', 'ready'):
                self._startup_finished |= started
                if not self._healthy():
                    self._state = 'failed'
                    exit_code = 1
                elif stopping:
                    self._state = 'stopping'
                    exit_code = 0
                elif self._startup_finished:
                    self._state = 'ready'
            snapshot = {'ready': self._state == 'ready', 'state': self._state}
        if exit_code is not None:
            self._request_shutdown(exit_code)
        return snapshot
