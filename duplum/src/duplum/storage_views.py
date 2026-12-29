"""Passive host and delivery bindings, not openers or transaction owners.

Shared bindings borrow the exact current connection and lock. Split bindings
are explicit preparation for fixture use; creating them does not qualify any
crossing, install a schema, or switch a running store. Callers still own every
lock region and transaction. No in-process lock excludes another process.

Ownership is by table, row class and container, never a bare payload field.
The delivery's stored warning and a host-composed display warning may have the
same key. Host annotations and copies never become dispatch input.
"""
from contextlib import contextmanager
from dataclasses import dataclass
from types import MappingProxyType

from duplum.storage import TABLE_MAP


ROW_OWNERS = MappingProxyType({
    'attachment': 'host', 'legacy': 'host', 'unsent': 'host',
    'peer': 'bridge', 'owner_codex': 'bridge', 'owner_claude': 'bridge',
    'owner_antigravity': 'bridge',
})
CONTAINER_OWNERS = MappingProxyType({
    'authoritative_delivery_payload': 'bridge',
    'host_annotations': 'host',
    'host_expiry': 'host',
    'host_local_unknown': 'host',
    'fulfilment_evidence': 'host',
    'open_journal': 'host',
    'public_projection': 'host',
})


def row_owner(kind):
    """Consume a classifier's answer; a refusal has no guessed owner."""
    return ROW_OWNERS[kind]


@dataclass(frozen=True)
class StorageView:
    db: object
    lock: object


@dataclass(frozen=True)
class StorageViews:
    mode: str
    host: StorageView
    bridge: StorageView

    def __post_init__(self):
        if type(self.mode) is not str or self.mode not in ('shared', 'split'):
            raise ValueError('An explicit storage mode is required.')
        for view in (self.host, self.bridge):
            if type(view) is not StorageView or view.db is None or view.lock is None:
                raise ValueError('Storage views require an open binding and its lock.')
        same_db, same_lock = self.host.db is self.bridge.db, self.host.lock is self.bridge.lock
        if self.mode == 'shared' and not (same_db and same_lock):
            raise ValueError('Shared storage must borrow the same connection and lock.')
        if self.mode == 'split' and (same_db or same_lock):
            raise ValueError('Split storage requires distinct connections and locks.')

    @classmethod
    def shared(cls, db, lock):
        view = StorageView(db, lock)
        return cls('shared', view, view)

    @classmethod
    def split(cls, host_db, host_lock, bridge_db, bridge_lock):
        return cls('split', StorageView(host_db, host_lock), StorageView(bridge_db, bridge_lock))


@contextmanager
def _host_scope(views):
    """Enter the bound host before an existing delivery region; shared is inert."""
    if type(views) is not StorageViews:
        raise ValueError('An exact storage binding is required.')
    if views.mode == 'shared':
        yield
    else:
        with views.host.lock:
            yield


@contextmanager
def _crossing_scope(views):
    """Native entrance after detached preparation, with no SQL authority."""
    if type(views) is not StorageViews:
        raise ValueError('An exact storage binding is required.')
    if views.mode == 'shared':
        yield
    else:
        with views.host.lock, views.bridge.lock:
            yield
