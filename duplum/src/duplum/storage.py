"""Checked storage and offline recovery; record migration is not implemented here.

Every writer of a two-file transaction must set a private file mask (0077)
before attaching the second database. SQLite creates superjournals with that
mask; recovery refuses companions that were not created privately.
"""
from collections import namedtuple
from contextlib import ExitStack, closing, contextmanager
import errno
import json
import os
from pathlib import Path
import re
import sqlite3
import stat
from types import MappingProxyType

from duplum import private_storage
from duplum.namespace import HISTORICAL_SQL
from duplum.owner_records import OwnerOperations


DATABASE = 'duplum.sqlite3'
LOCK_FILE = 'duplum.lock'
ORIGIN_FILE = 'duplum-origin.json'
HOST_DATABASE = 'officer-messages.sqlite3'
HOST_LOCK = 'officer-messages.lock'
FORMAT_VERSION = CURRENT_READER = 1
META_TABLE = 'duplum_meta'
META_SQL = ('CREATE TABLE duplum_meta (id INTEGER PRIMARY KEY CHECK(id=1), version INTEGER NOT NULL, '
            'origin INTEGER NOT NULL, min_reader INTEGER NOT NULL, state TEXT NOT NULL)')
PARTNER_DIGEST_TABLE = 'duplum_partner_digest'
PARTNER_DIGEST_SQL = ('CREATE TABLE duplum_partner_digest (digest TEXT NOT NULL, tables INTEGER NOT NULL, '
                      'rows INTEGER NOT NULL)')
READER_REFUSAL = 'Agent messaging is off: these records need a newer Duplum build.'
HOST_START_REFUSED = 'Agent messaging is off: this build cannot use the prepared Duplum storage layout.'

BRIDGE_TABLES = frozenset({
    'shared_bridge_service', 'shared_bridge_credentials', 'shared_bridge_requests', 'shared_bridge_nonces',
    'peer_principals', 'peer_requests', 'peer_nonces', 'peer_reply_admissions', 'peer_execution',
    'peer_execution_events', 'peer_inbox_requests', 'peer_inbox_payloads', 'claude_mod_pairs', 'foreign_ids',
    'claude_mod_enrollments', 'claude_mod_decisions', 'claude_mod_decision_counter',
    'claude_mod_reservations', 'claude_mod_setup_codes', 'claude_mod_grants',
    'peer_reply_hook_credentials', 'peer_reply_nonces', 'peer_reply_deliveries', 'antigravity_message_claims',
})
INDEXES = {
    'peer_requests_target': 'peer_requests', 'peer_requests_created': 'peer_requests',
    'peer_principals_session': 'peer_principals',
    'shared_bridge_requests_target': 'shared_bridge_requests',
    'shared_bridge_requests_created': 'shared_bridge_requests',
    'peer_execution_agent': 'peer_execution', 'peer_execution_active_created': 'peer_execution',
    'peer_inbox_history': 'peer_inbox_requests', 'peer_inbox_target': 'peer_inbox_requests',
    'peer_inbox_open': 'peer_inbox_requests', 'peer_inbox_expiry': 'peer_inbox_payloads',
    'claude_mod_agents': 'claude_mod_enrollments', 'claude_mod_active_agent': 'claude_mod_enrollments',
    'claude_mod_reservations_created': 'claude_mod_reservations', 'peer_reply_live': 'peer_reply_deliveries',
}
TOMBSTONES = {name: 'CREATE TABLE ' + name + ' (unavailable INTEGER NOT NULL CHECK(0))'
              for name in sorted(BRIDGE_TABLES)}
PROOF_TABLES = frozenset({'requests', 'peer_principals', 'peer_requests', 'peer_nonces',
    'shared_bridge_service', 'shared_bridge_credentials', 'shared_bridge_requests',
    'shared_bridge_nonces', 'peer_reply_admissions', 'peer_execution', 'peer_execution_events',
    'peer_inbox_requests', 'peer_inbox_payloads'})
Layout = namedtuple('Layout', 'database lock_file origin_file tables proof forbidden_files')
PROOF_LAYOUT = Layout(HOST_DATABASE, HOST_LOCK, ORIGIN_FILE, PROOF_TABLES, True, ('antigravity-inbox.json',))
HOST_MARKER_MAGIC = 0x44550000


# These declarations describe the dormant split layout, not ordinary startup.
TableRule = namedtuple('TableRule', 'owner transfer group')
_OWNER_PROTOCOL_TABLES = frozenset({
    'owner_admissions', 'owner_refusals', 'owner_record_identity', 'owner_changes',
})
_HOST_TABLES = frozenset({'controls', 'expired_controls', 'asks', 'request_fulfillments'})
_HOST_OWNER_TABLES = frozenset({'owner_intents', 'owner_copies', 'owner_mirror_cursor', 'owner_mirror_reports'})
_HOST_ATTACHMENT_TABLES = frozenset({
    'owner_attachment_links', 'owner_attachment_outcomes', 'owner_attachment_payload_permit',
    'owner_attachment_namespace_identity',
})
_HOST_CLAUDE_TABLES = frozenset({'owner_claude_attachment_claims', 'owner_claude_attachment_version'})
_HOST_OPEN_TABLES = frozenset({'motet_codex_opens'})
TABLE_MAP = MappingProxyType({
    **{name: TableRule('bridge', 'whole', 'ordinary') for name in BRIDGE_TABLES},
    **{name: TableRule('bridge', 'whole', 'owner_protocol') for name in _OWNER_PROTOCOL_TABLES},
    **{name: TableRule('host', 'stay', 'ordinary') for name in _HOST_TABLES},
    **{name: TableRule('host', 'stay', 'owner_protocol') for name in _HOST_OWNER_TABLES},
    **{name: TableRule('host', 'stay', 'attachment') for name in _HOST_ATTACHMENT_TABLES},
    **{name: TableRule('host', 'stay', 'claude_attachment') for name in _HOST_CLAUDE_TABLES},
    **{name: TableRule('host', 'stay', 'host_open') for name in _HOST_OPEN_TABLES},
    'requests': TableRule('both', 'split_rows', 'ordinary'),
    PARTNER_DIGEST_TABLE: TableRule('host', 'new_binding', 'split'),
    META_TABLE: TableRule('bridge', 'new_binding', 'split'),
    'owner_historical_bindings': TableRule('bridge', 'historical_import', 'split'),
    'sqlite_sequence': TableRule('bridge', 'selected_counter', 'owner_protocol'),
})
SPLIT_BRIDGE_TABLES = frozenset(name for name, rule in TABLE_MAP.items()
                                if rule.owner in ('bridge', 'both'))
PRODUCTION_LAYOUT = Layout(DATABASE, LOCK_FILE, ORIGIN_FILE,
                           SPLIT_BRIDGE_TABLES - {'sqlite_sequence'}, False, ())

