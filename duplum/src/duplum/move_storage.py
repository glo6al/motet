"""Dormant file lifecycle for the offline records move."""
from contextlib import ExitStack, closing, contextmanager
from dataclasses import dataclass
import hashlib
import os
import re
import secrets
import sqlite3
import stat
from threading import Lock

from duplum import move_journals, move_stop, private_storage as private, storage
from duplum.attachment_marker import bind_bridge_marker


_TEMPORARY = {storage.PREPARING_DATABASE, storage.PREPARING_ORIGIN, storage.PREPARING_JOURNAL}
_FINAL = {storage.DATABASE, storage.ORIGIN_FILE}
_STAGED_PAIR = {storage.PREPARING_DATABASE, storage.PREPARING_ORIGIN}
_SERVICE_FOLDERS = {'runtime', 'service'}
_SERVICE_FILES = {'owner-credential.json', 'credential-repoint.json', 'credential-repoint.lock'}
_SERVICE_TEMP = re.compile(r'(?:\.owner-credential-|\.repoint-)[0-9a-f]{24}\Z')
_EMPTY_TABLES = (storage.BORN_TABLE_SQL.keys() | {'sqlite_sequence'}) - {storage.META_TABLE}
_LAYOUT_REFUSAL = 'Duplum move records do not match the expected layout.'
_ACTIVE_HOSTS = set()
_ACTIVE_HOSTS_LOCK = Lock()


class MoveOperations:
    """Fixed statements for a recovered or prepared move connection."""

    def __init__(self, db):
        self.db = db

    def partner_user_version(self):
        return self.db.execute('PRAGMA main.user_version')

    def partner_integrity(self):
        return self.db.execute('PRAGMA main.integrity_check')

    def prepared_entry(self, table):
        if table not in _EMPTY_TABLES:
            raise ValueError('Unsupported prepared table.')
        return self.db.execute('SELECT 1 FROM main.' + table + ' LIMIT 1')

    def main_schema(self):
        return self.db.execute('SELECT type,name,tbl_name,sql FROM main.sqlite_master ORDER BY type,name')

    def encoding(self):
        return self.db.execute('PRAGMA main.encoding')

    def touch_schema(self):
        return self.db.execute('SELECT count(*) FROM main.sqlite_master')

    def secure_delete(self):
        return self.db.execute('PRAGMA main.secure_delete')

    def transaction_active(self):
        return self.db.in_transaction

    def begin_move(self, *, readonly=False):
        return self.db.execute('BEGIN' if readonly else 'BEGIN IMMEDIATE')

    def abort_move(self):
        return self.db.rollback()


@dataclass(frozen=True)
class VerifiedBackup:
    """H's size and digest from the caller's already verified pre-move backup."""
    size: int
    sha256: str


@dataclass(frozen=True)
class MoveRecovery:
    action: str
    origin: int = None


class PartnerLocked(storage.StorageError):
    def __init__(self, split_host):
        super().__init__('locked', 'Duplum storage is already in use.')
        self.split_host = split_host
        self.host_split = split_host


def _sqlite_busy(error):
    if not isinstance(error, sqlite3.OperationalError):
        return False
    code = getattr(error, 'sqlite_errorcode', None)
    return (code & 0xff) == 5 if code is not None else str(error) == 'database is locked'


