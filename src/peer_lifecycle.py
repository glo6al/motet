"""Compatibility alias for the extracted bridge implementation."""
import sys as _sys
import _duplum_path
from duplum import peer_lifecycle as _implementation

# Keep callers and patches on the same module, including private helpers.
_sys.modules[__name__] = _implementation