# Explicit indexes move with their tables. SQLite's implicit PK/UNIQUE indexes
# are named too: they must be recreated from table declarations, not copied as
# executable SQL (their sqlite_schema.sql is NULL).
_AUTO_INDEX_COUNTS = {
    **{name: 1 for name in BRIDGE_TABLES - {'shared_bridge_service', 'claude_mod_decision_counter'}},
    'peer_requests': 2, 'shared_bridge_requests': 2, 'claude_mod_enrollments': 2,
    'claude_mod_grants': 2,
    'peer_reply_deliveries': 2, 'requests': 1,
    **{name: 1 for name in _HOST_TABLES},
    'owner_admissions': 1, 'owner_refusals': 1, 'owner_record_identity': 1,
    'owner_intents': 1, 'owner_copies': 1, 'owner_mirror_reports': 1,
    'owner_historical_bindings': 1,
    'owner_attachment_links': 1, 'owner_attachment_outcomes': 1,
    'owner_claude_attachment_claims': 1, 'motet_codex_opens': 1,
}
IndexRule = namedtuple('IndexRule', 'table creation')
INDEX_MAP = MappingProxyType({
    **{name: IndexRule(table, 'explicit') for name, table in INDEXES.items()},
    'owner_claude_attachment_busy': IndexRule('owner_claude_attachment_claims', 'explicit'),
    **{'sqlite_autoindex_%s_%d' % (table, number): IndexRule(table, 'table_declaration')
       for table, count in _AUTO_INDEX_COUNTS.items() for number in range(1, count + 1)},
})

# The inventory names the shared source guards even when neither split file
# keeps them. Host guards stay on retained tables. Bridge namespace guards and
# the move's quarantine gate enforce the corresponding bridge protections.
TriggerRule = namedtuple('TriggerRule', 'table owners transfer')
_NAMESPACE_COLUMNS = (
    ('requests', 'id'), ('peer_requests', 'transport_id'),
    ('shared_bridge_requests', 'transport_id'), ('peer_execution', 'request_id'),
    ('peer_execution_events', 'request_id'), ('peer_reply_admissions', 'request_id'),
    ('owner_admissions', 'id'),
    ('owner_historical_bindings', 'id'),
)
_GUARDED_TABLES = ('requests', 'controls', 'expired_controls', 'asks', 'request_fulfillments',
                   'peer_requests', 'shared_bridge_requests', 'peer_execution',
                   'peer_execution_events', 'peer_reply_admissions')
TRIGGER_MAP = MappingProxyType({
    **{'duplum_foreign_ids_%s_%s_%s' % (table, column, event):
       TriggerRule(table, ('bridge',), 'rebind_request_policy' if table == 'requests' else
                   'new_binding_namespace' if table == 'owner_historical_bindings' else 'whole')
       for table, column in _NAMESPACE_COLUMNS for event in ('insert', 'update')},
    **{'owner_attachment_guard_v1_%s_%s' % (table, event):
       (TriggerRule(table, ('host',), 'keep_host_attachment_guard')
        if table == 'requests' or table in _HOST_TABLES else
        TriggerRule(table, (), 'retire_shared_attachment_guard'))
       for table in _GUARDED_TABLES for event in ('insert', 'update', 'delete')},
})
CHANGE_COUNTER = MappingProxyType({
    'table': 'sqlite_sequence', 'name': 'owner_changes', 'column': 'seq',
    'transfer': 'exact_value_even_when_log_empty',
    'other_sequence_entries': 'keep_with_their_owning_side',
})


# These tables are born here; every other moved declaration comes from the host.
BORN_TABLE_SQL = MappingProxyType({
    META_TABLE: META_SQL,
    'owner_historical_bindings': HISTORICAL_SQL,
    **{sql.split('(')[0].split()[-1]: sql.replace('CREATE TABLE IF NOT EXISTS ', 'CREATE TABLE ', 1)
       for sql in OwnerOperations._SCHEMA_SQL if sql.split('(')[0].split()[-1] != 'requests'},
})
PREPARING_DATABASE = DATABASE + '.preparing'
PREPARING_ORIGIN = ORIGIN_FILE + '.preparing'
PREPARING_JOURNAL = PREPARING_DATABASE + '-journal'


class StorageError(OSError):
    """A checked-storage refusal, with a stable kind for a caller's existing wording."""
    host_split = None

    def __init__(self, kind, message):
        super().__init__(message)
        self.kind = kind


class StorageOperations:
    """Fixed gate and recovery statements on the caller's original connection."""
    __slots__ = ('db',)

    def __init__(self, db):
        self.db = db

    def integrity_check(self, schema='main'):
        if schema not in ('main', 'duplum', 'host'):
            raise ValueError('schema')
        return self.db.execute('PRAGMA ' + schema + '.integrity_check')

    def user_version_schema(self, schema='main'):
        if schema not in ('main', 'duplum', 'host'):
            raise ValueError('schema')
        return self.db.execute('PRAGMA ' + schema + '.user_version')

    def set_full_sync(self, schema):
        return self.db.execute('PRAGMA ' + schema + '.synchronous=FULL')

    def enable_fullfsync(self):
        return self.db.execute('PRAGMA fullfsync=ON')

    def fullfsync(self):
        return self.db.execute('PRAGMA fullfsync')

    def attach_recovery_scope(self):
        return self.db.execute("ATTACH DATABASE ':memory:' AS recovery_scope")

    def metadata(self, schema):
        return self.db.execute('SELECT id,version,origin,min_reader,state FROM ' + schema + '.duplum_meta')

    def tables(self):
        return self.db.execute("SELECT name FROM sqlite_master WHERE type='table'")

    def backup_native_signal(self):
        return self.db.execute("SELECT 1 FROM main.sqlite_schema WHERE name='owner_attachment_namespace_identity' OR (type='table' AND name IN ('owner_attachment_links','owner_attachment_outcomes','owner_attachment_payload_permit')) OR (type='trigger' AND substr(name,1,26)='owner_attachment_guard_v1_') LIMIT 1")

    def secure_delete_on(self):
        return self.db.execute('PRAGMA secure_delete = ON')

    def attach_partner(self, uri):
        return self.db.execute('ATTACH DATABASE ? AS duplum', (uri,))

    def synchronous(self, schema):
        return self.db.execute('PRAGMA ' + schema + '.synchronous')

    def journal_mode(self, schema):
        return self.db.execute('PRAGMA ' + schema + '.journal_mode')

    def host_application_id(self):
        return self.db.execute('PRAGMA main.application_id')

    def host_user_version(self):
        return self.db.execute('PRAGMA main.user_version')

    def set_proof_origin(self, origin):
        return self.db.execute('PRAGMA application_id = %d' % origin)

    def host_schema_count(self):
        return self.db.execute('SELECT COUNT(*) FROM main.sqlite_schema')

    def partner_schema_count(self):
        return self.db.execute('SELECT COUNT(*) FROM duplum.sqlite_schema')

    def partner_application_id(self):
        return self.db.execute('PRAGMA duplum.application_id')

    def application_id(self):
        return self.db.execute('PRAGMA application_id')

    def create_born_table(self, name):
        return self.db.execute(BORN_TABLE_SQL[name])

    def install_binding_triggers(self):
        from duplum.namespace import new_binding_trigger_definitions
        for statement in new_binding_trigger_definitions().values():
            self.db.execute(statement)

    def set_application_id(self, origin):
        if type(origin) is not int or not 0 < origin < 2 ** 31:
            raise ValueError('origin')
        return self.db.execute('PRAGMA main.application_id=%d' % origin)

    def insert_meta(self, origin):
        return self.db.execute('INSERT INTO duplum_meta VALUES (1,?,?,?,?)',
                               (FORMAT_VERSION, origin, CURRENT_READER, 'prepared'))

    def schema_rows(self, schema='main'):
        if schema not in ('main', 'host', 'duplum'):
            raise ValueError('schema')
        return self.db.execute('SELECT type,name,tbl_name,sql FROM ' + schema + '.sqlite_schema ORDER BY type,name')

    def application_id_schema(self, schema='main'):
        if schema not in ('main', 'host', 'duplum'):
            raise ValueError('schema')
        return self.db.execute('PRAGMA ' + schema + '.application_id')



