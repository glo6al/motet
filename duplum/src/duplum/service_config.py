"""Checked release selection and inert login-launcher artifacts."""
from dataclasses import dataclass
from importlib.resources import files
import json
import os
from pathlib import Path
import re
import shlex
import sys

from duplum import private_storage


SETUP_UNAVAILABLE = "One of Duplum's set-up files is missing or cannot be read, so nothing was changed."
COMMAND_DISABLED = 'This command is not turned on in this version. Agent messaging still runs inside Motet. Nothing was changed.'
RELEASE_VERSION = re.compile(r'[0-9][A-Za-z0-9.+_-]{0,63}\Z')
_MAX_SETUP_BYTES = 8192


class ReleaseError(ValueError):
    """Invalid, unsafe or unsupported release selection."""

    def __init__(self):
        super().__init__(SETUP_UNAVAILABLE)


class MissingProgram(ReleaseError):
    """A checked selection refers to a missing release folder or executable."""

    def __init__(self, path):
        super().__init__()
        self.path = path


class OnlineStatusError(OSError):
    def __init__(self, *, incompatible=False):
        self.incompatible = incompatible
        if incompatible:
            super().__init__('This program and Duplum are on different versions. Nothing was changed.')
        else:
            super().__init__('A Duplum that is not answering already holds the records, so this one did not start. '
                             'Logging out and in again restarts it.')


@dataclass(frozen=True)
class Release:
    root: Path
    version: str
    argv: tuple


def _platform(os_name):
    name = os_name or sys.platform
    normalized = {'darwin': 'macos', 'win32': 'windows'}.get(name, name)
    if normalized not in ('macos', 'linux', 'windows'):
        raise ReleaseError()
    return normalized


def _canonical(value):
    path = Path(value)
    if (not path.is_absolute() or str(path) != value or '..' in path.parts
            or any(ord(character) < 32 or ord(character) == 127 for character in value)):
        raise ReleaseError()
    return path


def _open(path, *, directory=False, private=False):
    try:
        fd = private_storage.open_no_links(str(path), directory=directory,
                                           single_link=not directory, private=private,
                                           deny_writers=not directory)
    except FileNotFoundError:
        raise
    except OSError:
        raise ReleaseError() from None
    try:
        if not private:
            private_storage.unwritable(fd)
        return fd
    except OSError:
        os.close(fd)
        raise ReleaseError() from None


def _directory(path, *, private=False):
    os.close(_open(path, directory=True, private=private))


def _read(path, *, private=False):
    with os.fdopen(_open(path, private=private), 'rb') as file:
        data = file.read(_MAX_SETUP_BYTES + 1)
    if len(data) > _MAX_SETUP_BYTES:
        raise ReleaseError()
    return data.decode('utf-8')


def _unique(pairs):
    fields = dict(pairs)
    if len(fields) != len(pairs):
        raise ReleaseError()
    return fields


def _manifest(root, minimum, protocol):
    manifest = json.loads(_read(root / 'release.json'), object_pairs_hook=_unique)
    if (type(manifest) is not dict or set(manifest) != {'version', 'reader', 'protocol'}
            or type(manifest['reader']) is not int or manifest['reader'] < minimum
            or type(manifest['protocol']) is not int or manifest['protocol'] != protocol
            or type(manifest['version']) is not str or not RELEASE_VERSION.fullmatch(manifest['version'])):
        raise ReleaseError()
    return manifest['version']


def resolve_release(state, *, min_reader, protocol, os_name=None):
    """Read the private pointer without opening storage records or making changes."""
    if type(min_reader) is not int or type(protocol) is not int or min(min_reader, protocol) < 1:
        raise ReleaseError()
    state = _canonical(os.fspath(state))
    windows = _platform(os_name) == 'windows'
    try:
        _directory(state, private=True)
        _directory(state / 'runtime', private=True)
        pointer = _read(state / 'runtime' / 'current', private=True)
        root = _canonical(pointer.removesuffix('\r\n') if pointer.endswith('\r\n') else pointer.removesuffix('\n'))
        try:
            _directory(root)
        except FileNotFoundError:
            raise MissingProgram(root) from None
        version = _manifest(root, min_reader, protocol)
        _directory(root / 'duplum')
        _directory(root / 'duplum' / 'connector')
        os.close(_open(root / 'duplum' / 'connector' / 'peer.mjs'))
        program = root / 'Scripts' / 'duplum.exe' if windows else root / 'bin' / 'duplum'
        try:
            _directory(program.parent)
            fd = _open(program)
        except FileNotFoundError:
            raise MissingProgram(program) from None
        with os.fdopen(fd, 'rb') as executable:
            if not windows and not os.fstat(executable.fileno()).st_mode & 0o100:
                raise ReleaseError()
    except ReleaseError:
        raise
    except (OSError, ValueError, RecursionError):
        raise ReleaseError() from None
    return Release(root, version, (str(program), 'serve', '--state-dir', str(state)))


def launcher_argv(state, python, os_name=None):
    state = _canonical(os.fspath(state))
    python = _canonical(os.fspath(python))
    runtime = state / 'runtime'
    if _platform(os_name) == 'windows':
        if python.name.lower() != 'pythonw.exe':
            raise ReleaseError()
        return (str(python), '-I', str(runtime / 'Duplum.py'), '--state-dir', str(state))
    return (str(runtime / 'Duplum'),)


def launcher_files(state, python, os_name=None):
    """Render the fixed bootstrap. The manager never stores a release-specific path."""
    argv = launcher_argv(state, python, os_name)
    if _platform(os_name) == 'windows':
        script = files('duplum').joinpath('service_launcher.py.in').read_bytes()
        return {Path(argv[2]): script}
    template = files('duplum').joinpath('service_launcher.sh.in').read_text(encoding='utf-8')
    script = template.format(python=shlex.quote(os.fspath(python)), state=shlex.quote(os.fspath(state)))
    return {Path(argv[0]): script.encode('utf-8')}