class _MoveScope:
    def __init__(self, stack, host, host_lock_fd, host_database_fd):
        self._stack = stack
        self.host = host
        self.host_lock_fd = host_lock_fd
        self.host_database_fd = host_database_fd
        self.host_split = None
        self.switch_committed = False
        self.partner = self.partner_lock_fd = None
        self.partner_created = False
        self.partner_database_fd = self._partner_name = self._partner_pins = None
        self._open_files = set()
        self._phase = None
        self._paths = [
            (host.path, host.identity()[:2]),
            (os.path.join(host.path, storage.HOST_LOCK), private.file_identity(host_lock_fd)[:2]),
            (os.path.join(host.path, storage.HOST_DATABASE), private.file_identity(host_database_fd)[:2]),
        ]

    def _hold_partner(self, create=False, *, split_host=False):
        try:
            self._acquire_partner(create, split_host)
        except storage.StorageError:
            raise
        except OSError as error:
            raise storage.StorageError('layout_unplaced', _LAYOUT_REFUSAL) from error

    def _acquire_partner(self, create, split_host):
        if self.partner is not None:
            return
        try:
            folder = self.host.folder('duplum', private=True, listing=True, writable=True)
        except FileNotFoundError:
            if not create:
                return
            self.host.mkdir('duplum')
            folder = self.host.folder('duplum', private=True, listing=True, writable=True)
            self.partner_created = True
        self._stack.enter_context(folder)
        if create:
            _check_move_devices(self, folder)
            if self.partner_created:
                _qualify_flush_folder(folder)
        names = set(folder.names())
        if storage.LOCK_FILE not in names and not (split_host and storage.DATABASE not in names):
            if not _partner_inventory(folder):
                names.clear()
        if not names:
            if not create:
                folder.close()
                return
            fd = folder.open_or_create(storage.LOCK_FILE)
            try:
                if not private.try_lock(fd, record_ownership=True):
                    raise PartnerLocked(split_host)
            except BaseException:
                private.close_lock(fd)
                raise
        else:
            try:
                fd = storage._lock(folder, folder.path, storage.LOCK_FILE, record_ownership=True,
                                   busy_error=PartnerLocked(split_host))
            except FileNotFoundError as error:
                if split_host and storage.DATABASE not in names:
                    raise storage.StorageError('partner_missing', _LAYOUT_REFUSAL) from error
                raise storage.StorageError('layout_unplaced', _LAYOUT_REFUSAL) from error
        self._stack.callback(private.close_lock, fd)
        if not split_host or storage.DATABASE in names:
            _partner_inventory(folder)
        if create:
            folder.sync()
        self._paths.extend(((folder.path, folder.identity()[:2]),
                            (os.path.join(folder.path, storage.LOCK_FILE), private.file_identity(fd)[:2])))
        self.partner, self.partner_lock_fd = folder, fd

    def _pin_partner(self, name):
        if name not in (storage.DATABASE, storage.PREPARING_DATABASE) or self.partner is None:
            raise storage.StorageError('partner_prepared', _LAYOUT_REFUSAL)
        if self.partner_database_fd is None:
            if self._partner_pins is None:
                self._partner_pins = self._stack.enter_context(ExitStack())
            try:
                self.partner_database_fd = self.partner.open_existing_rw(name)
            except OSError as error:
                raise storage.StorageError('layout_unplaced', _LAYOUT_REFUSAL) from error
            self._partner_pins.callback(os.close, self.partner_database_fd)
            self._partner_name = name
        if self._partner_name != name:
            raise storage.StorageError('changed', _LAYOUT_REFUSAL)
        self.check_partner()

    def check_partner(self):
        if self.partner_database_fd is None:
            raise storage.StorageError('partner_prepared', _LAYOUT_REFUSAL)
        path = os.path.join(self.partner.path, self._partner_name)
        try:
            _check_paths(((path, private.file_identity(self.partner_database_fd)[:2]),))
        except (OSError, storage.StorageError) as error:
            raise storage.StorageError('changed', _LAYOUT_REFUSAL) from error

    def _release_partner_pin(self):
        if self.partner_database_fd is not None:
            if self._open_files:
                raise storage.StorageError('move_scope', _LAYOUT_REFUSAL)
            self.check_partner()
            self._partner_pins.close()
            self.partner_database_fd = self._partner_name = None

    def check_paths(self):
        """Revalidate names without opening a SQLite data file."""
        if self._stack is None:
            raise storage.StorageError('move_scope', 'Duplum move locks are unavailable.')
        try:
            _check_paths(self._paths)
        except FileNotFoundError:
            for name in (storage.HOST_DATABASE, storage.HOST_LOCK):
                try:
                    private.path_identity(os.path.join(self.host.path, name))
                except FileNotFoundError as error:
                    raise storage.StorageError('host_missing', 'The host records file is missing.') from error
            raise

    @contextmanager
    def _use(self, phase):
        if self._phase is not None:
            raise storage.StorageError('move_scope', 'Duplum move records are already in use.')
        self.check_paths()
        self._phase = phase
        try:
            yield
        finally:
            self._phase = None

    @contextmanager
    def backup_holds(self):
        """Lend the checked H and D holds while the backup owns A."""
        with self._use('backup'):
            yield self
            self.check_paths()


def _check_paths(pins):
    for path, _ in pins:
        storage._canonical(path)
    storage._require_paths(pins)


@contextmanager
def _one_host_scope(host):
    identity = host.identity()[:2]
    with _ACTIVE_HOSTS_LOCK:
        if identity in _ACTIVE_HOSTS:
            raise storage.StorageError('move_scope', 'Duplum move records are already in use.')
        _ACTIVE_HOSTS.add(identity)
    try:
        yield
    finally:
        with _ACTIVE_HOSTS_LOCK:
            _ACTIVE_HOSTS.remove(identity)


def _refuse_partner_superjournals(host):
    # This only places a named refusal before the raw H marker. Recovery
    # still checks every companion again under the partner's lifetime lock.
    try:
        with host.folder('duplum', private=True, listing=True) as partner:
            for database in (storage.DATABASE, storage.PREPARING_DATABASE):
                move_journals.active_companions(partner, database)
    except storage.StorageError as error:
        if error.kind == 'superjournal':
            raise
    except OSError:
        pass  # The checked partner open handles access errors in its usual order.