def _canonical(state_dir, layout=PRODUCTION_LAYOUT):
    path = os.fspath(state_dir)
    if (not isinstance(path, str) or not os.path.isabs(path) or os.path.abspath(path) != path
            or os.path.realpath(path) != path):
        raise StorageError('canonical', 'Duplum needs a private canonical state folder' +
                           (' for this proof.' if layout.proof else '.'))
    return path


def _pairs(pairs):
    value = {}
    for key, item in pairs:
        if key in value:
            raise ValueError('Repeated origin field.')
        value[key] = item
    return value


def _origin(folder, layout=PRODUCTION_LAYOUT, *, chain_access_error=False):
    try:
        fd = folder.open(layout.origin_file, private=True, single_link=True)
    except OSError as error:
        raise StorageError('origin', 'Duplum state has no readable ' +
                           ('proof origin marker.' if layout.proof else 'origin marker.')) from (
                               error if chain_access_error else None)
    try:
        raw = os.read(fd, 513)
    finally:
        os.close(fd)
    try:
        value = json.loads(raw.decode('utf-8'), object_pairs_hook=_pairs)
        if (len(raw) > 512 or not isinstance(value, dict) or set(value) != {'version', 'origin'}
                or type(value['version']) is not int or value['version'] != 1
                or type(value['origin']) is not int or not 0 < value['origin'] < 2 ** 31):
            raise ValueError()
        return value['origin']
    except (ValueError, TypeError, UnicodeError):
        raise StorageError('origin', 'Duplum state has no valid ' +
                           ('proof origin.' if layout.proof else 'origin.')) from None


def _connect(path, readonly=False, immutable=False, *, isolation_level=''):
    from duplum.peer_bridge import DB_TIMEOUT
    uri = Path(path).as_uri() + ('?mode=ro' if readonly else '?mode=rw')
    if immutable:
        uri += '&immutable=1'
    return sqlite3.connect(uri, uri=True, check_same_thread=False, timeout=DB_TIMEOUT,
                           isolation_level=isolation_level)


def _full_sync(db, schemas=('main',)):
    for schema in schemas:
        StorageOperations(db).set_full_sync(schema)
        if StorageOperations(db).synchronous(schema).fetchone() != (2,):
            raise StorageError('synchronous', 'Duplum storage requires full synchronisation.')


def _fullfsync(db):
    operations = StorageOperations(db)
    operations.enable_fullfsync()
    if operations.fullfsync().fetchone() != (1,):
        raise StorageError('fullfsync', 'Duplum move storage requires full file synchronisation.')


def _delete_mode(db, schemas=('main',)):
    for schema in schemas:
        if StorageOperations(db).journal_mode(schema).fetchone() != ('delete',):
            raise StorageError('journal_mode', 'Duplum storage requires delete journal mode.')


_JOURNAL_MAGIC = bytes.fromhex('d9d505f920a163d7')
SUPERJOURNAL_REFUSAL = 'Duplum journal names an unavailable superjournal in this state folder.'
# SQLite's own super-journal name ("-mj%06X9%02X"). Any other name is refused before SQLite is asked, because
# SQLite versions differ on how they treat a name they would never write.
SUPERJOURNAL_NAME = r'-mj[0-9A-Fa-f]{6}9[0-9A-Fa-f]{2}'


def _journal_master(fd):
    """Read an optional SQLite superjournal trailer from a checked hot journal."""
    size = os.fstat(fd).st_size
    os.lseek(fd, max(0, size - 16), os.SEEK_SET)
    trailer = os.read(fd, 16)
    if len(trailer) != 16 or trailer[8:] != _JOURNAL_MAGIC:
        return None
    length = int.from_bytes(trailer[:4], 'big')
    checksum = int.from_bytes(trailer[4:8], 'big')
    if not 0 < length <= min(size - 16, 32768):
        raise StorageError('recovery', SUPERJOURNAL_REFUSAL)
    os.lseek(fd, size - 16 - length, os.SEEK_SET)
    raw = os.read(fd, length)
    # SQLite's C-char signedness changes the sum for non-ASCII filenames.
    sums = {sum(raw) & 0xffffffff,
            sum(byte if byte < 128 else byte - 256 for byte in raw) & 0xffffffff}
    if len(raw) != length or checksum not in sums or b'\0' in raw:
        raise StorageError('recovery', SUPERJOURNAL_REFUSAL)
    return os.fsdecode(raw)


def _private_companion(folder, name):
    try:
        fd = folder.open(name, private=not private_storage.WIN, single_link=True)
    except OSError:
        raise StorageError('companions', 'Duplum SQLite companion files are unavailable.') from None
    try:
        if private_storage.WIN:
            private_storage._win_companion_check(private_storage._win_handle_of(fd))
        elif stat.S_IMODE(os.fstat(fd).st_mode) != 0o600:
            raise StorageError('companions', 'Duplum SQLite companion files are unavailable.')
        return fd
    except BaseException:
        os.close(fd)
        raise


def _companions(folder, database, *, allow_journals, proof=False, state_folder=None, names=None):
    state_folder = state_folder if state_folder is not None else folder
    journals = []
    for name in folder.names() if names is None else names:
        if not name.startswith(database + '-'):
            continue
        if (name != database + '-journal' and not (proof and name in (database + '-wal', database + '-shm'))
                and not re.fullmatch(re.escape(database) + SUPERJOURNAL_NAME, name)):
            raise StorageError('companions', 'Duplum SQLite companion files are unavailable.')
        fd = _private_companion(folder, name)
        try:
            if name != database + '-journal':
                continue
            # Only an empty file or a cleared first byte is not unfinished.
            if os.read(fd, 1) in (b'', b'\0'):
                continue
            journals.append(name)
            if not allow_journals:
                raise StorageError('recovery', 'Duplum storage needs offline journal recovery.')
            master = _journal_master(fd)
            if master is not None:
                master_name = os.path.basename(master)
                if (os.path.normcase(os.path.dirname(master)) != os.path.normcase(state_folder.path)
                        or os.path.normcase(os.path.realpath(master)) != os.path.normcase(master)
                        or not re.fullmatch(re.escape(HOST_DATABASE) + SUPERJOURNAL_NAME, master_name)):
                    raise StorageError('recovery', SUPERJOURNAL_REFUSAL)
                try:
                    master_fd = _private_companion(state_folder, master_name)
                except OSError:
                    if os.path.lexists(os.path.join(state_folder.path, master_name)):
                        raise
                    # Deleting the local superjournal is SQLite's commit point.
                else:
                    os.close(master_fd)
        finally:
            os.close(fd)
    return journals


