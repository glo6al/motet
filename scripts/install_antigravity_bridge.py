#!/usr/bin/env python3
"""Compatibility entry point for the extracted bridge command."""
import sys as _sys
from pathlib import Path as _Path
_sys.path.insert(0, str(_Path(__file__).resolve().parents[1] / 'duplum' / 'src'))
from duplum.cli import install_antigravity_bridge as _implementation
from duplum.cli._compat import LegacyModule as _LegacyModule

def __getattr__(name):
    return getattr(_implementation, name)

if __name__ == '__main__':
    raise SystemExit(_implementation.main())
else:
    _sys.modules[__name__].__class__ = _LegacyModule
    _sys.modules[__name__] = _implementation
