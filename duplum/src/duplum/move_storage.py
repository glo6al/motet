"""Dormant file lifecycle for the offline records move."""
from contextlib import ExitStack, closing, contextmanager
from dataclasses import dataclass
import hashlib
import os
from pathlib import Path
import re
import secrets
import sqlite3
import stat
from threading import Lock

from duplum import move_journals, private_storage as private, storage
from duplum.attachment_marker import bind_bridge_marker
from duplum.move_records import MoveBridgeOperations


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

    def partner_user_version(self, schema='duplum'):
        return self.db.execute('PRAGMA main.user_version' if schema == 'main' else 'PRAGMA duplum.user_version')

    def partner_integrity(self, schema='duplum'):
        return self.db.execute('PRAGMA main.integrity_check' if schema == 'main' else 'PRAGMA duplum.integrity_check')

    def prepared_entry(self, table, schema='duplum'):
        if table not in _EMPTY_TABLES:
            raise ValueError('Unsupported prepared table.')
        prefix = 'SELECT 1 FROM main.' if schema == 'main' else 'SELECT 1 FROM duplum.'
        return self.db.execute(prefix + table + ' LIMIT 1')

    def main_schema(self):
        return self.db.execute('SELECT type,name,tbl_name,sql FROM main.sqlite_master ORDER BY type,name')

    def encoding(self):
        return self.db.execute('PRAGMA main.encoding')

    def touch_schema(self):
        return self.db.execute('SELECT count(*) FROM main.sqlite_master')

    def secure_delete(self, schema):
        if schema not in ('main', 'duplum'):
            raise ValueError('Unsupported move schema.')
        return self.db.execute('PRAGMA ' + schema + '.secure_delete')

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


class _MoveScope:
    def __init__(self, stack, host, host_lock_fd, host_database_fd):
        self._stack = stack
        self.host = host
        self.host_lock_fd = host_lock_fd
        self.host_database_fd = host_database_fd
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

    def _hold_partner(self, create=False):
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
        names = _partner_inventory(folder)
        if not names and not create:
            folder.close()
            return
        if not names:
            fd = folder.open_or_create(storage.LOCK_FILE)
            try:
                if not private.try_lock(fd, record_ownership=True):
                    raise storage.StorageError('locked', 'Duplum storage is already in use.')
            except BaseException:
                private.close_lock(fd)
                raise
        else:
            fd = storage._lock(folder, folder.path, storage.LOCK_FILE, record_ownership=True)
        self._stack.callback(private.close_lock, fd)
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
            self.partner_database_fd = self.partner.open_existing_rw(name)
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
        _check_paths(self._paths)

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


@contextmanager
def hold_move_locks(host_state_dir, *, host_lock_fd=None):
    """Take H then D, or borrow the caller's verified lifetime H lock."""
    directory = storage._canonical(host_state_dir)
    with ExitStack() as stack:
        host = stack.enter_context(private.open_folder(directory, private=True, listing=True,
                                                       writable=True, alone=True))
        # Closing even a second descriptor can drop this process's SQLite locks on H.
        stack.enter_context(_one_host_scope(host))
        if host_lock_fd is None:
            try:
                host_lock_fd = storage._lock(host, directory, storage.HOST_LOCK, record_ownership=True)
            except FileNotFoundError as error:
                raise storage.StorageError('host_missing', 'The host records lock file is missing.') from error
            stack.callback(private.close_lock, host_lock_fd)
        else:
            storage._host_lock_proof(host, directory, host_lock_fd)
        try:
            host_database_fd = host.open_existing_rw(storage.HOST_DATABASE)
        except FileNotFoundError as error:
            raise storage.StorageError('host_missing', 'The host records file is missing.') from error
        stack.callback(os.close, host_database_fd)
        scope = _MoveScope(stack, host, host_lock_fd, host_database_fd)
        scope._hold_partner()
        try:
            yield scope
        finally:
            scope._stack = None