def _lock(folder, state_dir, filename, *, proof=False, record_ownership=False, busy_error=None):
    checked = folder.open(filename, private=True, single_link=True)
    try:
        identity = private_storage.file_identity(checked)[:2]
        fd = private_storage.open_private_rw(os.path.join(state_dir, filename))
        if private_storage.file_identity(fd)[:2] != identity:
            private_storage.close_lock(fd)
            raise StorageError('changed', 'Duplum storage lock changed while opening.')
    finally:
        os.close(checked)
    try:
        try:
            if not private_storage.try_lock(fd, record_ownership=record_ownership):
                raise BlockingIOError(errno.EWOULDBLOCK, 'Duplum proof storage is already in use.' if proof else
                                      'Duplum storage is already in use.')
        except BlockingIOError as error:
            if busy_error is None:
                raise
            raise busy_error from error
        return fd
    except BaseException:
        private_storage.close_lock(fd)
        raise


class OpenedStorage:
    def __init__(self):
        self.db = self.folder = self.owner_fd = self.origin = None
        self._checked_marker = None

    def status_at_open(self):
        """Return the checked production facts without reopening either database."""
        if self.db is None or self._checked_marker is None:
            raise StorageError('marker', 'Duplum storage markers are unavailable.')
        marker, reader = self._checked_marker
        report = _report(marker, marker, reader)
        report.update(host_reader=None, origin_match=None)
        return dict(format=marker['version'], min_reader=marker['min_reader'], records=report)

    def close(self):
        if self.db is not None:
            self.db.close()
            self.db = None
        if self.owner_fd is not None:
            private_storage.close_lock(self.owner_fd)
            self.owner_fd = None
        if self.folder is not None:
            self.folder.close()
            self.folder = None

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        self.close()
        return False


def _marker(value, reader):
    if (not isinstance(value, dict) or set(value) != {'id', 'version', 'origin', 'min_reader', 'state'}
            or type(value['id']) is not int or value['id'] != 1
            or type(value['version']) is not int or not 1 <= value['version'] <= 127
            or type(value['origin']) is not int or not 0 < value['origin'] < 2 ** 31
            or type(value['min_reader']) is not int or not 1 <= value['min_reader'] <= 255
            or value['state'] not in ('prepared', 'split')):
        raise StorageError('marker', 'Duplum storage markers are unavailable.')
    if type(reader) is not int or reader < value['min_reader'] or value['version'] != FORMAT_VERSION:
        raise StorageError('reader', READER_REFUSAL)
    return value


def encode_host_marker(origin, min_reader, state, version=FORMAT_VERSION):
    """Return header values as data; this function never opens or writes a file."""
    value = _marker(dict(id=1, version=version, origin=origin, min_reader=min_reader, state=state), 255)
    return dict(application_id=origin, user_version=HOST_MARKER_MAGIC | (version << 9)
                | (min_reader << 1) | (value['state'] == 'split'))


def _decode_host(application_id, user_version, reader):
    if user_version & 0xffff0000 != HOST_MARKER_MAGIC:
        return None
    return _marker(dict(id=1, version=(user_version >> 9) & 127, origin=application_id,
                        min_reader=(user_version >> 1) & 255,
                        state='split' if user_version & 1 else 'prepared'), reader)


def _host_header(fd):
    position = os.lseek(fd, 0, os.SEEK_CUR)
    try:
        os.lseek(fd, 0, os.SEEK_SET)
        raw = os.read(fd, 100)
    finally:
        os.lseek(fd, position, os.SEEK_SET)
    if len(raw) >= 64 and int.from_bytes(raw[60:64], 'big') & 0xffff0000 == HOST_MARKER_MAGIC and len(raw) < 100:
        raise StorageError('marker', 'Duplum storage markers are unavailable.')
    if len(raw) < 100 or raw[:16] != b'SQLite format 3\0':
        return None
    return int.from_bytes(raw[68:72], 'big'), int.from_bytes(raw[60:64], 'big')


def read_host_header(fd, reader=CURRENT_READER):
    """Read the authoritative marker before SQLite can recover; preserve the descriptor offset."""
    fields = _host_header(fd)
    return _decode_host(fields[0], fields[1], reader) if fields is not None else None


def _attachment_marker(fd):
    """Use only stable origin binding to choose an existing recovery partner."""
    fields = _host_header(fd)
    if fields is None or fields[1] & 0xffff0000 != HOST_MARKER_MAGIC:
        return None
    if not 0 < fields[0] < 2 ** 31:
        raise StorageError('origin', 'Duplum records do not match their origin.')
    return {'origin': fields[0]}


def read_host_marker(db, reader=CURRENT_READER):
    return _decode_host(StorageOperations(db).host_application_id().fetchone()[0],
                        StorageOperations(db).host_user_version().fetchone()[0], reader)


def _read_meta(db, reader=CURRENT_READER, schema='main', *, propagate_sqlite_errors=False):
    try:
        rows = StorageOperations(db).metadata(schema).fetchmany(2)
        if len(rows) != 1:
            raise ValueError()
        return _marker(dict(zip(('id', 'version', 'origin', 'min_reader', 'state'), rows[0])), reader)
    except sqlite3.Error:
        if propagate_sqlite_errors:
            raise
        raise StorageError('marker', 'Duplum storage markers are unavailable.') from None
    except (ValueError, TypeError):
        raise StorageError('marker', 'Duplum storage markers are unavailable.') from None


def _header_origin(fd, origin, layout=PRODUCTION_LAYOUT):
    raw = os.read(fd, 100)
    if (len(raw) != 100 or raw[:16] != b'SQLite format 3\0'
            or int.from_bytes(raw[68:72], 'big') != origin):
        raise StorageError('origin', 'Duplum records do not match their ' +
                           ('proof origin.' if layout.proof else 'origin.'))
    if raw[18:20] != b'\x01\x01':
        raise StorageError('journal_mode', 'Duplum storage requires delete journal mode.')