def _fresh_entries(names):
    records = _TEMPORARY | _FINAL | {'duplum', storage.HOST_DATABASE, storage.LOCK_FILE}
    sidecars = ('duplum-', '.duplum-move.json-', '.duplum-flush-probe-',
                'restore.', 'restore-', '.restore-journal-', 'put-back-', storage.HOST_DATABASE + '-')
    return not any(name in records or name.startswith(sidecars) for name in map(str.casefold, names))


def fresh_state(state_dir):
    """Check a private state folder for first startup using names alone."""
    try:
        directory = storage._canonical(state_dir)
        with private.open_folder(directory, private=True, listing=True) as host:
            return _fresh_entries(host.names())
    except OSError:
        return False


@contextmanager
def hold_move_locks(host_state_dir, *, host_lock_fd=None, reader=storage.CURRENT_READER):
    """Take H then D, or borrow the caller's verified lifetime H lock."""
    directory = storage._canonical(host_state_dir)
    with ExitStack() as stack:
        host = stack.enter_context(private.open_folder(directory, private=True, listing=True,
                                                       writable=True, alone=True))
        # Closing even a second descriptor can drop this process's SQLite locks on H.
        stack.enter_context(_one_host_scope(host))
        try:
            host_database_fd = host.open_existing_rw(storage.HOST_DATABASE)
        except FileNotFoundError as error:
            if _fresh_entries(host.names()):
                raise storage.StorageError('fresh', 'The host records have not been created.') from error
            raise storage.StorageError('host_missing', 'The host records file is missing.') from error
        stack.callback(os.close, host_database_fd)
        companions = move_journals.active_companions(host, storage.HOST_DATABASE)
        _refuse_partner_superjournals(host)
        fields = storage._host_header(host_database_fd)
        raw_split = _header_split(fields, host_database_fd)
        wal_leftovers = bool(companions) and companions <= {
            storage.HOST_DATABASE + '-wal', storage.HOST_DATABASE + '-shm',
        }
        host_split = None if companions and not wal_leftovers else raw_split
        try:
            marker = _raw_move_host(fields, reader)
            if wal_leftovers:
                raise storage.StorageError('journal_mode', 'Duplum storage requires delete journal mode.')
            if host_lock_fd is None:
                try:
                    host_lock_fd = storage._lock(host, directory, storage.HOST_LOCK, record_ownership=True)
                except FileNotFoundError as error:
                    raise storage.StorageError('host_missing', 'The host records lock file is missing.') from error
                stack.callback(private.close_lock, host_lock_fd)
            else:
                missing = storage.StorageError('host_missing', 'The host records lock file is missing.')
                storage._host_lock_proof(host, directory, host_lock_fd, missing_error=missing)
            scope = _MoveScope(stack, host, host_lock_fd, host_database_fd)
            scope.host_split = host_split
            scope._hold_partner(split_host=marker is not None)
        except (OSError, sqlite3.Error, ValueError) as error:
            error.host_split = host_split
            if isinstance(error, PartnerLocked):
                error.split_host = raw_split
            raise
        try:
            yield scope
        finally:
            scope._stack = None


def _require_scope(scope):
    if type(scope) is not _MoveScope:
        raise storage.StorageError('move_scope', 'Duplum move locks are unavailable.')
    return scope


class InvalidVerifiedBackup(storage.StorageError):
    """The supplied backup participant violated the move's contract."""

    def __init__(self):
        super().__init__('backup', 'Duplum move needs a verified backup.')


def _require_verified_backup(backup):
    if (type(backup) is not VerifiedBackup or type(backup.size) is not int or backup.size < 0
            or not isinstance(backup.sha256, str) or not re.fullmatch('[0-9a-f]{64}', backup.sha256)):
        raise InvalidVerifiedBackup()


def _verify_backup(scope, backup):
    _require_verified_backup(backup)
    scope.check_paths()
    fd = scope.host_database_fd
    before = private.file_identity(fd)
    os.lseek(fd, 0, os.SEEK_SET)
    digest = hashlib.sha256()
    for chunk in iter(lambda: os.read(fd, 1024 * 1024), b''):
        digest.update(chunk)
    scope.check_paths()
    if before != private.file_identity(fd) or before[2] != backup.size or digest.hexdigest() != backup.sha256:
        raise storage.StorageError('backup', 'Duplum move records differ from the verified backup.')


class PartnerJournalMode(storage.StorageError):
    """A bad journal header on D, distinct from the host's mode refusal."""


def _check_partner_header(fd, read_origin, *, split=False):
    position = os.lseek(fd, 0, os.SEEK_CUR)
    try:
        origin = read_origin()
        os.lseek(fd, 0, os.SEEK_SET)
        header = os.read(fd, 100)
        if len(header) != 100 or header[:16] != b'SQLite format 3\0':
            raise storage.StorageError('layout_unplaced', _LAYOUT_REFUSAL)
        if header[18:20] != b'\x01\x01':
            raise PartnerJournalMode('journal_mode', 'Duplum storage requires delete journal mode.')
        os.lseek(fd, 0, os.SEEK_SET)
        storage._header_origin(fd, origin)
    except storage.StorageError as error:
        if error.kind == 'origin' and not split:
            raise storage.StorageError('layout_unplaced', _LAYOUT_REFUSAL) from error
        raise
    finally:
        os.lseek(fd, position, os.SEEK_SET)