def _require_scope(scope):
    if type(scope) is not _MoveScope:
        raise storage.StorageError('move_scope', 'Duplum move locks are unavailable.')
    return scope


def _verify_backup(scope, backup):
    if (type(backup) is not VerifiedBackup or type(backup.size) is not int or backup.size < 0
            or not isinstance(backup.sha256, str) or not re.fullmatch('[0-9a-f]{64}', backup.sha256)):
        raise storage.StorageError('backup', 'Duplum move needs a verified backup.')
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


@contextmanager
def _connection(scope, partner_name=None, *, origin=None, write_partner=False):
    """Keep every data pin until SQLite has closed, even on an attach refusal."""
    with ExitStack() as stack:
        pins = []
        if partner_name is not None:
            folder = scope.partner
            fd = folder.open(partner_name, private=True, single_link=True)
            stack.callback(os.close, fd)
            storage._header_origin(fd, origin)
            path = os.path.join(folder.path, partner_name)
            pins.append((path, private.file_identity(fd)[:2]))
        else:
            path = None
        scope.check_paths()
        _check_paths(pins)
        old_mask = os.umask(0o077)
        stack.callback(os.umask, old_mask)
        host_path = os.path.join(scope.host.path, storage.HOST_DATABASE)
        db = stack.enter_context(closing(storage._connect(host_path, isolation_level=None)))
        operations = storage.StorageOperations(db)
        if path is not None:
            operations.attach_partner(Path(path).as_uri() + ('?mode=rw' if write_partner else '?mode=ro'))
        scope.check_paths()
        _check_paths(pins)
        yield db
        scope.check_paths()
        _check_paths(pins)


@contextmanager
def _one_file_connection(scope, folder, name, fd, check, *, readonly):
    identity = private.file_identity(fd)[:2]
    if identity in scope._open_files:
        raise storage.StorageError('move_scope', 'Duplum move records are already in use.')
    scope._open_files.add(identity)
    try:
        check()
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
                    if operations.secure_delete('main').fetchone() != (1,):
                        raise storage.StorageError('secure_delete', _LAYOUT_REFUSAL)
                yield db
            finally:
                if MoveBridgeOperations(db).transaction_active():
                    operations.abort_move()
    finally:
        scope._open_files.remove(identity)


def _host_connection(scope, *, readonly):
    return _one_file_connection(scope, scope.host, storage.HOST_DATABASE, scope.host_database_fd,
                                scope.check_paths, readonly=readonly)


def _partner_connection(scope, name, *, readonly):
    if scope._partner_name != name:
        raise storage.StorageError('partner_prepared', _LAYOUT_REFUSAL)

    def check():
        scope.check_paths()
        scope.check_partner()

    return _one_file_connection(scope, scope.partner, name, scope.partner_database_fd, check, readonly=readonly)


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
    return storage._origin(scope.partner, storage.PRODUCTION_LAYOUT._replace(origin_file=name))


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


def _require_empty(db, marker, origin, schema, *, database='duplum'):
    if marker != dict(id=1, version=storage.FORMAT_VERSION, min_reader=storage.CURRENT_READER,
                      state='prepared', origin=origin):
        raise storage.StorageError('partner_prepared', _LAYOUT_REFUSAL)
    operations = MoveOperations(db)
    try:
        integrity = operations.partner_integrity(database).fetchall()
    except sqlite3.Error as error:
        raise storage.StorageError('partner_prepared', _LAYOUT_REFUSAL) from error
    if integrity != [('ok',)]:
        raise storage.StorageError('partner_prepared', _LAYOUT_REFUSAL)
    actual = operations.main_schema() if database == 'main' else storage.StorageOperations(db).schema_rows('duplum')
    if (actual.fetchall() != schema or operations.partner_user_version(database).fetchone() != (0,)
            or any(operations.prepared_entry(name, database).fetchone() is not None for name in _EMPTY_TABLES)):
        raise storage.StorageError('partner_prepared', _LAYOUT_REFUSAL)