def open_checked(state_dir, *, layout=PRODUCTION_LAYOUT, reader=CURRENT_READER):
    """Open an existing checked file; production storage is never initialized here."""
    state_dir = _canonical(state_dir, layout)
    opened = OpenedStorage()
    try:
        opened.folder = private_storage.open_folder(state_dir, private=True, listing=True, writable=True, alone=True)
        opened.origin = _origin(opened.folder, layout)
        if set(layout.forbidden_files) & set(opened.folder.names()):
            raise StorageError('schema', 'A shared inbox is unavailable in the Duplum proof window.')
        opened.owner_fd = _lock(opened.folder, state_dir, layout.lock_file, proof=layout.proof)
        path = os.path.join(state_dir, layout.database)
        fd = opened.folder.open(layout.database, private=True, single_link=True)
        try:
            _header_origin(fd, opened.origin, layout)
            if layout.proof:
                if not private_storage.sqlite_companions_private(path, opened.folder):
                    raise StorageError('companions', 'Duplum SQLite companion files are unavailable.')
                _companions(opened.folder, layout.database, allow_journals=True, proof=True)
            else:
                _companions(opened.folder, layout.database, allow_journals=False)
            identity = private_storage.file_identity(fd)[:2]
            opened.db = _connect(path)
            if private_storage.path_identity(path) != identity:
                raise StorageError('changed', 'Duplum records changed while opening.')
        finally:
            os.close(fd)
        _delete_mode(opened.db)
        _full_sync(opened.db)
        tables = {name for name, in StorageOperations(opened.db).tables()
                  if layout.proof or name != 'sqlite_sequence'}
        if tables - layout.tables:
            raise StorageError('records', 'The records contain tables outside the Duplum proof.' if layout.proof else
                               'The records contain tables outside Duplum storage.')
        if layout.tables - tables or StorageOperations(opened.db).application_id().fetchone()[0] != opened.origin:
            raise StorageError('schema', 'Duplum proof tables or origin do not match.' if layout.proof else
                               'Duplum tables or origin do not match.')
        if not layout.proof:
            marker = _read_meta(opened.db, reader)
            if marker['origin'] != opened.origin:
                raise StorageError('origin', 'Duplum records do not match their origin.')
            if marker['state'] == 'split':
                from duplum.attachment_marker import bind_bridge_marker
                if not bind_bridge_marker(opened.db):
                    raise StorageError('schema_marker_unavailable', 'Duplum attachment checks are unavailable.')
            opened._checked_marker = marker, reader
        return opened
    except BaseException:
        opened.close()
        raise


def initialize_proof(state_dir):
    """Preserve the isolated proof's explicit initialization; not a production initializer."""
    import secrets
    from duplum import peer_bridge, peer_inbox
    state_dir = _canonical(state_dir, PROOF_LAYOUT)
    if not os.path.lexists(state_dir):
        private_storage.make_private_folder(state_dir)
    with private_storage.open_folder(state_dir, private=True, listing=True, writable=True, alone=True) as folder:
        if folder.names():
            raise StorageError('schema', 'Duplum can initialize only an empty proof folder.')
        owner_fd = folder.create(PROOF_LAYOUT.lock_file)
        db = None
        try:
            if not private_storage.try_lock(owner_fd):
                raise StorageError('locked', 'Duplum proof storage is already in use.')
            fd = folder.create(PROOF_LAYOUT.database)
            os.close(fd)
            fd = private_storage.open_private_rw(os.path.join(state_dir, PROOF_LAYOUT.database))
            try:
                db = _connect(os.path.join(state_dir, PROOF_LAYOUT.database))
                StorageOperations(db).secure_delete_on()
                origin = secrets.randbelow(2 ** 31 - 1) + 1
                with peer_bridge.transaction(db):
                    StorageOperations(db).set_proof_origin(origin)
                    peer_bridge.schema(db)
                    peer_bridge.shared_schema(db)
                    peer_inbox.schema(db)
                if {name for name, in StorageOperations(db).tables()} != PROOF_TABLES:
                    raise StorageError('schema', 'Duplum proof tables do not match.')
                os.fsync(fd)
            finally:
                os.close(fd)
            raw = (json.dumps(dict(version=1, origin=origin), sort_keys=True) + '\n').encode('utf-8')
            with os.fdopen(folder.create(ORIGIN_FILE), 'wb') as marker:
                marker.write(raw)
                marker.flush()
                os.fsync(marker.fileno())
            folder.sync()
        finally:
            if db is not None:
                db.close()
            private_storage.close_lock(owner_fd)
    return state_dir


def _report(marker, partner=None, reader=CURRENT_READER):
    return dict(state=marker['state'] if marker else 'unsplit', origin_match=True if marker else None,
                origin=marker['origin'] if marker else None, reader=reader,
                host_reader=marker['min_reader'] if marker else None,
                duplum_reader=partner['min_reader'] if partner else None)


def _same_markers(host, partner):
    if host != partner:
        raise StorageError('marker', 'Duplum storage markers do not match.')


def _require_paths(pins):
    for path, identity in pins:
        if private_storage.path_identity(path) != identity:
            raise StorageError('changed', 'Duplum records changed while opening.')


def _status_partner(folder, path, pins, stack, host, reader):
    from duplum import move_journals, move_storage

    companions = tuple(move_journals.companion_names(folder, DATABASE))
    if companions:
        if host is None:
            return None
        _companions(folder, DATABASE, allow_journals=False, names=companions)
    names = move_storage._partner_inventory(folder)
    if host is None and names - {LOCK_FILE} != {DATABASE, ORIGIN_FILE}:
        return None
    origin = None

    def read_origin():
        nonlocal origin
        origin = _origin(folder)
        return origin

    fd = folder.open(DATABASE, private=True, single_link=True)
    stack.callback(os.close, fd)
    pins.append((path, private_storage.file_identity(fd)[:2]))
    _require_paths(pins)
    move_storage._check_partner_header(fd, read_origin, split=True)
    if host is not None and origin != host['origin']:
        raise StorageError('origin', 'Duplum records do not match their origin.')
    if companions:
        # An inert journal does not change H's state. D's reader remains unverified.
        return None
    with closing(_connect(path, readonly=True, immutable=True)) as db:
        partner = _read_meta(db, reader)
    _require_paths(pins)
    if partner['origin'] != origin:
        raise StorageError('origin', 'Duplum records do not match their origin.')
    if host is not None:
        if host['state'] == 'split' and partner['state'] == 'prepared':
            _same_markers(host, dict(partner, state='split'))
        else:
            _same_markers(host, partner)
    return partner