@contextmanager
def _one_file_connection(scope, folder, name, fd, check, *, readonly, origin_name=None):
    identity = private.file_identity(fd)[:2]
    if identity in scope._open_files:
        raise storage.StorageError('move_scope', 'Duplum move records are already in use.')
    scope._open_files.add(identity)
    try:
        check()
        if origin_name is not None:
            _check_partner_header(fd, lambda: _origin(scope, origin_name),
                                  split=_raw_move_host(storage._host_header(scope.host_database_fd), storage.CURRENT_READER) is not None)
        with storage._private_creation_mask(), closing(storage._connect(
                os.path.join(folder.path, name), readonly=readonly, isolation_level=None)) as db:
            check()
            storage._delete_mode(db)
            operations = MoveOperations(db)
            if operations.encoding().fetchone() != ('UTF-8',):
                raise storage.StorageError('storage_unsupported', _LAYOUT_REFUSAL)
            try:
                if readonly:
                    operations.begin_move(readonly=True)
                    operations.touch_schema().fetchone()
                else:
                    storage._full_sync(db)
                    storage._fullfsync(db)
                    storage.StorageOperations(db).secure_delete_on()
                    if operations.secure_delete().fetchone() != (1,):
                        raise storage.StorageError('secure_delete', _LAYOUT_REFUSAL)
                yield db
            finally:
                if operations.transaction_active():
                    operations.abort_move()
    finally:
        scope._open_files.remove(identity)


def _host_connection(scope, *, readonly):
    return _one_file_connection(scope, scope.host, storage.HOST_DATABASE, scope.host_database_fd,
                                scope.check_paths, readonly=readonly)


def _partner_connection(scope, name, *, readonly, origin_name=None):
    if scope._partner_name != name:
        raise storage.StorageError('partner_prepared', _LAYOUT_REFUSAL)

    def check():
        scope.check_paths()
        scope.check_partner()

    if origin_name is None:
        origin_name = storage.ORIGIN_FILE if name == storage.DATABASE else storage.PREPARING_ORIGIN
    return _one_file_connection(scope, scope.partner, name, scope.partner_database_fd, check,
                                readonly=readonly, origin_name=origin_name)


_FLUSH_PROBE = re.compile(r'\.duplum-flush-probe-[0-9a-f]{24}\Z')
_STORAGE_UNSUPPORTED = 'Move storage could not be qualified.'


def _flush_probe_identity(fd):
    private.check_private_fd(fd, single_link=True)
    identity = private.file_identity(fd)
    if identity[2] != 0:
        raise storage.StorageError('storage_unsupported', _STORAGE_UNSUPPORTED)
    return identity[:2]


def _remove_flush_probe(folder, name, identity):
    outcome = folder.remove(name, lambda fd: _flush_probe_identity(fd) == identity)
    if outcome not in ('removed', 'absent'):
        raise storage.StorageError('storage_unsupported', _STORAGE_UNSUPPORTED)


def _qualify_flush_folder(folder):
    try:
        for name in folder.names():
            if _FLUSH_PROBE.fullmatch(name):
                fd = folder.open(name, private=True, single_link=True)
                try:
                    identity = _flush_probe_identity(fd)
                finally:
                    os.close(fd)
                _remove_flush_probe(folder, name, identity)
        name = '.duplum-flush-probe-' + secrets.token_hex(12)
        fd = folder.create(name)
        identity = None
        try:
            identity = private.file_identity(fd)[:2]
            private.full_flush(fd)
            private.folder_barrier(folder, fd)
        finally:
            # The Windows creation handle does not share deletion.
            os.close(fd)
            if identity is not None:
                _remove_flush_probe(folder, name, identity)
    except OSError as error:
        raise storage.StorageError('storage_unsupported', _STORAGE_UNSUPPORTED) from error


def _check_move_devices(scope, *folders):
    try:
        device = private.file_identity(scope.host_database_fd)[0]
        if any(folder.identity()[0] != device for folder in (scope.host, *folders)):
            raise storage.StorageError('storage_unsupported', _STORAGE_UNSUPPORTED)
    except OSError as error:
        raise storage.StorageError('storage_unsupported', _STORAGE_UNSUPPORTED) from error


