"""Check the move's journals before SQLite opens and after it closes."""
import os
import stat

from duplum import private_storage as private, storage


def check_before_open(databases, host, paired):
    for folder, database in databases:
        hot = storage._companions(folder, database, allow_journals=True, state_folder=host)
        for name in hot:
            fd = storage._private_companion(folder, name)
            try:
                master = storage._journal_master(fd)
            finally:
                os.close(fd)
            if master is not None:
                if not paired:
                    raise storage.StorageError('recovery', storage.SUPERJOURNAL_REFUSAL)
                _check_superjournal(host, master, databases)


def _check_superjournal(host, master, databases):
    # SQLite reads the names stored in a super-journal as paths. The move
    # creates it with precisely these two names.
    allowed = {os.fsencode(os.path.join(folder.path, name + '-journal')) for folder, name in databases}
    limit = sum(len(path) + 1 for path in allowed)
    try:
        fd = storage._private_companion(host, os.path.basename(master))
    except storage.StorageError:
        if os.path.lexists(master):
            raise
        return  # A missing super-journal at the original path is the commit point.
    try:
        fields = os.read(fd, limit + 1).split(b'\0')
    finally:
        os.close(fd)
    if len(fields) != len(allowed) + 1 or fields[-1] or set(fields[:-1]) != allowed:
        raise storage.StorageError('recovery', storage.SUPERJOURNAL_REFUSAL)


def checked_leftovers(databases):
    """Capture only inert companions under the lifetime locks."""
    journals, supers = [], []
    for folder, database in databases:
        storage._companions(folder, database, allow_journals=False)
        for name in folder.names():
            if not name.startswith(database + '-'):
                continue
            fd = storage._private_companion(folder, name)
            try:
                identity = private.file_identity(fd)
                if name == database + '-journal':
                    if os.read(fd, 1) not in (b'', b'\0'):
                        raise storage.StorageError('recovery', 'Duplum storage still has a live journal.')
                    journals.append((folder, name, identity))
                else:
                    supers.append((folder, name, identity))
            finally:
                os.close(fd)

    return journals, supers


def remove_after_recovery(databases, leftovers):
    """Only after the attached connection has closed under both lifetime locks."""
    journals, supers = leftovers
    checked = {(folder, name) for folder, name, _ in journals + supers}
    for folder, database in databases:
        if any(entry.startswith(database + '-') and (folder, entry) not in checked for entry in folder.names()):
            raise storage.StorageError('changed', 'Duplum journals changed during recovery.')
    changed = []
    try:
        for folder, name, identity in journals + supers:
            journal = name.endswith('-journal')
            if not journal and any(base + '-journal' in parent.names() for parent, base in databases):
                raise storage.StorageError('recovery', 'Duplum storage still has a live journal.')
            result = folder.remove(name, lambda fd: _matches(fd, identity, journal))
            if result not in ('removed', 'absent'):
                raise storage.StorageError('changed', 'Duplum journals changed during recovery.')
            if result == 'removed' and folder not in changed:
                changed.append(folder)
    finally:
        for folder in changed:
            folder.sync()


def _matches(fd, identity, journal):
    if private.file_identity(fd) != identity:
        return False
    info = os.fstat(fd)
    if info.st_nlink != 1:
        return False
    if private.WIN:
        private._win_companion_check(private._win_handle_of(fd))
    elif info.st_uid != os.geteuid() or stat.S_IMODE(info.st_mode) != 0o600:
        return False
    return not journal or os.read(fd, 1) in (b'', b'\0')
