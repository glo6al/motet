"""Check the move's journals before SQLite opens and after it closes."""
import os
import stat

from duplum import private_storage as private, storage


def companion_names(folder, database, *, names=None):
    """Refuse names SQLite could open by case alias rather than their listed spelling."""
    prefix = database + '-'
    folded_prefix = prefix.casefold()
    for name in folder.names() if names is None else names:
        if name.startswith(prefix):
            yield name
            continue
        folded = name.casefold()
        if not folded.startswith(folded_prefix):
            continue
        canonical = prefix + folded[len(folded_prefix):]
        try:
            alias = os.path.samestat(folder.child_stat(name), folder.child_stat(canonical))
        except FileNotFoundError:
            continue
        if alias:
            raise storage.StorageError('companions', 'Duplum found a misnamed SQLite companion: ' + repr(name))


def _check_empty_host_journal(folder, name):
    fd = storage._private_companion(folder, name)
    try:
        # The first journal header records the original database page count.
        original_pages = int.from_bytes(os.read(fd, 20)[16:20], 'big')
    except OSError as error:
        raise storage.StorageError('recovery', 'Duplum could not recover the move records safely.') from error
    finally:
        os.close(fd)
    if original_pages:
        raise storage.StorageError('recovery', 'Duplum could not recover the move records safely.')


def remove_after_recovery(databases, leftovers):
    """Remove only the checked inert journals after all SQLite connections close."""
    checked = {(folder, name) for folder, name, _ in leftovers}
    for folder, database in databases:
        if any((folder, entry) not in checked for entry in companion_names(folder, database)):
            raise storage.StorageError('changed', 'Duplum journals changed during recovery.')
    changed = []
    try:
        for folder, name, identity in leftovers:
            result = folder.remove(name, lambda fd: _matches(fd, identity))
            if result not in ('removed', 'absent'):
                raise storage.StorageError('changed', 'Duplum journals changed during recovery.')
            if result == 'removed' and folder not in changed:
                changed.append(folder)
    finally:
        for folder in changed:
            folder.sync()


def _matches(fd, identity):
    if private.file_identity(fd) != identity:
        return False
    info = os.fstat(fd)
    if info.st_nlink != 1:
        return False
    if private.WIN:
        private._win_companion_check(private._win_handle_of(fd))
    elif info.st_uid != os.geteuid() or stat.S_IMODE(info.st_mode) != 0o600:
        return False
    return os.read(fd, 1) in (b'', b'\0')


def refuse_super_names(database, names):
    if any(name.startswith(database + '-mj') for name in names):
        raise storage.StorageError('superjournal', storage.SUPERJOURNAL_REFUSAL)


def check_before_open(databases, host, *, empty_host):
    """Qualify every companion before any SQLite connection can use it."""
    for folder, database in databases:
        names = tuple(companion_names(folder, database))
        refuse_super_names(database, names)
        journal = database + '-journal'
        if not names:
            continue
        if names != (journal,):
            raise storage.StorageError('companions', 'Duplum SQLite companion files are unavailable.')
        if folder is host and empty_host:
            _check_empty_host_journal(folder, journal)
        fd = storage._private_companion(folder, journal)
        try:
            if os.read(fd, 1) not in (b'', b'\0'):
                try:
                    master = storage._journal_master(fd)
                except storage.StorageError as error:
                    raise storage.StorageError('superjournal', storage.SUPERJOURNAL_REFUSAL) from error
                if master is not None:
                    raise storage.StorageError('superjournal', storage.SUPERJOURNAL_REFUSAL)
        finally:
            os.close(fd)


def checked_leftovers(databases):
    """Capture only inert rollback journals, after the SQLite sessions close."""
    journals = []
    for folder, database in databases:
        journal = database + '-journal'
        for name in companion_names(folder, database):
            if name != journal:
                raise storage.StorageError('superjournal', storage.SUPERJOURNAL_REFUSAL)
            fd = storage._private_companion(folder, name)
            try:
                if os.read(fd, 1) not in (b'', b'\0'):
                    raise storage.StorageError('recovery', 'Duplum storage still has a live journal.')
                journals.append((folder, name, private.file_identity(fd)))
            finally:
                os.close(fd)
    return journals