def qualify_move_storage(scope, backups_folder):
    """Check the raw H header and flush semantics before move preparation."""
    with _require_scope(scope)._use('qualification'), ExitStack() as holds:
        partner = scope.partner
        if partner is None:
            try:
                partner = holds.enter_context(scope.host.folder('duplum', private=True, listing=True, writable=True))
            except FileNotFoundError:
                pass
            except OSError as error:
                raise storage.StorageError('storage_unsupported', _STORAGE_UNSUPPORTED) from error
        folders = (scope.host, backups_folder) if partner is None else (scope.host, partner, backups_folder)
        try:
            _check_move_devices(scope, *folders[1:])
            fd = scope.host_database_fd
            os.lseek(fd, 0, os.SEEK_SET)
            header = os.read(fd, 100)
            if (len(header) != 100 or header[:16] != b'SQLite format 3\0'
                    or header[18:20] != b'\x01\x01' or header[56:60] != b'\0\0\0\x01'):
                raise storage.StorageError('storage_unsupported', _STORAGE_UNSUPPORTED)
            for folder in folders:
                _qualify_flush_folder(folder)
        except OSError as error:
            raise storage.StorageError('storage_unsupported', _STORAGE_UNSUPPORTED) from error


def _check_delete_header(fd):
    if os.fstat(fd).st_size == 0:
        return True  # First start may initialize it after journal qualification.
    if storage._host_header(fd) is None:
        raise storage.StorageError('host_header', _LAYOUT_REFUSAL)
    os.lseek(fd, 18, os.SEEK_SET)
    if os.read(fd, 2) != b'\x01\x01':
        raise storage.StorageError('journal_mode', _LAYOUT_REFUSAL)
    return False


def _move_names(folder):
    """List move files and unknown entries, leaving checked service artifacts in place."""
    names = set()
    for name in folder.names():
        if private.ordinary_clutter_name(name) and stat.S_ISREG(folder.child_stat(name).st_mode):
            continue
        try:
            if _FLUSH_PROBE.fullmatch(name):
                fd = folder.open(name, private=True, single_link=True)
                try:
                    _flush_probe_identity(fd)
                finally:
                    os.close(fd)
                continue
            if name in _SERVICE_FOLDERS:
                with folder.folder(name, private=True):
                    continue
            if name in _SERVICE_FILES or _SERVICE_TEMP.fullmatch(name):
                os.close(folder.open(name, private=True, single_link=True))
                continue
        except OSError as error:
            raise _unexpected_partner_entry(name) from error
        names.add(name)
    return names


def _unexpected_partner_entry(name):
    return storage.StorageError('preparation_entries', 'Unexpected file in Duplum move records: ' + repr(name))


def _partner_inventory(folder):
    names = _move_names(folder)
    for database in (storage.DATABASE, storage.PREPARING_DATABASE):
        move_journals.refuse_super_names(database, names)
    companions = set(move_journals.companion_names(folder, storage.DATABASE, names=names))
    unknown = names - (_TEMPORARY | _FINAL | companions | {storage.LOCK_FILE})
    if companions and storage.DATABASE not in names:
        unknown |= companions
    if unknown:
        raise _unexpected_partner_entry(min(unknown))
    return names - companions


def _partner_names(scope):
    return set() if scope.partner is None else _partner_inventory(scope.partner) - {storage.LOCK_FILE}


def _origin(scope, name=storage.ORIGIN_FILE):
    try:
        return storage._origin(scope.partner, storage.PRODUCTION_LAYOUT._replace(origin_file=name),
                               chain_access_error=True)
    except OSError as error:
        raise storage.StorageError('layout_unplaced', _LAYOUT_REFUSAL) from error


def _header_split(fields, fd):
    if fields is None:
        return None if os.fstat(fd).st_size else False
    _, version = fields
    if version & 0xffff0000 != storage.HOST_MARKER_MAGIC:
        return False
    return True if version & 1 else None


def _raw_move_host(fields, reader):
    if fields is not None and fields[1] & 0xffff0000 == storage.HOST_MARKER_MAGIC and not fields[1] & 1:
        raise storage.StorageError('host_prepared', _LAYOUT_REFUSAL)
    return storage._decode_host(*fields, reader) if fields is not None else None


def _host_marker(db, reader):
    marker = storage.read_host_marker(db, reader)
    if marker is None:
        operations = storage.StorageOperations(db)
        if (operations.host_application_id().fetchone() != (0,)
                or operations.host_user_version().fetchone() != (0,)):
            raise storage.StorageError('host_header', _LAYOUT_REFUSAL)
    elif marker['state'] != 'split':
        raise storage.StorageError('host_prepared', _LAYOUT_REFUSAL)
    return marker


def _prepared_schema():
    with closing(sqlite3.connect(':memory:')) as reference:
        expected = storage.StorageOperations(reference)
        for name in storage.BORN_TABLE_SQL:
            expected.create_born_table(name)
        expected.install_binding_triggers()
        return MoveOperations(reference).main_schema().fetchall()


