"""Windows path checks shared by delivery and the folder chooser."""
import os
import re


def windows_path(value, *, share=True):
    """A folder path as the dialog gives it on Windows: a drive path (C:\\Projects\\Orchard) or, with `share`, a
    path inside a network share (\\\\server\\share\\Orchard), as the Mac accepts mounted network volumes. Never a
    device or long-path prefix (\\\\?\\, \\\\.\\), a relative or drive-relative path, a stream (a second ':'), '/',
    '.' or '..' parts, an empty part except at the end, or a control character."""
    if (type(value) is not str or not 3 <= len(value) <= 4096
            or any(ord(c) < 32 or ord(c) == 127 or 0xD800 <= ord(c) <= 0xDFFF for c in value) or '/' in value):
        return False
    if re.match(r'[A-Za-z]:\\', value):
        parts = value[3:].split('\\')
        if ':' in value[2:]:
            return False
    elif share and value.startswith('\\\\'):
        parts = value[2:].split('\\')
        if (len(parts) < 2 or ':' in value or parts[0] in ('', '.', '?') or not parts[1]
                or parts[0].strip('.') == ''):
            return False
    else:
        return False
    if parts == ['']:
        return True                     # a drive's root; the folder rules refuse it later, as they refuse '/'
    return all(p not in ('.', '..') for p in parts) and '' not in parts[:-1]


def drive_type(path):
    """GetDriveTypeW for the drive a drive path is on (4 is DRIVE_REMOTE, a letter mapped to a network share);
    0 when it cannot be told, or off Windows."""
    if os.name != 'nt' or not windows_path(path, share=False):
        return 0
    try:
        import ctypes
        from ctypes import wintypes
        k = ctypes.WinDLL('kernel32')
        k.GetDriveTypeW.argtypes, k.GetDriveTypeW.restype = [wintypes.LPCWSTR], ctypes.c_uint
        return k.GetDriveTypeW(path[:3])
    except (AttributeError, OSError):
        return 0


def remote_drive(path, kind=drive_type):
    """Whether a drive path is on a drive letter mapped to a network share."""
    return kind(path) == 4