def _recover_attached(scope, reader):
    scope._hold_partner()
    names = _partner_names(scope)
    paired = storage.DATABASE in names
    if paired and names != _FINAL:
        raise storage.StorageError('preparation_entries', _LAYOUT_REFUSAL)
    empty_host = _check_delete_header(scope.host_database_fd)
    raw = storage._attachment_marker(scope.host_database_fd)
    origin = _origin(scope) if paired else None
    if raw is not None and (not paired or raw['origin'] != origin):
        raise storage.StorageError('origin', _LAYOUT_REFUSAL)
    databases = [(scope.host, storage.HOST_DATABASE)]
    if paired:
        databases.append((scope.partner, storage.DATABASE))
    def host_is_split():
        marker = storage.read_host_header(scope.host_database_fd, reader)
        return marker is not None and marker['state'] == 'split'

    move_journals.check_before_open(databases, scope.host, paired,
                                   host_is_split=host_is_split, empty_host=empty_host)
    schemas = ('main', 'duplum') if paired else ('main',)
    with _connection(scope, storage.DATABASE if paired else None, origin=origin, write_partner=True) as db:
        storage._delete_mode(db, schemas)
        storage._full_sync(db, schemas)
        storage._fullfsync(db)
        host = _host_marker(db, reader)
        partner = storage._read_meta(db, reader, 'duplum') if paired else None
        if paired:
            with closing(storage.StorageOperations(db).partner_application_id()) as cursor:
                if partner['origin'] != origin or cursor.fetchone() != (origin,):
                    raise storage.StorageError('origin', _LAYOUT_REFUSAL)
        if host is not None:
            storage._same_markers(host, partner)
            if storage.check_split_schema(db, 'duplum') is not None:
                raise storage.StorageError('split_schema', _LAYOUT_REFUSAL)
            result = MoveRecovery('already_moved', origin)
        elif paired:
            _require_empty(db, partner, origin, _prepared_schema())
            result = MoveRecovery('reuse', origin)
        else:
            result = None
        # A remaining zero-headed journal can still belong to a live writer.
        # Check the real SQLite writer lock on every database before touching it.
        leftovers = move_journals.checked_leftovers(databases)
        operations = MoveOperations(db)
        operations.begin_move()
        operations.abort_move()
    scope.check_paths()
    if result is None:
        result = _staged_state(scope, names, reader)
    move_journals.remove_after_recovery(databases, leftovers)
    return result


def _staged_state(scope, names, reader):
    if storage.ORIGIN_FILE not in names:
        if scope.partner is not None:
            storage._preparation_entries(scope.partner, names=_move_names(scope.partner))
        return MoveRecovery('prepare')
    if names != {storage.ORIGIN_FILE, storage.PREPARING_DATABASE}:
        raise storage.StorageError('preparation_entries', _LAYOUT_REFUSAL)
    origin = _origin(scope)
    with _connection(scope, storage.PREPARING_DATABASE, origin=origin) as db:
        partner = storage._read_meta(db, reader, 'duplum')
        if storage.StorageOperations(db).partner_application_id().fetchone() != (origin,):
            raise storage.StorageError('origin', _LAYOUT_REFUSAL)
        _require_empty(db, partner, origin, _prepared_schema())
    return MoveRecovery('finish', origin)


def recover_move_records(host_state_dir, *, host_lock_fd=None, scope=None, reader=storage.CURRENT_READER):
    """Call before a raw header check or native fence. Ordinary recovery is separate."""
    if scope is None:
        with hold_move_locks(host_state_dir, host_lock_fd=host_lock_fd) as held:
            return _recover_for_move(held, reader)
    held = _require_scope(scope)
    if storage._canonical(host_state_dir) != held.host.path or host_lock_fd is not None:
        raise storage.StorageError('move_scope', _LAYOUT_REFUSAL)
    return _recover_for_move(held, reader)


def _recover_for_move(scope, reader):
    with scope._use('recovery'):
        return _checked_recovery(scope, reader)