def _require_empty(db, marker, origin, schema):
    if marker != dict(id=1, version=storage.FORMAT_VERSION, min_reader=storage.CURRENT_READER,
                      state='prepared', origin=origin):
        raise storage.StorageError('partner_prepared', _LAYOUT_REFUSAL)
    operations = MoveOperations(db)
    try:
        empty = (operations.partner_integrity().fetchall() == [('ok',)]
                 and operations.main_schema().fetchall() == schema
                 and operations.partner_user_version().fetchone() == (0,)
                 and all(operations.prepared_entry(name).fetchone() is None for name in _EMPTY_TABLES))
    except (sqlite3.Error, ValueError, OverflowError) as error:
        if _sqlite_busy(error):
            raise
        raise storage.StorageError('partner_prepared', _LAYOUT_REFUSAL) from error
    if not empty:
        raise storage.StorageError('partner_prepared', _LAYOUT_REFUSAL)


def recover_move_records(host_state_dir, *, host_lock_fd=None, scope=None, reader=storage.CURRENT_READER):
    """Call before a raw header check or native fence. Ordinary recovery is separate."""
    held = None
    try:
        if scope is None:
            with hold_move_locks(host_state_dir, host_lock_fd=host_lock_fd, reader=reader) as held:
                return _recover_for_move(held, reader)
        held = _require_scope(scope)
        if storage._canonical(host_state_dir) != held.host.path or host_lock_fd is not None:
            raise storage.StorageError('move_scope', _LAYOUT_REFUSAL)
        return _recover_for_move(held, reader)
    except storage.StorageError as error:
        if error.kind == 'fresh' and scope is None and held is None:
            return MoveRecovery('fresh')
        if error.host_split is None and held is not None:
            error.host_split = held.host_split
        raise
    except OSError as error:
        if scope is not None:
            raise
        refusal = storage.StorageError('layout_unplaced', _LAYOUT_REFUSAL)
        if held is not None:
            refusal.host_split = held.host_split
        raise refusal from error


def _recover_for_move(scope, reader):
    with scope._use('recovery'):
        return _checked_recovery(scope, reader)


def _checked_recovery(scope, reader):
    try:
        return _recover_locked(scope, reader)
    except (sqlite3.Error, ValueError, OverflowError) as error:
        if _sqlite_busy(error):
            raise storage.StorageError('locked', 'Duplum storage is already in use.') from error
        raise storage.StorageError('recovery', 'Duplum could not recover the move records safely.') from error


def prepare_move(scope, backup, *, reader=storage.CURRENT_READER):
    """Prepare D on staging names only, under the same lifetime locks."""
    with _require_scope(scope)._use('preparation'):
        move_stop.reached('prepare_started')
        state = _checked_recovery(scope, reader)
        if state.action in ('already_moved', 'step3_pending'):
            raise storage.StorageError(state.action, _LAYOUT_REFUSAL)
        _verify_backup(scope, backup)
        if state.action in ('reuse', 'stale'):
            _unpublish_partner(scope, state.origin, reader)
        elif _partner_names(scope) & _FINAL:
            _restage_names(scope)
        scope._hold_partner(create=True)
        private.folder_barrier(scope.host, scope.host_database_fd)
        scope._release_partner_pin()
        with storage._private_creation_mask():
            prepared = storage._prepare_locked(scope.partner, names=_move_names(scope.partner))
        scope._pin_partner(storage.PREPARING_DATABASE)
        move_stop.reached('prepare_staged')
        return MoveRecovery('prepared', prepared['origin'])


def _check_unpublish(scope, origin, reader):
    if any(move_journals.companion_names(scope.host, storage.HOST_DATABASE)):
        raise storage.StorageError('layout_unplaced', _LAYOUT_REFUSAL)
    scope.check_partner()
    _check_partner_header(scope.partner_database_fd, lambda: _origin(scope))
    with _host_connection(scope, readonly=True) as db:
        if _host_marker(db, reader) is not None or any(
                name.casefold() == 'duplum_partner_digest'
                or (kind == 'table' and name in storage.TOMBSTONES and sql == storage.TOMBSTONES[name])
                for kind, name, _, sql in MoveOperations(db).main_schema()):
            raise storage.StorageError('layout_unplaced', _LAYOUT_REFUSAL)
    with _partner_connection(scope, storage.DATABASE, readonly=True) as db:
        if (_origin(scope) != origin or _partner_marker(db, origin, reader)['state'] != 'prepared'
                or MoveOperations(db).partner_integrity().fetchall() != [('ok',)]):
            raise storage.StorageError('layout_unplaced', _LAYOUT_REFUSAL)


def _unpublish_partner(scope, origin, reader):
    try:
        _check_unpublish(scope, origin, reader)
    except (OSError, sqlite3.Error, storage.StorageError) as error:
        if isinstance(error, storage.StorageError) and error.kind == 'locked':
            raise
        if _sqlite_busy(error):
            raise storage.StorageError('locked', 'Duplum storage is already in use.') from error
        raise storage.StorageError('layout_unplaced', _LAYOUT_REFUSAL) from error
    _restage_names(scope)


