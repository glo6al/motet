"""Private, explicitly initialized storage for the isolated Codex proof window."""
from contextlib import contextmanager
import errno
import json
import os
from pathlib import Path
import secrets
import sqlite3
import threading

from duplum import codex_delivery, codex_transcript, peer_bridge, peer_inbox, peer_lifecycle, peer_progress, private_storage
from duplum.host import HOST_MEMBERS
from duplum.codex_readiness import WORKER_STOPPED


DATABASE = 'officer-messages.sqlite3'
LOCK_FILE = 'officer-messages.lock'
ORIGIN_FILE = 'duplum-origin.json'
TABLES = frozenset({'requests', 'peer_principals', 'peer_requests', 'peer_nonces',
    'shared_bridge_service', 'shared_bridge_credentials', 'shared_bridge_requests',
    'shared_bridge_nonces', 'peer_reply_admissions', 'peer_execution', 'peer_execution_events',
    'peer_inbox_requests', 'peer_inbox_payloads'})


class AloneError(OSError):
    """The proof's state is unavailable; no provider action was attempted."""


class OriginError(AloneError):
    """The origin marker is unavailable or does not bind this record file."""


class RecordsError(AloneError):
    """The record file contains tables outside this proof."""


class _ProofBridge(peer_bridge.SharedBridge):
    def _resolve(self, agent_id, revision, *, quiet=False, admission=False):
        if self.store.worker_failed:
            raise peer_bridge.PeerError(503, WORKER_STOPPED)
        return super()._resolve(agent_id, revision, quiet=quiet, admission=admission)


def _canonical(state_dir):
    path = os.fspath(state_dir)
    if (not isinstance(path, str) or not os.path.isabs(path) or os.path.abspath(path) != path
            or os.path.realpath(path) != path):
        raise AloneError('Duplum needs a private canonical state folder for this proof.')
    return path


def _pairs(pairs):
    result = {}
    for key, value in pairs:
        if key in result:
            raise ValueError('Repeated origin field.')
        result[key] = value
    return result


def _origin(folder):
    try:
        fd = folder.open(ORIGIN_FILE, private=True, single_link=True)
    except OSError:
        raise OriginError('Duplum state has no readable proof origin marker.') from None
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
        raise OriginError('Duplum state has no valid proof origin.') from None


def _connect(path):
    return sqlite3.connect(Path(path).as_uri() + '?mode=rw', uri=True,
                           check_same_thread=False, timeout=peer_bridge.DB_TIMEOUT)


def initialize(state_dir):
    """Create a new proof ledger, before the offline setup command writes its credential."""
    state_dir = _canonical(state_dir)
    if not os.path.lexists(state_dir):
        private_storage.make_private_folder(state_dir)
    with private_storage.open_folder(state_dir, private=True, listing=True, writable=True, alone=True) as folder:
        if folder.names():
            raise AloneError('Duplum can initialize only an empty proof folder.')
        owner_fd = folder.create(LOCK_FILE)
        db = None
        try:
            if not private_storage.try_lock(owner_fd):
                raise AloneError('Duplum proof storage is already in use.')
            fd = folder.create(DATABASE)
            os.close(fd)
            # A Windows create handle has DELETE access. Reopen without it before SQLite opens the same file.
            fd = private_storage.open_private_rw(os.path.join(state_dir, DATABASE))
            try:
                db = _connect(os.path.join(state_dir, DATABASE))
                db.execute('PRAGMA secure_delete = ON')
                origin = secrets.randbelow(2 ** 31 - 1) + 1
                with peer_bridge.transaction(db):
                    db.execute('PRAGMA application_id = %d' % origin)
                    peer_bridge.schema(db)
                    peer_bridge.shared_schema(db)
                    peer_inbox.schema(db)
                if {name for name, in db.execute("SELECT name FROM sqlite_master WHERE type='table'")} != TABLES:
                    raise AloneError('Duplum proof tables do not match.')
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


