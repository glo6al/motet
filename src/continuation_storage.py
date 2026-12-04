"""Descriptor-bound policy for reusing an unchanged continuation-head stamp.

Only local APFS on macOS may reuse discovery stamps without hashing the prefix.
Other filesystems first verify each prefix within the existing bounds, retaining
the legacy cache of completed private verifications at an unchanged file stamp. This policy never makes a head
clean: its parser/verification still has to prove one version across every byte.
No mount enumeration, path lookup, subprocess or import-time I/O is performed.
"""
import ctypes
from functools import lru_cache
import sys

# Darwin's public sys/mount.h: __DARWIN_STRUCT_STATFS64 and MNT_LOCAL.
# https://github.com/apple-oss-distributions/xnu/blob/main/bsd/sys/mount.h
_MNT_LOCAL = 0x00001000


class _DarwinStatfs64(ctypes.Structure):
    _fields_ = [
        ('block_size', ctypes.c_uint32), ('io_size', ctypes.c_int32),
        ('blocks', ctypes.c_uint64), ('blocks_free', ctypes.c_uint64),
        ('blocks_available', ctypes.c_uint64), ('files', ctypes.c_uint64),
        ('files_free', ctypes.c_uint64), ('fsid', ctypes.c_int32 * 2),
        ('owner', ctypes.c_uint32), ('type', ctypes.c_uint32),
        ('flags', ctypes.c_uint32), ('subtype', ctypes.c_uint32),
        ('type_name', ctypes.c_char * 16), ('mounted_on', ctypes.c_char * 1024),
        ('mounted_from', ctypes.c_char * 1024), ('extended_flags', ctypes.c_uint32),
        ('reserved', ctypes.c_uint32 * 7),
    ]


@lru_cache(maxsize=1)
def _darwin_function():
    # Use the explicit 64-bit layout/symbol; do not guess the legacy statfs ABI.
    function = ctypes.CDLL(None, use_errno=True).fstatfs64
    function.argtypes = [ctypes.c_int, ctypes.POINTER(_DarwinStatfs64)]
    function.restype = ctypes.c_int
    return function


def _darwin_facts(fd):
    if ctypes.sizeof(ctypes.c_void_p) != 8:
        raise OSError('Unsupported filesystem-stat layout')
    info = _DarwinStatfs64()
    if _darwin_function()(fd, ctypes.byref(info)) != 0:
        raise OSError(ctypes.get_errno(), 'Filesystem-stat unavailable')
    return bytes(info.type_name), info.flags


def supports_stamp_reuse(fd):
    """Whether this already safely opened descriptor is on an allowed filesystem.

    Failure to identify it is unsupported, not permission to reuse a stamp.
    A true result does not authorize following paths or accepting dirty proof.
    """
    if sys.platform != 'darwin' or type(fd) is not int or fd < 0:
        return False
    try:
        name, flags = _darwin_facts(fd)
    except (OSError, AttributeError, TypeError, ValueError, ctypes.ArgumentError):
        return False
    return name == b'apfs' and bool(flags & _MNT_LOCAL)