def _pair(host_state_dir, reader, *, recovery):
    """Own checked existing descriptors and locks for one offline operation."""
    stack = ExitStack()
    try:
        directory = _canonical(host_state_dir)
        folder = stack.enter_context(private_storage.open_folder(directory, private=True, listing=True, writable=recovery, alone=True))
        lock = _lock(folder, directory, HOST_LOCK)
        stack.callback(private_storage.close_lock, lock)
        fd = folder.open(HOST_DATABASE, private=True, single_link=True)
        stack.callback(os.close, fd)
        pins = [(os.path.join(directory, HOST_DATABASE), private_storage.file_identity(fd)[:2])]
        host = _attachment_marker(fd) if recovery else read_host_header(fd, reader)
        os.lseek(fd, 18, os.SEEK_SET)
        if os.read(fd, 2) != b'\x01\x01':
            raise StorageError('journal_mode', 'Duplum storage requires delete journal mode.')
        _companions(folder, HOST_DATABASE, allow_journals=recovery)
        partner = target = None
        if host is not None:
            target_dir = os.path.join(directory, 'duplum')
            target_folder = stack.enter_context(folder.folder('duplum', private=True, listing=True, writable=recovery))
            lock = _lock(target_folder, target_dir, LOCK_FILE)
            stack.callback(private_storage.close_lock, lock)
            target = os.path.join(target_dir, DATABASE)
            if not recovery:
                partner = _status_partner(target_folder, target, pins, stack, host, reader)
                return stack, directory, host, partner, target, pins
            origin = _origin(target_folder)
            if origin != host['origin']:
                raise StorageError('origin', 'Duplum records do not match their origin.')
            target_fd = target_folder.open(DATABASE, private=True, single_link=True)
            stack.callback(os.close, target_fd)
            _header_origin(target_fd, origin)
            _companions(target_folder, DATABASE, allow_journals=recovery, state_folder=folder)
            pins.append((target, private_storage.file_identity(target_fd)[:2]))
        elif not recovery:
            try:
                target_dir = os.path.join(directory, 'duplum')
                target_folder = stack.enter_context(folder.folder('duplum', private=True, listing=True))
                lock = _lock(target_folder, target_dir, LOCK_FILE)
            except FileNotFoundError:
                pass
            else:
                stack.callback(private_storage.close_lock, lock)
                try:
                    partner = _status_partner(target_folder, os.path.join(target_dir, DATABASE),
                                              pins, stack, host, reader)
                except (OSError, sqlite3.Error):
                    # An unmarked H stays authoritative even if D is unreadable.
                    pass
        return stack, directory, host, partner, target, pins
    except BaseException:
        stack.close()
        raise


def _status_move_backup(directory, origin):
    try:
        with private_storage.open_folder(directory, private=True) as folder:
            with os.fdopen(folder.open('duplum-move.json', private=True, single_link=True), 'rb') as file:
                raw = file.read(1025)
        value = json.loads(raw.decode('utf-8'), object_pairs_hook=_pairs)
        backup = value['backup']
        if (len(raw) <= 1024 and type(value['version']) is int and value['version'] == 1
                and type(value['origin']) is int and value['origin'] == origin
                and isinstance(backup, str) and re.fullmatch(r'[0-9]{8}T[0-9]{6}Z-pre-move-[0-9a-f]{8}', backup)):
            return backup
    except (OSError, ValueError, TypeError, KeyError):
        pass
    return None


def status(host_state_dir, reader=CURRENT_READER):
    """Read-only status never repairs or recovers a journal."""
    stack, directory, host, partner, target, pins = _pair(host_state_dir, reader, recovery=False)
    with stack:
        _require_paths(pins)
        report = _report(host, partner if host is not None else None, reader)
        if partner is not None and partner['state'] == 'prepared':
            if host is None:
                report['move_row'] = 'E16'
            elif host['state'] == 'split':
                report['move_row'] = 'E32'
                backup = _status_move_backup(directory, host['origin'])
                if backup is not None:
                    report['backup'] = backup
        return report


def recover(host_state_dir, reader=CURRENT_READER):
    """Recover validated existing files on a private, structurally separate coordinator connection."""
    stack, directory, host, partner, target, pins = _pair(host_state_dir, reader, recovery=True)
    with stack:
        _require_paths(pins)
        db = _connect(os.path.join(directory, HOST_DATABASE))
        try:
            StorageOperations(db).attach_recovery_scope()
            schemas = ['main']
            if target is not None:
                StorageOperations(db).attach_partner(Path(target).as_uri() + '?mode=rw')
                schemas.append('duplum')
            _require_paths(pins)
            _delete_mode(db, schemas)
            _full_sync(db, schemas)
            StorageOperations(db).host_schema_count().fetchone()
            recovered_host = read_host_marker(db, reader)
            if target is None:
                if recovered_host is not None:
                    raise StorageError('marker', 'Duplum storage markers changed during recovery.')
                _require_paths(pins)
                return _report(None, reader=reader)
            StorageOperations(db).partner_schema_count().fetchone()
            recovered_partner = _read_meta(db, reader, 'duplum')
            _same_markers(recovered_host, recovered_partner)
            if recovered_host is None or recovered_host['origin'] != host['origin']:
                raise StorageError('origin', 'Duplum records do not match their origin.')
            if StorageOperations(db).partner_application_id().fetchone() != (host['origin'],):
                raise StorageError('origin', 'Duplum records do not match their origin.')
            _require_paths(pins)
            return _report(recovered_host, recovered_partner, reader)
        finally:
            db.close()


def check_split_schema(db, schema='main', *, host_schema=None, host_rows=None):
    """Validate before host tombstones; build 8 separately requires split state."""
    from duplum.production_schema import check_split_schema as check
    return check(db, schema, host_schema=host_schema, host_rows=host_rows)


def _host_lock_proof(folder, directory, host_lock_fd, *, missing_error=None):
    """Require both the exact host lock file and an already held lifetime lock."""
    try:
        if type(host_lock_fd) is not int or host_lock_fd < 0:
            raise ValueError()
        checked = folder.open(HOST_LOCK, private=True, single_link=True)
        try:
            expected = private_storage.file_identity(checked)[:2]
        finally:
            os.close(checked)
        if private_storage.file_identity(host_lock_fd)[:2] != expected:
            raise ValueError()
        probe = private_storage.open_private_rw(os.path.join(directory, HOST_LOCK))
        try:
            if private_storage.file_identity(probe)[:2] != expected:
                raise ValueError()
            if private_storage.try_lock(probe):
                raise ValueError()
            if not private_storage.lock_is_held(host_lock_fd):
                raise ValueError()
        finally:
            private_storage.close_lock(probe)
    except (OSError, ValueError, TypeError) as error:
        if missing_error is not None and isinstance(error, FileNotFoundError):
            raise missing_error from error
        raise StorageError('host_lock', 'Host lifetime lock is required for preparation.') from None


def _preparation_entries(folder, *, names=None):
    allowed = {LOCK_FILE, PREPARING_DATABASE, PREPARING_ORIGIN, PREPARING_JOURNAL}
    names = set(folder.names() if names is None else names)
    if names - allowed:
        raise StorageError('preparation_entries', 'Duplum preparation has unrelated files.')
    identities = {}
    for name in names:
        if private_storage.WIN and name == PREPARING_JOURNAL:
            fd = _private_companion(folder, name)
        else:
            fd = folder.open(name, private=True, single_link=True)
        try:
            identities[name] = private_storage.file_identity(fd)[:2]
        finally:
            os.close(fd)
    return identities


def _same_windows_preparation_journal(fd, identity):
    if private_storage.file_identity(fd)[:2] != identity:
        return False
    handle = private_storage._win_handle_of(fd)
    private_storage._win_kind(private_storage._win_facts(handle), False, 'file', single_link=True)
    private_storage._win_companion_check(handle)
    return True