class _Reservation:
    def __init__(self, store):
        self.store = store

    def reserved(self, request_id):
        return False

    def payload(self, request_id):
        with self.store.lock:
            return 'clear', self.store.db.execute('SELECT data FROM requests WHERE id=?', (request_id,)).fetchone()

    @contextmanager
    def owner_slots(self, now):
        raise AloneError('Owner messages are unavailable in the Duplum proof window.')
        yield


class _Mods:
    def active_entry(self, *args, **kwargs):
        return None

    def readiness_cause(self, *args, **kwargs):
        return 'unverified'


class _Requests:
    def rows(self):
        raise AloneError('Additional delivery is unavailable in the Duplum proof window.')

    def save(self, row, commit=True, ordinary_proof=None):
        raise AloneError('Additional delivery is unavailable in the Duplum proof window.')

    def put(self, row):
        raise AloneError('Additional delivery is unavailable in the Duplum proof window.')

    @contextmanager
    def writer(self):
        raise AloneError('Additional delivery is unavailable in the Duplum proof window.')
        yield  # Keep this a context manager; entry always raises.


class _OwnerPin:
    def prepare(self, row):
        raise AloneError('Owner delivery is unavailable in the Duplum proof window.')

    def check(self, agent, revision):
        raise AloneError('Owner delivery is unavailable in the Duplum proof window.')


class _Attachments:
    def mount(self):
        return None

    def bind(self, value):
        if value is not None:
            raise AloneError('Attachments are unavailable in the Duplum proof window.')

    def current(self, mount):
        return mount is None

    def busy(self, agent):
        return True

    def event(self, mount, data, *, recheck):
        raise AloneError('Attachments are unavailable in the Duplum proof window.')

    def poll(self, mount, entry, *, recheck):
        raise AloneError('Attachments are unavailable in the Duplum proof window.')


class _Host:
    __slots__ = ('__store',)

    def __init__(self, store):
        object.__setattr__(self, '_Host__store', store)

    def __getattr__(self, name):
        if name not in HOST_MEMBERS:
            raise AttributeError(name)
        return getattr(self.__store, name)

    def __setattr__(self, name, value):
        raise AttributeError(name)

    def steered_turns(self):
        return ()

    def held_acceptance(self, request_id):
        return None

    def release_eligible(self, request_id):
        return False


