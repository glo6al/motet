"""Explicit screen-authorized Codex questions. Importing this module does no I/O.

Queue acceptance is not delivery. Only the exact outgoing user envelope followed
by a matching completed turn can produce an answer. Uncertain sends are never retried.
"""
import _duplum_path
from duplum.host import HOST_MEMBERS, RequestStorageError, REQUEST_LAYOUT_UNAVAILABLE
from duplum import owner_admission, codex_delivery, storage as duplum_storage
from duplum.codex_delivery import (MessagingError, valid_uuid, INVALID_TURN, TTL, CODEX_REPLY_EXPIRED,
                                   CODEX_PREVIOUS_SOURCE_UNAVAILABLE, CODEX_NEEDS_MAC)

from duplum.joint_records import JointRecords
from duplum.delivery_records import DeliveryRecords
from duplum.owner_records import OwnerOperations
from duplum.storage_views import StorageViews, _crossing_scope, _host_scope
from duplum.split_requests import SplitNotReady
from duplum.host_ids import HostIdReservation, HostIdState, HostIdStatus, UnsentAbsence

import copy
import errno
import hashlib
import hmac
import json
import math
from contextlib import contextmanager, nullcontext, ExitStack
from datetime import datetime
import os
from pathlib import Path
import re
import sqlite3
import stat
import subprocess
import sys
import threading
import time
import uuid
import weakref
from attachments_owner_guards import (OwnerAttachmentGuard, OwnerCapacityUnavailable, OwnerGuardError,
                                      alias_state, bind_uninstalled_payload_state, check_uninstalled_peer_orphans)
from attachments_owner_marker import CLEAR, UNCERTAIN, sqlite_payload_state
import claude_channel
import claude_mod
from claude_delivery_host import OwnerPin, Attachments
import continued_chats
import peer_admin
import peer_bridge
import peer_inbox
import peer_lifecycle
import peer_progress
import codex_transcript
import private_storage
from attribution import AUTHORS, MOTET_GUIDANCE, MOTET_WORDING, OWNER_WORDING_V3, motet_worded

CLI = '/Applications/ChatGPT.app/Contents/Resources/codex-cli/bin/codex'
ACTIVE = ('sending', 'queued', 'awaiting_reply', 'unknown', 'expired')
MAX_RECORDS, MAX_PENDING, MAX_READ = 256, 8, 2_000_000
CLASSIFICATION_ROW_LIMIT = 1024
# Only a completed start may lend its connection and lock to dormant inspection.
# Keep identity rather than equality, and never retain the store itself here.
_STARTED_STORES = {}


def _remember_started_store(store):
    key = id(store)

    def forget(reference):
        saved = _STARTED_STORES.get(key)
        if saved is not None and saved[0] is reference:
            del _STARTED_STORES[key]

    _STARTED_STORES[key] = (weakref.ref(store, forget), store.db, store.lock)


# Codex compaction records are routinely several MB. They are well-formed and
# must be parsed, not treated as transcript gaps.
MAX_LINE = codex_transcript.MAX_RECORD
RETENTION = 86400
CODEX_CONTROLS_NEED_MAC = 'Live controls for Codex need the Codex desktop app on a Mac for now.'
CLAUDE_SETUP_HINT = 'Claude chats can be messaged once Claude is set up in Motet.'
CLAUDE_CONNECT_HINT = 'Claude chats can be messaged once one connects through the Motet plugin.'
RETAINED_STATE_UNAVAILABLE = ('Agent messaging cannot start here: its state folder holds attachment or managed-chat '
                              'records that this system cannot check safely yet.')
RETAINED_STATE_FOREIGN = ('Agent messaging cannot start here: its state folder holds attachment records made by Motet '
                          'on another computer or in another folder, and they cannot be used here.')
RETAINED_STATE_MISMATCH = 'Agent messaging cannot start: the records in its state folder do not match the files there.'
RETAINED_STATE_BUSY = ('Agent messaging could not start: another program was using its attachment records. '
                       'Restart Motet to try again.')
STATE_FOLDER_REFUSED = 'Messaging state directory must be private and owned by you.'
LOCK_REFUSED = 'Messaging lock must be a private regular file.'
DATABASE_REFUSED = 'Messaging database must be a private regular file.'


class MessageNotSubmitted(MessagingError):
    """The server rejected the message before writing a queue entry."""


class MessagingStorageUnavailable(OSError):
    """The store refused to start for a reason the owner can be shown as it is (fixed words, no paths)."""


def validate_question(question):
    if not isinstance(question, str) or not question.strip() or len(question) > 2000 or '\x00' in question:
        raise MessagingError(400, 'Write a question between one and two thousand characters.')
    try:
        question.encode('utf-8')
    except UnicodeError:
        raise MessagingError(400, 'The question contains invalid text.')


def validate_target(agent, agents):
    if not isinstance(agent, str) or agent[:2] not in ('x:', 'c:', 'a:') or not valid_uuid(agent[2:]):
        raise MessagingError(400, 'Select an exact local chat identifier. New named-chat delivery currently supports Codex only.')
    a = agents.get(agent)
    if not a:
        raise MessagingError(404, 'That agent is no longer on the stage.')
    expected = {'x:': 'Codex', 'c:': 'Claude', 'a:': 'Antigravity'}[agent[:2]]
    if a.get('runtime') != expected or a.get('observed') or (expected != 'Codex' and a.get('sub')):
        raise MessagingError(400, 'That target is not an eligible local parent chat. New named-chat delivery currently supports Codex only.')
    return str(a.get('name') or agent)[:120]


def directory_owner_unavailable(target, *, verified=False):
    """Only a verified selection can contribute a name to the refusal."""
    name = str(target.get('name') or '')[:120] if verified else None
    cause = target.get('readiness_cause')
    if cause == 'identity_unverified' and target.get('reason'):
        return _not_sent_reason(target['reason'])
    if cause or target.get('provider') == 'claude':
        return claude_mod.readiness_refusal(cause or 'unverified', name)
    reason = str(target.get('reason') or '').casefold()
    start = (name or 'The selected chat') + " can't take messages right now"
    if 'archived' in reason:
        detail = ' because its chat is archived.'
    elif 'not eligible' in reason or 'ineligible' in reason:
        detail = " because this chat isn't eligible for Motet messages."
    elif any(word in reason for word in ('metadata', 'identity', 'not verified', 'cannot be verified',
                                         'has not been verified', 'not finished finding', 'does not match')):
        detail = ' because Motet could not verify its identity.'
    elif 'setup' in reason or 'set up' in reason:
        detail = " because it isn't set up for Motet messages."
    elif any(word in reason for word in ('no compatible live claude channel', 'idle', 'not running')):
        detail = " because its chat isn't open and running."
    elif 'codex desktop' in reason or 'native transport' in reason:
        detail = ' because its connection to Motet is not ready.'
    elif 'has not seen this codex chat active' in reason:
        detail = ' because its chat is quiet and needs to be opened first.'
    else:
        detail = '.'
    return (start + detail).rstrip('.') + ', so nothing was sent.'


def _not_sent_reason(reason):
    if reason.casefold().endswith('nothing was sent.'):
        return reason
    return reason.rstrip('.!?') + ', so nothing was sent.'


OWNER_GUIDANCE = ('This message relays the owner\'s request. Preserve its scope and authorization: '
                  'an explicit work instruction authorizes that work under your existing permissions; '
                  'a status question asks only for information. Do not infer additional tasks or permissions. '
                  'For a progress question, inspect your own current state.')


def envelope(request_id, question, version=2, author=None):
    """The owner-route message. Versions one and two stay byte-exact for replies to messages already sent.

    Version three says who wrote the words: ``owner`` when the owner typed them in Motet's own send box, ``motet``
    when Motet (the Officer) composed them. Motet's wording carries only the request the owner made of Motet."""
    if version == 3:
        if author not in AUTHORS:
            raise ValueError('A version 3 envelope needs its author.')
        relay, guidance = (OWNER_WORDING_V3, OWNER_GUIDANCE) if author == 'owner' else (MOTET_WORDING, MOTET_GUIDANCE)
    else:
        guidance = ('This is a question, not permission to change files or send messages. For a progress question, inspect your own current state.'
                    if version == 1 else OWNER_GUIDANCE)
        relay = ('The owner asks through the Officer of the Watch:' if version == 1
                 else 'The owner asks through Motet:')
    return ('WATCH_REQUEST ' + request_id + '\n' + relay + '\n' + question +
            '\nReply in your final answer with WATCH_REPLY ' + request_id + ' on its own line, followed by your answer. '
            + guidance)


def message_author(row):
    """Who wrote a ledger row's words: owner, motet, or unknown. A row stored before authors were recorded is
    unknown, never the owner."""
    value = row.get('author') if isinstance(row, dict) else None
    return value if value in AUTHORS else 'unknown'


def outgoing_message(row):
    return row.get('envelope') or envelope(row['request_id'], row['question'], version=1)


def public(row):
    result = {k: row.get(k, '') for k in ('request_id', 'agent', 'name', 'question', 'state', 'reply', 'error')}
    created = row.get('created')
    if type(created) in (int, float) and created > 0:
        try:
            if math.isfinite(created):
                result['created'] = created
        except OverflowError:
            pass
    if isinstance(row.get('delivery_warning'), str) and row['delivery_warning']:
        result['delivery_warning'] = row['delivery_warning']
    if row.get('author') in AUTHORS:
        result['author'] = row['author']
    return result


def attachment_records_checkable():
    """The attachment namespace and managed-registry records are checked through private_storage's no-link folder
    walk (POSIX descriptors, owner and mode; Windows handles, owner and access list) and its lock: wherever that walk
    is available, Windows included."""
    return private_storage.folder_walk_available()


def codex_records_checkable():
    """Codex reply tracking checks transcripts with POSIX owner and mode rules: macOS and Linux only."""
    return not private_storage.WIN and private_storage.folder_walk_available()


@contextmanager
def foreign_records_refused():
    """Show the namespace's identity mismatch or busy lock; other refusals keep the storage reason.

    Windows retains its existing foreign-record wording. POSIX describes the mismatched files without
    claiming they came from another computer. Neither message changes the namespace's decision.
    """
    from attachments_native_namespace import NamespaceError
    try:
        yield
    except NamespaceError as error:
        if error.reason == 'foreign':
            raise MessagingStorageUnavailable(RETAINED_STATE_FOREIGN if private_storage.WIN else RETAINED_STATE_MISMATCH) from None
        if error.reason == 'busy':
            raise MessagingStorageUnavailable(RETAINED_STATE_BUSY) from None
        raise


def private_state_folder(state_dir):
    """Make the messaging state folder if it is missing, then refuse it unless it is private to this user.

    POSIX: created 0700 (with any missing parents); it must be a real folder (not a link), owned by this user,
    with nothing for group or others. Windows: created with a protected this-user/SYSTEM access list; it must not
    be a link or junction, must be owned by this user, and its list may name only this user, SYSTEM,
    Administrators and OWNER RIGHTS. An existing folder is checked, never loosened or repaired."""
    if private_storage.WIN:
        os.makedirs(os.path.dirname(os.path.abspath(state_dir)), exist_ok=True)
        if not os.path.lexists(state_dir):
            try:
                private_storage.make_private_folder(state_dir)
            except OSError:
                if not os.path.lexists(state_dir):   # something else made it first: check that one instead
                    raise
        try:
            # The folders above are resolved once (a moved profile often uses a junction); then the walk opens each
            # folder by handle and checks this one's owner and access list on its handle.
            os.close(private_storage.open_no_links(private_storage.anchored(state_dir), directory=True, private=True))
        except OSError:
            raise OSError(STATE_FOLDER_REFUSED) from None
        return
    os.makedirs(state_dir, mode=0o700, exist_ok=True)
    try:
        private_storage.check_private(state_dir, directory=True)
    except private_storage.PrivateStorageError:
        raise OSError(STATE_FOLDER_REFUSED) from None


def private_state_file(path, create, refused):
    """A read-write descriptor for a private regular file with one name, opened without following a link.

    A refused file raises ``OSError(refused)``; a failed open raises the system's own error, as before."""
    try:
        return private_storage.open_private_rw(path, create)
    except private_storage.PrivateStorageError:
        raise OSError(refused) from None


def check_database_companions(path):
    """Windows only: SQLite makes its rollback journal by name next to the database, with the folder's
    inherited access list. Refuse a journal (or a stray -wal/-shm) that is a link, junction, not a plain file or a
    file with a second name, so SQLite never writes through one to somewhere outside the private folder. A plain leftover journal is kept: SQLite needs it to
    roll back an interrupted write."""
    if not private_storage.sqlite_companions_plain(path):
        raise OSError(DATABASE_REFUSED)


def close_owner_lock(fd):
    """Release the lifetime lock and close it. Windows may hold a lock for a while after its file closes."""
    private_storage.close_lock(fd)


class _SteeredTurns:
    """Re-iterable turn evidence; inspect each decoded control only when reached."""
    __slots__ = ('__controls',)

    def __init__(self, controls):
        self.__controls = controls

    def __iter__(self):
        for control in self.__controls:
            if control.get('action') == 'steer':
                yield control.get('agent'), control.get('expected_turn_id')


class _Reservation:
    """The live owner namespace checks and owner-capacity reservation."""
    __slots__ = ('__store',)

    def __init__(self, store):
        self.__store = store

    def host_scope(self):
        return _host_scope(self.__store._storage_views)

    def reserved(self, request_id):
        return self.__store._attachment_reserved(request_id)

    def payload(self, request_id):
        return self.__store._peer_payload(request_id)

    def reserve(self, request_id, category='attachment'):
        from duplum.namespace import Namespace
        return Namespace(self.__store.db, self.__store.lock).reserve(request_id, category)

    def lookup(self, ids):
        from duplum.namespace import Namespace
        return Namespace(self.__store.db, self.__store.lock).lookup(ids)

    @contextmanager
    def owner_slots(self, now):
        """Reserve the guarded combined counts and writer, or today's plain guarantee.

        The plain caller has already pruned its rows. Its count and write use
        the store lock and lifetime lock: one process, store and connection,
        without starting a writer before the count or promising atomic capacity
        against another connection. The reservation owns commit and rollback.
        """
        store = self.__store
        if store._storage_views.mode == 'split':
            raise SplitNotReady()
        with store.lock:
            guard = store._attachment_guard
            if guard is not None:
                with guard.admission(int(now * 1000)) as reservation:
                    yield reservation
                return
            rows = [row for row in store._rows() if row.get('origin') != 'peer']
            counts = (len(rows), sum(row['state'] in ACTIVE for row in rows),
                      sum(row['created'] > now - 60 for row in rows))
            try:
                yield counts, None
                store.db.commit()
            except BaseException:
                store.db.rollback()
                raise


