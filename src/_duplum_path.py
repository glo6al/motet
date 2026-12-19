"""Locate the sibling bridge package in an unpacked repository install."""
from pathlib import Path
import sys

_PACKAGE_ROOT = str(Path(__file__).resolve().parents[1] / "duplum" / "src")
if _PACKAGE_ROOT not in sys.path:
    sys.path.insert(0, _PACKAGE_ROOT)
