"""Locate the sibling bridge package in an unpacked repository install."""
from pathlib import Path
import sys
from types import ModuleType

_PACKAGE_ROOT = str(Path(__file__).resolve().parents[1] / "duplum" / "src")
if not (Path(_PACKAGE_ROOT) / "duplum" / "__init__.py").is_file():
    raise SystemExit("Duplum folder is missing from this copy of Motet.")
if _PACKAGE_ROOT not in sys.path:
    sys.path.insert(0, _PACKAGE_ROOT)


class LegacyModule(ModuleType):
    """Forward patches made through a first-import object retained on 3.9."""
    def __setattr__(self, name, value):
        setattr(self.__dict__['_implementation'], name, value)

    def __delattr__(self, name):
        delattr(self.__dict__['_implementation'], name)