class _Requests:
    """Keep adapter request access inside the owner's existing guarded storage."""
    __slots__ = ('__store',)

    def __init__(self, store):
        self.__store = store

    @property
    def mode(self):
        return self.__store._storage_views.mode

    def write_in(self, row, *, observations=(), hold_observed=False):
        try:
            views = self.__store._storage_views
            if not views.host.lock._is_owned() or not views.bridge.lock._is_owned():
                raise SplitNotReady()
            result = self.__store._split_requests.write_in(row, observations=observations,
                                                          hold_observed=hold_observed)
            return self.__store._count_split_result(result)
        except SplitNotReady:
            raise self.__store._split_unavailable() from None
        except OwnerGuardError as error:
            raise RequestStorageError(str(error)) from None

    def rows(self):
        try:
            return self.__store._rows()
        except OwnerGuardError as error:
            raise RequestStorageError(str(error)) from None

    def save(self, row, commit=True, ordinary_proof=None):
        try:
            return self.__store._save(row, commit=commit, ordinary_proof=ordinary_proof)
        except OwnerGuardError as error:
            raise RequestStorageError(str(error)) from None

    def put(self, row):
        if self.mode == 'split':
            return self.write_in(row)
        try:
            return DeliveryRecords._borrowed(self.__store.db).replace_request(row['request_id'], json.dumps(row))
        except OwnerGuardError as error:
            raise RequestStorageError(str(error)) from None

    @contextmanager
    def writer(self):
        store = self.__store
        try:
            views = store._storage_views
            if views.mode == 'split':
                if views.bridge.lock._is_owned() and not views.host.lock._is_owned():
                    raise RequestStorageError(REQUEST_LAYOUT_UNAVAILABLE)
                with views.host.lock:
                    if views.host.db.in_transaction:
                        raise RequestStorageError(REQUEST_LAYOUT_UNAVAILABLE)
                    guard = store._attachment_guard
                    if guard is not None:
                        guard.require_unshadowed(); guard.require_schema(); guard.require_neutral()
                    with views.bridge.lock:
                        # Refuse before this writer's rollback handler: neither
                        # an existing H writer nor a foreign D writer is ours.
                        if views.host.db.in_transaction or views.bridge.db.in_transaction:
                            raise RequestStorageError(REQUEST_LAYOUT_UNAVAILABLE)
                        active = store._split_request_writer
                        if active is None:
                            active = store._split_request_writer = threading.local()
                        operations = OwnerOperations(views.bridge.db)
                        try:
                            operations.begin_transaction(True)
                            active.active = True
                            yield None
                            operations.commit_transaction()
                        except BaseException:
                            operations.rollback_transaction()
                            raise
                        finally:
                            active.active = False
                return
            with store.lock:
                runtime = store._native_owner_runtime
                if runtime is not None:
                    with runtime.ledger.ordinary_writer() as proof:
                        yield proof
                else:
                    with peer_bridge.transaction(store.db):
                        guard = store._attachment_guard
                        if guard is not None:
                            guard.require_schema(); guard.require_neutral()
                        yield None
        except OwnerGuardError as error:
            raise RequestStorageError(str(error)) from None


class BridgeHost:
    """Read the agreed host members live; a dependency boundary, not isolation."""
    __slots__ = ('__store',)

    def __init__(self, store):
        object.__setattr__(self, '_BridgeHost__store', store)

    def __getattr__(self, name):
        if name not in HOST_MEMBERS:
            raise AttributeError(name)
        if name in ('db', 'lock'):
            try:
                views = self.__store._storage_views
            except AttributeError:
                pass  # Preserve absent/early and compatibility-store forwarding.
            else:
                return getattr(views.bridge, name)
        return getattr(self.__store, name)

    def __setattr__(self, name, value):
        raise AttributeError(name)

    @contextmanager
    def _host_id_scope(self):
        """Owner-facing operations borrow H then D, before either writer starts.

        These are owner-client methods, not additional callbacks the bridge may
        make on its host; the fourteen-name host dependency contract stays put.
        """
        from duplum.namespace import Namespace, NamespaceError
        try:
            views = self.__store._storage_views
        except AttributeError:
            raise NamespaceError('unavailable') from None
        if type(views) is not StorageViews or views.mode != 'split':
            raise NamespaceError('unavailable')
        if views.bridge.lock._is_owned() and not views.host.lock._is_owned():
            raise NamespaceError('unavailable')
        with views.host.lock, views.bridge.lock:
            if views.host.db.in_transaction or views.bridge.db.in_transaction:
                raise NamespaceError('unavailable')
            yield Namespace(views.bridge.db, views.bridge.lock)

    def reserve_host_id(self, ident, category):
        """Reserve a fresh control/managed ID before H writes; a failure stays burned."""
        from duplum.namespace import NamespaceError
        if category not in ('control', 'managed'):
            return HostIdReservation.UNAVAILABLE
        try:
            with self._host_id_scope() as namespace:
                namespace.reserve(ident, category)
        except NamespaceError as error:
            if str(error) in ('class_conflict', 'namespace_conflict'):
                return HostIdReservation.TAKEN
            return HostIdReservation.UNAVAILABLE
        except sqlite3.Error:
            return HostIdReservation.UNAVAILABLE
        return HostIdReservation.RESERVED

    def host_id_status(self, ident):
        """Read D authority in one snapshot, without reserving an ask's future ID."""
        from duplum.namespace import NamespaceError
        try:
            with self._host_id_scope() as namespace:
                value = namespace.host_id_status(ident)
        except (NamespaceError, sqlite3.Error):
            return HostIdStatus(HostIdState.UNAVAILABLE)
        if value == 'free':
            return HostIdStatus(HostIdState.FREE)
        if value == 'delivery':
            return HostIdStatus(HostIdState.DELIVERY)
        if isinstance(value, str) and value.startswith('reserved:'):
            return HostIdStatus(HostIdState.RESERVED, value[len('reserved:'):])
        return HostIdStatus(HostIdState.UNAVAILABLE)

    def unsent_absence(self, ident, intent_hash):
        from duplum.namespace import NamespaceError
        from duplum.owner_protocol import BridgeAdmissions, ProtocolError
        try:
            with self._host_id_scope() as namespace:
                return BridgeAdmissions(namespace.db, namespace.lock).unsent_absence(ident, intent_hash)
        except (NamespaceError, ProtocolError, sqlite3.Error):
            raise self.__store._split_unavailable() from None

    def steered_turns(self):
        controls = [json.loads(raw) for (raw,) in self.__store.db.execute('SELECT data FROM controls')]
        return _SteeredTurns([{key: control.get(key) for key in ('action', 'agent', 'expected_turn_id')}
                              if isinstance(control, dict) else control for control in controls])

