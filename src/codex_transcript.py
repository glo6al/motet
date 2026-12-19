"""Compatibility alias for the extracted bridge implementation."""
import sys as _sys
import _duplum_path
from duplum import codex_transcript as _implementation

# Keep callers and patches on the same module, including private helpers.
_sys.modules[__name__] = _implementation
