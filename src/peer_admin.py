"""Owner metadata compatibility and host-only owner-page entry points."""
import sys as _sys
from types import ModuleType as _ModuleType

import _duplum_path
from duplum import owner_api as _implementation


# These entry points retain their old signatures while the host owns page and application work.
def held(store, data):
    import peer_admin_host
    return peer_admin_host.held(store, data)


def waiting(store, data):
    import peer_admin_host
    return peer_admin_host.waiting(store, data)


def _waiting_public(items, store=None):
    import peer_admin_host
    return peer_admin_host.waiting_public(items, store)


def _caught_up(store, row, name):
    import peer_admin_host
    return peer_admin_host.caught_up(store, row, name)


def open_waiting(store, data):
    import peer_admin_host
    return peer_admin_host.open_waiting(store, data)


def release_overdue(store, now=None):
    import peer_admin_host
    return peer_admin_host.release_overdue(store, now)


def handle_http(handler, store, owner_key, port):
    import peer_admin_host
    return peer_admin_host.handle_http(handler, store, owner_key, port)


_HOST_WRAPPERS = frozenset({'held', 'waiting', '_waiting_public', '_caught_up', 'open_waiting',
                            'release_overdue', 'handle_http'})
# Freeze membership: patch deletion must not redirect its later restoration to a local alias.
_CORE_EXPORTS = frozenset(name for name in vars(_implementation)
                          if not name.startswith('__') and name not in _HOST_WRAPPERS)
__all__ = sorted(name for name in _CORE_EXPORTS | _HOST_WRAPPERS if not name.startswith('_'))


class _OwnerModule(_ModuleType):
    def __getattribute__(self, name):
        if name in _CORE_EXPORTS:
            return getattr(_implementation, name)
        return super().__getattribute__(name)

    def __setattr__(self, name, value):
        if name in _CORE_EXPORTS:
            setattr(_implementation, name, value)
        else:
            super().__setattr__(name, value)

    def __delattr__(self, name):
        if name in _CORE_EXPORTS:
            delattr(_implementation, name)
        else:
            super().__delattr__(name)

    def __dir__(self):
        return sorted(set(super().__dir__()) | _CORE_EXPORTS | _HOST_WRAPPERS)


_sys.modules[__name__].__class__ = _OwnerModule