class AloneStore:
    def __init__(self, state_dir, sessions_dir):
        self.state_dir = _canonical(state_dir)
        self.sessions_dir = os.path.realpath(os.fspath(sessions_dir))
        self.lock, self.stop = threading.RLock(), threading.Event()
        self.available, self.worker_failed = False, False
        self._driver_started = False
        self._peer_progress_clock = None
        self.mods, self.requests = _Mods(), _Requests()
        self.owner_pin, self.attachments = _OwnerPin(), _Attachments()
        self.reservation = _Reservation(self)
        self.host = _Host(self)
        self.codex = codex_delivery.CodexDelivery(self.host)
        self.db = self.owner_fd = self.folder = None
        try:
            self.folder = private_storage.open_folder(self.state_dir, private=True, listing=True, writable=True, alone=True)
            origin = _origin(self.folder)
            if peer_inbox.CONFIG_NAME in self.folder.names():
                raise AloneError('A shared inbox is unavailable in the Duplum proof window.')
            self.owner_fd = private_storage.open_private_rw(os.path.join(self.state_dir, LOCK_FILE))
            if not private_storage.try_lock(self.owner_fd):
                raise BlockingIOError(errno.EWOULDBLOCK, 'Duplum proof storage is already in use.')
            path = os.path.join(self.state_dir, DATABASE)
            fd = self.folder.open(DATABASE, private=True, single_link=True)
            try:
                header = os.read(fd, 100)
                if (len(header) != 100 or header[:16] != b'SQLite format 3\0'
                        or int.from_bytes(header[68:72], 'big') != origin):
                    raise OriginError('Duplum records do not match their proof origin.')
                if not private_storage.sqlite_companions_private(path, self.folder):
                    raise AloneError('Duplum SQLite companion files are unavailable.')
                identity = private_storage.file_identity(fd)[:2]
                self.db = _connect(path)
                if private_storage.path_identity(path) != identity:
                    raise AloneError('Duplum records changed while opening.')
            finally:
                os.close(fd)
            tables = {name for name, in self.db.execute("SELECT name FROM sqlite_master WHERE type='table'")}
            if tables - TABLES:
                raise RecordsError('The records contain tables outside the Duplum proof.')
            if tables != TABLES or self.db.execute('PRAGMA application_id').fetchone()[0] != origin:
                raise AloneError('Duplum proof tables or origin do not match.')
            rows = self._rows()
            self.db.execute('PRAGMA secure_delete = ON')
            with peer_bridge.transaction(self.db, self.lock):
                for row in rows:
                    if row.get('state') != 'sending':
                        continue
                    meta = peer_bridge.transport_metadata(self.db, transport_ids=(row['request_id'],)).get(row['request_id'])
                    if meta is not None and meta['launched_at'] is None:
                        row.update(state='failed', settled=True,
                                   error='Motet restarted before peer dispatch was authorized. Nothing was sent.')
                    else:
                        row.update(state='unknown', error='Motet restarted during sending. Delivery is unknown; it will not resend.')
                    self._write_request(row)
            self.peers = peer_bridge.PeerBridge(self.host, codex=self.codex)
            self.shared = _ProofBridge(self.host, peers=self.peers, codex=self.codex, mods=self.mods)
        except BaseException:
            self.close()
            raise

    def _metadata(self, path, ident):
        try:
            selected, source, info, _ = codex_transcript.open_pinned(self.sessions_dir, path, ident)
            source.close()
            if selected != path:
                raise codex_transcript.Unavailable('The active native transcript changed.')
            return info
        except (OSError, codex_transcript.Unavailable) as error:
            raise codex_delivery.MessagingError(400, str(error)) from None

    def _rows(self):
        rows = []
        for identity, raw in self.db.execute('SELECT id,data FROM requests'):
            row = json.loads(raw)
            if (not isinstance(row, dict) or row.get('request_id') != identity
                    or row.get('origin') != 'peer' or row.get('runtime') != 'codex' or row.get('bridge_version') != 2):
                raise AloneError('Only Codex peer records belong in the Duplum proof.')
            rows.append(row)
        return rows

    def _write_request(self, row, observations=(), *, hold_observed=False):
        """Persist an own peer row inside the caller's transaction; never send anything."""
        previous = self.db.execute('SELECT data FROM requests WHERE id=?', (row['request_id'],)).fetchone()
        if previous:
            try:
                saved = json.loads(previous[0])
            except (ValueError, TypeError):
                saved = None
            saved = saved if isinstance(saved, dict) else {}
            accepted = saved.get('codex_accepted_at')
            if (saved.get('agent') == row.get('agent') and saved.get('question') == row.get('question')
                    and codex_delivery.timestamp(accepted) and accepted > 0):
                row['codex_accepted_at'] = accepted
        terminal = peer_lifecycle.project_terminal(self.db, row['request_id'], dict(row))
        retained = self.db.execute('SELECT 1 FROM requests WHERE id=?', (row['request_id'],)).fetchone() if terminal else True
        peer_lifecycle.reconcile(self.db, row, hold_observed=hold_observed)
        peer_lifecycle.project_terminal(self.db, row['request_id'], row)
        if not terminal or retained:
            self.db.execute('INSERT OR REPLACE INTO requests VALUES (?,?)', (row['request_id'], json.dumps(row)))
            peer_progress.ensure(self.host, row)
            for observation in observations:
                peer_progress.observe(self.host, row, observation)

    def close(self):
        self.stop.set()
        with self.lock:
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
