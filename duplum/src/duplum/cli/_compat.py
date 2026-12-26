"""Forward patches through a first-import object retained by Python 3.9."""
from types import ModuleType

class LegacyModule(ModuleType):
    def __setattr__(self, name, value):
        setattr(self.__dict__["_implementation"], name, value)

    def __delattr__(self, name):
        delattr(self.__dict__["_implementation"], name)
