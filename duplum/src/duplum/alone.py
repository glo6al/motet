"""Private, explicitly initialized storage for the isolated Codex proof window."""
from contextlib import contextmanager
import errno
import json
import os
from pathlib import Path
import secrets
import sqlite3
import threading

from duplum import codex_delivery, codex_transcript, peer_bridge, peer_inbox, peer_lifecycle, peer_progress, private_storage, storage
from duplum.host import HOST_MEMBERS
from duplum.delivery_records import DeliveryRecords
from duplum.storage_views import StorageViews
from duplum.proof_records import ProofOperations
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
    def _held_acceptance(self, request_id):
        return None

    def _release_eligible(self, request_id):
        return False

    def _resolve(self, agent_id, revision, *, quiet=False, admission=False):
        if self.store.worker_failed:
            raise peer_bridge.PeerError(503, WORKER_STOPPED)
        return super()._resolve(agent_id, revision, quiet=quiet, admission=admission)


class _ProofPeers(peer_bridge.PeerBridge):
    def _held_acceptance(self, request_id):
        return None

    def _release_eligible(self, request_id):
        return False


def _storage_call(function, *args, **kwargs):
    try:
        return function(*args, **kwargs)
    except storage.StorageError as error:
        if error.kind == 'locked':
            raise BlockingIOError(errno.EWOULDBLOCK, str(error)) from None
        error_type = {'origin': OriginError, 'records': RecordsError}.get(error.kind, AloneError)
        raise error_type(str(error)) from None


def _canonical(state_dir):
    return _storage_call(storage._canonical, state_dir, storage.PROOF_LAYOUT)


_pairs = storage._pairs


def _origin(folder):
    return _storage_call(storage._origin, folder, storage.PROOF_LAYOUT)


def _connect(path):
    return storage._connect(path)


def initialize(state_dir):
    """Create the same isolated proof records through the checked storage module."""
    return _storage_call(storage.initialize_proof, state_dir)


class _Reservation:
    def __init__(self, store):
        self.store = store

    @contextmanager
    def host_scope(self):
        """The proof has no separate host view; its entrance is explicitly inert."""
        yield

    def reserved(self, request_id):
        return False

    def payload(self, request_id):
        with self.store.lock:
            return 'clear', ProofOperations(self.store.db).payload(request_id).fetchone()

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
    @property
    def mode(self):
        return 'shared'

    def write_in(self, row, *, observations=(), hold_observed=False):
        raise AloneError('Additional delivery is unavailable in the Duplum proof window.')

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
        if name in ('db', 'lock'):
            try:
                views = self.__store._storage_views
            except AttributeError:
                pass
            else:
                return getattr(views.bridge, name)
        return getattr(self.__store, name)

    def __setattr__(self, name, value):
        raise AttributeError(name)

    def steered_turns(self):
        return ()

class AloneStore:
    @property
    def _storage_views(self):
        """The proof uses its existing opened connection and live lock only."""
        db, lock = self.db, self.lock
        if db is None or lock is None:
            raise AttributeError('Storage is not open.')
        return StorageViews.shared(db, lock)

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
        self._storage = None
        try:
            self._storage = _storage_call(storage.open_checked, self.state_dir, layout=storage.PROOF_LAYOUT)
            self.db, self.owner_fd, self.folder = self._storage.db, self._storage.owner_fd, self._storage.folder
            rows = self._rows()
            storage.StorageOperations(self.db).secure_delete_on()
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
            self.peers = _ProofPeers(self.host, codex=self.codex)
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
        for identity, raw in ProofOperations(self.db).rows():
            row = json.loads(raw)
            if (not isinstance(row, dict) or row.get('request_id') != identity
                    or row.get('origin') != 'peer' or row.get('runtime') != 'codex' or row.get('bridge_version') != 2):
                raise AloneError('Only Codex peer records belong in the Duplum proof.')
            rows.append(row)
        return rows

    def _write_request(self, row, observations=(), *, hold_observed=False):
        """Persist an own peer row inside the caller's transaction; never send anything."""
        previous = ProofOperations(self.db).payload(row['request_id']).fetchone()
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
        retained = ProofOperations(self.db).payload_exists(row['request_id']).fetchone() if terminal else True
        peer_lifecycle.reconcile(self.db, row, hold_observed=hold_observed)
        peer_lifecycle.project_terminal(self.db, row['request_id'], row)
        if not terminal or retained:
            DeliveryRecords._borrowed(self.db).replace_request(row['request_id'], json.dumps(row))
            peer_progress.ensure(self.host, row)
            for observation in observations:
                peer_progress.observe(self.host, row, observation)

    def close(self):
        self.stop.set()
        with self.lock:
            if self._storage is not None:
                self._storage.close()
                self._storage = None
            self.db = self.owner_fd = self.folder = None

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        self.close()
        return False