def _restage_names(scope):
    scope.check_paths()
    scope.check_partner()
    folder = scope.partner
    names = _partner_names(scope)
    if storage.DATABASE in names:
        private.publish_no_replace(folder, storage.DATABASE, folder, storage.PREPARING_DATABASE)
        scope._partner_name = storage.PREPARING_DATABASE
    if storage.ORIGIN_FILE in names:
        private.publish_no_replace(folder, storage.ORIGIN_FILE, folder, storage.PREPARING_ORIGIN)
    private.folder_barrier(folder, scope.partner_database_fd)


def _opener_layout(scope, names, database):
    if _partner_names(scope) != names:
        raise storage.StorageError('partner_prepared', _LAYOUT_REFUSAL)
    for folder, name in ((scope.host, storage.HOST_DATABASE), (scope.partner, database)):
        if any(move_journals.companion_names(folder, name)):
            raise storage.StorageError('recovery', _LAYOUT_REFUSAL)
    scope.check_partner()


def _partner_marker(db, origin, reader):
    try:
        marker = storage._read_meta(db, reader, propagate_sqlite_errors=True)
    except sqlite3.Error as error:
        if _sqlite_busy(error):
            raise
        raise storage.StorageError('marker', 'Duplum storage markers are unavailable.') from None
    if (marker['origin'] != origin
            or storage.StorageOperations(db).host_application_id().fetchone() != (origin,)):
        raise storage.StorageError('origin', _LAYOUT_REFUSAL)
    return marker


def _bind_marker(db):
    if not bind_bridge_marker(db):
        raise storage.StorageError('schema_marker_unavailable', 'Duplum attachment checks are unavailable.')


@contextmanager
def open_partner_builder(scope, backup, *, reader=storage.CURRENT_READER):
    """Hold a read snapshot of H while building only staged D."""
    with _require_scope(scope)._use('partner_builder'):
        _opener_layout(scope, _STAGED_PAIR, storage.PREPARING_DATABASE)
        _verify_backup(scope, backup)
        origin = _origin(scope, storage.PREPARING_ORIGIN)
        _check_partner_header(scope.partner_database_fd, lambda: origin)
        with _host_connection(scope, readonly=True) as h_read, \
                _partner_connection(scope, storage.PREPARING_DATABASE, readonly=False) as db_d:
            _bind_marker(db_d)
            MoveOperations(db_d).begin_move()
            _require_empty(db_d, _partner_marker(db_d, origin, reader), origin,
                           _prepared_schema())
            if _host_marker(h_read, reader) is not None:
                raise storage.StorageError('already_moved', _LAYOUT_REFUSAL)
            yield db_d, h_read


def publish_partner(scope):
    """Flush staged D and publish its origin before its database."""
    with _require_scope(scope)._use('publish_partner'):
        move_stop.reached('publish_started')
        _opener_layout(scope, _STAGED_PAIR, storage.PREPARING_DATABASE)
        origin = _origin(scope, storage.PREPARING_ORIGIN)
        folder, fd = scope.partner, scope.partner_database_fd
        private.full_flush(fd)
        private.folder_barrier(folder, fd)
        if scope.partner_created:
            private.folder_barrier(scope.host, scope.host_database_fd)
        move_stop.reached('publish_flushed')
        private.publish_no_replace(folder, storage.PREPARING_ORIGIN, folder, storage.ORIGIN_FILE)
        move_stop.reached('publish_origin_renamed')
        private.publish_no_replace(folder, storage.PREPARING_DATABASE, folder, storage.DATABASE)
        scope._partner_name = storage.DATABASE
        move_stop.reached('publish_database_renamed')
        private.folder_barrier(folder, fd)
        move_stop.reached('publish_synced')
        scope.check_partner()
        return origin


@contextmanager
def open_host_switch(scope, backup, *, reader=storage.CURRENT_READER):
    """Hold D's read snapshot before taking H's writer reservation."""
    with _require_scope(scope)._use('host_switch'):
        _opener_layout(scope, _FINAL, storage.DATABASE)
        origin = _origin(scope)
        with _partner_connection(scope, storage.DATABASE, readonly=True) as d_read, \
                _host_connection(scope, readonly=False) as db_h:
            _bind_marker(db_h)
            MoveOperations(db_h).begin_move()
            _verify_backup(scope, backup)
            if _host_marker(db_h, reader) is not None:
                raise storage.StorageError('already_moved', _LAYOUT_REFUSAL)
            if _partner_marker(d_read, origin, reader)['state'] != 'prepared':
                raise storage.StorageError('partner_prepared', _LAYOUT_REFUSAL)
            yield db_h, d_read


@contextmanager
def open_partner_finisher(scope):
    """Open only final D for the caller's last transaction."""
    with _require_scope(scope)._use('partner_finisher'):
        _opener_layout(scope, _FINAL, storage.DATABASE)
        with _partner_connection(scope, storage.DATABASE, readonly=False) as db_d:
            MoveOperations(db_d).begin_move()
            yield db_d