def _discard_preparation(folder, *, names=None):
    identities = _preparation_entries(folder, names=names)
    removed = False
    # A crash after the database unlink can leave only its journal. Remove that
    # exact checked name last; none of these untrusted temporary files is opened
    # through SQLite or recovered.
    for name in (PREPARING_DATABASE, PREPARING_ORIGIN, PREPARING_JOURNAL):
        if name not in identities:
            continue
        if private_storage.WIN and name == PREPARING_JOURNAL:
            outcome = folder.remove(name, lambda fd: _same_windows_preparation_journal(fd, identities[name]))
        else:
            outcome = folder.remove(name, lambda fd: private_storage.file_identity(fd)[:2] == identities[name])
        if outcome not in ('removed', 'absent'):
            raise StorageError('changed', 'Duplum preparation changed while discarding.')
        removed = True
    if removed:
        folder.sync()
    return removed


def _preparation_scope(host_state_dir, host_lock_fd, create):
    """Acquire only the prepared file's lock, while holding the caller's host lock proof."""
    @contextmanager
    def scope():
        directory = _canonical(host_state_dir)
        with private_storage.open_folder(directory, private=True, listing=True, writable=True, alone=True) as host:
            _host_lock_proof(host, directory, host_lock_fd)
            try:
                folder = host.folder('duplum', private=True, listing=True, writable=True)
            except FileNotFoundError:
                if not create:
                    yield None
                    return
                host.mkdir('duplum')
                folder = host.folder('duplum', private=True, listing=True, writable=True)
            with folder:
                # A previous creator may have died before flushing this entry.
                host.sync()
                _preparation_entries(folder)
                fd = folder.open_or_create(LOCK_FILE)
                try:
                    if not private_storage.try_lock(fd):
                        raise StorageError('locked', 'Duplum storage is already in use.')
                    folder.sync()
                    yield folder
                finally:
                    private_storage.close_lock(fd)
    return scope()


def discard_stale_preparation(host_state_dir, *, host_lock_fd):
    """Discard checked exact temporary names, deleting their journal last."""
    with _preparation_scope(host_state_dir, host_lock_fd, False) as folder:
        return _discard_preparation(folder) if folder is not None else False


@contextmanager
def _private_creation_mask():
    old_mask = os.umask(0o077)
    try:
        yield
    finally:
        os.umask(old_mask)


def prepare_production(host_state_dir, *, host_lock_fd):
    """Prepare D-born records only; never open, attach or mark the host database."""
    with _private_creation_mask(), _preparation_scope(host_state_dir, host_lock_fd, True) as folder:
        return _prepare_locked(folder)


def _prepare_locked(folder, *, names=None):
    """Build the staging layout under the held D lock and private creation mask."""
    import secrets
    from duplum.peer_bridge import transaction
    _discard_preparation(folder, names=names)
    created = folder.create(PREPARING_DATABASE)
    try:
        identity = private_storage.file_identity(created)[:2]
    finally:
        os.close(created)
    path = os.path.join(folder.path, PREPARING_DATABASE)
    fd = private_storage.open_private_rw(path)
    try:
        if private_storage.file_identity(fd)[:2] != identity:
            raise StorageError('changed', 'Duplum preparation changed while opening.')
        with closing(_connect(path)) as db:
            if private_storage.path_identity(path) != identity:
                raise StorageError('changed', 'Duplum preparation changed while opening.')
            StorageOperations(db).secure_delete_on()
            _delete_mode(db)
            _full_sync(db)
            _fullfsync(db)
            origin = secrets.randbelow(2 ** 31 - 1) + 1
            with transaction(db):
                operations = StorageOperations(db)
                operations.set_application_id(origin)
                for name in BORN_TABLE_SQL:
                    operations.create_born_table(name)
                operations.install_binding_triggers()
                operations.insert_meta(origin)
            if private_storage.path_identity(path) != identity:
                raise StorageError('changed', 'Duplum preparation changed while writing.')
        os.fsync(fd)
    finally:
        os.close(fd)
    raw = (json.dumps(dict(version=FORMAT_VERSION, origin=origin), sort_keys=True) + '\n').encode('utf-8')
    with os.fdopen(folder.create(PREPARING_ORIGIN), 'wb') as marker:
        marker.write(raw)
        marker.flush()
        os.fsync(marker.fileno())
    folder.sync()
    return dict(origin=origin, database=PREPARING_DATABASE, origin_file=PREPARING_ORIGIN)


