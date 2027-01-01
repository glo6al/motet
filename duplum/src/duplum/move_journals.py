"""Check the move's journals before SQLite opens and after it closes."""
import os
import stat
import struct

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


def active_companions(folder, database):
    """Read companion names without asking SQLite to open either database."""
    names = set(companion_names(folder, database))
    refuse_super_names(database, names)
    journal = database + '-journal'
    if journal in names:
        fd = storage._private_companion(folder, journal)
        try:
            if os.read(fd, 1) in (b'', b'\0'):
                names.remove(journal)
            else:
                _refuse_master(fd)
        finally:
            os.close(fd)
    return names


def _refuse_master(fd):
    try:
        master = storage._journal_master(fd)
    except storage.StorageError as error:
        raise storage.StorageError('superjournal', storage.SUPERJOURNAL_REFUSAL) from error
    if master is not None:
        raise storage.StorageError('superjournal', storage.SUPERJOURNAL_REFUSAL)


def _saved_page_says_wal(fd, page_size, nonce):
    record = os.read(fd, page_size + 4)
    if (len(record) != page_size + 4 or record[:16] != b'SQLite format 3\x00'
            or 2 not in record[18:20]):
        return False
    checksum = (nonce + sum(record[index] for index in range(page_size - 200, 0, -200))) & 0xffffffff
    return checksum == int.from_bytes(record[page_size:], 'big')


def _hot_journal_restores_wal(fd):
    """Scan complete rollback records for a valid WAL-mode database header."""
    size = os.fstat(fd).st_size
    offset = 0
    original_pages = 0
    while offset + 28 <= size:
        os.lseek(fd, offset, os.SEEK_SET)
        header = os.read(fd, 28)
        if len(header) != 28 or header[:8] != storage._JOURNAL_MAGIC:
            return False
        count, nonce, header_pages, sector_size, page_size = struct.unpack('>5I', header[8:])
        if offset == 0:
            original_pages = header_pages
        if (not 32 <= sector_size <= 65536 or sector_size & (sector_size - 1)
                or not 512 <= page_size <= 65536 or page_size & (page_size - 1)):
            return False
        offset += sector_size
        record_size = page_size + 8  # Page number, page image, checksum.
        available = max(0, size - offset) // record_size
        records = available if count == 0xffffffff else min(count, available)
        for record in range(records):
            os.lseek(fd, offset + record * record_size, os.SEEK_SET)
            page = int.from_bytes(os.read(fd, 4), 'big')
            if page == 0:
                return False
            if page == 1 and original_pages and _saved_page_says_wal(fd, page_size, nonce):
                return True
        offset += records * record_size
        offset += (-offset) % sector_size
    return False


class WalRestoringJournal(storage.StorageError):
    def __init__(self, *, on_host):
        super().__init__('layout_unplaced', 'Duplum move records are not in a supported layout.')
        self.on_host = on_host


def check_before_open(databases, host, *, empty_host):
    """Qualify every companion before any SQLite connection can use it."""
    wal_folders = set()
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
                _refuse_master(fd)
                if _hot_journal_restores_wal(fd):
                    wal_folders.add(folder)
        finally:
            os.close(fd)
    if wal_folders:
        raise WalRestoringJournal(on_host=host in wal_folders)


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