def _pending_intents(scope):
    """Reserved for the restore and put-back start checks when they land."""


def _confirm_no_writer(db):
    operations = MoveOperations(db)
    operations.begin_move()
    operations.abort_move()


def _recover_locked(scope, reader):
    _pending_intents(scope)
    raw_host = _raw_move_host(storage._host_header(scope.host_database_fd), reader)
    scope._hold_partner(split_host=raw_host is not None)
    if raw_host is not None and (scope.partner is None or storage.DATABASE not in scope.partner.names()):
        raise storage.StorageError('partner_missing', _LAYOUT_REFUSAL)
    names = _partner_names(scope) - {storage.PREPARING_JOURNAL}
    host_entry = scope.host, storage.HOST_DATABASE
    databases = [host_entry]
    if scope.partner is not None:
        databases.extend((scope.partner, name) for name in (storage.DATABASE, storage.PREPARING_DATABASE))
    try:
        move_journals.check_before_open(databases, scope.host,
                                        empty_host=_check_delete_header(scope.host_database_fd))
    except move_journals.WalRestoringJournal as error:
        error.raw_host_split = raw_host is not None
        raise
    database = storage.DATABASE if storage.DATABASE in names else storage.PREPARING_DATABASE
    origin_name = storage.ORIGIN_FILE if storage.ORIGIN_FILE in names else storage.PREPARING_ORIGIN
    paired = names == {database, origin_name}
    if names - _STAGED_PAIR and (not paired or (raw_host is not None and names != _FINAL)):
        raise storage.StorageError('layout_unplaced', _LAYOUT_REFUSAL)
    if paired and names - _STAGED_PAIR:
        scope._pin_partner(database)
        _check_partner_header(scope.partner_database_fd, lambda: _origin(scope, origin_name),
                              split=raw_host is not None)
    checked = [host_entry]
    with _host_connection(scope, readonly=False) as db:
        host = _host_marker(db, reader)
        scope.host_split = host is not None
        _confirm_no_writer(db)
    if host is not None and storage.DATABASE not in names:
        raise storage.StorageError('partner_missing', _LAYOUT_REFUSAL)
    if not (names - _STAGED_PAIR):
        if scope.partner is not None:
            storage._preparation_entries(scope.partner, names=_move_names(scope.partner))
        result = MoveRecovery('prepare')
    else:
        if not paired or (host is not None and names != _FINAL):
            raise storage.StorageError('layout_unplaced', _LAYOUT_REFUSAL)
        try:
            with _partner_connection(scope, database, readonly=False, origin_name=origin_name) as db:
                result = _recover_partner(scope, db, host, names == _FINAL, origin_name, reader)
                if result.action == 'already_moved' and storage.check_split_schema(db, 'main') is not None:
                    raise storage.StorageError('split_schema', _LAYOUT_REFUSAL)
                _confirm_no_writer(db)
        except (sqlite3.Error, ValueError, OverflowError) as error:
            if _sqlite_busy(error):
                raise storage.StorageError('locked', 'Duplum storage is already in use.') from error
            raise storage.StorageError('layout_unplaced', _LAYOUT_REFUSAL) from error
        checked.append((scope.partner, database))
    leftovers = move_journals.checked_leftovers(checked)
    scope.check_paths()
    if scope.partner_database_fd is not None:
        scope.check_partner()
    move_journals.remove_after_recovery(checked, leftovers)
    if result.action == 'already_moved':
        private.full_flush(scope.partner_database_fd)
        private.folder_barrier(scope.partner, scope.partner_database_fd)
    return result


def _recover_partner(scope, db, host, final, origin_name, reader):
    try:
        origin = _origin(scope, origin_name)
        marker = _partner_marker(db, origin, reader)
    except storage.StorageError as error:
        if host is not None and error.kind == 'reader':
            raise
        code = 'origin' if host is not None and error.kind == 'origin' else 'layout_unplaced'
        raise storage.StorageError(code, _LAYOUT_REFUSAL) from error
    if not final:
        if marker['state'] != 'prepared':
            raise storage.StorageError('layout_unplaced', _LAYOUT_REFUSAL)
        return MoveRecovery('prepare')
    if host is not None and host['origin'] != origin:
        raise storage.StorageError('origin', _LAYOUT_REFUSAL)
    if marker['state'] == 'split':
        if host is None:
            raise storage.StorageError('origin', _LAYOUT_REFUSAL)
        return MoveRecovery('already_moved', origin)
    try:
        _require_empty(db, marker, origin, _prepared_schema())
    except storage.StorageError:
        return MoveRecovery('step3_pending' if host is not None else 'stale', origin)
    if host is not None:
        raise storage.StorageError('origin', _LAYOUT_REFUSAL)
    return MoveRecovery('reuse', origin)
