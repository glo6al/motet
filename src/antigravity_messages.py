"""Compatibility alias for the extracted message-delivery implementation."""
import sys as _sys
import _duplum_path
from duplum import antigravity_delivery as _implementation

def __getattr__(name):
    # Python 3.9 can retain this object while waiting for the first import.
    return getattr(_implementation, name)


# Retained first-import objects forward patches to the canonical module too.
_sys.modules[__name__].__class__ = _duplum_path.LegacyModule
_sys.modules[__name__] = _implementation