def _checked_recovery(scope, reader):
    try:
        return _recover_locked(scope, reader)
    except sqlite3.Error as error:
        raise storage.StorageError('recovery', 'Duplum could not recover the move records safely.') from error


def prepare_move(scope, backup, *, reader=storage.CURRENT_READER):
    """Prepare D on staging names only, under the same lifetime locks."""
    with _require_scope(scope)._use('preparation'):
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
        return MoveRecovery('prepared', prepared['origin'])


def _check_unpublish(scope, origin, reader):
    if any(move_journals.companion_names(scope.host, storage.HOST_DATABASE)):
        raise storage.StorageError('layout_unplaced', _LAYOUT_REFUSAL)
    with _host_connection(scope, readonly=True) as db:
        if _host_marker(db, reader) is not None or any(
                name.casefold() == 'duplum_partner_digest'
                or (kind == 'table' and name in storage.TOMBSTONES and sql == storage.TOMBSTONES[name])
                for kind, name, _, sql in MoveOperations(db).main_schema()):
            raise storage.StorageError('layout_unplaced', _LAYOUT_REFUSAL)
    with _partner_connection(scope, storage.DATABASE, readonly=True) as db:
        if (_origin(scope) != origin or _partner_marker(db, origin, reader)['state'] != 'prepared'
                or MoveOperations(db).partner_integrity('main').fetchall() != [('ok',)]):
            raise storage.StorageError('layout_unplaced', _LAYOUT_REFUSAL)


def _unpublish_partner(scope, origin, reader):
    try:
        _check_unpublish(scope, origin, reader)
    except (OSError, sqlite3.Error, storage.StorageError) as error:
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


@contextmanager
def open_move_writer(scope, backup, *, reader=storage.CURRENT_READER):
    """Borrow the checked attached writer. The later coordinator owns commit."""
    with _require_scope(scope)._use('writer'):
        _verify_backup(scope, backup)
        if _partner_names(scope) != _FINAL:
            raise storage.StorageError('partner_prepared', _LAYOUT_REFUSAL)
        for folder, name in ((scope.host, storage.HOST_DATABASE), (scope.partner, storage.DATABASE)):
            if any(move_journals.companion_names(folder, name)):
                raise storage.StorageError('recovery', _LAYOUT_REFUSAL)
        origin = _origin(scope)
        expected = _prepared_schema()
        with _connection(scope, storage.DATABASE, origin=origin, write_partner=True) as db:
            schemas = ('main', 'duplum')
            storage._delete_mode(db, schemas)
            storage._full_sync(db, schemas)
            storage._fullfsync(db)
            backend = storage.StorageOperations(db)
            backend.secure_delete_on()
            operations = MoveOperations(db)
            if any(operations.secure_delete(schema).fetchone() != (1,) for schema in schemas):
                raise storage.StorageError('secure_delete', _LAYOUT_REFUSAL)
            operations.begin_move()
            try:
                if _host_marker(db, reader) is not None:
                    raise storage.StorageError('already_moved', _LAYOUT_REFUSAL)
                if backend.partner_application_id().fetchone() != (origin,):
                    raise storage.StorageError('origin', _LAYOUT_REFUSAL)
                _require_empty(db, storage._read_meta(db, reader, 'duplum'), origin, expected)
                if not bind_bridge_marker(db):
                    raise storage.StorageError('schema_marker_unavailable', 'Duplum attachment checks are unavailable.')
                yield db
            finally:
                if MoveBridgeOperations(db).transaction_active():
                    operations.abort_move()


def _opener_layout(scope, names, database):
    if _partner_names(scope) != names:
        raise storage.StorageError('partner_prepared', _LAYOUT_REFUSAL)
    for folder, name in ((scope.host, storage.HOST_DATABASE), (scope.partner, database)):
        if any(move_journals.companion_names(folder, name)):
            raise storage.StorageError('recovery', _LAYOUT_REFUSAL)
    scope.check_partner()