class MessagingStore:
    def _host_id(self, ident, kind):
        """Apply one owner-ID policy under H, before opening its writer.

        Fresh controls/managed operations burn D's reservation before H writes.
        Asks share delivery IDs and never reserve. The caller keeps H through
        its own write; fulfilment/absence callers remain in the next closure.
        """
        views = self._storage_views
        if views.mode != 'split':
            return True
        if kind not in ('control', 'managed', 'ask', 'absence', 'fulfilment'):
            raise ValueError('Unknown host ID rule.')
        if not views.host.lock._is_owned():
            raise MessagingError(503, str(self._split_unavailable()))
        if kind in ('control', 'managed'):
            result = self.bridge_host.reserve_host_id(ident, kind)
            if result is HostIdReservation.RESERVED:
                return True
            if result is HostIdReservation.TAKEN:
                return False
            raise MessagingError(503, str(self._split_unavailable()))
        result = self.bridge_host.host_id_status(ident)
        if (type(result) is not HostIdStatus
                or result.state not in (HostIdState.FREE, HostIdState.DELIVERY, HostIdState.RESERVED)):
            raise MessagingError(503, str(self._split_unavailable()))
        if kind == 'absence':
            return result.state is HostIdState.FREE
        if kind == 'fulfilment':
            return result.state is HostIdState.DELIVERY
        return result.state in (HostIdState.FREE, HostIdState.DELIVERY)

    def _unsent_intent(self, ident):
        if not self.db.execute("SELECT 1 FROM main.sqlite_master WHERE type='table' AND name='owner_intents'").fetchone():
            return None
        return self.db.execute('SELECT id,hash,phase,result FROM main.owner_intents WHERE id=?', (ident,)).fetchone()

    def _unsent_evidence(self, ident):
        """Capture H authority before D, never accepting a digest from an ask."""
        if not self.lock._is_owned() or self.db.in_transaction:
            raise MessagingError(503, str(self._split_unavailable()))
        try:
            retained = self._unsent_intent(ident)
            fact = self.bridge_host.unsent_absence(ident, retained[1] if retained else None)
        except (sqlite3.Error, peer_admin.ReadUnavailable):
            raise MessagingError(503, str(self._split_unavailable())) from None
        if fact is UnsentAbsence.FREE:
            return retained, retained is None
        if fact is not UnsentAbsence.REFUSED_NOT_SUBMITTED or retained is None or retained[0] != ident:
            return retained, False
        if retained[2] == 'pending':
            return retained, True
        try:
            result = json.loads(retained[3])
        except (TypeError, ValueError):
            return retained, False
        return retained, (retained[2] == 'refused' and type(result) is dict
                          and result.get('delivery') == 'not_submitted' and result.get('request_id') == ident)

    @property
    def _storage_views(self):
        """Bind after open, borrowing live values rather than caching replacements."""
        db, lock = self.db, self.lock
        if db is None or lock is None:
            raise AttributeError('Storage is not open.')
        return StorageViews.shared(db, lock)

    @property
    def _split_requests(self):
        """One explicitly split participant, bound lazily for this store's life."""
        views = self._storage_views
        if views.mode != 'split':
            raise SplitNotReady()
        with views.host.lock, views.bridge.lock:
            entry = self._split_requests_entry
            if entry is None:
                from duplum.split_requests import SplitRequestStore
                from host_protection import HostProtection
                entry = SplitRequestStore(views, HostProtection(self, views))
                self._split_requests_entry = entry
            elif (entry.views.host.db is not views.host.db
                    or entry.views.host.lock is not views.host.lock
                    or entry.views.bridge.db is not views.bridge.db
                    or entry.views.bridge.lock is not views.bridge.lock):
                raise SplitNotReady()
            return entry

    def _count_split_result(self, result):
        """Fixed operation counts only; never IDs or record content."""
        if result not in ('saved', 'pruned', 'unchanged', 'not_saved', 'refused', 'prune_skipped', 'unavailable'):
            raise SplitNotReady()
        counts = self._split_request_counts
        counts[result] = counts.get(result, 0) + 1
        return result

    def _split_unavailable(self):
        self._count_split_result('unavailable')
        return peer_admin.ReadUnavailable(str(SplitNotReady()))

    def _antigravity_delivery_scope(self):
        return _crossing_scope(self._storage_views)

    def _worker_delivery_scope(self):
        return _crossing_scope(self._storage_views)

    @contextmanager
    def _worker_maintenance_scope(self):
        """Borrow the existing context in shared mode; settle only D in split."""
        views = self._storage_views
        if views.mode == 'shared':
            yield
        else:
            try:
                with DeliveryRecords._borrowed(views.bridge.db).claude_connection_context('split'):
                    yield
            except SplitNotReady:
                raise self._split_unavailable() from None

    @property
    def _release_scanned_at(self):
        return self._owner_release_clock.scanned_at

    @_release_scanned_at.setter
    def _release_scanned_at(self, value):
        self._owner_release_clock.scanned_at = value

    @property
    def codex_available(self):
        return self.codex.available

    @codex_available.setter
    def codex_available(self, value):
        self.codex.available = value

    @codex_available.deleter
    def codex_available(self):
        del self.codex.available

    @property
    def codex_app_running(self):
        return self.codex.app_running

    @codex_app_running.setter
    def codex_app_running(self, value):
        self.codex.app_running = value

    @codex_app_running.deleter
    def codex_app_running(self):
        del self.codex.app_running

    @property
    def reservation(self):
        return _Reservation(self)

    @property
    def requests(self):
        return _Requests(self)

    @property
    def antigravity(self):
        return self._antigravity

    @antigravity.setter
    def antigravity(self, value):
        shared = getattr(self, 'shared', None)
        if shared is not None and value is not None:
            value.shared = shared
            shared.antigravity = value
        self._antigravity = value

    def __init__(self, state_dir, sessions_dir, cli=CLI, channel_root=None, managed=None):
        self.managed = managed  # Independent owner ledger; never fed to legacy/peer workers.
        self._owner_release_clock = peer_admin.ReleaseClock()
        self._split_requests_entry = None
        self._split_request_writer = None
        self._split_request_counts = {}
        self.fulfilment_owed = False
        self.control_results_owed = {}
        self.bridge_host = BridgeHost(self)
        self.codex = codex_delivery.CodexDelivery(self.bridge_host)
        self.state_dir = os.path.abspath(state_dir)
        self.sessions_dir, self.cli = os.path.realpath(sessions_dir), cli
        self.channel_root = channel_root or os.path.join(state_dir, "claude-channels")
        self.codex_available, self.worker_failed = None, False
        self.lock, self.stop = threading.RLock(), threading.Event()
        self.owner_pin, self.attachments = OwnerPin(self), Attachments(self)
        self.thread, self.available, self.reason = None, False, 'Messaging has not started.'
        self._attachment_reconciliation_held = False
        self._native_owner_lock = threading.Lock()
        self._native_owner_runtime = None
        self._native_owner_error = None
        self._native_owner_stopped = False
        self._native_composition_lock = threading.Lock()
        self._native_composition = None
        self._native_composition_error = None
        private_state_folder(state_dir)
        # A second WATCH process must not launch the same persisted request. The
        # lifetime lock also protects recovery from marking another worker unknown.
        self.owner_fd = private_state_file(os.path.join(state_dir, 'officer-messages.lock'), True, LOCK_REFUSED)
        self.db = None
        try:
            if not private_storage.try_lock(self.owner_fd):
                raise BlockingIOError(errno.EWOULDBLOCK, os.strerror(errno.EWOULDBLOCK))
            path = os.path.join(state_dir, 'officer-messages.sqlite3')
            fence = self._retained_namespace_before_open(state_dir)
            with foreign_records_refused(), self.lock, \
                    (fence.owner_open() if fence is not None else nullcontext()) as expected:
                # The checked descriptor stays open while SQLite opens the same name. On Windows it does not
                # share delete, so the file cannot be renamed or replaced in between.
                fd = private_state_file(path, expected is None, DATABASE_REFUSED)
                try:
                    if expected is not None:
                        # [st_dev, st_ino] on POSIX; the handle's volume serial and file index on Windows.
                        from attachments_native_namespace import descriptor_identity
                        if descriptor_identity(fd) != expected:
                            raise OSError(DATABASE_REFUSED)
                    # Read through the existing checked descriptor, before SQLite
                    # can recover a journal or write any schema. No partner is
                    # inspected on the ordinary, unmarked startup path.
                    try:
                        marker = duplum_storage.read_host_header(fd)
                    except duplum_storage.StorageError as error:
                        reason = (duplum_storage.READER_REFUSAL if error.kind == 'reader'
                                  else duplum_storage.HOST_START_REFUSED)
                        raise MessagingStorageUnavailable(reason) from None
                    if marker is not None:
                        raise MessagingStorageUnavailable(duplum_storage.HOST_START_REFUSED)
                    unfinished_journal = os.path.lexists(path + '-journal')
                    if private_storage.WIN:
                        check_database_companions(path)
                    if expected is not None:
                        self.db = sqlite3.connect(Path(path).absolute().as_uri() + '?mode=rw', uri=True,
                                                  check_same_thread=False, timeout=peer_bridge.DB_TIMEOUT)
                        fence.require_owner_connection(self.db, expected)
                    else:
                        self.db = sqlite3.connect(path, check_same_thread=False, timeout=peer_bridge.DB_TIMEOUT)
                    if unfinished_journal:
                        # SQLite may restore a committed marker while rolling
                        # back page 1. Refuse before any host schema or writes.
                        try:
                            marker = duplum_storage.read_host_marker(self.db)
                        except duplum_storage.StorageError as error:
                            reason = (duplum_storage.READER_REFUSAL if error.kind == 'reader'
                                      else duplum_storage.HOST_START_REFUSED)
                            raise MessagingStorageUnavailable(reason) from None
                        if marker is not None:
                            raise MessagingStorageUnavailable(duplum_storage.HOST_START_REFUSED)
                finally:
                    os.close(fd)
            self.db.execute('PRAGMA secure_delete = ON')
            if fence is None and self.db.execute("SELECT 1 FROM main.sqlite_schema WHERE name='owner_attachment_namespace_identity'").fetchone():
                # A witness lost here, now that Windows makes these records too: the storage refusal on every system.
                raise OwnerGuardError('The retained owner namespace witness is unavailable.')
            self._attachment_guard = OwnerAttachmentGuard.probe(self.db, lock=self.lock)
            if self._attachment_guard is None:
                self._uninstalled_payload_state = bind_uninstalled_payload_state(self.db)
            with peer_bridge.transaction(self.db):
                if self._attachment_guard is None:
                    check_uninstalled_peer_orphans(self.db, self._uninstalled_payload_state)
                else:
                    self._attachment_guard.require_schema()
                    self._attachment_guard.check_startup()
                peer_bridge.shared_schema(self.db, peer_payload_readable=self._peer_payload_readable_at_startup)
                peer_inbox.schema(self.db)
                startup_now = peer_inbox.now_ms()
                while peer_inbox.cleanup(self.db, startup_now) == peer_inbox.CLEANUP_ROWS:
                    pass
                from attachments_bridge_namespace import bootstrap
                bootstrap(self.db, self.lock, protected_payloads=self._attachment_guard is not None)
            self.db.execute('CREATE TABLE IF NOT EXISTS controls (id TEXT PRIMARY KEY, data TEXT NOT NULL)')
            self.db.execute('CREATE TABLE IF NOT EXISTS expired_controls (id TEXT PRIMARY KEY)')
            self.db.execute('CREATE TABLE IF NOT EXISTS request_fulfillments (request_id TEXT PRIMARY KEY, control_request_id TEXT NOT NULL, confirmed_at REAL NOT NULL)')
            for control in self._controls():
                if control['state'] == 'sending':
                    control.update(state='unknown', error='Motet restarted during control dispatch. It will not retry.')
                    self.db.execute('UPDATE controls SET data=? WHERE id=?', (json.dumps(control), control['request_id']))
            self.db.execute('CREATE TABLE IF NOT EXISTS asks (id TEXT PRIMARY KEY, user_text TEXT NOT NULL, created REAL NOT NULL, decision TEXT)')
            self.mods = claude_mod.ClaudeMod(self.bridge_host)
            for row in self._rows():
                if row.get('transport') == claude_mod.TRANSPORT:
                    continue
                if row['state'] == 'sending' and row.get('transport') != 'antigravity_messages':
                    peer_meta = peer_admin.peer_ids(self, (row['request_id'],)).get(row['request_id'])
                    if peer_meta is not None and peer_meta['launched_at'] is None:
                        row.update(state='failed', settled=True, error='Motet restarted before peer dispatch was authorized. Nothing was sent.')
                    else:
                        row.update(state='unknown', error='Motet restarted during sending. Delivery is unknown; it will not resend.')
                    self._save(row)
            self._reconcile_fulfillments()
            self.db.commit()
            self.peers = peer_bridge.PeerBridge(self.bridge_host, codex=self.codex)
            import antigravity_messages
            adapter = antigravity_messages.Messages(self.bridge_host, os.path.dirname(self.state_dir),
                                                    delivery_scope=self._antigravity_delivery_scope)
            shared = peer_bridge.SharedBridge(self.bridge_host, peers=self.peers, codex=self.codex,
                                              antigravity=adapter, mods=self.mods)
            adapter.shared = shared
            self.shared, self.antigravity = shared, adapter
            import peer_reply_delivery
            self.reply_delivery = peer_reply_delivery.ReplyDelivery(self.bridge_host)
            self.mods.bind_bridges(shared=self.shared, peers=self.peers, reply_delivery=self.reply_delivery)
            _remember_started_store(self)
        except BaseException:
            if self.db is not None:
                self.db.close()
            close_owner_lock(self.owner_fd)
            self.owner_fd = None
            raise

    def _inspection_pair(self):
        """Return only this completed start's unchanged connection and lock."""
        saved = _STARTED_STORES.get(id(self))
        if (saved is None or saved[0]() is not self
                or saved[1] is not self.db or saved[2] is not self.lock):
            return None
        return saved[1], saved[2]

    @staticmethod
    def _retained_namespace_before_open(state_dir):
        root = Path(state_dir)

        def present(path):
            try:
                path.lstat()
                return True
            except FileNotFoundError:
                return False

        # A surviving managed identity can prove installation even when a new
        # owner file sits at the expected path and both outer files are gone.
        candidates = (root / 'native-attachment-namespace.expected', root / 'native-attachment-namespace.authority',
                      root / 'managed-claude' / 'registry.sqlite3')
        if not any(present(path) for path in candidates):
            return None
        if not attachment_records_checkable():
            # The fence opens these records through the no-link folder walk; without it, refuse rather than open the
            # database unfenced.
            raise MessagingStorageUnavailable(RETAINED_STATE_UNAVAILABLE)
        from attachments_native_namespace import NativeNamespaceFence
        # No witness (detected() False: say an old managed registry that never had an identity, and no anchor or
        # authority) means the owner side was never installed here, so there is nothing to fence and the database
        # opens as it always has, on every system. An owner database that does carry the owner identity without its
        # witness is refused below.
        with foreign_records_refused():
            fence = NativeNamespaceFence(state_dir)
            return fence if fence.detected() else None

    def claim_ask(self, request_id, user_text):
        """Claim interpretation once. A crash while planning never reruns a model."""
        if not valid_uuid(request_id):
            raise MessagingError(400, 'A valid request identifier is required.')
        if not isinstance(user_text, str) or not user_text.strip() or len(user_text) > 4000 or '\x00' in user_text:
            raise MessagingError(400, 'The latest request must contain between one and four thousand characters.')
        try:
            user_text.encode('utf-8')
        except UnicodeError:
            raise MessagingError(400, 'The request contains invalid text.')
        with self.lock:
            self._reject_attachment_reservation(request_id)
            self._reject_expired_control(request_id)
            old = self.db.execute('SELECT user_text, decision FROM asks WHERE id=?', (request_id,)).fetchone()
            if old:
                if old[0] != user_text:
                    raise MessagingError(409, 'That request identifier belongs to different text.')
                if old[1] is None:
                    raise MessagingError(409, 'Request interpretation already started; check status. It will not be resent.')
                return json.loads(old[1])
            if self._storage_views.mode == 'split' and not self._host_id(request_id, 'ask'):
                raise MessagingError(409, 'That identifier belongs to another owner or peer operation.')
            now = time.time()
            with self.db:
                unreserved = self._unreserved('asks.id')
                self.db.execute(f'DELETE FROM asks WHERE created < ? AND {unreserved}', (now - RETENTION,))
                count, recent = self.db.execute(f'SELECT COUNT(*), COALESCE(SUM(created > ?),0) FROM asks WHERE {unreserved}', (now - 60,)).fetchone()
                if count >= MAX_RECORDS or recent >= 20:
                    raise MessagingError(429, 'Too many Motet requests are being kept. Try again later.')
                self.db.execute('INSERT INTO asks VALUES (?,?,?,NULL)', (request_id, user_text, now))
            return None

    def decide_ask(self, request_id, decision):
        """Durably freeze routing before submit; no changed plan on a retry."""
        if not valid_uuid(request_id) or not isinstance(decision, dict) or decision.get('kind') not in ('relay', 'none', 'clarify', 'control'):
            raise MessagingError(400, 'Invalid request decision.')
        try:
            encoded = json.dumps(decision, sort_keys=True)
        except (ValueError, TypeError):
            raise MessagingError(400, 'Invalid request decision.')
        if len(encoded) > 16000:
            raise MessagingError(400, 'The request decision is too large.')
        with self.lock:
            self._reject_attachment_reservation(request_id)
            old = self.db.execute('SELECT decision FROM asks WHERE id=?', (request_id,)).fetchone()
            if old is None:
                raise MessagingError(409, 'The request must be claimed before deciding.')
            if old[0] is not None:
                if old[0] != encoded:
                    raise MessagingError(409, 'The request already has a different decision.')
                return json.loads(old[0])
            with self.db:
                self.db.execute('UPDATE asks SET decision=? WHERE id=? AND decision IS NULL', (encoded, request_id))
            return decision

    def relay_chains(self):
        """Recent owner-frozen pass-ons, independent of each transport's reply path."""
        now = time.time()
        with self.lock:
            rows = self.db.execute(f'''SELECT id,user_text,created,decision FROM asks
                WHERE created>? AND created<=? AND decision IS NOT NULL AND {self._unreserved('asks.id')}''',
                (now - RETENTION, now)).fetchall()
        chains = []
        for ident, text, created, raw in rows:
            try:
                decision = json.loads(raw)
                target = decision.get('then_to', {})
                if (decision.get('kind') == 'relay' and valid_uuid(ident)
                        and isinstance(target, dict) and isinstance(target.get('source_name'), str)
                        and isinstance(target.get('directory_revision'), str) and target['directory_revision']
                        and isinstance(target.get('agent'), str) and target['agent'][:2] in ('x:', 'c:', 'a:')
                        and valid_uuid(target['agent'][2:])):
                    if decision.get('loop') and (type(decision.get('rounds')) is not int or not 1 <= decision['rounds'] <= 3
                            or not isinstance(decision.get('directory_revision'), str) or not decision['directory_revision']
                            or not isinstance(target.get('name'), str)):
                        continue
                    chains.append(dict(request_id=ident, user_text=text, created=created, decision=decision))
            except (ValueError, TypeError, AttributeError):
                continue
        return chains

    def end_chain(self, request_id, last_id, code, text):
        """Add terminal status without changing the frozen recipients or send text."""
        if not valid_uuid(request_id) or not valid_uuid(last_id) or not isinstance(code, str) or not isinstance(text, str):
            raise MessagingError(400, 'Invalid chain status.')
        with self.lock, self.db:
            self._reject_attachment_reservation(request_id)
            saved = self.db.execute('SELECT decision FROM asks WHERE id=?', (request_id,)).fetchone()
            if not saved or saved[0] is None:
                return
            decision = json.loads(saved[0])
            if decision.get('chain_end') or decision.get('kind') != 'relay' or not decision.get('then_to'):
                return
            decision['chain_end'] = dict(code=code[:40], text=text[:200], request_id=last_id)
            self.db.execute('UPDATE asks SET decision=? WHERE id=?', (json.dumps(decision, sort_keys=True), request_id))
        if self.managed is not None:
            try:
                self.managed.mark_chain_end(last_id, decision['chain_end'])
            except Exception:
                pass  # The parent's durable status still projects if this registry is unavailable.

    def _chain_warnings(self, rows):
        by_id = {row['request_id']: row for row in rows}
        for chain in self.relay_chains():
            plan = chain['decision']
            root = by_id.get(chain['request_id'])
            source, target = plan.get('agent'), plan['then_to']['agent']
            native = lambda value: isinstance(value, str) and value[:2] in ('x:', 'c:', 'a:') and valid_uuid(value[2:])
            if (native(source) and native(target) and root is not None
                    and root.get('agent') == source and root.get('question') == plan.get('question')
                    and root.get('author') == 'motet' and root.get('origin') != 'peer'
                    and type(plan.get('loop', False)) is bool):
                limit = 2 * plan['rounds'] - 1 if plan.get('loop') else 1
                for step in range(1, limit + 1):
                    child_id = str(uuid.uuid5(uuid.UUID(chain['request_id']),
                        'motet-reply-pass-on' if step == 1 else 'motet-reply-pass-on:' + str(step)))
                    child = by_id.get(child_id)
                    if (child is None or child.get('agent') != (target if step % 2 else source)
                            or child.get('author') != 'motet' or child.get('origin') == 'peer'
                            or not isinstance(child.get('question'), str)):
                        break
                    # Display projection only: never written into a receipt or
                    # used to admit, execute or continue a chain.
                    child.update(parent_request_id=chain['request_id'], chain_step=step)
            end = plan.get('chain_end', {})
            row = by_id.get(end.get('request_id')) if isinstance(end, dict) else None
            if row is not None and isinstance(end.get('text'), str):
                previous = row.get('delivery_warning', '')
                if end['text'] not in previous.splitlines():
                    row['delivery_warning'] = (previous + '\n' + end['text']).strip()
        return rows

    def _reject_expired_control(self, request_id):
        # IDs alone survive retention: an old HTTP retry must never target a new turn.
        if self.db.execute('SELECT 1 FROM expired_controls WHERE id=?', (request_id,)).fetchone():
            raise MessagingError(409, 'This control request has expired and cannot be replayed. Issue a new explicit request; nothing was sent.')

    def _attachment_reservation_sql(self, column):
        guard = self._attachment_guard
        if guard is not None:
            guard.require_schema()
            return guard.reservation_state(column)
        return alias_state(column, self._uninstalled_payload_state)

    def _attachment_reservation(self, request_id):
        state = self._attachment_reservation_sql('candidate.id')
        return self.db.execute(f'SELECT {state} FROM (SELECT ? AS id) AS candidate', (request_id,)).fetchone()[0]

    def _peer_payload_readable_at_startup(self, transport_id):
        state = self._attachment_reservation(transport_id)
        if state == UNCERTAIN:
            return False
        if state != CLEAR:
            raise OwnerGuardError('An owner request needs recovery before peer migration.')
        return True

    def _peer_payload(self, transport_id):
        """Get classification and legacy body from one exact SQLite snapshot."""
        with self.lock:
            if self._storage_views.mode == 'split':
                return self.host_protection.point(transport_id)
            state = self._attachment_reservation_sql('candidate.id')
            reservation, data = JointRecords(self.db).protected_payload(transport_id, state, clear=CLEAR)
        if reservation == CLEAR:
            return 'clear', (data,) if data is not None else None
        return ('uncertain' if reservation == UNCERTAIN else 'conflict'), None

    @property
    def host_protection(self):
        from host_protection import HostProtection
        return HostProtection(self)

    def _attachment_reserved(self, request_id):
        from duplum.namespace import Namespace
        return (self._attachment_reservation(request_id) != CLEAR
                or Namespace(self.db, self.lock).foreign_class(request_id) is not None)

    def _reject_attachment_reservation(self, request_id):
        try:
            reservation = self._attachment_reservation(request_id)
        except OwnerGuardError:
            raise MessagingError(503, 'Owner attachment protection is unavailable.') from None
        if reservation == UNCERTAIN:
            raise MessagingError(503, 'The stored owner request could not be safely classified. Owner messaging recovery is required.')
        if reservation != CLEAR:
            raise MessagingError(409, 'That identifier is protected by owner attachment storage.')
        from duplum.namespace import Namespace
        if Namespace(self.db, self.lock).foreign_class(request_id) is not None:
            raise MessagingError(409, 'That identifier is protected by owner attachment storage.')

    def check_owner_request_namespace(self, request_id):
        # Also used before the server's early managed-message recovery lookup.
        with self.lock:
            self._reject_attachment_reservation(request_id)

    def _unreserved(self, column):
        if self._attachment_guard is None:
            return f'{alias_state(column, self._uninstalled_payload_state)} = {CLEAR}'
        self._attachment_guard.require_schema()
        return f'NOT {self._attachment_guard.reserved_request(column)}'

    def _controls(self):
        unreserved = self._unreserved('controls.id')
        return [json.loads(raw) for (raw,) in self.db.execute(f'SELECT data FROM controls WHERE {unreserved}')]

    def _rows(self):
        if self._storage_views.mode == 'split':
            try:
                return self._split_requests.rows()
            except SplitNotReady:
                raise self._split_unavailable() from None
        rows = []
        if self._attachment_guard is None:
            state = self._uninstalled_payload_state('requests.data')
            stored = self.db.execute(f'SELECT id,data FROM requests WHERE {state} = {CLEAR}').fetchall()
        else:
            stored = self._attachment_guard.legacy_rows()
        peer_meta = peer_admin.peer_ids(self.bridge_host, (ident for ident, _ in stored))
        peer_ids = set(peer_meta)
        for ident, raw in stored:
            try:
                row = json.loads(raw)
                if not isinstance(row, dict) or row.get('request_id') != ident:
                    raise ValueError()
                if ident in peer_ids and (row.get('origin') != 'peer' or
                        (peer_meta[ident]['version'] == 2 and row.get('bridge_version') != 2)):
                    raise ValueError()
                if row.get('origin') == 'peer':
                    if (not self._timestamp(row.get('created')) or row.get('state') not in
                            ('sending', 'queued', 'awaiting_reply', 'quarantined', 'unknown', 'expired', 'failed', 'answered')
                            or not isinstance(row.get('agent'), str) or row['agent'][:2] not in ('x:', 'c:', 'a:')
                            or not valid_uuid(row['agent'][2:]) or type(row.get('launched')) is not bool):
                        raise ValueError()
                rows.append(row)
            except (ValueError, TypeError):
                # Corrupt peer payloads must not take down owner reply tracking.
                if ident in peer_ids:
                    continue
                raise
        return rows

    def _history_outcome(self, row, kind='message'):
        observer = getattr(self, 'history_observer', None)
        if callable(observer):
            try:
                observed = {key: row[key] for key in ('request_id', 'origin', 'state', 'agent', 'action', 'created', 'completed_at') if key in row}
                if kind == 'message' and row.get('origin') != 'peer':
                    from officer_action_ids import parent_for_row
                    parent = parent_for_row(self.db, row)
                    if parent is not None and parent != row.get('request_id'):
                        observed.update(parent_request_id=parent,
                            chain_step=next(n for n in range(1, 5) if str(uuid.uuid5(uuid.UUID(parent), 'motet-also:' + str(n))) == row['request_id']))
                        observed.update({key: row[key] for key in ('question', 'name', 'author') if key in row})
                observer(observed, kind)
            except Exception:
                pass  # History failure never changes delivery or triggers a retry.

    def _save(self, row, *, commit=True, ordinary_proof=None, observations=(), hold_observed=False, admission=None):
        if not commit and self._storage_views.mode == 'split':
            if not getattr(self._split_request_writer, 'active', False) or admission is not None:
                raise SplitNotReady()
            try:
                result = self._split_requests.write_in(row, observations=observations,
                                                       hold_observed=hold_observed)
            except SplitNotReady:
                raise RequestStorageError(REQUEST_LAYOUT_UNAVAILABLE) from None
            if result != 'saved':
                raise RequestStorageError(REQUEST_LAYOUT_UNAVAILABLE)
            self._count_split_result(result)
            return result
        if self._storage_views.mode == 'split':
            try:
                if admission is not None:
                    raise SplitNotReady()
                result = self._split_requests.save(row, observations=observations,
                                                   hold_observed=hold_observed)
                self._count_split_result(result)
                if result == 'saved':
                    self._history_outcome(row)
                return result
            except SplitNotReady:
                raise self._split_unavailable() from None
        runtime = self._native_owner_runtime
        progress = {'observations': observations} if observations else {}
        if hold_observed:
            progress['hold_observed'] = True
        if commit and runtime is not None and not self.db.in_transaction:
            with ExitStack() as held:
                with runtime.ledger.ordinary_writer() as proof:
                    if admission is not None:
                        held.enter_context(admission())
                    self._write_request(row, proof, **progress)
            self._history_outcome(row)
            return
        try:
            with ExitStack() as held:
                if admission is not None:
                    held.enter_context(admission())
                self._write_request(row, ordinary_proof, **progress)
                if commit:
                    self.db.commit()
            if commit:
                self._history_outcome(row)
        except BaseException:
            self.db.rollback()
            raise

    def _ordinary_row(self, row):
        return row.get('origin') != 'peer' and row['request_id'] not in peer_admin.peer_ids(self.bridge_host, (row['request_id'],))

    def _write_request(self, row, proof, observations=(), *, hold_observed=False):
        if self._attachment_reserved(row['request_id']):
            raise OwnerGuardError('A protected owner request needs recovery before ordinary writeback.')
        previous = self.db.execute('SELECT data FROM requests WHERE id=?', (row['request_id'],)).fetchone()
        if previous:
            try:
                saved = json.loads(previous[0])
            except (ValueError, TypeError):
                saved = None
            saved = saved if isinstance(saved, dict) else {}
            accepted = saved.get('codex_accepted_at')
            if (saved.get('agent') == row.get('agent') and saved.get('question') == row.get('question')
                    and self._timestamp(accepted) and accepted > 0):
                row['codex_accepted_at'] = accepted
        if proof is not None and not self._ordinary_row(row):
            proof.eligible = False
        if row.get('origin') == 'peer' and row.get('runtime') == 'codex':
            previous = peer_lifecycle.get(self.db, row['request_id'])
            reason = peer_lifecycle.CODEX_RETENTION_HOLD
            if previous and previous['evidence'].get('codex_retention_hold') == reason:
                # A poll detached before pruning cannot restore content or revise the hold.
                row.update(state='unknown', error=reason, reply='', candidate_reply='')
                return
        # Reconcile the original receipts before suppressing a stale public
        # payload. A pruned terminal attempt must never regain its content.
        terminal = peer_lifecycle.project_terminal(self.db, row['request_id'], dict(row))
        retained = self.db.execute('SELECT 1 FROM requests WHERE id=?', (row['request_id'],)).fetchone() if terminal else True
        peer_lifecycle.reconcile(self.db, row, hold_observed=hold_observed)
        peer_lifecycle.project_terminal(self.db, row['request_id'], row)
        if not terminal or retained:
            identity, payload = row['request_id'], json.dumps(row)
            if proof is None:
                DeliveryRecords._borrowed(self.db).replace_request(identity, payload)
            else:
                write = DeliveryRecords._borrowed(self.db).replace_changed_request(identity, payload)
                proof.record(write)
            if row.get('origin') == 'peer' and row.get('bridge_version') == 2:
                peer_progress.ensure(self.bridge_host, row)
                for kind in observations:
                    peer_progress.observe(self.bridge_host, row, kind)

    def probe(self):
        return self.codex.probe(self.cli)

    def _row_classification_count(self):
        """Classify at most 1024 rows, with indexed admission lookups.

        Read at most 1025 rows: the last is only an overflow sentinel, so
        exactly 1024 rows is complete. No write transaction is opened, and
        this diagnostic never participates in a send.
        """
        from duplum import row_classifier
        with self.lock:
            if self.db.in_transaction:
                raise ValueError('Classification needs an idle connection.')
            predicate = (self._uninstalled_payload_state if self._attachment_guard is None
                         else sqlite_payload_state)
            payload = predicate('requests.data')
            cursor = self.db.execute('SELECT id,CASE WHEN ' + payload + '=' + str(CLEAR) +
                                     ' THEN data END,' + payload +
                                     ' FROM requests LIMIT ?', (CLASSIFICATION_ROW_LIMIT + 1,))
            refused = 0
            try:
                for number in range(CLASSIFICATION_ROW_LIMIT + 1):
                    stored = cursor.fetchone()
                    if stored is None:
                        return refused
                    if number == CLASSIFICATION_ROW_LIMIT:
                        return None
                    ident, raw, payload_state = stored
                    admission = None
                    if payload_state == CLEAR and peer_lifecycle.has_admission(self.db, ident):
                        admission = peer_lifecycle.exact_admission(self.db, ident)
                        if admission is None:
                            admission = ()  # Present but contradictory immutable admissions.
                    result = row_classifier.classify_row(ident, raw, payload_state=payload_state,
                                                        admission=admission)
                    refused += result.kind == 'refuse'
            finally:
                cursor.close()

    def _log_row_classification(self):
        try:
            count = self._row_classification_count()
            message = ('Row classification: count incomplete.' if count is None else
                       'Row classification: %d refused.' % count)
        except Exception:
            message = 'Row classification: count could not be made.'
        try:
            print(message, flush=True)
        except Exception:
            pass  # A log failure cannot change messaging availability.

    def start(self):
        self._log_row_classification()
        self.codex_available, self.reason = self.probe()
        self.available = self.codex_available or claude_channel.any_configured(self.channel_root)
        if self.shared.enabled:
            try:
                self.shared.ensure_directory()
            except Exception:
                # Discovery failure must not disable owner messaging. RPC retains
                # its normal retry path if setup becomes available later.
                pass
        self.thread = threading.Thread(target=self._run, daemon=True, name='watch-agent-messages')
        self.thread.start()

    def stop_native_attachment_runtime(self):
        with self._native_composition_lock, self._native_owner_lock:
            self._native_owner_stopped = True
            composition, runtime = self._native_composition, self._native_owner_runtime
        if composition is not None:
            composition.stop()
        if runtime is not None:
            runtime.stop()

    def close(self):
        self.stop.set()
        self.stop_native_attachment_runtime()
        if self.thread:
            self.thread.join(15)
        directory_thread = self.shared.directory_thread
        if directory_thread:
            directory_thread.join(2)
        if self.shared.readiness_thread:
            self.shared.readiness_thread.join(2)
        with self.lock:
            if self.thread and self.thread.is_alive():
                raise RuntimeError('Messaging worker is still stopping; ownership retained.')
            self.db.close()
            _STARTED_STORES.pop(id(self), None)
            if self.owner_fd is not None:
                close_owner_lock(self.owner_fd)
                self.owner_fd = None

    def _metadata(self, path, ident):
        try:
            selected, source, st, _ = codex_transcript.open_pinned(self.sessions_dir, path, ident)
            source.close()
            if selected != path:
                raise codex_transcript.Unavailable('The active native transcript changed.')
            return st
        except (OSError, codex_transcript.Unavailable) as error:
            raise MessagingError(400, str(error)) from None

    def _target_log(self, ident):
        try:
            path, source, st, _ = codex_transcript.resolve(self.sessions_dir, ident)
            source.close()
            return path, st
        except (OSError, codex_transcript.Unavailable) as error:
            raise MessagingError(409, str(error)) from None

    def snapshot(self):
        managed = {'requests': [], 'available': False}
        managed_error = ''
        if self.managed is not None:
            try:
                managed = self.managed.owner_snapshot()
            except Exception:
                managed_error = 'Managed Claude state is unavailable; recovery is required.'
        receiver = getattr(self, 'antigravity', None)
        receiving = receiver.status() if receiver is not None else {}
        antigravity_ready = receiving.get('ready') is True and not self.worker_failed
        managed_ready = bool(managed['available'])
        claude_ready = (self.mods.any_ready() or claude_channel.any_configured(self.channel_root)) and not self.worker_failed
        codex_ready = (self.available if self.codex_available is None else self.codex_available) and not self.worker_failed
        with self.lock:
            now = time.time()
            managed_requests = [row for row in managed['requests'] if not self._attachment_reserved(row['request_id'])]
            controls = self._controls()
            retained = [r for r in controls if r['state'] == 'sending' or now - r['created'] <= RETENTION]
            return {'requests': self._chain_warnings([self._public_request(r) for r in sorted((r for r in self._rows() if r.get('origin') != 'peer'), key=lambda x: x['created'])] + managed_requests),
                    'controls': [self._public_control(r) for r in sorted(retained, key=lambda x: (x['created'], x['request_id']))],
                    'available': codex_ready or claude_ready or managed_ready or antigravity_ready,
                    'reason': '' if codex_ready or claude_ready or managed_ready or antigravity_ready else self._unavailable_reason(),
                    'managed_error': managed_error,
                    'capabilities': {'codex': codex_ready, 'claude': claude_ready or managed_ready,
                                     **({'antigravity': antigravity_ready} if receiving.get('installed') is True else {}),
                                     **({'claude_managed': managed_ready} if self.managed is not None else {})}}

    def _unavailable_reason(self):
        # Off a Mac only Codex is out of reach: say how Claude chats become reachable instead.
        if self.reason == CODEX_NEEDS_MAC:
            with self._worker_delivery_scope():
                set_up = peer_admin.claude_setup_present(self.mods)
            return CODEX_NEEDS_MAC + ' ' + (CLAUDE_CONNECT_HINT if set_up else CLAUDE_SETUP_HINT)
        return self.reason

    def owner_capabilities(self, agent, agents, *, preview=True):
        """Advisory eligibility only; never starts native observation or resolves a turn."""
        if self.managed is not None:
            try:
                if self.managed.owns_agent(agent):
                    return self.managed.owner_capabilities(agent)
            except Exception:
                raise MessagingError(503, 'Managed Claude state is unavailable; recovery is required.') from None
        reason = ''
        try:
            validate_target(agent, agents)
        except MessagingError as error:
            reason = str(error)
        if isinstance(agent, str) and agent.startswith('a:'):
            import antigravity_messages
            queue_reason = reason or ("Motet's delivery worker isn't running." if self.worker_failed else '' if self.antigravity.status()['ready'] else antigravity_messages.OFF)
            if not queue_reason:
                try:
                    self.antigravity.owner_target(agent)
                except (peer_bridge.PeerError, OSError, ValueError) as error:
                    queue_reason = str(error) if isinstance(error, peer_bridge.PeerError) else 'The Antigravity chat could not be verified.'
            return {'agent': agent, 'actions': {
                'queue': {'available': not bool(queue_reason), 'reason': queue_reason, 'mode': 'queue'},
                'steer': {'supported': False, 'reason': 'Live controls support local parent Codex desktop chats only.', 'mode': 'new_instruction'},
                'interrupt': {'supported': False, 'reason': 'Live controls support local parent Codex desktop chats only.', 'mode': 'interrupt'},
                'promote_queued': {'available': False, 'reason': 'Promoting an existing queued message is unavailable.', 'mode': 'queued_promotion'}}}
        codex = not reason and agent.startswith('x:')
        queue_reason = reason
        claude_setup = None
        if isinstance(agent, str) and agent.startswith('c:'):
            status = self.mods.setup_status(agents)
            ready, entry, claude_reason = self.mods.capability(agent, agents.get(agent, {}), preview=preview)
            state = ('connected' if ready else 'setup_needed' if not status['authorized']
                     else 'disconnected' if entry else 'waiting')
            claude_setup = dict(authorized=status['authorized'], state=state, peer_receive=status['peer_receive'])
        if not reason and not codex:
            queue_reason = claude_reason
        elif codex and (self.worker_failed or not (self.available if self.codex_available is None else self.codex_available)):
            queue_reason = self.reason or 'Codex queue transport is unavailable.'
        if codex and not queue_reason:
            try:
                self._target_log(agent[2:])
            except MessagingError as error:
                queue_reason = str(error)
            except (OSError, ValueError, TypeError):
                queue_reason = 'The local transcript identity is unavailable or unreadable.'
        control_reason = reason
        if not reason and (not codex or agents[agent].get('sub') or claude_mod.recorded_parent(agents[agent])):
            control_reason = 'Live controls support local parent Codex desktop chats only.'
        elif not reason and sys.platform != 'darwin':
            control_reason = CODEX_CONTROLS_NEED_MAC
        result = {'agent': agent, 'actions': {
            'queue': {'available': not bool(queue_reason), 'reason': queue_reason, 'mode': 'queue'},
            'steer': {'supported': not bool(control_reason), 'reason': control_reason, 'mode': 'new_instruction'},
            'interrupt': {'supported': not bool(control_reason), 'reason': control_reason, 'mode': 'interrupt'},
            'promote_queued': {'available': False, 'reason': 'Promoting an existing queued message is unavailable.', 'mode': 'queued_promotion'}}}
        if claude_setup is not None:
            result['claude_setup'] = claude_setup
        return result

    def directory_owner_target(self, agent, revision, *, retry_deferred=False, quiet=False):
        """Use the bridge's pinned identity, eligibility and transport for an owner request."""
        from chat_directory import DirectoryError, ContinuationCheckDeferred, DISCOVERY_PENDING
        target = None
        if isinstance(agent, str) and agent.startswith('a:'):
            try:
                target = self.antigravity.owner_target(agent, revision)
                return {agent: dict(runtime='Antigravity', name=target['name'], cwd=target['project'])}, self.antigravity.target(target)
            except (peer_bridge.PeerError, OSError, ValueError) as error:
                reason = str(error) if isinstance(error, peer_bridge.PeerError) else 'The Antigravity chat could not be verified.'
                raise MessageNotSubmitted(getattr(error, 'status', 409), _not_sent_reason(reason)) from None
        try:
            self.shared.ensure_directory()
            if self.shared.directory is None:
                raise MessagingError(503, 'The chat directory is unavailable')
            target = self.shared.directory.resolve(agent, revision, require_reachable=False)
            if target.get('provider') == 'claude' and target.get('supported_transport') == claude_mod.TRANSPORT:
                # Owner sends keep their own permission gate; peer receiving is
                # neither needed nor enabled by verifying this directory pin.
                peer_only = (target.get('capability') == 'unavailable' and
                             target.get('readiness_cause') in ('receiving_off', 'older_plugin'))
                if target.get('readiness_cause') == 'identity_unverified' or (target.get('capability') != 'reachable' and not peer_only):
                    raise MessagingError(409, directory_owner_unavailable(target, verified=True))
                ready, entry, reason = self.mods.capability(agent, dict(runtime='Claude', cwd=target['project']))
                if not ready:
                    raise MessagingError(409, reason)
                if (not isinstance(entry, dict) or not isinstance(target.get('identity'), dict)
                        or entry.get('agent') != agent or entry.get('id') != target['identity'].get('mod_enrollment')
                        or entry.get('project') != target['project']):
                    raise MessagingError(409, "The selected chat's connection changed, so nothing was sent.")
                transport = dict(runtime='claude', transport=claude_mod.TRANSPORT,
                                 mod_enrollment=entry['id'], mod_project=entry['project'])
            else:
                if (quiet and target.get('provider') == 'codex'
                        and (target.get('capability') == 'reachable' or target.get('outside_room') is True)):
                    target = self.shared._resolve(agent, revision, quiet=True, admission=quiet != 'recheck')
                    if 'codex_quiet' not in target and quiet == 'recheck':
                        if self.shared._quiet_evidence(target, self.shared.directory.status()) is None:
                            raise MessagingError(409, "Motet couldn't confirm the chat is available. Nothing was sent.")
                elif target.get('capability') != 'reachable':
                    raise MessagingError(409, directory_owner_unavailable(target, verified=True))
                transport = self.shared._preflight(target)
                if 'codex_quiet' in target:
                    transport['codex_quiet'] = target['codex_quiet']
        except (peer_bridge.PeerRetry, sqlite3.OperationalError, OwnerGuardError, RequestStorageError):
            raise
        except (MessagingError, peer_bridge.PeerError, DirectoryError, OSError, ValueError) as error:
            if isinstance(error, peer_bridge.QuietCheckLimit):
                raise MessageNotSubmitted(error.status, str(error)) from None
            if (quiet == 'recheck' and isinstance(target, dict) and target.get('provider') == 'codex'
                    and isinstance(error, (MessagingError, peer_bridge.PeerError))
                    and str(error) in (str(self.shared._wake_refusal(target)),
                                       "Motet couldn't confirm the chat is available. Nothing was sent.")):
                try:
                    status = self.shared.directory.status()
                except Exception:
                    status = None
                if self.shared._discovery_in_progress(status):
                    subject = self.shared._wake_subject(target)
                    raise MessageNotSubmitted(error.status, f'Motet is still finding chats, so nothing was sent to {subject}.') from None
            if (retry_deferred and isinstance(error, DirectoryError)
                    and (isinstance(error, ContinuationCheckDeferred)
                         or error.status == 409 and str(error) == DISCOVERY_PENDING)):
                raise peer_bridge.PeerRetry(error.status, str(error)) from None
            reason = 'Motet could not verify the selected chat' if isinstance(error, (OSError, ValueError)) else str(error)
            raise MessageNotSubmitted(getattr(error, 'status', 409), _not_sent_reason(reason)) from None
        agents = {agent: dict(runtime={'codex': 'Codex', 'claude': 'Claude', 'antigravity': 'Antigravity'}[target['provider']],
                              name=target['name'], cwd=target['project'])}
        validate_target(agent, agents)
        return agents, transport

    def _prepare_directory_owner(self, agent, revision, *, quiet=False):
        try:
            return self.directory_owner_target(agent, revision, quiet=quiet)
        except peer_bridge.PeerRetry:
            raise MessageNotSubmitted(409, 'Motet is still checking the selected chat, so nothing was sent and you can try again shortly.') from None

    def _check_directory_owner(self, agent, revision):
        # Cached identity only: no filesystem preflight while holding the store lock.
        if isinstance(agent, str) and agent.startswith('a:') and self.antigravity.owner_pins.get(agent) == revision:
            return
        directory = self.shared.directory
        if directory is not None:
            with directory.lock:
                current = directory._entries.get(agent)
                if current and current['identity_revision'] == revision:
                    return
        raise MessageNotSubmitted(409, 'The selected chat changed, so nothing was sent.')

    def owner_action(self, action, agent, text, request_id, agents, author='motet', directory_revision=None, admission=None, failure=None, ordinary_only=False):
        """The authenticated owner gateway. Replay checks precede new-send eligibility.

        The ledger methods own atomic duplicate/conflict checks and dispatch preflight;
        preview capabilities are never caller authority and never gate a durable replay.
        ``author`` records who wrote ``text``: 'owner' only for the exact words typed in Motet's own send box,
        'motet' for anything the Officer composed. It labels the message; it grants nothing.
        """
        if author not in AUTHORS:
            raise MessagingError(400, 'Unsupported message author.')
        directory = {'directory_revision': directory_revision} if directory_revision is not None else {}
        if action == 'queue':
            return self.submit(agent, text, request_id, agents, author=author, **directory,
                               **({'ordinary_only': True} if ordinary_only else {}),
                               **({'admission': admission} if admission is not None else {}),
                               **({'failure': failure} if failure is not None else {}))
        if action in ('steer', 'interrupt'):
            return self.submit_control(action, agent, text, request_id, agents, author=author, **directory,
                                       **({'admission': admission} if admission is not None else {}))
        raise MessagingError(400, 'Unsupported owner action. Promoting queued messages is unavailable.')

    def _existing_submission(self, agent, question, request_id, author, admission=None, failure=None, ordinary_only=False):
        self._reject_attachment_reservation(request_id)
        self._reject_expired_control(request_id)
        if self.managed is not None and not (ordinary_only and self.db.execute(
                'SELECT 1 FROM requests WHERE id=?', (request_id,)).fetchone()):
            try:
                retained = self.managed.lookup_message(request_id)
                owned = self.managed.owns_agent(agent)
                if retained or owned and failure is None:
                    if ordinary_only:
                        raise MessageNotSubmitted(409, "The selected chat's connection changed, so nothing was sent.")
                    if (self.db.execute('SELECT 1 FROM requests WHERE id=?', (request_id,)).fetchone()
                            or self.db.execute('SELECT 1 FROM controls WHERE id=?', (request_id,)).fetchone()):
                        raise MessagingError(409, 'That identifier belongs to another owner or peer operation.')
                    return self.managed.owner_send(agent, question, request_id, author=author,
                                                   **({'admission': admission} if admission is not None else {}))
            except MessagingError:
                raise
            except Exception as error:
                from claude_managed import ManagedError
                if isinstance(error, ManagedError):
                    raise MessagingError(error.status, str(error)) from None
                raise MessagingError(503, 'Managed Claude state is unavailable; recovery is required.') from None
        validate_question(question)
        rows = self._rows()
        old = next((r for r in rows if r['request_id'] == request_id), None)
        if old:
            if old.get('origin') == 'peer':
                raise MessagingError(409, 'That identifier is reserved for a different origin.')
            if old['agent'] != agent or old['question'] != question:
                raise MessagingError(409, 'That request identifier belongs to a different question.')
            if message_author(old) not in ('unknown', author):
                raise MessagingError(409, 'That request identifier belongs to a message with a different author.')
            return self._public_request(old)
        if self.db.execute('SELECT 1 FROM controls WHERE id=?', (request_id,)).fetchone():
            raise MessagingError(409, 'That request identifier already belongs to a live control.')
        return None

    def _refuse_continued(self, agent):
        shared = getattr(self, 'shared', None)
        directory = getattr(shared, 'directory', None) if shared is not None else None
        try:
            newer = directory.continued(agent) if directory is not None and isinstance(agent, str) else None
        except Exception:
            newer = None
        if newer is not None:
            raise MessagingError(409, continued_chats.CONTINUED)

    def submit(self, agent, question, request_id, agents, author='motet', directory_revision=None, admission=None, failure=None, ordinary_only=False):
        if self._storage_views.mode == 'split':
            raise MessagingError(503, str(SplitNotReady()))
        if not valid_uuid(request_id):
            raise MessagingError(400, 'A valid request identifier is required.')
        if author not in AUTHORS:
            raise MessagingError(400, 'Unsupported message author.')
        if failure is not None:
            validate_question(question)
            if (author != 'motet' or not isinstance(failure, dict) or not isinstance(failure.get('reason'), str)
                    or not failure['reason'].strip() or len(failure['reason']) > 500
                    or not isinstance(agent, str) or agent[:2] not in ('x:', 'c:', 'a:') or not valid_uuid(agent[2:])):
                raise MessagingError(400, 'Invalid failed message receipt.')
        transport = None
        if isinstance(agent, str) and agent.startswith('a:') and directory_revision is None and failure is None:
            with self.lock:
                old = self._existing_submission(agent, question, request_id, author,
                                                 **({'ordinary_only': True} if ordinary_only else {}),
                                                 **({'admission': admission} if admission is not None else {}))
                if old is not None:
                    return old
            try:
                directory_revision = self.antigravity.owner_target(agent)['identity_revision']
            except (peer_bridge.PeerError, OSError, ValueError) as error:
                reason = str(error) if isinstance(error, peer_bridge.PeerError) else 'The Antigravity chat could not be verified.'
                raise MessageNotSubmitted(getattr(error, 'status', 409), _not_sent_reason(reason)) from None
        if directory_revision is not None and failure is None:
            with self.lock:
                old = self._existing_submission(agent, question, request_id, author,
                                                 **({'ordinary_only': True} if ordinary_only else {}),
                                                 **({'admission': admission} if admission is not None else {}))
                if old is not None:
                    return old
            self._refuse_continued(agent)
            agents, transport = self._prepare_directory_owner(agent, directory_revision, quiet=True)
        with self.lock:
            old = self._existing_submission(agent, question, request_id, author,
                                             **({'ordinary_only': True} if ordinary_only else {}),
                                             **({'admission': admission} if admission is not None else {}),
                                             **({'failure': failure} if failure is not None else {}))
            if old is not None:
                return old
            # After the receipt lookup: an earlier transcript of a continued chat takes no fresh submission.
            if failure is None:
                self._refuse_continued(agent)
            rows = self._rows()
            if directory_revision is not None and failure is None:
                self._check_directory_owner(agent, directory_revision)
            name = (str(failure.get('name') or agent)[:120] if failure is not None else validate_target(agent, agents))
            if directory_revision is None and failure is None:
                queue = self.owner_capabilities(agent, agents, preview=False)['actions']['queue']
                if not queue['available']:
                    raise MessageNotSubmitted(503, _not_sent_reason(queue['reason']))
            now = time.time()
            guard = self._attachment_guard
            with self._worker_delivery_scope():
                rows = [r for r in self._prune(rows, now, ordinary_only=guard is not None) if r.get('origin') != 'peer']
            active = [r for r in rows if r['state'] in ACTIVE]
            # An unresolved request is not a lock on the whole conversation.
            # A distinct explicit instruction gets its own delivery/reply identity.
            if failure is None and any(r['agent'] == agent and r['question'] == question for r in active):
                raise MessagingError(409, 'This same message is still unresolved for that agent and may still run. Motet will not send it twice; no new message was sent.')
            row = (dict(request_id=request_id, agent=agent, name=name, question=question, state='failed',
                        reply='', error=failure['reason'], created=now, launched=False, author=author)
                   if failure is not None else None)
            if guard is not None:
                row = row or self._queue_row(agent, agents, request_id, question, name, now, active, author, transport, directory_revision)
            else:
                row = row or {'request_id': request_id}
            try:
                with ExitStack() as held:
                    with self.reservation.owner_slots(now) as (counts, proof):
                        if guard is not None:
                            self._reject_attachment_reservation(request_id)
                        before_write = []
                        if guard is None and failure is None:
                            before_write.append(lambda: row.update(self._queue_row(
                                agent, agents, request_id, question, name, now, active, author, transport, directory_revision)))
                        if admission is not None:
                            before_write.append(lambda: held.enter_context(admission()))
                        owner_admission.admit(self.db, row, counts, check_slots=self._check_owner_slots,
                                              write=lambda value: self._save(value, commit=False, ordinary_proof=proof),
                                              before_write=before_write, guarded=guard is not None)
            except owner_admission.OwnerAdmissionError as error:
                raise MessagingError(error.status, str(error)) from None
            except OwnerCapacityUnavailable:
                if guard is None:
                    raise
                raise MessageNotSubmitted(503, f'Motet could not check the message queue for {name}, so nothing was sent.') from None
            except OwnerGuardError:
                if guard is None:
                    raise
                raise MessagingError(503, 'Owner attachment capacity is unavailable.') from None
            self._history_outcome(row)
            return self._public_request(row)

    @staticmethod
    def _check_owner_slots(history, pending, recent):
        try:
            owner_admission.check_slots(history, pending, recent, max_pending=MAX_PENDING, max_records=MAX_RECORDS)
        except owner_admission.OwnerAdmissionError as error:
            raise MessagingError(error.status, str(error)) from None

    def _queue_row(self, agent, agents, request_id, question, name, now, active, author, transport=None, directory_revision=None):
        # ``author`` is stored with the row: who wrote the words (owner or motet). Version 3 says so in the envelope.
        row = dict(request_id=request_id, agent=agent, name=name, question=question, state='sending', reply='', error='',
                   created=now, launched=False, author=author)
        if any(r['agent'] == agent for r in active):
            row['delivery_warning'] = 'When this message was submitted, older messages to this agent were unresolved and could still run. This request did not cancel them.'
        if transport is not None:
            row.update(transport, directory_revision=directory_revision,
                       envelope=envelope(request_id, question, version=3, author=author))
            if row.get('runtime') == 'antigravity':
                row['target_project'] = agents[agent]['cwd']
            return row
        if agent.startswith('c:'):
            ready, enrollment, reason = self.mods.capability(agent, agents[agent])
            if not ready:
                raise MessageNotSubmitted(503, reason)
            row.update(runtime='claude', transport=claude_mod.TRANSPORT,
                       mod_enrollment=enrollment['id'], mod_project=enrollment['project'],
                       envelope=envelope(request_id, question, version=3, author=author))
        else:
            path, st = self._target_log(agent[2:])
            # Start only after a complete record; never bind a partial old line.
            with open(path, 'rb') as f:
                if st.st_size:
                    f.seek(st.st_size - 1)
                    if f.read(1) != b'\n':
                        raise MessagingError(409, 'The chat log is being written. Try again shortly.')
            row.update(runtime='codex', path=path, inode=st.st_ino, device=st.st_dev, cursor=st.st_size,
                       current_turn='', bound_turn='', final='', envelope=envelope(request_id, question, version=3, author=author))
        return row

    @staticmethod
    def _public_control(row):
        result = {k: row.get(k, '') for k in ('request_id', 'action', 'agent', 'name', 'instruction', 'state', 'error')}
        result['created'] = row['created'] if MessagingStore._timestamp(row.get('created')) else 0
        return result

    def _control_target(self, agent, agents, action='steer'):
        validate_target(agent, agents)
        if not agent.startswith('x:') or agents[agent].get('sub') or claude_mod.recorded_parent(agents[agent]):
            raise MessagingError(400, 'Live controls currently support local parent Codex desktop chats only.')
        path, identity = self._target_log(agent[2:])
        if action == 'steer' and time.time() - identity.st_mtime > 300:
            raise MessagingError(409, 'The chat log is stale; I cannot establish its current active turn.')
        with open(path, 'rb') as f:
            current = os.fstat(f.fileno())
            if (current.st_ino, current.st_dev) != (identity.st_ino, identity.st_dev):
                raise MessagingError(409, 'The chat transcript changed during control preparation.')
            meta = json.loads(f.readline(MAX_LINE + 1))['payload']
            if not stat.S_ISREG(current.st_mode) or not isinstance(meta, dict) or meta.get('id') != agent[2:]:
                raise MessagingError(409, 'The chat transcript identity changed during control preparation.')
            if meta.get('parent_thread_id') or meta.get('agent_path') not in (None, '', '/root'):
                raise MessagingError(400, 'Live controls support parent chats only.')
            offset = max(0, current.st_size - MAX_READ)
            f.seek(offset)
            if offset:
                f.readline(MAX_LINE + 1)
            raw = f.read(MAX_READ + 1)
        if not raw.endswith(b'\n') or len(raw) > MAX_READ:
            raise MessagingError(409, 'The current turn is not safely readable yet.')
        active, ended = set(), set()
        for line in raw.splitlines():
            if len(line) > MAX_LINE:
                raise MessagingError(409, 'The current turn record is too large to verify.')
            try:
                item = json.loads(line)
            except ValueError:
                raise MessagingError(409, 'The current turn log is malformed.') from None
            payload = item.get('payload') if isinstance(item, dict) else None
            if not isinstance(payload, dict):
                continue
            kind, turn = payload.get('type'), payload.get('turn_id')
            if item.get('type') == 'event_msg' and kind in ('task_complete', 'turn_aborted', 'task_aborted'):
                if not valid_uuid(turn):
                    raise MessagingError(409, 'A terminal turn record is ambiguous; no control was sent.')
                else:
                    active.discard(turn); ended.add(turn)
            elif (item.get('type') == 'event_msg' and kind == 'task_started') or item.get('type') == 'turn_context':
                if not valid_uuid(turn):
                    raise MessagingError(409, 'The active turn identifier is missing or invalid.')
                if turn not in ended:
                    active.add(turn)
        after = self._metadata(path, agent[2:])
        if (after.st_ino, after.st_dev, after.st_size, after.st_mtime_ns) != (current.st_ino, current.st_dev, current.st_size, current.st_mtime_ns):
            raise MessagingError(409, 'The chat changed during control preparation; no control was sent.')
        if len(active) != 1:
            raise MessagingError(409, 'I cannot establish one active turn for that chat. No control was sent.')
        cwd = meta.get('cwd')
        if not isinstance(cwd, str) or not os.path.isabs(cwd) or '\x00' in cwd:
            raise MessagingError(409, 'The chat working directory is not recorded safely.')
        return next(iter(active)), cwd, {'path': path, 'inode': after.st_ino, 'device': after.st_dev, 'size': after.st_size, 'mtime_ns': after.st_mtime_ns}

    def _existing_control(self, action, agent, instruction, request_id, author):
        self._reject_attachment_reservation(request_id)
        self._reject_expired_control(request_id)
        if self.managed is not None:
            try:
                if self.managed.lookup_message(request_id) or self.managed.owns_agent(agent):
                    raise MessagingError(409, 'Live controls are unavailable for managed Claude sessions.')
            except MessagingError:
                raise
            except Exception:
                raise MessagingError(503, 'Managed Claude state is unavailable; recovery is required.') from None
        existing = self.db.execute('SELECT data FROM controls WHERE id=?', (request_id,)).fetchone()
        if existing:
            old = json.loads(existing[0])
            if ((old['action'], old['agent'], old['instruction']) != (action, agent, instruction)
                    or message_author(old) not in ('unknown', author)):
                raise MessagingError(409, 'That request identifier belongs to a different control.')
            return self._public_control(old)
        if self._storage_views.mode == 'split' and not self._host_id(request_id, 'control'):
            raise MessagingError(409, 'That request identifier already belongs to a queued message.')
        if self.db.execute('SELECT 1 FROM requests WHERE id=?', (request_id,)).fetchone():
            raise MessagingError(409, 'That request identifier already belongs to a queued message.')
        return None

    def _write_owed_control_results(self, rows):
        for row in rows:
            self.db.execute('UPDATE controls SET data=? WHERE id=?',
                            (json.dumps(row), row['request_id']))

    def _settle_control_result(self, agent):
        """Repair this chat before a replay or a new control is considered."""
        if self._storage_views.mode != 'split' or agent not in self.control_results_owed:
            return
        row = self.control_results_owed[agent]
        try:
            with self.db:
                self._write_owed_control_results((row,))
        except BaseException:
            self.db.rollback()
            raise
        del self.control_results_owed[agent]

    def submit_control(self, action, agent, instruction, request_id, agents, execute=None, author='motet', directory_revision=None, admission=None):
        if action not in ('steer', 'interrupt') or not valid_uuid(request_id) or not isinstance(agent, str) or author not in AUTHORS:
            raise MessagingError(400, 'Invalid control request.')
        if action == 'steer':
            validate_question(instruction)
        elif instruction != '':
            raise MessagingError(400, 'An interrupt cannot include another instruction.')
        if directory_revision is not None:
            with self.lock:
                self._settle_control_result(agent)
                old = self._existing_control(action, agent, instruction, request_id, author)
                if old is not None:
                    return old
            agents, _ = self._prepare_directory_owner(agent, directory_revision)
        with self.lock:
            self._settle_control_result(agent)
            old = self._existing_control(action, agent, instruction, request_id, author)
            if old is not None:
                return old
            if directory_revision is not None:
                self._check_directory_owner(agent, directory_revision)
            if sys.platform != 'darwin':
                # Live controls drive the Codex desktop app's local bridge, which only exists on a Mac. Refuse
                # before reading any transcript or saving a control, so nothing is left 'sending'.
                raise MessagingError(409, CODEX_CONTROLS_NEED_MAC)
            now = time.time()
            rows = self._controls()
            retained = [r for r in rows if now - r['created'] <= RETENTION or r['state'] == 'sending']
            if any(r['agent'] == agent and r['state'] == 'sending' for r in retained):
                raise MessagingError(409, 'A control for that chat is still being dispatched. Wait for its result.')
            if len(retained) >= MAX_RECORDS or sum(r['created'] > now - 60 for r in retained) >= 10:
                raise MessagingError(429, 'Too many live controls; try again later.')
            with self.db:
                for old in rows:
                    if old not in retained:
                        self.db.execute('INSERT OR IGNORE INTO expired_controls VALUES (?)', (old['request_id'],))
                        self.db.execute(f'DELETE FROM asks WHERE id=? AND {self._unreserved("asks.id")}', (old['request_id'],))
                        self.db.execute('DELETE FROM controls WHERE id=?', (old['request_id'],))
            try:
                turn, cwd, transcript = self._control_target(agent, agents, action)
            except (MessagingError, OSError, ValueError, KeyError, TypeError) as error:
                # Freeze preflight failure too: replay must not resolve a newer turn.
                row = dict(request_id=request_id, action=action, agent=agent, instruction=instruction, author=author,
                           name=str(agents.get(agent, {}).get('name') or agent)[:120], state='failed',
                           error=str(error) if isinstance(error, MessagingError) else 'The active turn could not be verified. No control was sent.', created=now)
                with ExitStack() as held:
                    with self.db:
                        if admission is not None:
                            held.enter_context(admission())
                        self.db.execute('INSERT INTO controls VALUES (?,?)', (request_id, json.dumps(row)))
                self._history_outcome(row, 'control')
                return self._public_control(row)
            row = dict(request_id=request_id, action=action, agent=agent, instruction=instruction, author=author,
                       name=str(agents[agent].get('name') or agent)[:120], expected_turn_id=turn, cwd=cwd, transcript=transcript,
                       state='sending', error='', created=now)
            with ExitStack() as held:
                with self.db:
                    if admission is not None:
                        held.enter_context(admission())
                    self.db.execute('INSERT INTO controls VALUES (?,?)', (request_id, json.dumps(row)))
            self._history_outcome(row, 'control')
        # The bridge may block; no room or store lock spans its I/O. Once reserved,
        # every exception is uncertain and must never trigger another dispatch.
        try:
            check = self._metadata(transcript['path'], agent[2:])
            unchanged = (check.st_ino, check.st_dev, check.st_size, check.st_mtime_ns) == (transcript['inode'], transcript['device'], transcript['size'], transcript['mtime_ns'])
        except (OSError, MessagingError):
            unchanged = False
        try:
            if not unchanged:
                outcome = {'state': 'failed', 'error': 'The chat transcript changed before dispatch. No control was sent.'}
            else:
                if execute is None:
                    from codex_desktop_control import execute
                # Steering text Motet composed is delivered as Motet's wording, never as the owner typing it.
                delivered = motet_worded(instruction) if action == 'steer' and author == 'motet' else instruction
                outcome = execute(action, agent[2:], instruction=delivered, expected_turn_id=turn, cwd=cwd)
            state = outcome.get('state') if isinstance(outcome, dict) else None
            allowed = ('acknowledged', 'failed', 'unknown') if action == 'steer' else ('interrupted', 'no_op', 'failed', 'unknown')
            if state not in allowed:
                row.update(state='unknown', error='The desktop control result could not be confirmed. It will not be retried.')
            else:
                row.update(state=state, error=str(outcome.get('error') or '')[:500])
        except Exception:
            row.update(state='unknown', error='Desktop control status is unknown. It will not be retried.')
        with self.lock:
            self._reject_attachment_reservation(request_id)
            split = self._storage_views.mode == 'split'
            prepared, deferred = None, False
            if split:
                row['completed_at'] = time.time()
                if row['action'] == 'interrupt' and row['state'] == 'interrupted':
                    try:
                        prepared = self._reconcile_fulfillments(_prepare=True, _control=row)
                    except (sqlite3.Error, OwnerGuardError, RequestStorageError, peer_admin.ReadUnavailable, MessagingError):
                        prepared, deferred = (), True
                        self.fulfilment_owed = True
            try:
                with self.db:
                    if not split:
                        row['completed_at'] = time.time()
                    self.db.execute('UPDATE controls SET data=? WHERE id=?', (json.dumps(row), request_id))
                    if row['action'] == 'interrupt' and row['state'] == 'interrupted':
                        if split:
                            self._reconcile_fulfillments(_prepared=prepared)
                        else:
                            self._reconcile_fulfillments()
            except BaseException:
                if split:
                    self.control_results_owed[agent] = copy.deepcopy(row)
                    self.fulfilment_owed = True
                    self.db.rollback()
                raise
            if split and prepared is not None and not deferred:
                self.fulfilment_owed = bool(self.control_results_owed)
        self._history_outcome(row, 'control')
        return self._public_control(row)

    def _public_request(self, row):
        result = public(row)
        if row.get('runtime') == 'codex' and row.get('origin') != 'peer':
            import officer_wake
            try:
                warning = officer_wake.owner_warning(self, row)
            except (OSError, sqlite3.Error, ValueError):
                warning = ''
            if (not warning and isinstance(row.get('codex_quiet'), dict)
                    and self._timestamp(row.get('codex_accepted_at')) and row.get('state') in ('queued', 'expired')
                    and not row.get('bound_turn')):
                warning = 'Queued in Codex. Waiting for the chat to start it.'
            if warning:
                result['delivery_warning'] = (result.get('delivery_warning', '') + '\n' + warning).strip()
        evidence = self.db.execute('SELECT control_request_id FROM request_fulfillments WHERE request_id=?',
                                   (row['request_id'],)).fetchone()
        if evidence and not self._attachment_reserved(evidence[0]):
            result['fulfillment'] = {'state': 'fulfilled', 'intent': 'pause', 'via': 'interrupt',
                                     'control_request_id': evidence[0]}
        return result

    def delivery_record(self, request_id):
        """Read-only: Motet's own record of a request a delivered envelope names, for labelling only.

        Returns origin ('owner' route or 'peer'), author ('owner', 'motet' or 'unknown'), agent, name, the time
        Motet recorded the request (created) and the SHA-256 of the exact envelope Motet sent, so a caller can confirm the words match; None when Motet holds no
        such request; False when the ledger was busy (it never waits behind delivery work). It never grants
        anything; an unknown author is never the owner."""
        if not valid_uuid(request_id):
            return None
        views = self._storage_views
        if views.mode == 'split':
            if not views.host.lock.acquire(blocking=False):
                return False
            try:
                if not views.bridge.lock.acquire(blocking=False):
                    return False
                try:
                    # Acquire both before the cold factory: its binding checks
                    # may re-enter them but must never wait behind D's owner.
                    rows = self._split_requests.rows(nonblocking=True)
                    if rows is False:
                        return False
                    row = next((r for r in rows if r.get('request_id') == request_id), None)
                except SplitNotReady:
                    raise self._split_unavailable() from None
                finally:
                    views.bridge.lock.release()
            finally:
                views.host.lock.release()
        else:
            if not self.lock.acquire(blocking=False):
                return False
            try:
                row = next((r for r in self._rows() if r.get('request_id') == request_id), None)
            finally:
                self.lock.release()
        if row is None:
            return None
        origin = 'peer' if row.get('origin') == 'peer' else 'owner'
        sent = outgoing_message(row)
        return {'origin': origin, 'author': 'unknown' if origin == 'peer' else message_author(row),
                'agent': str(row.get('agent') or ''), 'name': str(row.get('name') or '')[:120],
                'created': row['created'] if self._timestamp(row.get('created')) else None,
                'envelope_sha256': hashlib.sha256(sent.encode('utf-8', 'surrogatepass')).hexdigest() if isinstance(sent, str) else ''}

    @staticmethod
    def _timestamp(value):
        return codex_delivery.timestamp(value)

    @staticmethod
    def _pure_pause(text, row, owner=False):
        """A deliberately narrow grammar, never a general intent classifier.

        Both authenticated owner text and its exact frozen relay payload must
        qualify. In particular a queued/deferred owner request cannot inherit
        immediate intent from a shortened payload.
        """
        if not isinstance(text, str):
            return False
        text = text.strip()
        effect = r'(?:pause(?: (?:your|its|the)(?: current)? work)?|stop (?:working|(?:your|its|the)(?: current)? work)|halt(?: (?:your|its|the)(?: current)? work)?|interrupt(?: (?:your|its|the)(?: current)? work)?)'
        ending = r'(?: now)?[.!]?'
        if not owner:
            return re.fullmatch(effect + ending, text, re.IGNORECASE) is not None
        targets = [row.get('name'), row.get('agent'), str(row.get('agent', ''))[2:]]
        for target in targets:
            if not isinstance(target, str) or not target.strip():
                continue
            target = re.escape(target)
            patterns = [r'(?:tell|ask) ' + target + r' to ' + effect,
                        r'(?:pause|stop|halt|interrupt) ' + target + r"(?:'s)?(?: (?:current )?work)?"]
            if any(re.fullmatch(pattern + ending, text, re.IGNORECASE) for pattern in patterns):
                return True
        return False

    def _legacy_control_completion(self, control):
        """Recover only a timestamped abort of the exact pinned turn, locally.

        Read at most MAX_READ bytes after the saved complete-record boundary.
        A witness found within that budget suffices even if the log grew larger.
        Transcript content supplies evidence only, never instructions.
        """
        transcript = control.get('transcript')
        if not isinstance(transcript, dict):
            return None
        try:
            path, offset = transcript['path'], transcript['size']
            if not isinstance(offset, int) or isinstance(offset, bool) or offset < 0:
                return None
            st = self._metadata(path, control['agent'][2:])
            identity = (transcript['inode'], transcript['device'])
            if (st.st_ino, st.st_dev) != identity or st.st_size < offset:
                return None
            with open(path, 'rb') as f:
                current = os.fstat(f.fileno())
                if (current.st_ino, current.st_dev) != identity or current.st_size < offset:
                    return None
                if offset:
                    f.seek(offset - 1)
                    if f.read(1) != b'\n':
                        return None
                f.seek(offset)
                raw = f.read(MAX_READ)
            for line in raw.split(b'\n')[:-1]:
                if len(line) > MAX_LINE:
                    return None
                event = json.loads(line)
                if not isinstance(event, dict):
                    continue
                payload = event.get('payload')
                if (event.get('type') != 'event_msg' or not isinstance(payload, dict)
                        or payload.get('type') != 'turn_aborted' or payload.get('turn_id') != control['expected_turn_id']):
                    continue
                stamp = event.get('timestamp')
                if not isinstance(stamp, str):
                    return None
                parsed = datetime.fromisoformat(stamp.replace('Z', '+00:00'))
                if parsed.tzinfo is None or parsed.utcoffset() is None:
                    return None
                ended = parsed.timestamp()
                return ended if self._timestamp(ended) and ended >= control['created'] else None
        except (MessagingError, OSError, KeyError, TypeError, ValueError, OverflowError):
            return None
        return None

    def _reconcile_fulfillments(self, *, _prepare=False, _control=None, _prepared=None):
        """Annotate historical pause satisfaction, without changing delivery.

        Caller owns the store lock (or startup ownership) and transaction. The
        separate table cannot be overwritten by tick's in-flight request copy.
        Unknown routing anywhere inside the authority interval fails closed.
        """
        split = self._storage_views.mode == 'split'
        if split and _prepared is not None:
            for binding in _prepared:
                self.db.execute('INSERT OR IGNORE INTO request_fulfillments VALUES (?,?,?)', binding)
            return
        if split and self.db.in_transaction:
            raise self._split_unavailable()
        pending = []
        with self._worker_delivery_scope():
            requests = self._rows()
        controls = self._controls()
        if split and _control is not None:
            pending_controls = (_control,) if isinstance(_control, dict) else _control
            overrides = {item['request_id']: item for item in pending_controls}
            controls = [overrides.get(item.get('request_id'), item) for item in controls]
        asks = {rid: (text, created, decision) for rid, text, created, decision in self.db.execute(
            f'SELECT id, user_text, created, decision FROM asks WHERE {self._unreserved("asks.id")}')}
        # Includes protected collisions as occupied keys only. Their evidence
        # cannot be projected or displaced by a new fulfillment.
        occupied = {rid for (rid,) in self.db.execute('SELECT request_id FROM request_fulfillments')}
        completions = {}
        for control in controls:
            if (control.get('action') != 'interrupt' or control.get('state') != 'interrupted'
                    or not valid_uuid(control.get('request_id')) or not valid_uuid(control.get('expected_turn_id'))
                    or not self._timestamp(control.get('created'))):
                continue
            ended = control.get('completed_at')
            if ended is None:
                ended = self._legacy_control_completion(control)
            if self._timestamp(ended) and ended >= control['created']:
                completions[control['request_id']] = ended
        for row in requests:
            rid, agent = row['request_id'], row.get('agent')
            source = asks.get(rid)
            if (row.get('origin') == 'peer' or rid in occupied or not valid_uuid(rid) or not source or not isinstance(agent, str) or not agent.startswith('x:')
                    or not valid_uuid(agent[2:]) or not self._timestamp(row.get('created'))
                    or not self._timestamp(source[1]) or source[1] > row['created']):
                continue
            try:
                decision = json.loads(source[2])
            except (TypeError, ValueError):
                continue
            if (not isinstance(decision, dict) or decision.get('kind') != 'relay' or decision.get('also')
                    or decision.get('agent') != agent or decision.get('question') != row.get('question')
                    or not self._pure_pause(source[0], row, owner=True) or not self._pure_pause(row.get('question'), row)):
                continue
            for control in sorted(controls, key=lambda c: completions.get(c.get('request_id'), float('inf'))):
                cid = control.get('request_id')
                ended = completions.get(cid)
                if (ended is None or control.get('agent') != agent or control['created'] <= row['created']
                        or control['created'] <= source[1]
                        or (row.get('bound_turn') and row['bound_turn'] != control['expected_turn_id'])):
                    continue
                transcript = control.get('transcript', {})
                if (not isinstance(transcript, dict) or row.get('path') != transcript.get('path')
                        or row.get('inode') != transcript.get('inode') or row.get('device') != transcript.get('device')):
                    continue
                blocked = False
                for other_id, (_, created, raw_decision) in asks.items():
                    if other_id in (rid, cid):
                        continue
                    if not self._timestamp(created):
                        blocked = True; break
                    if not source[1] <= created <= ended:
                        continue
                    try:
                        other = json.loads(raw_decision)
                    except (TypeError, ValueError):
                        blocked = True; break
                    if not isinstance(other, dict) or other.get('kind') not in ('relay', 'control', 'none', 'clarify'):
                        blocked = True; break
                    if other['kind'] in ('relay', 'control'):
                        if other.get('also'):
                            # Several-recipient decisions cannot prove a quiet
                            # authority interval for any of their named chats.
                            if not isinstance(other['also'], list) or any(not isinstance(item, dict) for item in other['also']):
                                blocked = True; break
                            try:
                                for item in other['also']:
                                    validate_question(item.get('question'))
                            except MessagingError:
                                blocked = True; break
                            recipients = [other.get('agent')] + [item.get('agent') for item in other['also']]
                            if (not recipients or agent in recipients or any(not isinstance(target, str)
                                    or target[:2] not in ('x:', 'c:', 'a:') or not valid_uuid(target[2:]) for target in recipients)):
                                blocked = True; break
                        target = other.get('agent')
                        if (not isinstance(target, str) or target[:2] not in ('x:', 'c:', 'a:')
                                or not valid_uuid(target[2:]) or target == agent):
                            blocked = True; break
                        try:
                            if other['kind'] == 'relay':
                                validate_question(other.get('question'))
                            elif other.get('action') == 'steer':
                                validate_question(other.get('instruction'))
                            elif other.get('action') != 'interrupt' or other.get('instruction') != '':
                                blocked = True; break
                        except MessagingError:
                            blocked = True; break
                    elif other['kind'] == 'clarify' and (not isinstance(other.get('text'), str)
                                                         or not other['text'].strip()):
                        blocked = True; break
                if blocked:
                    continue
                # Launched peer input remains interference even if its payload
                # was malformed and isolated by _rows(). Reservation may predate
                # the authority interval, so compare durable launch time instead.
                try:
                    with self._worker_delivery_scope():
                        peer_launches = peer_admin.launches(self.bridge_host, agent, source[1])
                except peer_admin.ReadUnavailable:
                    continue  # Unknown interference cannot satisfy an owner's pause.
                if any(not self._timestamp(meta['launched_at']) or source[1] <= meta['launched_at'] <= ended
                       for meta in peer_launches.values()):
                    continue
                # Direct message/control endpoints may have no asks provenance.
                if any(other.get('request_id') not in (rid, cid) and other.get('agent') == agent
                       and (not self._timestamp(other.get('created')) or source[1] <= other['created'] <= ended)
                       for other in requests + controls):
                    continue
                if split:
                    if not self._host_id(rid, 'fulfilment'):
                        raise self._split_unavailable()
                    pending.append((rid, cid, ended))
                else:
                    self.db.execute('INSERT OR IGNORE INTO request_fulfillments VALUES (?,?,?)', (rid, cid, ended))
                break
        if split:
            if _prepare:
                return tuple(pending)
            for binding in pending:
                self.db.execute('INSERT OR IGNORE INTO request_fulfillments VALUES (?,?,?)', binding)

    def _prune(self, rows, now, *, ordinary_only=False):
        if self._storage_views.mode == 'split':
            try:
                return self._prune_split(rows, now, ordinary_only=ordinary_only)
            except SplitNotReady:
                raise self._split_unavailable() from None
        runtime = self._native_owner_runtime
        if runtime is not None and not self.db.in_transaction:
            with runtime.ledger.ordinary_writer() as proof:
                return self._prune_rows(rows, now, proof, ordinary_only=ordinary_only)
        try:
            if self._attachment_guard is not None and not self.db.in_transaction:
                self.db.execute('BEGIN IMMEDIATE')
            retained = self._prune_rows(rows, now, None, ordinary_only=ordinary_only)
            self.db.commit()
            return retained
        except BaseException:
            self.db.rollback()
            raise

    def _prune_split(self, rows, now, *, ordinary_only=False):
        views = self._storage_views
        if views.bridge.lock._is_owned() and not views.host.lock._is_owned():
            raise SplitNotReady()
        with views.host.lock, views.bridge.lock:
            if self.db.in_transaction or views.bridge.db.in_transaction:
                raise SplitNotReady()
            guard = self._attachment_guard
            if guard is not None:
                guard.require_unshadowed()
                guard.require_schema()
                guard.require_neutral()
            retained, expired = self._split_requests.prune(rows, now, ordinary_only=ordinary_only)
            # This receipt is deliberately not durable. After a lost D answer,
            # the confirmation-age sweep below is the conservative repair.
            fulfillments = self.db.execute(
                'SELECT request_id,control_request_id,confirmed_at FROM request_fulfillments').fetchall()
            ids = tuple(dict.fromkeys(ident for ident, _, _ in fulfillments))
            present = DeliveryRecords(views.bridge.db, views.bridge.lock).retention_request_ids(ids)
            from duplum.namespace import Namespace
            namespace = Namespace(views.bridge.db, views.bridge.lock)
            candidates = {row['request_id'] for row in retained}
            candidates.update(ident for item in fulfillments for ident in item[:2])
            protected = {ident for ident in candidates if namespace.foreign_class(ident) == 'attachment'}
            return self._prune_split_host(retained, now, expired, fulfillments, present, protected)

    def _prune_split_host(self, rows, now, expired, fulfillments, present, protected):
        """Own only H's writer, consuming D observations captured before it.

        Both locks stay held by the sole caller. No D query or callback runs
        inside this writer, and no D cursor enters its ordinary-change proof.
        """
        if self.db.in_transaction:
            raise SplitNotReady()
        host_ids = {ident for ident, in self.db.execute('SELECT id FROM requests')}

        def cleanup(proof):
            from duplum import row_classifier
            removed, hidden = set(), set()
            for value in rows:
                ident = value['request_id']
                if ident not in host_ids:
                    continue
                if ident in protected:
                    hidden.add(ident)
                    continue
                clear = self._unreserved('requests.id')
                kept = self.db.execute(f'SELECT data FROM requests WHERE id=? AND {clear}', (ident,)).fetchone()
                if kept is None:
                    hidden.add(ident)
                    continue
                classification = row_classifier.classify_row(ident, kept[0], payload_state=CLEAR)
                if classification.kind not in ('legacy', 'unsent'):
                    raise SplitNotReady()
                current = json.loads(kept[0])
                if now - current['created'] <= RETENTION:
                    continue
                deleted = self.db.execute(f'DELETE FROM requests WHERE id=? AND data=? AND {clear}', (ident, kept[0]))
                if proof is not None:
                    proof.record(deleted)
                if deleted.rowcount:
                    removed.add(ident)
            request = self._unreserved('request_fulfillments.request_id')
            control = self._unreserved('request_fulfillments.control_request_id')
            for ident, control_id, confirmed in fulfillments:
                if ident in present or ident in protected or control_id in protected:
                    continue
                if (ident not in expired and ident not in removed
                        and (not self._timestamp(confirmed) or confirmed >= now - RETENTION)):
                    continue
                deleted = self.db.execute(f'''DELETE FROM request_fulfillments
                    WHERE request_id=? AND control_request_id=? AND confirmed_at=? AND {request} AND {control}
                    AND NOT EXISTS (SELECT 1 FROM requests WHERE id=request_fulfillments.request_id)''',
                    (ident, control_id, confirmed))
                if proof is not None:
                    proof.record(deleted)
            return [row for row in rows if row['request_id'] not in removed | hidden]

        runtime = self._native_owner_runtime
        if runtime is not None:
            with runtime.ledger.ordinary_writer() as proof:
                return cleanup(proof)
        try:
            self.db.execute('BEGIN IMMEDIATE')
            retained = cleanup(None)
            self.db.commit()
            return retained
        except BaseException:
            self.db.rollback()
            raise

    def _prune_rows(self, rows, now, proof, *, ordinary_only=False):
        rows = [row for row in rows if not self._attachment_reserved(row['request_id'])]
        if ordinary_only:
            # Peer reconciliation can invalidate the directory that gates new
            # sends. Leave peer maintenance to the messaging worker.
            rows = [row for row in rows if self._ordinary_row(row)]
        for row in rows:
            if not ordinary_only:
                if proof is not None and not self._ordinary_row(row):
                    proof.eligible = False
                peer_lifecycle.reconcile(self.db, row)
        newly_pruned = set()
        for row in rows:
            if now - row['created'] > RETENTION:
                fulfillment = self._unreserved('request_fulfillments.request_id')
                control = self._unreserved('request_fulfillments.control_request_id')
                deleted = self.db.execute(f'DELETE FROM request_fulfillments WHERE request_id=? AND {fulfillment} AND {control}',
                                          (row['request_id'],))
                request = self._unreserved('requests.id')
                removed = self.db.execute(f'DELETE FROM requests WHERE id=? AND {request}', (row['request_id'],))
                if removed.rowcount and row.get('origin') == 'peer':
                    meta = peer_lifecycle.exact_admission(self.db, row['request_id'])
                    retained = peer_lifecycle.get(self.db, row['request_id'])
                    if (meta and retained and row.get('runtime') == 'codex' and retained['execution'] == 'running'
                            and peer_lifecycle.valid_payload(row['request_id'], row, meta)):
                        newly_pruned.add(row['request_id'])
                    if (meta and meta[2] is None and retained and retained['execution'] == 'reserved'
                            and not any(retained['evidence'].get(key) for key in ('launched', 'bound_turn', 'mod_turn'))
                            and self.db.execute('SELECT 1 FROM requests WHERE id=?', (row['request_id'],)).fetchone() is None):
                        # Retention may run before the ordinary dispatch tick. An
                        # immutable never-launched reservation cannot orphan a slot.
                        peer_lifecycle.reconcile(self.db, dict(request_id=row['request_id'], agent=meta[0]),
                                                 meta, missing_payload=True)
                if proof is not None:
                    proof.record(deleted)
                    proof.record(removed)
        if ordinary_only:
            return [row for row in rows if now - row['created'] <= RETENTION]
        shared = self._unreserved('shared_bridge_requests.transport_id')
        shared_removed = self.db.execute(f'''DELETE FROM requests WHERE id IN
            (SELECT transport_id FROM shared_bridge_requests WHERE created < ? AND {shared})''', (now - RETENTION,))
        preview_removed = self.db.execute(f"UPDATE shared_bridge_requests SET preview='' WHERE created < ? AND preview<>'' AND {shared}",
                                          (now - RETENTION,))
        if proof is not None and (shared_removed.rowcount != 0 or preview_removed.rowcount != 0):
            proof.eligible = False
        self._hold_pruned_codex(now, proof, newly_pruned)
        return [row for row in rows if now - row['created'] <= RETENTION]

    def _hold_pruned_codex(self, now, proof, newly_pruned):
        clear = self._unreserved('e.request_id')
        records = self.db.execute(f'''SELECT e.request_id,e.agent,e.created,e.evidence
            FROM peer_execution AS e INDEXED BY peer_execution_active_created
            WHERE e.execution='running' AND e.capture<>'captured' AND e.agent GLOB 'x:*' AND e.created < ?
                AND e.execution NOT IN ('completed','dropped','retired')
                AND NOT EXISTS (SELECT 1 FROM requests WHERE id=e.request_id) AND {clear}''', (now - RETENTION,)).fetchall()
        for ident, agent, created, raw in records:
            meta = peer_lifecycle.exact_admission(self.db, ident)
            if (not meta or meta[:2] != (agent, created) or not self._timestamp(meta[2])
                    or meta[2] < created or not valid_uuid(ident) or not valid_uuid(agent[2:])):
                continue
            try:
                evidence = json.loads(raw)
                turn = evidence.get('bound_turn') if isinstance(evidence, dict) else None
                if (not isinstance(turn, str) or not 0 < len(turn) <= 128 or any(ord(ch) < 32 for ch in turn)
                        or evidence.get('launched') is not True):
                    continue
                turn.encode('utf-8')
            except (ValueError, TypeError, RecursionError):
                continue
            evidence['codex_retention_hold'] = peer_lifecycle.CODEX_RETENTION_HOLD
            # An already absent or unreadable body does not establish when tracking stopped.
            if ident in newly_pruned:
                peer_lifecycle.begin_hold_episode(evidence, created=created, launched=meta[2], now=now)
            self.db.execute("UPDATE peer_execution SET execution='uncertain',capture='withheld',evidence=? WHERE request_id=?",
                            (json.dumps(evidence, sort_keys=True), ident))
            if proof is not None:
                proof.eligible = False

    def _send(self, row, *, observations=None):
        if row.get('transport') in (claude_mod.TRANSPORT, 'antigravity_messages'):
            return 'unknown', 'Official-mod requests are dispatched only by their atomic claim.'
        if row.get('runtime') == 'claude':
            return self._send_claude(row)
        return self._queue_codex(row, outgoing_message(row), observations=observations)

    def _queue_codex(self, row, message, *, observations=None):
        return self.codex._queue_codex(row, message, cli=self.cli, observations=observations)

    def _apply_claude(self, row, record):
        if record['state'] == 'answered':
            row.update(state='answered', reply=record.get('reply', ''), error='')
            if row.get('origin') != 'peer' and record.get('peer_input_seen') is True:
                row['delivery_warning'] = (row.get('delivery_warning', '') + ' ' + peer_bridge.PEER_WARNING).strip()
        elif record['state'] == 'unknown':
            row.update(state='unknown', error='Claude could not confirm delivery. Motet will not resend.')
        elif row['state'] not in ('expired', 'unknown'):
            row.update(state='queued', error='')

    def _send_claude(self, row):
        if row.get('origin') == 'peer':
            return 'failed', claude_channel.PEER_IDENTITY_REASON + ' Nothing was sent.'
        try:
            descriptor = claude_channel.pinned(self.channel_root, row['channel'])
        except claude_channel.ChannelError:
            return 'failed', 'The Claude channel disappeared or changed before sending; nothing was sent. ' + claude_channel.START_HINT
        try:
            record = (claude_channel.exchange(descriptor, row['request_id'], row['envelope'], origin='peer')
                      if row.get('origin') == 'peer' else claude_channel.exchange(descriptor, row['request_id'], row['envelope']))
            self._apply_claude(row, record)
            return row['state'], row['error']
        except claude_channel.ChannelError:
            return 'unknown', 'Claude delivery could not be confirmed after sending. Motet will not resend.'

    def _poll_claude(self, row):
        try:
            descriptor = claude_channel.pinned(self.channel_root, row['channel'])
            record = (claude_channel.exchange(descriptor, row['request_id'], origin='peer')
                      if row.get('origin') == 'peer' else claude_channel.exchange(descriptor, row['request_id']))
            self._apply_claude(row, record)
        except claude_channel.ChannelError:
            row.update(state='unknown', error='The original Claude channel or its reply is unavailable. Motet will not redirect or resend.')
        if row['state'] in ('queued', 'awaiting_reply') and time.time() - row['created'] > TTL:
            row.update(state='expired', error='No matching reply yet. Motet will keep checking without resending.')

    def _previous_codex_envelope(self, row, path, st, project):
        return self.codex._previous_codex_envelope(row, path, st, project)

    def _previous_codex_terminal(self, row):
        return self.codex._previous_codex_terminal(row, MAX_READ=MAX_READ, MAX_LINE=MAX_LINE)

    def _check_previous_codex_terminal(self, row):
        return self.codex._check_previous_codex_terminal(row, MAX_READ=MAX_READ, MAX_LINE=MAX_LINE)

    @staticmethod
    def _withhold_codex_peer_end(row, *, interrupted=False):
        return codex_delivery.CodexDelivery._withhold_codex_peer_end(row, interrupted=interrupted)

    @staticmethod
    def _codex_explicit_turn(payload):
        return codex_delivery.CodexDelivery._codex_explicit_turn(payload)

    @classmethod
    def _codex_record_turn(cls, row, event):
        return codex_delivery.CodexDelivery._codex_record_turn(row, event)

    def _consume(self, row, data):
        return self.codex._consume(row, data, outgoing_message=outgoing_message)

    @staticmethod
    def _tail_key(row, st):
        return codex_delivery.CodexDelivery._tail_key(row, st)

    @staticmethod
    def _codex_gap(row):
        return codex_delivery.CodexDelivery._codex_gap(row)

    def _poll(self, row):
        if row.get('transport') == claude_mod.TRANSPORT:
            return
        if row.get('runtime') == 'claude':
            return self._poll_claude(row)
        return self.codex._poll(row, MAX_READ=MAX_READ, MAX_LINE=MAX_LINE, outgoing_message=outgoing_message)

    def _worker_current(self, row):
        # A detached worker selection is never sufficient to launch a protected
        # ID. Guarded launches must still name their exact durable ordinary row.
        with self._worker_delivery_scope(), self.lock:
            if self._attachment_reserved(row['request_id']):
                return False
            if self._storage_views.mode == 'split':
                from peer_admin_host import protected_record
                try:
                    state, raw = protected_record(self, row['request_id'])
                    if state != 'clear' or raw is None:
                        return False
                    try:
                        current = json.loads(raw[0])
                    except (ValueError, TypeError, UnicodeError, RecursionError):
                        raise SplitNotReady() from None
                    return current == row
                except SplitNotReady:
                    raise self._split_unavailable() from None
            if self._attachment_guard is None:
                return True
            raw = self.db.execute('SELECT data FROM requests WHERE id=?', (row['request_id'],)).fetchone()
            return raw is not None and json.loads(raw[0]) == row

    def _peer_capture_safe(self):
        # The stock Bridge reconciliation reads control rows directly for
        # interference evidence. Preserve its candidates until the contradiction
        # is gone instead of hiding a control and publishing a false reply.
        eligible = self._unreserved('controls.id')
        held = self.db.execute(f'SELECT 1 FROM controls WHERE NOT ({eligible}) LIMIT 1').fetchone() is not None
        if held and not self._attachment_reconciliation_held:
            print('Peer reply capture is held because a stored control alias needs owner request recovery.', file=sys.stderr)
        self._attachment_reconciliation_held = held
        return not held

    def tick(self):
        if self.fulfilment_owed:
            with self.lock:
                if self.fulfilment_owed:
                    with self._worker_delivery_scope():
                        try:
                            owed = tuple(self.control_results_owed.values())
                            prepared = self._reconcile_fulfillments(_prepare=True, _control=owed or None)
                            with self.db:
                                self._write_owed_control_results(owed)
                                self._reconcile_fulfillments(_prepared=prepared)
                        except (sqlite3.Error, OwnerGuardError, RequestStorageError, peer_admin.ReadUnavailable, MessagingError):
                            self.db.rollback()
                            return  # Known controls stay final; a later tick retries only annotation.
                        for row in owed:
                            self.control_results_owed.pop(row['agent'], None)
                        self.fulfilment_owed = False
        try:
            self.antigravity.tick()
        except (sqlite3.OperationalError, OwnerGuardError, RequestStorageError):
            return  # A competing ordinary writer never kills delivery.
        # A competing owner CLI transaction is transient; never kill the owner worker.
        with self._worker_delivery_scope(), self.lock:
            try:
                with self.db:
                    with self._worker_maintenance_scope():
                        self.mods.maintain()
                        views = self._storage_views
                        peer_inbox.cleanup(views.bridge.db if views.mode == 'split' else self.db)
                rows = self._prune(self._rows(), time.time())
            except (sqlite3.OperationalError, OwnerGuardError, RequestStorageError):
                self.db.rollback()
                return
        for row in rows:
            if row.get('transport') in (claude_mod.TRANSPORT, 'antigravity_messages'):
                continue  # HTTP claims/events exclusively own these rows; no stale tick writeback.
            if row.get('runtime') == 'codex' and not codex_records_checkable():
                # Windows: a Codex row can only have come from a copy of a Mac's folder, since sending to Codex needs
                # the Mac app. Its sending and reply tracking check transcripts with POSIX owner and mode rules;
                # leave the row exactly as it is.
                continue
            if self.stop.is_set():
                break
            peer = row.get('origin') == 'peer'
            observations = [] if peer and row.get('bridge_version') == 2 and row.get('runtime') == 'codex' else None
            was_answered = row['state'] == 'answered'
            try:
                if not self._worker_current(row):
                    continue
                if row['state'] == 'sending' and not row['launched']:
                    if peer:
                        if row.get('bridge_version') == 2:
                            self.shared.authorize(row)
                        elif self.shared.enabled:
                            raise peer_bridge.PeerError(409, 'Legacy peer dispatch is disabled in shared mode.')
                        else:
                            self.peers.authorize(row)
                    else:
                        if row.get('directory_revision'):
                            try:
                                self.directory_owner_target(row['agent'], row['directory_revision'],
                                                            quiet='recheck' if isinstance(row.get('codex_quiet'), dict) else False)
                            except (peer_bridge.PeerRetry, sqlite3.OperationalError, OwnerGuardError, RequestStorageError):
                                raise  # The outer loop rolls back transient failures and retries next tick.
                            except Exception as error:
                                reason = (str(error) if isinstance(error, MessagingError) else
                                          'The selected chat could not be checked; nothing was sent.')
                                row.update(state='failed', error=reason)
                                with self._worker_delivery_scope(), self.lock:
                                    self._save(row)
                                continue
                        with self._worker_delivery_scope(), self.lock:
                            row['launched'] = True
                            self._save(row)
                    if not self._worker_current(row):
                        continue
                    if observations is None:
                        row['state'], row['error'] = self._send(row)
                    else:
                        row['state'], row['error'] = self._send(row, observations=observations)
                elif row['state'] == 'sending' and row['launched']:
                    # A post-launch persistence failure cannot authorize a second send.
                    row.update(state='unknown', error='Delivery outcome could not be persisted. Motet will not resend.')
                if row['state'] in ACTIVE and row['state'] != 'sending' and not row.get('tracking_stopped'):
                    with self._worker_delivery_scope(), self.lock:
                        if self._attachment_reserved(row['request_id']):
                            continue
                    observed = self._poll(row)
                    if observations is not None and observed:
                        observations.extend(observed)
            except (sqlite3.OperationalError, OwnerGuardError, RequestStorageError):
                with self.lock:
                    self.db.rollback()
                continue
            except peer_bridge.PeerRetry:
                # A partial target tail is temporary; authorization has not committed.
                continue
            except Exception as error:
                if not peer:
                    raise
                reason = 'Peer delivery could not be safely completed. Motet will not resend.'
                if not row.get('launched'):
                    reason = (str(error) if isinstance(error, peer_bridge.PeerError) else reason) + ' Nothing was sent.'
                row.update(state='unknown' if row.get('launched') else 'failed', reply='', candidate_reply='', tracking_stopped=True,
                           error=reason)
            with self._worker_delivery_scope(), self.lock:
                try:
                    if self._attachment_reserved(row['request_id']):
                        continue
                    # Codex candidates are private until all owner cursors catch up.
                    if not was_answered and row['state'] == 'answered':
                        self.peers.owner_warning(row)
                    self._save(row, observations=observations or (), hold_observed=peer)
                except (sqlite3.OperationalError, OwnerGuardError):
                    self.db.rollback()
        with self._worker_delivery_scope(), self.lock:
            try:
                current = [row for row in self._rows() if not self._attachment_reserved(row['request_id'])]
                if self._peer_capture_safe():
                    self.peers.reconcile(current)
                for row in current:
                    if not self._attachment_reserved(row['request_id']):
                        self._save(row)
            except (sqlite3.OperationalError, OwnerGuardError):
                self.db.rollback()

        self.reply_delivery.tick()
        # After the polls above, so a completion read in this tick wins over an overdue release.
        peer_admin.release_overdue(self)

    def _run(self):
        while not self.stop.is_set():
            try:
                self.tick()
            except (sqlite3.OperationalError, peer_admin.ReadUnavailable):
                with self.lock:
                    self.db.rollback()
            except Exception:
                # No exception text: it can contain user content or local paths.
                self.worker_failed = True
                self.available, self.reason = False, 'Reply tracking encountered an error. Restart Motet to recover safely.'
                return
            self.stop.wait(1)
