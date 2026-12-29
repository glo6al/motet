"""Held-folder I/O for the prepared credential repoint command."""
from contextlib import contextmanager
from dataclasses import dataclass, field
import os
from pathlib import Path
import re
import stat
from uuid import UUID

from duplum import private_storage as storage


CREDENTIAL_LIMIT = 8192
JOURNAL_LIMIT = 262144
JOURNAL = 'credential-repoint.json'
LOCK = 'credential-repoint.lock'
_TEMP_NAME = re.compile(r'\.repoint-[0-9a-f]{24}\Z')


class FileUnavailable(OSError):
    pass


class FileChanged(OSError):
    pass


class LockBusy(FileUnavailable):
    pass


class SweepUnavailable(FileUnavailable):
    def __init__(self, path=None):
        super().__init__()
        self.path = path


@dataclass(frozen=True)
class Snapshot:
    raw: bytes = field(repr=False)
    identity: tuple


def _absolute(value):
    try:
        text = os.fspath(value)
        path = Path(text)
    except (TypeError, ValueError):
        raise FileUnavailable() from None
    if (not path.is_absolute() or str(path) != text or '..' in path.parts
            or any(ord(character) < 32 or ord(character) == 127 for character in text)):
        raise FileUnavailable()
    return path


@contextmanager
def _file_errors():
    """Do not pass filesystem details out to owner-facing callers."""
    try:
        yield
    except (FileChanged, FileUnavailable):
        raise
    except OSError:
        raise FileUnavailable() from None


def _read(folder, name, limit):
    try:
        fd = folder.open(name, single_link=True, private=True, deny_writers=True)
    except FileNotFoundError:
        return None
    with os.fdopen(fd, 'rb') as stream:
        if not storage.WIN and stat.S_IMODE(os.fstat(fd).st_mode) != 0o600:
            raise FileUnavailable()
        identity = storage.file_identity(fd)
        raw = stream.read(limit + 1)
        if len(raw) > limit:
            raise FileUnavailable()
        if len(raw) != identity[2] or storage.file_identity(fd) != identity:
            raise FileChanged()
        return Snapshot(raw, identity)


def _match(folder, name, limit, expected):
    if _read(folder, name, limit) != expected:
        raise FileChanged()


def _publish(folder, name, limit, expected, raw):
    if type(raw) is not bytes or not 0 < len(raw) <= limit:
        raise FileUnavailable()
    _match(folder, name, limit, expected)
    fd, temporary = storage.create_temp(folder, '.repoint-')
    created = None
    try:
        with os.fdopen(fd, 'wb') as stream:
            created = storage.file_identity(fd)[:2]
            stream.write(raw)
            stream.flush()
            storage.sync_file(fd)
        staged = _read(folder, temporary, limit)
        if staged is None or staged.raw != raw or staged.identity[:2] != created:
            raise FileChanged()
        _match(folder, name, limit, expected)
        publish = storage.publish_no_replace if expected is None else storage.replace_child
        publish(folder, temporary, folder, name)
        folder.sync()
    finally:
        if created is not None:
            cleanup = folder.remove(temporary, lambda candidate: storage.file_identity(candidate)[:2] == created)
            if cleanup not in ('removed', 'absent'):
                raise FileUnavailable()


def _private_temp(fd):
    try:
        storage.check_private_fd(fd, single_link=True)
        return storage.WIN or stat.S_IMODE(os.fstat(fd).st_mode) == 0o600
    except OSError:
        return False


def _sweep(folder):
    removed = False
    with folder.iter_names() as names:
        temporaries = [name for name in names if _TEMP_NAME.fullmatch(name)]
    for name in temporaries:
        result = folder.remove(name, _private_temp)
        if result == 'busy':
            raise FileUnavailable()
        removed |= result == 'removed'
    if removed:
        folder.sync()


class RepointFiles:
    def __init__(self, home, state, *, _state_folder=None):
        self.home = _absolute(home)
        self.state = self._under_home(state)
        self._state_folder = _state_folder

    def _under_home(self, value):
        path = _absolute(value)
        try:
            relative = path.relative_to(self.home)
        except ValueError:
            raise FileUnavailable() from None
        if not relative.parts:
            raise FileUnavailable()
        return path

    @contextmanager
    def _credential_folder(self, path, writable=False, listing=False):
        path = self._under_home(path)
        try:
            valid = path.suffix == '.json' and str(UUID(path.stem)) == path.stem
        except ValueError:
            valid = False
        if path.parent.name != 'bridge-credentials' or not valid:
            raise FileUnavailable()
        with _file_errors(), storage.open_folder(str(path.parent.parent), private=True) as state, \
                state.folder(path.parent.name, private=True, writable=writable, listing=listing) as folder:
            yield folder, path.name

    def credential(self, path):
        with self._credential_folder(path) as (folder, name):
            snapshot = _read(folder, name, CREDENTIAL_LIMIT)
            if snapshot is None:
                raise FileUnavailable()
            return snapshot

    def replace_credential(self, path, expected, raw):
        if not isinstance(expected, Snapshot):
            raise FileUnavailable()
        with self._credential_folder(path, writable=True) as (folder, name):
            _publish(folder, name, CREDENTIAL_LIMIT, expected, raw)

    def sync_credential(self, path, expected):
        if not isinstance(expected, Snapshot):
            raise FileUnavailable()
        with self._credential_folder(path, writable=True) as (folder, name):
            _match(folder, name, CREDENTIAL_LIMIT, expected)
            folder.sync()

    def journal(self):
        with _file_errors():
            if self._state_folder is not None:
                return _read(self._state_folder, JOURNAL, JOURNAL_LIMIT)
            with storage.open_folder(str(self.state), private=True) as folder:
                return _read(folder, JOURNAL, JOURNAL_LIMIT)

    def save_journal(self, expected, raw):
        if self._state_folder is None:
            raise FileUnavailable()
        with _file_errors():
            _publish(self._state_folder, JOURNAL, JOURNAL_LIMIT, expected, raw)

    @contextmanager
    def locked(self, paths=()):
        if self._state_folder is not None:
            raise FileUnavailable()
        with _file_errors(), storage.open_folder(str(self.state), private=True, writable=True, listing=True) as folder:
            fd = folder.open_or_create(LOCK)
            try:
                if not storage.try_lock(fd):
                    raise LockBusy()
                held = type(self)(self.home, self.state, _state_folder=folder)
                try:
                    _sweep(folder)
                except OSError:
                    raise SweepUnavailable() from None
                visited = set()
                for path in paths:
                    try:
                        # Validate each supplied path even when an adjacent credential was already visited.
                        with held._credential_folder(path, writable=True, listing=True) as (credentials, _):
                            if path.parent not in visited:
                                _sweep(credentials)
                                visited.add(path.parent)
                    except OSError:
                        raise SweepUnavailable(path) from None
                yield held
            finally:
                storage.close_lock(fd)