def _partner_marker(db, origin, reader):
    marker = storage._read_meta(db, reader)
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
        with _host_connection(scope, readonly=True) as h_read, \
                _partner_connection(scope, storage.PREPARING_DATABASE, readonly=False) as db_d:
            _bind_marker(db_d)
            MoveOperations(db_d).begin_move()
            _require_empty(db_d, _partner_marker(db_d, origin, reader), origin,
                           _prepared_schema(), database='main')
            if _host_marker(h_read, reader) is not None:
                raise storage.StorageError('already_moved', _LAYOUT_REFUSAL)
            yield db_d, h_read


def publish_partner(scope):
    """Flush staged D and publish its origin before its database."""
    with _require_scope(scope)._use('publish_partner'):
        _opener_layout(scope, _STAGED_PAIR, storage.PREPARING_DATABASE)
        origin = _origin(scope, storage.PREPARING_ORIGIN)
        folder, fd = scope.partner, scope.partner_database_fd
        private.full_flush(fd)
        private.folder_barrier(folder, fd)
        if scope.partner_created:
            private.folder_barrier(scope.host, scope.host_database_fd)
        private.publish_no_replace(folder, storage.PREPARING_ORIGIN, folder, storage.ORIGIN_FILE)
        private.publish_no_replace(folder, storage.PREPARING_DATABASE, folder, storage.DATABASE)
        scope._partner_name = storage.DATABASE
        private.folder_barrier(folder, fd)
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
    scope._hold_partner()
    names = _partner_names(scope) - {storage.PREPARING_JOURNAL}
    host_entry = scope.host, storage.HOST_DATABASE
    databases = [host_entry]
    if scope.partner is not None:
        databases.extend((scope.partner, name) for name in (storage.DATABASE, storage.PREPARING_DATABASE))
    move_journals.check_one_file_before_open(databases, scope.host,
                                           empty_host=_check_delete_header(scope.host_database_fd))
    checked = [host_entry]
    with _host_connection(scope, readonly=False) as db:
        host = _host_marker(db, reader)
        _confirm_no_writer(db)
    if host is not None and storage.DATABASE not in names:
        raise storage.StorageError('partner_missing', _LAYOUT_REFUSAL)
    if not (names - _STAGED_PAIR):
        if scope.partner is not None:
            storage._preparation_entries(scope.partner, names=_move_names(scope.partner))
        result = MoveRecovery('prepare')
    else:
        final_origin = storage.ORIGIN_FILE in names
        final_database = storage.DATABASE in names
        database = storage.DATABASE if final_database else storage.PREPARING_DATABASE
        origin_name = storage.ORIGIN_FILE if final_origin else storage.PREPARING_ORIGIN
        if names != {database, origin_name} or (host is not None and names != _FINAL):
            raise storage.StorageError('layout_unplaced', _LAYOUT_REFUSAL)
        scope._pin_partner(database)
        try:
            with _partner_connection(scope, database, readonly=False) as db:
                result = _recover_partner(scope, db, host, names == _FINAL, origin_name, reader)
                _confirm_no_writer(db)
        except sqlite3.DatabaseError as error:
            if type(error) is not sqlite3.DatabaseError:
                raise
            raise storage.StorageError('layout_unplaced', _LAYOUT_REFUSAL) from error
        checked.append((scope.partner, database))
    leftovers = move_journals.one_file_leftovers(checked)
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
        if storage.check_split_schema(db, 'main') is not None:
            raise storage.StorageError('split_schema', _LAYOUT_REFUSAL)
        return MoveRecovery('already_moved', origin)
    try:
        _require_empty(db, marker, origin, _prepared_schema(), database='main')
    except storage.StorageError:
        return MoveRecovery('step3_pending' if host is not None else 'stale', origin)
    if host is not None:
        raise storage.StorageError('origin', _LAYOUT_REFUSAL)
    return MoveRecovery('reuse', origin)
