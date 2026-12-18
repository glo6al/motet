"""Opt-in local evidence archive. No native-log reading, network, or import-time I/O.

Only projected prose and structural facts cross this boundary. Defensive redaction
cannot identify every secret in arbitrary prose. Source logs and OS backups are
outside this archive's deletion boundary.
"""
import collections
import hashlib
import hmac
import json
import math
import os
import pathlib
import re
import secrets
import shutil
import sqlite3
import stat
import threading
import tempfile
import time
from officer_history import OfficerHistoryMixin
from officer_window import OfficerWindowMixin
# The Windows access-list check lives in the shared private-storage layer; this name is kept for callers and tests.
from private_storage import windows_security as _windows_security

DEFAULTS = dict(enabled=False, paused=False, retention_days=30,
                excluded_chats=[], excluded_projects=[])
LIMITS = dict(queue=256, events=800000, records=1600000, bytes=1024 * 1024 * 1024,
              batch_bytes=32768, projections=32, prose_bytes=2048, fallback_rows=1000)
# A full archive makes room from its oldest end instead of stopping. It drops the oldest source records until this
# share of each limit (size, events, records) is free again, and records one coverage gap with this reason.
ROOM_MARGIN = 0.1
ROOM_GAP = 'oldest_dropped_storage_full'
# A rollback journal plus a disk-backed VACUUM copy, with headroom for FTS
# merging and temporary sort files. This is free space in addition to the DB.
DISK_RESERVE_FACTOR = 3
# A query can inspect fewer candidates than its work allowance. Keep the
# request-local population bounded even when admission permits a whole archive.
EVIDENCE_ROWS = 50000
ROOM_RECORDS = 4096
HEX = re.compile(r'[0-9a-f]{64}\Z')
CHAT = re.compile(r'[xcka]:[A-Za-z0-9_.:-]{1,196}\Z')
KINDS = frozenset(('message', 'user', 'say', 'operation', 'read', 'write', 'edit',
                   'patch', 'run', 'search', 'web', 'tool', 'result', 'turn_start',
                   'turn_end', 'compact', 'queued', 'dequeued', 'waiting', 'ask',
                   'task', 'task_upd', 'spawn', 'assign', 'see'))
OPERATIONS = frozenset(('', 'read', 'write', 'edit', 'patch', 'run', 'search', 'web',
                        'tool', 'spawn', 'task', 'delete', 'check', 'compact', 'see'))
CANDIDATE_KEYS = frozenset(('kind', 'role', 'text', 'operation', 'operation_id',
                           'phase', 'outcome', 'file_ref', 'chat_name', 'project_name', 'source', 'certainty', 'attribution'))
# Who wrote a user-role message (src/attribution.py). '' is a row saved before attributions were recorded.
ATTRIBUTIONS = frozenset(('motet_delivery', 'agent_message', 'automatic', 'voice', 'unverified_user',
                          'unverified_user/exec_prompt', 'unverified_user/question_reply'))
# 5 added events.attribution. Motet 0.1.0 writes schema 4 with 21 positional event values, so it must never see a
# version-4 label on a 22-column table: it would open, then fail every write. 0.1.0 refuses any version above 4.
SCHEMA_VERSION = 5
EVENT_COLUMNS = ('id,record_key,slot,provider,chat_id,chat_name,project_id,project_name,source_ts,observed_ts,time_basis,'
                 'kind,role,text,operation,operation_id,phase,outcome,file_ref,redacted,certainty,attribution')
SECRET = re.compile(r'(?i)(?:\b(?:api[_-]?key|password|passwd|secret|access[_-]?token|authorization)[\"\']?\s*[:=]|\bBearer\s+\S+|sk-(?:ant-)?[\w-]{12,}|gh[pousr]_[\w]{20,}|AKIA[A-Z0-9]{16}|-----BEGIN [^-]*PRIVATE KEY-----)')
MACHINE = re.compile(r'<(?:task-notification|system-reminder|environment_context|tool_result|svg|html|script)\b', re.I)
LOCAL_CAPABILITY = re.compile(r'(?i)(?:https?://(?:localhost|127(?:\.\d{1,3}){3}|\[::1\])(?::\d+)?(?:[^\s<>]*)|(?<![\w:/])/?fs/[^\s<>]+)')



def _plain(row):
    """A saved event as a dict. A row saved before attributions were recorded reads exactly as it did then, so
    source proofs made from it stay valid."""
    value = dict(row)
    if value.get('attribution') == '':
        del value['attribution']
    return value


def _sqlite_full(error):
    """SQLite ran out of room: SQLITE_FULL (13). Python 3.9 and 3.10 carry no error code, only SQLite's fixed phrase."""
    return isinstance(error, sqlite3.OperationalError) and (
        getattr(error, 'sqlite_errorcode', None) == 13 or 'database or disk is full' in str(error))


def _finite(value):
    return isinstance(value, (int, float)) and not isinstance(value, bool) and math.isfinite(value) and value > 0


def _text(value, maximum=120):
    if not isinstance(value, str) or len(value) > maximum or any(ord(c) < 32 for c in value):
        return ''
    try:
        value.encode('utf-8')
    except UnicodeError:
        return ''
    if SECRET.search(value) or MACHINE.search(value) or LOCAL_CAPABILITY.search(value):
        return ''
    return value.strip()


def _prose(value, maximum):
    if not isinstance(value, str) or len(value.encode('utf-8', 'replace')) > 16384:
        return '[content omitted]', True
    if SECRET.search(value) or MACHINE.search(value) or value.lstrip().startswith(('{', '[')):
        return '[content omitted]', True
    clean = LOCAL_CAPABILITY.sub('[local link omitted]', value)
    clean = re.sub(r'```[\s\S]*?(?:```|\Z)|~~~[\s\S]*?(?:~~~|\Z)', '[code omitted]', clean)
    clean = re.sub(r'`[^`\n]*`', '[code omitted]', clean)
    clean = re.sub(r'https?://[^\s/@]+(?::[^\s/@]*)?@\S+', '[credentialed URL omitted]', clean, flags=re.I)
    clean = re.sub(r'(?m)^(?:diff --git|@@|\+\+\+|--- |[+-]).*$', '[diff omitted]', clean)
    clean = re.sub(r'(?<!\w)(?:[A-Za-z]:[\\/]|(?<![\w:/])/(?!/)|\\\\)[^\s<>]*', '[path omitted]', clean)
    clean = ''.join(c for c in clean if ord(c) >= 32 or c in '\n\t').strip()
    clean = clean.encode('utf-8', 'replace').decode('utf-8')
    encoded = clean.encode('utf-8')
    if len(encoded) > maximum:
        clean = encoded[:maximum].decode('utf-8', 'ignore')
    return clean, clean != value


def _relative(value):
    if not isinstance(value, str) or not value or len(value) > 300 or SECRET.search(value) or LOCAL_CAPABILITY.search(value):
        return ''
    try:
        value.encode('utf-8')
    except UnicodeError:
        return ''
    value = value.replace('\\', '/')
    if value.startswith(('/', '~')) or ':' in value or any(x in ('', '.', '..') for x in value.split('/')) or any(ord(c) < 32 for c in value):
        return ''
    return value


def _error_summary(error, step):
    """Why the writer stopped, for diagnosing it later: the exception's type, its SQLite error name (Python 3.11+),
    errno and Windows error code, and the step as a fixed word (write, verify, commit, room, gap, purge). Never record
    content or a file path: a system OSError's message can name its file, so only the codes are kept; the message
    is kept only for SQLite's own fixed phrases and for this module's own OSError and OverflowError reasons, which
    carry neither. At most 300 characters, on one line. Internal: shown by no page, route or archive row."""
    parts = [type(error).__name__]
    if getattr(error, 'sqlite_errorname', None):
        parts.append(str(error.sqlite_errorname))
    for label in ('errno', 'winerror'):
        if getattr(error, label, None) is not None:
            parts.append('%s %s' % (label, getattr(error, label)))
    summary = ' '.join(parts) + ' in ' + step
    own = isinstance(error, OverflowError) or (isinstance(error, OSError) and error.errno is None
                                                and error.filename is None and len(error.args) == 1)
    if isinstance(error, sqlite3.Error) or own:
        summary += ': ' + str(error)
    return ' '.join(summary.split())[:300]


class UnsupportedArchiveVersion(ValueError):
    """The archive was written by a newer Motet. It is left exactly as it is: nothing is read further or written."""
    reason = 'archive_from_newer_motet'


class ArchiveRecoveryPending(ValueError):
    """The archive's `-wal` file holds changes not yet in the main file. This build never writes in WAL mode, so a newer
    or other program wrote them; opening it here would fold them in. It is left exactly as it is."""
    reason = 'archive_recovery_pending'


class StorageReserveShort(OSError):
    """The disk has less free space than the maintenance reserve. Room is never made then: nothing is dropped, and
    recording stops (or the archive stays closed) until the disk has room."""
    reason = 'storage_full_or_unavailable'


