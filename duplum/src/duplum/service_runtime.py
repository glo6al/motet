"""Explicit fixture wiring for an authenticated running service."""
from dataclasses import dataclass
from threading import Event, Lock
from typing import Callable

from duplum.service_config import COMMAND_DISABLED, OnlineStatusError, RELEASE_VERSION
from duplum.service_owner import OwnerChannel, OwnerIncompatible, OwnerUnavailable, owner_credential
from duplum.services import ALREADY_RUNNING, LiveStatus, STARTING, StopResult


RUNNING = 'Duplum is running. Press Ctrl-C to stop it.'
STOPPED = 'Duplum has stopped.'
FAULT = 'Duplum stopped because of a fault. Start it again with: duplum serve'


def open_owner(opened, port, release, health, operations=None, *, stop=None, host_state=None):
    records = opened.status_at_open()['records']
    if (records['state'] != 'split' or not isinstance(release, str)
            or not RELEASE_VERSION.fullmatch(release)):
        raise ValueError('Invalid service readiness inputs.')

    def status():
        # Only the signed status asks host_state (the client's lasting(); absent until the switch-on).
        host = 'not_answering' if host_state is not None and host_state() is True else None
        return dict(opened.status_at_open(), release=release, host=host, **health.snapshot())

    credential = owner_credential(opened.folder, create=True)
    return OwnerChannel(credential, port, records['origin'], status, health.ready, operations,
                        stop=ServiceStop() if stop is None else stop)


class ServiceStop:
    """Split admission closure from supervisor teardown after the signed reply."""

    def __init__(self):
        self.requested, self.acknowledged = Event(), Event()
        self._finish_lock, self._finished = Lock(), False

    def finish(self, *, close_admission, settle, join_handlers, join_worker, close_records, release_lock):
        if not self.acknowledged.is_set():
            return False
        with self._finish_lock:
            if not self._finished:
                close_admission()
                settle()
                join_handlers()
                join_worker()
                close_records()
                release_lock()
                self._finished = True
        return True


class PreparedServe:
    """Run the outer command with explicit startup, supervisor and output fixtures."""

    def __init__(self, prepare, holder, emit, *, fixture=False):
        self.prepare, self.holder, self.emit = prepare, holder, emit
        self.fixture = fixture is True

    def run(self, state_dir, port):
        if not self.fixture:
            return 1, (COMMAND_DISABLED,)
        entered = announced = False
        try:
            with self.prepare(state_dir, port) as service:
                entered = True

                def report_ready():
                    nonlocal announced
                    if not announced and service.health.ready():
                        announced = True
                        self.emit(RUNNING)

                failed = service.wait(report_ready) != 0
        except BlockingIOError:
            if entered:
                return 1, (FAULT,)
            try:
                holder = self.holder.status()
            except OnlineStatusError as error:
                return 1, (str(error),)
            if holder.ready:
                return 0, (ALREADY_RUNNING,)
            return 1, (STARTING if holder.running else str(OnlineStatusError()),)
        except KeyboardInterrupt:
            return 0, (STOPPED,)
        except Exception:
            return 1, (FAULT,)
        return (1, (FAULT,)) if failed else (0, (STOPPED,))


@dataclass(frozen=True)
class StopLocks:
    """Checked backup/restore probes supplied by composition. D is checked last."""

    host: Callable[[], bool]
    attachments: Callable[[], bool]
    managed_claude: Callable[[], bool]
    registry: Callable[[], bool]
    runs: Callable[[], bool]
    new_chat: Callable[[], bool]

    def free(self):
        return all(check() is True for check in (
            self.host, self.attachments, self.managed_claude, self.registry, self.runs, self.new_chat,
        ))


class RunningStatus:
    """Probe the signed status without opening the running service's records."""

    def __init__(self, client, holds_records, wait_for_exit=None, *, stop_locks=None):
        self.client, self.holds_records = client, holds_records
        self.wait_for_exit = wait_for_exit
        self.stop_locks = stop_locks

    def _snapshot(self):
        try:
            return self.client.status()
        except OwnerIncompatible:
            raise OnlineStatusError(incompatible=True) from None
        except OwnerUnavailable:
            if self.holds_records():
                raise OnlineStatusError() from None
            return None

    def records(self):
        snapshot = self._snapshot()
        if snapshot is None:
            raise OSError()
        return snapshot['records']

    def status(self):
        snapshot = self._snapshot()
        if snapshot is None:
            return LiveStatus(False)
        return LiveStatus(True, snapshot['ready'], snapshot['release'], snapshot['host'])

    def stop(self):
        if self.wait_for_exit is None:
            return False
        try:
            return (self.client.request_stop() is True and self.wait_for_exit() is True
                    and self.holds_records() is False)
        except (OSError, ValueError):
            return False

    def locks_free(self):
        try:
            return self.stop_locks is not None and self.stop_locks.free() and self.holds_records() is False
        except (OSError, ValueError):
            return False

    def stop_for_owner(self):
        try:
            if self.client.request_stop() is not True:
                return StopResult.NO_ANSWER
        except (OSError, ValueError):
            return StopResult.NO_ANSWER
        try:
            if self.wait_for_exit is not None and self.wait_for_exit() is True and self.locks_free():
                return StopResult.STOPPED
        except (OSError, ValueError):
            pass
        return StopResult.PENDING
