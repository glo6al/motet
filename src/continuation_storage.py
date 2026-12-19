"""Compatibility alias for the extracted bridge implementation."""
import sys as _sys
import _duplum_path
from duplum import continuation_storage as _implementation

def __getattr__(name):
    # Python 3.9 can retain this object while waiting for the first import.
    return getattr(_implementation, name)


# A waiting importer may retain this forwarding object; later imports use the
# canonical module. Forward writes too, so patches through either object work.
_sys.modules[__name__].__class__ = _duplum_path.LegacyModule
_sys.modules[__name__] = _implementation