class DeckLog(OfficerHistoryMixin, OfficerWindowMixin):
    def __init__(self, state_dir, *, clock=time.time, limits=None, pending_window=None):
        self.clock, self.limits = clock, dict(LIMITS, **(limits or {}))
        self.path = os.path.join(os.path.abspath(state_dir), 'deck-log.sqlite3')
        self.root = os.path.dirname(self.path)
        self.lock = threading.RLock()
        # Controls wait on the same recursive lock, avoiding lock-order inversion
        # for callers that already own it. Readers may enter between room chunks.
        self._room_changed = threading.Condition(self.lock)
        self._making_room = False
        self._room_owner = None
        self.wake = threading.Condition(threading.RLock())
        self.inflight = 0
        self.queue = collections.deque()
        self.settings = dict(DEFAULTS)
        self.epoch = secrets.token_hex(16)
        self.active = False
        self.available = False
        self.reason = ''
        self.fts = False
        self.closed = False
        self.db = None
        self.window_db = None
        # A process restart has no restored engine question. Only an actual
        # surviving pending token can retain a hold across a storage reopen.
        pending_key = self._window_hold_key(pending_window)
        self._window_holds = {pending_key} if pending_key is not None else set()
        self.window_path = os.path.join(self.root, 'officer-window.sqlite3')
        self.key = secrets.token_bytes(32)
        self.dropped = 0
        self.last_gap = ''
        self.last_error = None        # why the writer last stopped (_error_summary); internal, for diagnosis
        self._writer_step = 'write'
        self.last_purge = self.clock()
        self.thread = None
        self.erasure_observer = None
        self._erasure_pending = None
        self._evidence_store = None
        self._committed_erasure = None
        if os.path.lexists(self.path):
            self._initialize()
        else:
            try:
                if os.path.lexists(self.root):
                    self._private(self.root, True)
                self.available = True
            except OSError:
                self.reason = 'private_storage_unavailable'

    def _initialize(self):
        try:
            self._private_open()
            try:
                self._schema()
            except sqlite3.OperationalError as error:
                # _schema made room before the upgrade. If the upgrade still ran short, make twice that and run it again.
                if not self._archive_full(error):
                    raise
                self._room_before_upgrade(2 * ROOM_MARGIN)
                self._schema()
            self.available = True
            self._purge()
            self._gap('offline_or_not_recording')
            self.thread = threading.Thread(target=self._writer, name='deck-log-writer', daemon=True)
            self.thread.start()
        except (OSError, sqlite3.Error, ValueError, TypeError) as error:
            self.available = False
            # Only the two archive refusals name their own reason; a private-storage refusal (which carries a Windows
            # access-list reason of its own) stays the general storage reason the page and tests know.
            self.reason = (error.reason if isinstance(error, (UnsupportedArchiveVersion, ArchiveRecoveryPending))
                           else 'private_storage_unavailable')
            if _sqlite_full(error) or isinstance(error, StorageReserveShort):
                # Room could not be made (or the disk itself is full). That is not a storage permission problem.
                self.reason = 'storage_full_or_unavailable'
            if self.db:
                self.db.close()
                self.db = None

    def _private(self, path, directory=False):
        st = os.lstat(path)
        if stat.S_ISLNK(st.st_mode) or getattr(st, 'st_file_attributes', 0) & 0x400:
            raise OSError('linked storage')
        if directory != stat.S_ISDIR(st.st_mode) or (not directory and (not stat.S_ISREG(st.st_mode) or st.st_nlink != 1)):
            raise OSError('invalid storage')
        if os.name == 'nt':
            _windows_security(path, directory)
        elif st.st_uid != os.getuid() or stat.S_IMODE(st.st_mode) != (0o700 if directory else 0o600):
            raise OSError('nonprivate storage')
        return st.st_dev, st.st_ino

    def _unlinked_ancestors(self):
        ancestor = os.path.dirname(self.root)
        while ancestor != os.path.dirname(ancestor):
            st = os.lstat(ancestor)
            if stat.S_ISLNK(st.st_mode) or getattr(st, 'st_file_attributes', 0) & 0x400:
                raise OSError('linked storage parent')
            ancestor = os.path.dirname(ancestor)

    def _fresh_storage(self):
        """Read-only: Memory could open its storage here, and no archive exists yet."""
        try:
            self._unlinked_ancestors()
            if os.path.lexists(self.root):
                self._private(self.root, True)
            return not os.path.lexists(self.path)
        except OSError:
            return False

    def _private_open(self):
        self._unlinked_ancestors()
        if not os.path.lexists(self.root):
            if os.name == 'nt':
                _windows_security(self.root, True, True)
            else:
                os.mkdir(self.root, 0o700)
        self.root_identity = self._private(self.root, True)
        if not os.path.lexists(self.path):
            if os.name == 'nt':
                _windows_security(self.path, False, True)
            else:
                fd = os.open(self.path, os.O_RDWR | os.O_CREAT | os.O_EXCL | getattr(os, 'O_NOFOLLOW', 0), 0o600)
                os.close(fd)
        self.file_identity = self._private(self.path)
        self._probe_version()
        self.db = sqlite3.connect(self.path, timeout=0.1, check_same_thread=False)
        self._verify()      # the file opened for writing is still the one checked and probed
        self.db.row_factory = sqlite3.Row
        # Connection-only settings. The persistent journal mode is set in _schema, once the version is supported.
        self.db.execute('PRAGMA foreign_keys=ON')
        self.db.execute('PRAGMA secure_delete=ON')
        self.db.execute('PRAGMA temp_store=FILE')
        self.db.execute('PRAGMA max_page_count=%d' % max(32, self.limits['bytes'] // self.db.execute('PRAGMA page_size').fetchone()[0]))

    def _verify(self):
        if self._private(self.root, True) != self.root_identity or self._private(self.path) != self.file_identity:
            raise OSError('storage replaced')
        for suffix in ('-journal', '-wal', '-shm'):
            if os.path.lexists(self.path + suffix):
                self._private(self.path + suffix)

    def _probe_version(self):
        """Before the writable open: refuse an archive from a newer Motet, or one with changes waiting in a `-wal` file,
        without writing a byte. The probe is SQLite's immutable read-only open: no locks, no sidecar files, no
        recovery, the main file only. If it cannot read the version (a crash left a hot rollback journal that must be
        rolled back first, say), the writable open recovers the archive as any SQLite reader would, and _schema checks
        the version again before setting anything persistent."""
        try:
            waiting = os.lstat(self.path + '-wal').st_size > 0
        except FileNotFoundError:
            waiting = False
        probe = None
        try:
            probe = sqlite3.connect(pathlib.Path(self.path).as_uri() + '?mode=ro&immutable=1', uri=True)
            self._stored_version(probe)
        except UnsupportedArchiveVersion:
            raise
        except (sqlite3.Error, ValueError, TypeError):
            pass    # unreadable, or torn mid-commit: the writable open recovers it and checks the version again
        finally:
            if probe is not None:
                probe.close()
        if waiting:
            raise ArchiveRecoveryPending('archive has changes waiting in its -wal file')

    def _stored_version(self, db=None):
        """Read-only: the archive's schema version before anything is created or changed. A missing settings table or
        version is an archive from before versions were recorded (1)."""
        db = self.db if db is None else db
        if not db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='settings'").fetchone():
            return 1
        row = db.execute("SELECT value FROM settings WHERE key='schema_version'").fetchone()
        version = json.loads(row[0]) if row else 1
        if type(version) is not int or version < 1:
            raise ValueError('invalid archive schema')
        if version > SCHEMA_VERSION:
            raise UnsupportedArchiveVersion('archive schema %d is newer than this build supports' % version)
        return version

    def _schema(self):
        self._stored_version()
        self.db.execute('PRAGMA journal_mode=DELETE')
        self._room_before_upgrade()
        self.db.executescript('''
        CREATE TABLE IF NOT EXISTS settings(key TEXT PRIMARY KEY,value TEXT NOT NULL);
        CREATE TABLE IF NOT EXISTS source_records(key TEXT PRIMARY KEY,stream TEXT NOT NULL,chat_id TEXT NOT NULL,project_id TEXT NOT NULL,source_ts REAL NOT NULL,observed_ts REAL NOT NULL,age_ts REAL NOT NULL);
        CREATE TABLE IF NOT EXISTS events(id TEXT PRIMARY KEY,record_key TEXT NOT NULL REFERENCES source_records(key) ON DELETE CASCADE,slot TEXT NOT NULL,provider TEXT NOT NULL,chat_id TEXT NOT NULL,chat_name TEXT NOT NULL,project_id TEXT NOT NULL,project_name TEXT NOT NULL,source_ts REAL NOT NULL,observed_ts REAL NOT NULL,time_basis TEXT NOT NULL,kind TEXT NOT NULL,role TEXT NOT NULL,text TEXT NOT NULL,operation TEXT NOT NULL,operation_id TEXT NOT NULL,phase TEXT NOT NULL,outcome TEXT NOT NULL,file_ref TEXT NOT NULL,redacted INTEGER NOT NULL,certainty TEXT NOT NULL DEFAULT 'recorded',attribution TEXT NOT NULL DEFAULT '');
        CREATE INDEX IF NOT EXISTS events_time ON events(source_ts,id);
        CREATE INDEX IF NOT EXISTS events_scope ON events(chat_id,project_id);
        CREATE TABLE IF NOT EXISTS erased_records(key TEXT PRIMARY KEY);
        CREATE TABLE IF NOT EXISTS erase_floors(scope TEXT PRIMARY KEY,cutoff REAL NOT NULL);
        CREATE TABLE IF NOT EXISTS coverage(id INTEGER PRIMARY KEY,reason TEXT NOT NULL,started REAL NOT NULL,ended REAL NOT NULL,count INTEGER NOT NULL);
        ''')
        existing = {r['key']: json.loads(r['value']) for r in self.db.execute('SELECT * FROM settings')}
        if existing.get('schema_version', 1) not in range(1, SCHEMA_VERSION + 1):
            raise ValueError('unsupported archive schema')
        if existing.get('schema_version') != SCHEMA_VERSION:
            # Label first, in its own commit: each ALTER below commits at once, so an upgrade stopped part-way must
            # leave a version 0.1.0 refuses, never a 22-column table still labelled 4. This build adds any missing
            # column on its next open whatever the label says.
            self._save_setting('schema_version', SCHEMA_VERSION)
            self.db.commit()
        if 'certainty' not in {r[1] for r in self.db.execute('PRAGMA table_info(events)')}:
            self.db.execute("ALTER TABLE events ADD COLUMN certainty TEXT NOT NULL DEFAULT 'recorded'")
        if 'attribution' not in {r[1] for r in self.db.execute('PRAGMA table_info(events)')}:
            # Additive: rows saved earlier keep '' (not recorded), which readers never treat as more than unverified.
            self.db.execute("ALTER TABLE events ADD COLUMN attribution TEXT NOT NULL DEFAULT ''")
        # A separate table preserves old event/source insert contracts and IDs.
        # AUTOINCREMENT survives deletion, VACUUM and reopening; source time is not an ingest fence.
        self.db.execute('CREATE TABLE IF NOT EXISTS event_ingest(seq INTEGER PRIMARY KEY AUTOINCREMENT,event_id TEXT UNIQUE NOT NULL)')
        self.db.execute('INSERT INTO event_ingest(event_id) SELECT e.id FROM events e WHERE NOT EXISTS (SELECT 1 FROM event_ingest i WHERE i.event_id=e.id) ORDER BY e.observed_ts,e.source_ts,e.id')
        self.db.execute('CREATE INDEX IF NOT EXISTS events_operation ON events(chat_id,operation_id)')
        generation = existing.get('erasure_generation', 0)
        if type(generation) is not int or generation < 0:
            raise ValueError('invalid erasure generation')
        self._save_setting('erasure_generation', generation)
        self._save_setting('schema_version', SCHEMA_VERSION)
        self._officer_schema()
        for key in DEFAULTS:
            if key in existing:
                self.settings[key] = existing[key]
        self._validate_settings(self.settings)
        self.key = bytes.fromhex(existing.get('identity_key', self.key.hex()))
        if len(self.key) != 32:
            raise ValueError('invalid archive identity')
        self._evidence_store = hmac.new(self.key,b'officer-evidence-store',hashlib.sha256).hexdigest()
        self._committed_erasure = generation
        self._save_setting('identity_key', self.key.hex())
        for key, value in self.settings.items():
            self._save_setting(key, value)
        try:
            if self.limits.get('fts', True):
                self.db.execute('CREATE VIRTUAL TABLE IF NOT EXISTS event_fts USING fts5(id UNINDEXED,text)')
                self.fts = True
        except sqlite3.OperationalError:
            self.fts = False
        self.db.commit()

    def _save_setting(self, key, value):
        self.db.execute('INSERT OR REPLACE INTO settings VALUES (?,?)', (key, json.dumps(value)))

    def _room_before_upgrade(self, margin=ROOM_MARGIN):
        """Before the upgrade writes anything, an archive at its size limit gets room, so the upgrade cannot fail for
        lack of it. The version is already checked. Only tables every schema has had are needed, and the stored
        settings must be valid before anything is removed."""
        used, maximum = self._pages()
        if used <= maximum * (1 - margin):
            return
        tables = self._tables()
        if not {'settings', 'source_records', 'events'} <= tables:
            return
        stored = {r[0]: json.loads(r[1]) for r in self.db.execute('SELECT key,value FROM settings')}
        settings = dict(DEFAULTS, **{key: stored[key] for key in DEFAULTS if key in stored})
        self._validate_settings(settings)
        self.settings = settings
        self.fts = bool('event_fts' in tables and self.limits.get('fts', True))
        self._make_room(margin=margin)

    def _tables(self):
        return {r[0] for r in self.db.execute("SELECT name FROM sqlite_master WHERE type='table'")}

    def _pages(self):
        """Pages in use (free pages are reused before the file grows) and the most the archive may have."""
        count, free, maximum = (self.db.execute('PRAGMA ' + name).fetchone()[0]
                                for name in ('page_count', 'freelist_count', 'max_page_count'))
        return count - free, maximum

    def _rollback(self):
        self.db.rollback()
        self._erasure_pending = None    # an erasure rolled back was never committed, so it is never announced

    def _archive_full(self, error):
        """Roll back, then say whether SQLite ran out of room because the archive met its own size limit. A disk with
        less free space than the maintenance reserve is a full disk however
        full the archive is, and a full disk never drops history. Only when free space cannot be read does an archive
        close to its limit count."""
        if not _sqlite_full(error) or self.db is None:
            return False
        self._rollback()
        reserve = self._disk_reserve(self.limits['bytes'])
        if reserve is not None:
            return reserve
        used, maximum = self._pages()
        return used > maximum * (1 - ROOM_MARGIN)

    def _disk_reserve(self, size):
        """Reserve 3x size beyond the DB for journals, VACUUM and temporary work.

        SQLite may use another volume for temporary files: require 2x there too.
        On POSIX these are SQLite's directory preferences, in order. None means
        free space could not be read, preserving the existing unavailable-disk
        distinction; a measured shortage is always False.
        """
        try:
            if shutil.disk_usage(self.root).free < size * DISK_RESERVE_FACTOR:
                return False
            candidates = ([tempfile.gettempdir()] if os.name == 'nt' else
                          [os.environ.get('SQLITE_TMPDIR'), os.environ.get('TMPDIR'),
                           '/var/tmp', '/usr/tmp', '/tmp', os.getcwd()])
            for directory in candidates:
                if directory and os.path.isdir(directory) and os.access(directory, os.W_OK | os.X_OK):
                    return shutil.disk_usage(directory).free >= size * 2
            return None
        except OSError:
            return None

    def _gap(self, reason, count=1):
        try:
            self._gap_row(reason, count)
            self.db.commit()
        except sqlite3.OperationalError as error:
            if not self._archive_full(error):
                raise
            self._make_room()
            self._gap_row(reason, count)
            self.db.commit()

    def _gap_row(self, reason, count=1):
        now = self.clock()
        row = self.db.execute('SELECT * FROM coverage ORDER BY id DESC LIMIT 1').fetchone()
        if row and row['reason'] == reason:
            self.db.execute('UPDATE coverage SET ended=?,count=count+? WHERE id=?', (now, count, row['id']))
        else:
            if row:
                self.db.execute('UPDATE coverage SET ended=? WHERE id=?', (now, row['id']))
            self.db.execute('INSERT INTO coverage(reason,started,ended,count) VALUES (?,?,?,?)', (reason, now, now, count))
        self.db.execute('DELETE FROM coverage WHERE id NOT IN (SELECT id FROM coverage ORDER BY id DESC LIMIT 200)')

    @staticmethod
    def _validate_settings(value):
        if type(value['enabled']) is not bool or type(value['paused']) is not bool or type(value['retention_days']) is not int or not 1 <= value['retention_days'] <= 365:
            raise ValueError('invalid settings')
        for field in ('excluded_chats', 'excluded_projects'):
            if not isinstance(value[field], list) or len(value[field]) > 1000 or any(not isinstance(x, str) or not x or len(x) > 200 for x in value[field]):
                raise ValueError('invalid exclusions')
        if any(not CHAT.fullmatch(x) for x in value['excluded_chats']) or any(not HEX.fullmatch(x) for x in value['excluded_projects']):
            raise ValueError('invalid exclusion identity')

    def opaque_identity(self, namespace, *parts):
        if namespace not in ('project', 'stream', 'record', 'operation') or len(parts) > 16:
            raise ValueError('invalid identity')
        data = bytearray(namespace.encode())
        for part in parts:
            if isinstance(part, bytes):
                tag, raw = b'b', part
            elif isinstance(part, str):
                tag, raw = b's', part.encode('utf-8', 'surrogatepass')
            elif type(part) is int:
                tag, raw = b'i', str(part).encode()
            else:
                raise ValueError('invalid identity')
            if len(raw) > 32768:
                raise ValueError('invalid identity')
            data.extend(tag + str(len(raw)).encode() + b':' + raw)
        return hmac.new(self.key, data, hashlib.sha256).hexdigest()

    def _status(self):
        try:
            coverage = [dict(r) for r in self.db.execute('SELECT * FROM coverage ORDER BY id DESC LIMIT 200')] if self.db else []
        except sqlite3.Error:
            coverage = []
            self.active = False
            self.reason = 'history_read_unavailable'
        if coverage and self.active:
            coverage[0]['ended'] = self.clock()
        return dict(available=self.available, reason=self.reason, settings={k: list(v) if isinstance(v, list) else v for k, v in self.settings.items()},
                    enabled=self.settings['enabled'], paused=self.settings['paused'],
                    recording=bool(self.available and self.active), capture_epoch=self.epoch,
                    state='recording' if self.active else 'arming' if self.settings['enabled'] and not self.settings['paused'] else 'paused' if self.settings['paused'] else 'off',
                    search_mode='fts5' if self.fts else 'bounded_plain', fallback_rows=self.limits['fallback_rows'],
                    queued=len(self.queue), dropped=self.dropped,
                    coverage=coverage,
                    limits=dict(self.limits))

    def status(self):
        with self.lock:
            return self._status()

    def configure(self, *, enabled=None, paused=None, retention_days=None, excluded_chats=None, excluded_projects=None):
        patch = {k: v for k, v in locals().items() if k != 'self' and v is not None}
        with self.lock:
            self._wait_for_room()
            value = dict(self.settings, **patch)
            self._validate_settings(value)
            value = {k: list(v) if isinstance(v, list) else v for k, v in value.items()}
            if not self.available:
                return self._status()
            if self.db is None:
                self._initialize()
                if not self.available:
                    return self._status()
            old_window_generation = self._window_policy_prepare()
            self.active = False
            self.epoch = secrets.token_hex(16)
            with self.wake:
                self.queue.clear()
            try:
                self._verify()
                officer_cleanup = bool(value['excluded_chats'] or value['excluded_projects'] or self._officer_cleanup_pending())
                if officer_cleanup:
                    # Refuse before committing policy or fail-closed cleanup intent.
                    self._check_cleanup_reserve()
                    # Durable fail-closed intent survives cleanup failure/restart.
                    self._save_setting('officer_cleanup_pending', True)
                    self.db.commit()
                # A tighter owner policy invalidates prior archive answers; the
                # same removals during ordinary retention do not. Exclusions keep
                # existing source rows, but remove saved Motet conversations.
                restricted = (value['retention_days'] < self.settings['retention_days'] or
                              any(set(value[key]) - set(self.settings[key])
                                  for key in ('excluded_chats', 'excluded_projects')))
                if restricted:
                    self._erased()
                for key, val in value.items():
                    self._save_setting(key, val)
                self.db.commit()
                self.settings = value
                self._window_policy_changed(old_window_generation)
                self._notify_erasure()
                if officer_cleanup:
                    self._officer_erase('excluded_scope')
                    self._cleanup(reserve_checked=True)
                    self._save_setting('officer_cleanup_pending', False)
                    self.db.commit()
                self._officer_gap('policy_changed')
                self._purge()
                self._gap('policy_changed')
                self.reason = ''
            except (OSError, sqlite3.Error) as error:
                self._rollback()
                self.reason = (error.reason if isinstance(error, StorageReserveShort)
                               else 'settings_storage_unavailable')
            return self._status()

    def activate(self, capture_epoch):
        with self.lock:
            self._wait_for_room()
            if self.available and not self.reason and not self.closed and capture_epoch == self.epoch and self.settings['enabled'] and not self.settings['paused']:
                try:
                    self._verify()
                    self._gap('recording_started')
                    self.active = True
                except (OSError, sqlite3.Error):
                    self.active = False
                    self.reason = 'settings_storage_unavailable'
            return self._status()

    def _prepare(self, record, candidates):
        fields = {'key', 'stream', 'provider', 'chat_id', 'project_id', 'source_ts', 'time_basis'}
        if not isinstance(record, dict) or set(record) != fields or not isinstance(candidates, list) or len(candidates) > self.limits['projections']:
            raise ValueError('invalid_record')
        if not all(isinstance(record[k], str) and HEX.fullmatch(record[k]) for k in ('key', 'stream')):
            raise ValueError('invalid_provenance')
        prefixes = {'codex': 'x:', 'claude': 'c:', 'cursor': 'k:', 'antigravity': 'a:'}
        provider, chat, project = record['provider'], record['chat_id'], record['project_id']
        if provider not in prefixes or not isinstance(chat, str) or not chat.startswith(prefixes[provider]) or not CHAT.fullmatch(chat) or not isinstance(project, str) or (project and not HEX.fullmatch(project)) or record['time_basis'] not in ('source', 'observed') or not _finite(record['source_ts']):
            raise ValueError('invalid_scope')
        for candidate in candidates:
            if not isinstance(candidate, dict) or set(candidate) - CANDIDATE_KEYS:
                raise ValueError('invalid_projection')
            if any(key != 'source' and (not isinstance(value, str) or len(value) > 16384) for key, value in candidate.items()):
                raise ValueError('invalid_projection')
        if len(json.dumps([record, candidates], ensure_ascii=True).encode()) > self.limits['batch_bytes']:
            raise ValueError('record_too_large')
        now = self.clock()
        rows, slots = [], set()
        for c in candidates:
            if not isinstance(c, dict) or set(c) - CANDIDATE_KEYS or c.get('kind') not in KINDS:
                raise ValueError('invalid_projection')
            source = c.get('source')
            if not isinstance(source, dict) or set(source) != {'slot'} or not isinstance(source['slot'], str) or not re.fullmatch(r'[A-Za-z0-9:_-]{1,80}', source['slot']) or source['slot'] in slots:
                raise ValueError('invalid_slot')
            slots.add(source['slot'])
            role = c.get('role', '')
            if c.get('attribution', '') not in ATTRIBUTIONS | {''} or (c.get('attribution') and role != 'user'):
                raise ValueError('invalid_attribution')
            if role not in ('', 'user', 'assistant') or c.get('operation', '') not in OPERATIONS or c.get('phase', '') not in ('', 'started', 'result', 'observation') or c.get('outcome', 'unknown') not in ('success', 'failure', 'unknown', 'pending') or c.get('certainty', 'recorded') not in ('recorded', 'inferred', 'probably'):
                raise ValueError('invalid_outcome')
            text, redacted = ('', False)
            if c['kind'] in ('message', 'user', 'say', 'assign'):
                text, redacted = _prose(c.get('text', ''), self.limits['prose_bytes'])
            operation_id = c.get('operation_id', '')
            if operation_id and (not isinstance(operation_id, str) or not HEX.fullmatch(operation_id)):
                raise ValueError('invalid_operation_identity')
            name = _text(c.get('chat_name', ''))
            project_name = _text(c.get('project_name', ''))
            # Names cannot become an alternate channel for private absolute paths.
            if '/' in name or '\\' in name:
                name = ''
            if '/' in project_name or '\\' in project_name:
                project_name = ''
            event_id = hmac.new(self.key, (record['key'] + ':' + source['slot']).encode(), hashlib.sha256).hexdigest()
            rows.append((event_id, record['key'], source['slot'], provider, chat, name, project, project_name,
                         record['source_ts'], now, record['time_basis'], c['kind'], role, text, c.get('operation', ''),
                         operation_id, c.get('phase', ''), c.get('outcome', 'unknown'), _relative(c.get('file_ref', '')), int(redacted), c.get('certainty', 'recorded'),
                         c.get('attribution', '')))
        return dict(record), rows, now

    def offer_record(self, record, candidates, *, capture_epoch):
        try:
            prepared = self._prepare(record, candidates)
        except (ValueError, TypeError, OverflowError, RecursionError):
            self.dropped += 1
            self.last_gap = 'invalid_or_oversized_record'
            return dict(status='dropped', reason=self.last_gap)
        if not self.wake.acquire(False):
            self.dropped += 1
            self.last_gap = 'writer_busy'
            return dict(status='dropped', reason='writer_busy')
        try:
            if not self.available or not self.active or self.closed or capture_epoch != self.epoch:
                return dict(status='ignored', reason='not_recording')
            if len(self.queue) >= self.limits['queue']:
                self.dropped += 1
                self.last_gap = 'queue_full'
                return dict(status='dropped', reason='queue_full')
            self.queue.append((self.epoch, prepared))
            self.wake.notify()
            return dict(status='queued', reason='')
        finally:
            self.wake.release()

    def _scope_hash(self, kind, identity):
        return hmac.new(self.key, (kind + ':' + identity).encode(), hashlib.sha256).hexdigest()

    def _write(self, epoch, prepared):
        if epoch != self.epoch or not self.active:
            return
        record, rows, observed = prepared
        if record['chat_id'] in self.settings['excluded_chats'] or record['project_id'] in self.settings['excluded_projects']:
            return
        age = min(record['source_ts'], observed)
        if age < self.clock() - self.settings['retention_days'] * 86400:
            return
        if self._floored(record, age):
            return
        self._writer_step = 'verify'
        self._verify()
        self._writer_step = 'commit'
        if self.db.execute('SELECT 1 FROM erased_records WHERE key=?', (record['key'],)).fetchone():
            return
        try:
            if self._save(record, rows, observed, age):
                return
        except sqlite3.OperationalError as error:
            if not self._archive_full(error):
                raise
        # At a limit. A record larger than an empty archive's limits can never fit: refuse it without dropping anything.
        if len(rows) > self.limits['events'] or self.limits['records'] < 1:
            raise OverflowError('storage_full')
        # Otherwise make room from the oldest end and keep recording, unless the room made now shuts this record out.
        self._writer_step = 'room'
        self._make_room(len(rows), 1)
        self._writer_step = 'commit'
        if self._floored(record, age):
            return
        if not self._save(record, rows, observed, age):
            raise OverflowError('storage_full')

    def _floored(self, record, age):
        """An erase floor shuts this record out: history at least as old was erased or expired."""
        scopes = ('all', self._scope_hash('chat', record['chat_id']), self._scope_hash('project', record['project_id']))
        return any(age <= r[0] for scope in scopes for r in self.db.execute('SELECT cutoff FROM erase_floors WHERE scope=?', (scope,)))

    def _save(self, record, rows, observed, age):
        """Save one record in one transaction. True once it is saved or was already saved; False, with nothing written,
        when it would pass the event or record limit."""
        self.db.execute('BEGIN IMMEDIATE')
        try:
            # F1: deduplicate the COMPLETE source record before considering any slots.
            cursor = self.db.execute('INSERT OR IGNORE INTO source_records VALUES (?,?,?,?,?,?,?)',
                                     (record['key'], record['stream'], record['chat_id'], record['project_id'], record['source_ts'], observed, age))
            if cursor.rowcount == 0:
                self.db.rollback()
                return True
            # Erased-record markers are not history and never count against the record limit (nor push history out).
            if self.db.execute('SELECT COUNT(*) FROM events').fetchone()[0] + len(rows) > self.limits['events'] or self.db.execute('SELECT COUNT(*) FROM source_records').fetchone()[0] > self.limits['records']:
                self.db.rollback()
                return False
            self.db.executemany('INSERT INTO events(' + EVENT_COLUMNS + ') VALUES (' + ','.join('?' * 22) + ')', rows)
            self.db.executemany('INSERT INTO event_ingest(event_id) VALUES (?)', [(r[0],) for r in rows])
            if self.fts:
                self.db.executemany('INSERT INTO event_fts(id,text) VALUES (?,?)', [(r[0], ' '.join(str(r[i]) for i in (13, 11, 14, 17, 18, 5, 7, 20))) for r in rows])
            self.db.commit()
            return True
        except BaseException:
            self.db.rollback()
            raise

    def _writer(self):
        while True:
            with self.wake:
                if not self.queue and not self.closed:
                    self.wake.wait(0.2)
                if self.closed:
                    return
                item = self.queue.popleft() if self.queue else None
                if item:
                    self.inflight += 1
            try:
                with self.lock:
                    self._wait_for_room()
                    if self.clock() - self.last_purge >= 3600:
                        self._writer_step = 'purge'
                        self._purge()
                        self.last_purge = self.clock()
                    if self.last_gap:
                        self._writer_step = 'gap'
                        self._gap(self.last_gap)
                        self.last_gap = ''
                    if item:
                        self._writer_step = 'write'
                        self._write(*item)
            except (sqlite3.Error, OSError, OverflowError) as error:
                with self.lock:
                    self._wait_for_room()
                    self.last_error = _error_summary(error, self._writer_step)
                    self.active = False
                    self.reason = 'storage_full_or_unavailable'
                    with self.wake:
                        self.queue.clear()
                    try:
                        self._gap(self.reason)
                    except (sqlite3.Error, OSError):
                        pass
            finally:
                with self.wake:
                    if item:
                        self.inflight -= 1
                    self.wake.notify_all()

    def _check_cleanup_reserve(self):
        # Include free pages: they still occupy the file before compaction.
        size = (self.db.execute('PRAGMA page_count').fetchone()[0] *
                self.db.execute('PRAGMA page_size').fetchone()[0])
        if self._disk_reserve(size) is False:
            raise StorageReserveShort('too little free disk for cleanup')

    def _cleanup(self, *, reserve_checked=False):
        # Configuration checks before its durable policy writes. Do not introduce
        # a second reserve refusal after those writes have already committed.
        if not reserve_checked:
            self._check_cleanup_reserve()
        tables = self._tables()
        # This technical index has no prose; remove erased IDs without resetting its high-water mark.
        if 'event_ingest' in tables:    # absent only while room is made before an upgrade from schema 3 or earlier
            self.db.execute('DELETE FROM event_ingest WHERE NOT EXISTS (SELECT 1 FROM events WHERE events.id=event_ingest.event_id)')
        # Recreate instead of relying on optional recent FTS5 secure-delete support.
        if 'event_fts' in tables:
            self.db.execute('DROP TABLE event_fts')
        if self.fts:
            # A schema 1 archive has no certainty column until its upgrade adds it with 'recorded' for every row.
            certainty = 'certainty' if 'certainty' in {r[1] for r in self.db.execute('PRAGMA table_info(events)')} else "'recorded'"
            self.db.execute('CREATE VIRTUAL TABLE event_fts USING fts5(id UNINDEXED,text)')
            self.db.execute("INSERT INTO event_fts(id,text) SELECT id,text||' '||kind||' '||operation||' '||outcome||' '||file_ref||' '||chat_name||' '||project_name||' '||" + certainty + " FROM events")
        self.db.commit()
        self._notify_erasure()
        self.db.execute('VACUUM')
        self._verify()

    def _erased(self, *, owner=True):
        """Only owner deletions or tighter policy discard saved prose and invalidate answers."""
        if owner:
            if 'officer_entries' in self._tables():     # absent only before an upgrade from schema 3 or earlier
                self._officer_erase('source_erased_or_expired')
            self._advance_erasure()

    def _advance_erasure(self):
        """Invalidate archive answers alongside an owner deletion or tighter policy."""
        row = self.db.execute("SELECT value FROM settings WHERE key='erasure_generation'").fetchone()
        generation = json.loads(row[0]) if row else 0
        if type(generation) is not int or generation < 0:
            raise ValueError('invalid erasure generation')
        self._save_setting('erasure_generation', generation + 1)
        self._erasure_pending = generation + 1

    def _notify_erasure(self):
        generation = self._erasure_pending
        self._erasure_pending = None
        if generation is not None:
            self._committed_erasure = max(self._committed_erasure or 0,generation)
        if generation is not None and callable(self.erasure_observer):
            try:
                # Observer must only set a wake flag. Never call a model, take room
                # locks, or perform network I/O while the archive lock is held.
                self.erasure_observer(generation)
            except Exception:
                pass

    def _purge(self):
        """Remove what retention has expired. On an archive at its size limit, make room from the oldest end instead."""
        self._window_maintenance()
        if self._making_room:
            return
        try:
            self._expire()
        except sqlite3.OperationalError as error:
            if not self._archive_full(error):
                raise
            self._make_room()

    def _expire(self):
        cutoff = self.clock() - self.settings['retention_days'] * 86400
        if 'officer_entries' in self._tables():     # absent only before an upgrade from schema 3 or earlier
            expired = self.db.execute('SELECT MIN(started),MAX(updated) FROM officer_entries WHERE started<?', (cutoff,)).fetchone()
            if expired and expired[0] is not None:
                self.db.execute('DELETE FROM officer_entries WHERE started<?', (cutoff,))
                self._officer_gap('officer_history_expired', expired[0], expired[1])
                self.db.commit()
        if not self._making_room:
            self._remove_sources('age_ts<?', (cutoff,), cutoff)
            return
        # Expiry encountered during room-making uses the same small, targeted
        # transactions. Readers refuse expired evidence until this phase ends.
        remaining = self.db.execute('SELECT COUNT(*) FROM source_records WHERE age_ts<?', (cutoff,)).fetchone()[0]
        if remaining:
            self._plan_room(remaining)
            self._room_pause()
        while remaining:
            batch = min(remaining, ROOM_RECORDS)
            age, key = self.db.execute('SELECT age_ts,key FROM source_records ORDER BY age_ts,key LIMIT 1 OFFSET ?', (batch - 1,)).fetchone()
            self._remove_sources('(age_ts<? OR (age_ts=? AND key<=?))', (age, age, key), cutoff, planned=True, room=True)
            remaining -= batch
            self._room_pause()

    def _make_room(self, events=0, records=0, margin=ROOM_MARGIN):
        """Make room from the oldest end. First remove what retention has expired; then drop the oldest source records,
        with their events, search rows and dependent rows, until `margin` of each limit is free with `events` more
        events in `records` more records, noting what is dropped in one coverage gap. Dropping for room is not an
        erasure: it sets no erase floor, so a record as old as a dropped one can still be saved. Expired records caught
        in a drop get the retention floor, as expiry gives them. Erased-record markers and erase floors are only ever
        added to. Returns how many source records it dropped. Every way into room-making comes through here, and on a
        disk without the reserve nothing at all is removed."""
        if self._disk_reserve(self.limits['bytes']) is False:
            raise StorageReserveShort('too little free disk to make room')
        self._wait_for_room()
        self._making_room = True
        self._room_owner = threading.get_ident()
        try:
            return self._room_batches(events, records, margin)
        finally:
            try:
                self._rollback()
                for table in ('room_records', 'room_events', 'room_fts', 'room_batch', 'room_uncovered'):
                    self.db.execute('DROP TABLE IF EXISTS temp.' + table)
            finally:
                with self._room_changed:
                    self._making_room = False
                    self._room_owner = None
                    self._room_changed.notify_all()

    def _wait_for_room(self):
        """Serialize controls/writers with room-making, but let read-only calls in."""
        with self._room_changed:
            while self._making_room and self._room_owner != threading.get_ident():
                self._room_changed.wait()

    def _room_pause(self):
        """Yield the recursive archive lock only at a committed boundary.

        Condition.wait releases *all* recursive acquisitions and restores them.
        Controls wait for room-making to finish, so deletion/configuration cannot
        race a pending capture write. Readers see a consistent committed prefix.
        """
        assert not self.db.in_transaction
        if threading.current_thread() is self.thread:
            readers = threading.Condition(self.lock)
            with readers:
                readers.wait(0.001)
        self._verify()
        if self._disk_reserve(self.limits['bytes']) is False:
            raise StorageReserveShort('too little free disk to make room')

    def _room_batches(self, events, records, margin):
        try:
            self._expire()
        except sqlite3.OperationalError as error:
            if not _sqlite_full(error):
                raise
            self._rollback()
        dropped = at_least = 0
        for _ in range(16):
            batch = self._oldest_batch(events, records, margin)
            if not batch:
                break
            remaining = min(max(batch, at_least), self.db.execute('SELECT COUNT(*) FROM source_records').fetchone()[0])
            self._room_pause()
            self._plan_room(remaining)
            self._room_pause()
            while remaining:
                batch = min(remaining, ROOM_RECORDS)
                # Keep ties deterministic, exactly as in the unsplit batch.
                age, key = self.db.execute('SELECT age_ts,key FROM source_records ORDER BY age_ts,key LIMIT 1 OFFSET ?', (batch - 1,)).fetchone()
                cutoff = self.clock() - self.settings['retention_days'] * 86400
                oldest = self.db.execute('SELECT MIN(age_ts) FROM source_records').fetchone()[0]
                floor = min(age, cutoff) if oldest < cutoff else None
                try:
                    dropped += self._remove_sources('(age_ts<? OR (age_ts=? AND key<=?))', (age, age, key), floor, ROOM_GAP, planned=True)
                except sqlite3.OperationalError as error:
                    if not _sqlite_full(error):
                        raise
                    at_least = 2 * batch
                    break
                remaining -= batch
                self._room_pause()
        if dropped:
            self._expire()
        return dropped

    def _plan_room(self, count):
        """Map the chosen records to event and FTS IDs once, on disk.

        The normal archive schema has no record-key or FTS-id index. A temporary
        plan avoids rescanning every event/FTS document for each small transaction,
        without adding permanent indexes to an archive already at its page cap.
        """
        db = self.db
        for table in ('room_records', 'room_events', 'room_fts', 'room_batch'):
            db.execute('DROP TABLE IF EXISTS temp.' + table)
        db.execute('CREATE TEMP TABLE room_records(key TEXT PRIMARY KEY)')
        db.execute('INSERT INTO room_records SELECT key FROM source_records ORDER BY age_ts,key LIMIT ?', (count,))
        db.execute('CREATE TEMP TABLE room_events(id TEXT PRIMARY KEY,record_key TEXT NOT NULL)')
        db.execute('INSERT INTO room_events SELECT id,record_key FROM events WHERE record_key IN (SELECT key FROM room_records)')
        db.execute('CREATE INDEX temp.room_events_record ON room_events(record_key)')
        db.execute('CREATE TEMP TABLE room_fts(rowid INTEGER PRIMARY KEY,event_id TEXT NOT NULL)')
        if 'event_fts' in self._tables():
            db.execute('INSERT INTO room_fts SELECT f.rowid,f.id FROM event_fts f JOIN room_events e ON e.id=f.id')
        db.execute('CREATE TEMP TABLE room_batch(key TEXT PRIMARY KEY)')
        db.commit()

    def _oldest_batch(self, events, records, margin):
        """How many of the oldest source records to drop so `margin` of each limit is free again: 0 when none need to go
        or none are left. The size share is an estimate, a quarter over; _make_room measures again after each drop."""
        total_records = self.db.execute('SELECT COUNT(*) FROM source_records').fetchone()[0]
        if not total_records:
            return 0
        total_events = self.db.execute('SELECT COUNT(*) FROM events').fetchone()[0]
        keep = 1 - margin
        used, maximum = self._pages()
        share = max(0.0, (used - maximum * keep) / used) * 1.25 if used else 0.0
        need_records = total_records + records - math.floor(self.limits['records'] * keep)
        need_events = total_events + events - math.floor(self.limits['events'] * keep)
        if need_records <= 0 and need_events <= 0 and share <= 0:
            return 0
        if total_events:
            need_events = max(need_events, math.ceil(total_events * share))
        else:
            need_records = max(need_records, math.ceil(total_records * share))
        count = seen = 0
        # SQLite materializes the grouped counts/sort on disk, with a bounded
        # page cache. Never build a Python dictionary proportional to the archive.
        for (event_count,) in self.db.execute('''
                SELECT COALESCE(n,0) FROM source_records s LEFT JOIN
                (SELECT record_key,COUNT(*) AS n FROM events GROUP BY record_key) e
                ON e.record_key=s.key ORDER BY s.age_ts,s.key'''):
            count += 1
            seen += event_count
            if count >= need_records and seen >= need_events:
                break
        return count

    def _remove_sources(self, where, args, floor=None, gap=None, *, planned=False, room=False):
        """Remove the source records matching `where`, with their events, search rows and ingest rows, preserving
        durable Motet history, in one transaction that frees room before it writes anything. With a
        `floor`, the 'all' erase floor rises to it and shuts out every removed record at or below it. Returns how many
        were removed."""
        db = self.db
        db.commit()
        count = db.execute('SELECT COUNT(*) FROM source_records WHERE ' + where, args).fetchone()[0]
        if not count:
            return 0
        # The floor shuts out every removed record whose own source time is at or below it, as its age can never be
        # later than that time. Only a record whose source time is later (one seen before its source clock said, say)
        # needs its own erased-record marker.
        db.execute('CREATE TEMP TABLE IF NOT EXISTS room_uncovered(key TEXT PRIMARY KEY)')
        db.execute('DELETE FROM room_uncovered')
        if floor is not None:
            db.execute('INSERT INTO room_uncovered SELECT key FROM source_records WHERE (' + where +
                       ') AND age_ts<=? AND source_ts>?', args + (floor, floor))
        db.commit()
        tables = self._tables()
        # Remove events directly: the cascade from source_records would scan every event once per record removed.
        db.execute('PRAGMA foreign_keys=OFF')
        try:
            room = room or gap == ROOM_GAP
            if planned:
                db.execute('DELETE FROM room_batch')
                db.execute('INSERT INTO room_batch SELECT key FROM source_records WHERE ' + where, args)
                selected = 'SELECT id FROM room_events WHERE record_key IN (SELECT key FROM room_batch)'
                if 'event_ingest' in tables:
                    db.execute('DELETE FROM event_ingest WHERE event_id IN (' + selected + ')')
                if 'event_fts' in tables:
                    db.execute('DELETE FROM event_fts WHERE rowid IN (SELECT rowid FROM room_fts WHERE event_id IN (' + selected + '))')
                db.execute('DELETE FROM events WHERE id IN (' + selected + ')')
                db.execute('DELETE FROM source_records WHERE key IN (SELECT key FROM room_batch)')
            else:
                if room and 'event_ingest' in tables:
                    db.execute('DELETE FROM event_ingest WHERE event_id IN (SELECT id FROM events WHERE record_key IN '
                               '(SELECT key FROM source_records WHERE ' + where + '))', args)
                if room and 'event_fts' in tables:
                    db.execute('DELETE FROM event_fts WHERE id IN (SELECT id FROM events WHERE record_key IN '
                               '(SELECT key FROM source_records WHERE ' + where + '))', args)
                db.execute('DELETE FROM events WHERE record_key IN (SELECT key FROM source_records WHERE ' + where + ')', args)
                db.execute('DELETE FROM source_records WHERE ' + where, args)
            if not room and 'event_fts' in tables:
                db.execute('DROP TABLE event_fts')      # _cleanup rebuilds it from the events kept
            # Only now write: the rows removed above have freed room for these.
            self._erased(owner=False)
            db.execute('INSERT OR IGNORE INTO erased_records SELECT key FROM room_uncovered')
            if floor is not None:
                db.execute("INSERT INTO erase_floors VALUES ('all',?) ON CONFLICT(scope) DO UPDATE SET cutoff=MAX(cutoff,excluded.cutoff)", (floor,))
            if gap:
                self._gap_row(gap, count)
            if room:
                if 'event_fts' in tables:
                    # Merge deletion markers out of old segments as well. Core
                    # secure_delete then wipes the retired pages; no full rebuild
                    # or VACUUM copy is needed to reuse the freed pages.
                    db.execute("INSERT INTO event_fts(event_fts) VALUES ('optimize')")
                db.commit()
                self._notify_erasure()
                self._verify()
            else:
                self._cleanup()
        except BaseException:
            if db.in_transaction:
                self._rollback()
            raise
        finally:
            db.execute('PRAGMA foreign_keys=ON')
        return count

    def delete(self, *, chat_id=None, project_id=None, all=False):
        if (chat_id is not None and not _text(chat_id, 200)) or (project_id is not None and not _text(project_id, 200)):
            raise ValueError('invalid deletion scope')
        if sum((chat_id is not None, project_id is not None, all is True)) != 1:
            raise ValueError('one deletion scope required')
        with self.lock:
            self._wait_for_room()
            if not self.available:
                return dict(ok=False, reason=self.reason)
            self._verify()
            self.active = False
            self.epoch = secrets.token_hex(16)
            with self.wake:
                self.queue.clear()
            scope = 'all' if all else self._scope_hash('chat' if chat_id is not None else 'project', chat_id if chat_id is not None else project_id)
            now = self.clock()
            try:
                if self.db.execute('SELECT COUNT(*) FROM erase_floors').fetchone()[0] >= 2000:
                    # Bounded anti-resurrection ledger; a global floor is conservative. No floor ever moves back, even if
                    # the clock does: most expired records are shut out by the 'all' floor alone.
                    highest = self.db.execute('SELECT MAX(cutoff) FROM erase_floors').fetchone()[0]
                    self.db.execute('DELETE FROM erase_floors')
                    self.db.execute('INSERT INTO erase_floors VALUES (?,?)', ('all', max(now, highest)))
                self._window_erase()
                self._erased()
                self.db.execute('INSERT INTO erase_floors VALUES (?,?) ON CONFLICT(scope) DO UPDATE SET cutoff=MAX(cutoff,excluded.cutoff)', (scope, now))
                if all:
                    self.db.execute('INSERT OR IGNORE INTO erased_records SELECT key FROM source_records')
                    self.db.execute('DELETE FROM source_records')
                    self.db.execute('DELETE FROM coverage')
                else:
                    field = 'chat_id' if chat_id is not None else 'project_id'
                    self.db.execute('INSERT OR IGNORE INTO erased_records SELECT key FROM source_records WHERE ' + field + '=?', (chat_id if chat_id is not None else project_id,))
                    self.db.execute('DELETE FROM source_records WHERE ' + field + '=?', (chat_id if chat_id is not None else project_id,))
                self._cleanup()
                self._gap('history_deleted')
                self.reason = ''
            except (sqlite3.Error, OSError) as error:
                self._rollback()
                self.active = False
                self.reason = (error.reason if isinstance(error, StorageReserveShort)
                               else 'deletion_cleanup_failed')
                return dict(ok=False, reason=self.reason, capture_epoch=self.epoch, rearm_required=True)
            return dict(ok=True, capture_epoch=self.epoch, rearm_required=True)

    def flush(self, timeout=2.0):
        end = time.monotonic() + timeout
        with self.wake:
            while (self.queue or self.inflight) and time.monotonic() < end:
                self.wake.wait(max(0, end - time.monotonic()))
            return not self.queue and not self.inflight and not self.reason

    def close(self, timeout=30.0):
        deadline = time.monotonic() + timeout
        self.flush(timeout)
        with self.wake:
            self.active = False
            self.closed = True
            self.queue.clear()
            self.wake.notify_all()
        if self.thread:
            self.thread.join(max(0, deadline - time.monotonic()))
        if self.thread and self.thread.is_alive():
            return
        with self.lock:
            if self.db:
                try:
                    self._gap('watch_stopped')
                except (sqlite3.Error, OSError):
                    pass
                self.db.close()
                self.db = None
            if self.window_db is not None:
                self.window_db.close()
                self.window_db = None

    def _readable(self):
        if not self.available or self.db is None:
            return False
        try:
            self._verify()
            if self._making_room and self.db.execute('SELECT 1 FROM source_records WHERE age_ts<? LIMIT 1',
                    (self.clock() - self.settings['retention_days'] * 86400,)).fetchone():
                return False
            self._purge()
            return True
        except (sqlite3.Error, OSError):
            self.active = False
            self.reason = 'history_read_unavailable'
            return False

    @staticmethod
    def _event(row):
        value = _plain(row)
        value['citation'] = 'deck:' + value['id']
        value['historical'] = True
        return value

    def search(self, *, query='', chat_id=None, project_id=None, since=None, until=None, limit=50, cursor=None):
        if not isinstance(query, str) or len(query) > 256:
            raise ValueError('invalid query')
        limit = max(1, min(100, int(limit)))
        with self.lock:
            if not self._readable():
                return dict(events=[], cursor=None, search_mode='unavailable', coverage=[], reason=self.reason)
            where, args = [], []
            for field, val, op in (('chat_id', chat_id, '='), ('project_id', project_id, '='), ('source_ts', since, '>='), ('source_ts', until, '<')):
                if val is not None:
                    where.append(field + op + '?')
                    args.append(val)
            if cursor:
                if not isinstance(cursor, str) or not HEX.fullmatch(cursor):
                    raise ValueError('invalid cursor')
                row = self.db.execute('SELECT source_ts FROM events WHERE id=?', (cursor,)).fetchone()
                if row:
                    where.append('(source_ts<? OR (source_ts=? AND id<?))')
                    args.extend((row[0], row[0], cursor))
            if query.strip():
                if self.fts:
                    terms = re.findall(r'\w+', query, re.UNICODE)[:12]
                    if not terms:
                        return dict(events=[], cursor=None, search_mode='fts5', coverage=self._status()['coverage'])
                    where.append('id IN (SELECT id FROM event_fts WHERE event_fts MATCH ?)')
                    args.append(' AND '.join('"' + t.replace('"', '""') + '"' for t in terms))
                else:
                    where.append('id IN (SELECT id FROM events ORDER BY source_ts DESC,id DESC LIMIT ?)')
                    args.append(self.limits['fallback_rows'])
                    where.append("instr(lower(text||' '||kind||' '||operation||' '||outcome||' '||file_ref||' '||chat_name||' '||project_name||' '||certainty),lower(?))>0")
                    args.append(query)
            sql = 'SELECT ' + EVENT_COLUMNS + ' FROM events' + (' WHERE ' + ' AND '.join(where) if where else '') + ' ORDER BY source_ts DESC,id DESC LIMIT ?'
            rows, reason, selected = [], '', None
            end = time.monotonic() + 2.0
            self.db.set_progress_handler(lambda: int(time.monotonic() >= end), 1000)
            try:
                selected = self.db.execute(sql, args + [limit + 1])
                for row in selected:
                    rows.append(row)
                    if time.monotonic() >= end:
                        reason = 'query_deadline'
                        break
            except sqlite3.OperationalError as error:
                if 'interrupt' in str(error).lower() or 'locked' in str(error).lower():
                    reason = 'query_deadline'
                else:
                    raise
            finally:
                if selected is not None:
                    selected.close()
                self.db.set_progress_handler(None, 0)
            result = dict(events=[self._event(r) for r in rows[:limit]],
                          cursor=rows[min(limit, len(rows)) - 1]['id'] if rows and (len(rows) > limit or reason) else None,
                          search_mode='fts5' if self.fts else 'bounded_plain', coverage=self._status()['coverage'])
            if reason:
                result.update(complete=False, reason=reason)
            return result

    def get_event(self, event_id):
        if not isinstance(event_id, str) or not HEX.fullmatch(event_id):
            return None
        with self.lock:
            if not self._readable():
                return None
            row = self.db.execute('SELECT * FROM events WHERE id=?', (event_id,)).fetchone()
            return self._event(row) if row else None

    def chats(self, *, limit=100, cursor=None):
        with self.lock:
            if not self._readable():
                return dict(chats=[], cursor=None)
            rows = self.db.execute('SELECT chat_id,provider,chat_name,project_id,project_name,MAX(source_ts) AS last_ts FROM events WHERE chat_id>? GROUP BY chat_id,provider ORDER BY chat_id LIMIT ?', (cursor or '', min(100, max(1, int(limit))) + 1)).fetchall()
            cap = min(100, max(1, int(limit)))
            return dict(chats=[dict(r) for r in rows[:cap]], cursor=rows[cap - 1]['chat_id'] if len(rows) > cap else None)

    def projects(self, *, limit=100, cursor=None):
        with self.lock:
            if not self._readable():
                return dict(projects=[], cursor=None)
            cap = min(100, max(1, int(limit)))
            rows = self.db.execute('SELECT project_id,MAX(project_name) AS project_name,MAX(source_ts) AS last_ts FROM events WHERE project_id>? GROUP BY project_id ORDER BY project_id LIMIT ?', (cursor or '', cap + 1)).fetchall()
            return dict(projects=[dict(r) for r in rows[:cap]], cursor=rows[cap - 1]['project_id'] if len(rows) > cap else None)

    def resolve_chat(self, label_or_id, *, provider=None, project_id=None):
        with self.lock:
            if not self._readable():
                return dict(error='not_found', candidates=[])
            exact = self.db.execute('SELECT 1 FROM events WHERE chat_id=? LIMIT 1', (label_or_id,)).fetchone()
            where, args = (['chat_id=?'], [label_or_id]) if exact else (['lower(chat_name)=lower(?)'], [label_or_id])
            for field, value in (('provider', provider), ('project_id', project_id)):
                if value is not None:
                    where.append(field + '=?')
                    args.append(value)
            rows = self.db.execute('SELECT DISTINCT chat_id,provider,chat_name,project_id,project_name FROM events WHERE ' + ' AND '.join(where) + ' LIMIT 101', args).fetchall()
            ids = {r['chat_id'] for r in rows}
            if len(ids) == 1:
                return dict(chat_id=next(iter(ids)), candidates=[dict(r) for r in rows])
            return dict(error='ambiguous' if ids else 'not_found', candidates=[dict(r) for r in rows[:100]])

    def session_day_summary(self, day, *, chat_id=None, project_id=None):
        try:
            parsed = time.strptime(day, '%Y-%m-%d')
            start = time.mktime((parsed.tm_year, parsed.tm_mon, parsed.tm_mday, 0, 0, 0, 0, 0, -1))
            following = time.localtime(start + 36 * 3600)
            end = time.mktime((following.tm_year, following.tm_mon, following.tm_mday, 0, 0, 0, 0, 0, -1))
        except (TypeError, ValueError, OverflowError):
            raise ValueError('invalid day') from None
        with self.lock:
            if not self._readable():
                return dict(day=day, events=[], counts={}, complete=False, coverage=[])
            where, args = ['source_ts>=?', 'source_ts<?'], [start, end]
            for field, value in (('chat_id', chat_id), ('project_id', project_id)):
                if value is not None:
                    where.append(field + '=?')
                    args.append(value)
            rows = self.db.execute('SELECT * FROM events WHERE ' + ' AND '.join(where) + ' ORDER BY source_ts,id LIMIT 1001', args).fetchall()
            selected = rows[:1000]
            outcomes, outcome_certainty = {}, {}
            for r in selected:
                if r['operation_id']:
                    # Only an explicit result can replace an operation's pending state.
                    if r['phase'] == 'result' or r['operation_id'] not in outcomes:
                        outcomes[r['operation_id']] = r['outcome'] if r['phase'] == 'result' else 'pending'
                        outcome_certainty[r['operation_id']] = r['certainty']
            return dict(day=day, digest_type='deterministic_local_day', events=[self._event(r) for r in selected],
                        counts=dict(collections.Counter(r['kind'] for r in selected)), outcomes=outcomes,
                        outcome_certainty=outcome_certainty, certainty_counts=dict(collections.Counter(r['certainty'] for r in selected)),
                        truncated=len(rows) > 1000, complete=False,
                        qualification='Historical evidence only; inferred/probably observations retain that qualification. Gaps, omitted content, and unobserved outcomes may remain.', coverage=self._status()['coverage'])


    def event_count(self):
        """Stored events for admission estimates; None if the archive cannot be read."""
        with self.lock:
            if self.available and self.db is None and not os.path.lexists(self.path):
                return 0        # Memory has never been switched on: there is no archive yet, so nothing is stored
            if not self.available or self.db is None:
                return None
            try:
                self._verify()
                return self.db.execute('SELECT COUNT(*) FROM events').fetchone()[0]
            except (OSError, sqlite3.Error):
                return None

    def evidence_state(self):
        """Metadata only; erasure counts owner deletions, not routine expiry or room-making.

        A live query never holds this lock across an Officer call.
        """
        with self.lock:
            if not self._readable():
                return dict(available=False, store=None, fence=0, erasure=None,
                            coverage=self._status().get('coverage', []), queued=None, dropped=self.dropped,
                            known_store=self._evidence_store, committed_erasure=self._committed_erasure)
            row = self.db.execute("SELECT value FROM settings WHERE key='erasure_generation'").fetchone()
            generation = json.loads(row[0]) if row else 0
            high = self.db.execute("SELECT seq FROM sqlite_sequence WHERE name='event_ingest'").fetchone()
            return dict(available=True, store=hmac.new(self.key, b'officer-evidence-store', hashlib.sha256).hexdigest(),
                        fence=high[0] if high else 0, erasure=generation,
                        known_store=self._evidence_store, committed_erasure=max(generation,self._committed_erasure or 0),
                        coverage=self._status().get('coverage', []), queued=len(self.queue), dropped=self.dropped)

    def evidence_current(self, ids, expected_store):
        """Current exact projections, distinguishing confirmed absence from unknown storage.

        A missing ID is removal only when the caller has authenticated its prior
        existence in this same store. No original logs or old snapshot rows are read.
        """
        if not isinstance(ids,list) or len(ids)>200 or any(not isinstance(x,str) or not HEX.fullmatch(x) for x in ids):
            raise ValueError('invalid evidence references')
        with self.lock:
            state=self.evidence_state()
            identity=dict(store=state.get('store') or state.get('known_store'),
                          erasure=state.get('erasure') if state.get('erasure') is not None else state.get('committed_erasure'))
            if not state.get('available'):
                return dict(available=False,identity=identity,records={},missing=[],reason='retained_unavailable')
            if expected_store != state.get('store'):
                return dict(available=False,identity=identity,records={},missing=[],reason='store_unavailable')
            rows=[]
            if ids:
                rows=self.db.execute('SELECT * FROM events WHERE id IN ('+','.join('?' for _ in ids)+')',ids).fetchall()
            records={row['id']:_plain(row) for row in rows}
            return dict(available=True,identity=identity,records=records,missing=sorted(set(ids)-set(records)),reason='')

    def evidence_rows(self, fence, spec, *, max_work=250000, metadata_only=False, seconds=2.0):
        """Allowlisted scoped reads, newest candidates first, with an honest partial prefix.

        Work is measured after structural scope/filtering, before text matching.
        A row cap bounds retained Python objects independently of the work allowance;
        the SQL/Python deadline also preserves rows already read on interruption.
        """
        allowed = {'scope', 'interval', 'filters'}
        if not isinstance(spec, dict) or set(spec) - allowed:
            raise ValueError('invalid evidence query')
        scope, interval, filters = spec.get('scope', {}), spec.get('interval', {}), spec.get('filters', {})
        fields = {'provider', 'kind', 'role', 'operation', 'phase', 'outcome', 'certainty', 'file_ref', 'operation_id', 'id'}
        if not isinstance(filters, dict) or set(filters) - fields:
            raise ValueError('invalid evidence filters')
        where, args = ['i.seq<=?'], [fence.get('fence', 0)]
        for field, values in [('chat_id', scope.get('chat_ids', [])), ('project_id', scope.get('project_ids', [])), *filters.items()]:
            if not isinstance(values, list) or len(values) > 100 or any(not isinstance(v, str) or len(v) > 300 for v in values):
                raise ValueError('invalid evidence scope')
            if values:
                where.append('e.' + field + ' IN (' + ','.join('?' for _ in values) + ')')
                args.extend(values)
        basis = interval.get('time_basis', 'source')
        if basis not in ('source', 'observed'):
            raise ValueError('invalid evidence time basis')
        for key, op in [('since', '>='), ('until', '<')]:
            value = interval.get(key)
            if value is not None:
                if not isinstance(value, (float, int)) or isinstance(value, bool) or not math.isfinite(value):
                    raise ValueError('invalid evidence interval')
                where.append('e.' + basis + '_ts' + op + '?')
                args.append(value)
        with self.lock:
            current = self.evidence_state()
            if not current['available']:
                return dict(available=False, rows=[], work=0, complete=False, reason='retained_unavailable')
            if current['store'] != fence.get('store'):
                return dict(available=False, rows=[], work=0, complete=False, reason='store_unavailable')
            end = time.monotonic() + max(0.001, min(2.0, seconds))
            self.db.set_progress_handler(lambda: int(time.monotonic() >= end), 1000)
            rows = []
            cap = max(0, min(max_work, EVIDENCE_ROWS))
            reason = ''
            cursor = None
            try:
                # CROSS JOIN fixes the outer scan to the timestamp index, avoiding
                # a sort of the entire matching archive before the first result.
                index = '' if filters.get('id') else ' INDEXED BY events_time'
                clause = (' FROM events e' + index + ' CROSS JOIN event_ingest i '
                          'ON i.event_id=e.id WHERE ' + ' AND '.join(where))
                columns = ('id,chat_id,chat_name,provider,project_id,project_name,source_ts,observed_ts'
                           if metadata_only else EVENT_COLUMNS)
                # Full records are also canonical signed-receipt inputs: their
                # record_key and slot are required even though prose views omit
                # them. Use the explicit schema contract, never e.*.
                cursor = self.db.execute('SELECT ' + ','.join('e.' + c for c in columns.split(',')) + clause
                                         + ' ORDER BY e.source_ts DESC,e.id DESC LIMIT ?', args + [cap + 1])
                for row in cursor:
                    if len(rows) == cap:
                        reason = 'query_work_exhausted'
                        break
                    rows.append(_plain(row))
                    if time.monotonic() >= end:
                        reason = 'query_deadline'
                        break
            except sqlite3.OperationalError as error:
                if 'interrupt' in str(error).lower() or 'locked' in str(error).lower():
                    reason = 'query_deadline'
                else:
                    raise
            finally:
                if cursor is not None:
                    cursor.close()
                self.db.set_progress_handler(None, 0)
            result = dict(available=True, rows=rows, work=len(rows), complete=not reason,
                          reason=reason, erasure=current['erasure'])
            if reason == 'query_work_exhausted':
                # The old preflight count supplied an exact required_work. A
                # bounded stream cannot know that total; keep the field honest.
                result['required_work'] = None
            return result