@contextmanager
def check_pair_offline(state_dir, reader=CURRENT_READER):
    """Pin the complete backup cohort and hold all existing locks without writes."""
    from duplum import backup_layout as layout
    from duplum import backup_files as backup_io, backup_namespace as native_backup
    stack = ExitStack()
    files, identities, paths, folder_pins = {}, {}, [], []
    running, lock_pins = [], []

    def pin(parent, leaf, relative, *, borrowed=None):
        fd = parent.open(leaf, private=True, single_link=True) if borrowed is None else borrowed
        if borrowed is None:stack.callback(os.close, fd)
        files[relative] = fd
        identities[relative] = private_storage.file_identity(fd)
        paths.append((os.path.join(directory, *relative.split('/')), identities[relative][:2]))
        return fd

    def hold_lock(parent, leaf, program):
        checked = parent.open(leaf, private=True, single_link=True)
        try:
            identity = private_storage.file_identity(checked)
            fd = private_storage.open_private_rw(os.path.join(parent.path, leaf))
        finally:
            os.close(checked)
        stack.callback(private_storage.close_lock, fd)
        if private_storage.file_identity(fd) != identity:
            raise StorageError('changed', 'Backup source changed.')
        if not private_storage.try_lock(fd) and program not in running:
            running.append(program)
        lock_pins.append((parent, leaf, fd, identity))
        return fd

    def native_lock(parent, leaf, program):
        fd = hold_lock(parent, leaf, program)
        if running:
            error = StorageError('running', 'Backup source is running.')
            error.running = tuple(running)
            raise error
        return fd

    def database_ready(parent, leaf, fd, program):
        if any(name.startswith(leaf + '-') for name in parent.names()):
            error = StorageError('journal', 'Backup source was not closed cleanly.')
            error.program = program
            raise error
        os.lseek(fd, 0, os.SEEK_SET)
        header = os.read(fd, 100)
        if len(header) != 100 or header[:16] != b'SQLite format 3\0':
            raise StorageError('marker', 'Backup source markers are unavailable.')
        if header[18:20] != b'\x01\x01':
            error = StorageError('journal', 'Backup source was not closed cleanly.')
            error.program = program
            raise error
        os.lseek(fd, 0, os.SEEK_SET)

    def require_names():
        _require_paths(paths)
        for parent, name, held in folder_pins:
            if not os.path.samestat(parent.child_stat(name), held.stat()):
                raise StorageError('changed', 'Backup source changed.')

    try:
        directory = _canonical(state_dir)
        folder = stack.enter_context(private_storage.open_folder(directory, private=True, listing=True, alone=True))
        hold_lock(folder, HOST_LOCK, 'Motet')

        def refuse_running(probe_partner=False, probe_attachments=False):
            # Busy source data may be torn: inspect only existing lock metadata.
            probes = []
            if probe_partner:
                probes.append(('duplum', LOCK_FILE, 'Duplum'))
            if probe_attachments:
                probes.append((layout.ATTACHMENT_DIRECTORY, layout.WRITER_LOCK, 'Motet'))
            for child, lock_name, program in probes:
                try:
                    held = stack.enter_context(folder.folder(child, private=True))
                    hold_lock(held, lock_name, program)
                except OSError:
                    pass
            error = StorageError('running', 'Backup source is running.')
            error.running = tuple(running)
            raise error

        if running:
            refuse_running(probe_partner=True, probe_attachments=True)
        host_fd = pin(folder, HOST_DATABASE, HOST_DATABASE)
        host = read_host_header(host_fd, reader)
        partner = None
        if host is not None:
            partner_folder = stack.enter_context(folder.folder('duplum', private=True, listing=True))
            folder_pins.append((folder, 'duplum', partner_folder))
            hold_lock(partner_folder, LOCK_FILE, 'Duplum')
            if running:
                refuse_running(probe_attachments=True)
        attachments = stack.enter_context(folder.folder(layout.ATTACHMENT_DIRECTORY, private=True, listing=True))
        folder_pins.append((folder, layout.ATTACHMENT_DIRECTORY, attachments))
        hold_lock(attachments, layout.WRITER_LOCK, 'Motet')
        if running:
            refuse_running()
        if host is not None:
            partner_fd = pin(partner_folder, DATABASE, 'duplum/' + DATABASE)
            pin(partner_folder, ORIGIN_FILE, 'duplum/' + ORIGIN_FILE)
        ledger_fd = pin(attachments, layout.LEDGER, layout.LEDGER_PATH)
        objects = stack.enter_context(attachments.folder(layout.OBJECTS, private=True, listing=True))
        folder_pins.append((attachments, layout.OBJECTS, objects))
        native = native_backup.Capture(folder, stack, pin, native_lock).acquire()
        database_ready(folder, HOST_DATABASE, host_fd, 'Motet')
        database_ready(attachments, layout.LEDGER, ledger_fd, 'Motet')
        if host is not None:
            database_ready(partner_folder, DATABASE, partner_fd, 'Duplum')
            origin = _origin(partner_folder)
            if origin != host['origin']:
                raise StorageError('origin', 'Duplum records do not match their origin.')
            _header_origin(partner_fd, origin)
            require_names()
            with closing(_connect(os.path.join(directory, 'duplum', DATABASE), readonly=True, immutable=True)) as db:
                partner = _read_meta(db, reader)
            if partner['origin'] != origin:
                raise StorageError('origin', 'Duplum records do not match their origin.')
            _same_markers(host, partner)
        require_names()
        with closing(_connect(os.path.join(directory, HOST_DATABASE), readonly=True, immutable=True)) as db:
            _delete_mode(db)
            _same_markers(host, read_host_marker(db, reader))
            native.classify(StorageOperations(db).backup_native_signal().fetchone() is not None)
        databases = {HOST_DATABASE, layout.LEDGER_PATH} | native.databases
        if host is not None:
            databases.add('duplum/' + DATABASE)
        for relative in native.databases:
            parent = native.managed if relative.startswith(layout.MANAGED + '/') else native.new_chat
            database_ready(parent, relative.rsplit('/', 1)[-1], files[relative], 'Motet')
            with closing(_connect(os.path.join(directory, *relative.split('/')), readonly=True, immutable=True)) as db:
                _delete_mode(db)
        files.update(native.references)
        identities.update({relative: ref.identity for relative, ref in native.references.items()})
        digests = {}
        for relative, reference in files.items():
            with ExitStack() as opened:
                fd = backup_io.open_ref(reference, opened)
                digests[relative] = backup_io.digest(fd)
        require_names()
        directories = {'': folder, layout.ATTACHMENT_DIRECTORY: attachments, layout.OBJECTS_PATH: objects}
        if host is not None:
            directories['duplum'] = partner_folder
        directories.update(native.directories)
        cohort = {'files': files, 'report': _report(host, partner, reader), 'objects': objects,
                  'identities': identities, 'folder': folder, '_offline_active': True,
                  'directories': directories, 'locks': native.locks, 'databases': databases,
                  'skipped': native.skipped}

        def verify():
            if not cohort['_offline_active']:
                raise StorageError('changed', 'Backup source scope ended.')
            try:
                require_names()
                native.verify()
                for parent, leaf, fd, identity in lock_pins:
                    if private_storage.file_identity(fd) != identity:
                        raise StorageError('changed', 'Backup source changed.')
                    checked = parent.open(leaf, private=True, single_link=True)
                    try:
                        if private_storage.file_identity(checked) != identity:
                            raise StorageError('changed', 'Backup source changed.')
                    finally:
                        os.close(checked)
                for relative, reference in files.items():
                    with ExitStack() as opened:
                        fd = backup_io.open_ref(reference, opened)
                        if (private_storage.file_identity(fd) != identities[relative]
                                or backup_io.digest(fd) != digests[relative]):
                            raise StorageError('changed', 'Backup source changed.')
                        if relative in databases:
                            parent = (folder if relative == HOST_DATABASE else attachments if relative == layout.LEDGER_PATH
                                      else partner_folder if relative == 'duplum/' + DATABASE
                                      else native.managed if relative.startswith(layout.MANAGED + '/') else native.new_chat)
                            database_ready(parent, relative.rsplit('/', 1)[-1], fd,
                                           'Duplum' if relative == 'duplum/' + DATABASE else 'Motet')
            except native_backup.CaptureError as error:
                converted = StorageError(error.kind, 'Backup source changed.')
                for key, value in error.details.items():setattr(converted, key, value)
                raise converted from None
            except StorageError:
                raise
            except OSError:
                raise StorageError('changed', 'Backup source changed.') from None
        cohort['verify'] = verify
        verify()
        for reference in files.values():
            if isinstance(reference, int):os.lseek(reference, 0, os.SEEK_SET)
    except native_backup.CaptureError as error:
        stack.close()
        converted = StorageError(error.kind, 'Backup attachment records are incomplete.')
        for key, value in error.details.items():setattr(converted, key, value)
        raise converted from None
    except StorageError:
        stack.close()
        raise
    except FileNotFoundError:
        stack.close()
        raise StorageError('missing', 'Backup source files are unavailable.') from None
    except OSError:
        stack.close()
        raise StorageError('verification', 'Backup source files could not be checked safely.') from None
    except sqlite3.Error:
        stack.close()
        raise StorageError('marker', 'Backup source markers are unavailable.') from None
    except BaseException:
        stack.close()
        raise
    try:
        yield cohort
        verify()
    finally:
        cohort['_offline_active'] = False
        stack.close()
