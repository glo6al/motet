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


def check_before_open(databases, host, paired, *, host_is_split, empty_host=False):
    for folder, database in databases:
        names = tuple(companion_names(folder, database))
        journal = database + '-journal'
        if empty_host and folder is host and journal in names:
            _check_empty_host_journal(folder, journal)
        hot = storage._companions(folder, database, allow_journals=True, state_folder=host, names=names)
        for name in hot:
            fd = storage._private_companion(folder, name)
            try:
                master = storage._journal_master(fd)
            finally:
                os.close(fd)
            if master is not None:
                if not paired:
                    raise storage.StorageError('recovery', storage.SUPERJOURNAL_REFUSAL)
                _check_superjournal(host, master, databases, host_is_split)


def _check_superjournal(host, master, databases, host_is_split):
    # SQLite reads the names stored in a super-journal as paths. The move
    # creates it with precisely these two names.
    allowed = {os.fsencode(os.path.join(folder.path, name + '-journal')) for folder, name in databases}
    limit = sum(len(path) + 1 for path in allowed)
    try:
        fd = storage._private_companion(host, os.path.basename(master))
    except storage.StorageError:
        if os.path.lexists(master):
            raise
        if not host_is_split():
            raise storage.StorageError('recovery', storage.SUPERJOURNAL_REFUSAL) from None
        return  # The split header also records the commit.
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
        names = tuple(companion_names(folder, database))
        storage._companions(folder, database, allow_journals=False, names=names)
        for name in names:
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
        if any((folder, entry) not in checked for entry in companion_names(folder, database)):
            raise storage.StorageError('changed', 'Duplum journals changed during recovery.')
    changed = []
    try:
        for folder, name, identity in journals + supers:
            journal = name.endswith('-journal')
            if not journal and any(base + '-journal' in companion_names(parent, base) for parent, base in databases):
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


def refuse_super_names(database, names):
    if any(name.startswith(database + '-mj') for name in names):
        raise storage.StorageError('superjournal', storage.SUPERJOURNAL_REFUSAL)


def check_one_file_before_open(databases, host, *, empty_host):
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


def one_file_leftovers(databases):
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
    return journals, []
