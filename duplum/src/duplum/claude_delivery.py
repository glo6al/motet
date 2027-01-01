"""Scoped owner and shared-v2 peer official-mod delivery. No native credentials or native IPC.

SQLite reservations precede returning a claim. Claims never replay; only status
and completion events may replay. The official host owns native input execution.
"""
import collections
import hashlib
import hmac
import json
import os
from duplum import peer_bridge
from duplum import peer_lifecycle
from duplum import peer_progress
import re
import secrets
import sqlite3
import threading
import time
import uuid
from duplum.delivery_records import DeliveryRecords
from duplum.host import RequestStorageError, REQUEST_LAYOUT_UNAVAILABLE
from duplum.readiness import readiness_reason, readiness_refusal
from duplum.claude_receipts import EmptyReplyError, ModError, ReceiptError, reply_text, turn_id
from duplum.stage_reads import NOT_ANSWERING, HostDecision, HostNotAnswering, InProcessStage

LEASE, PAIR_TTL, TTL, RETENTION = 12, 300, 900, 86400
RESERVATION_TTL = 86400           # how long a reservation's answer can be asked for again
RESERVATION_LIMIT = 4096          # the most reservations kept; the oldest go first
COMMAND_ID = re.compile(r'^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}:[0-9]{1,15}$')
TRANSPORT = 'claude_mod'
MAX_ENROLLMENTS = 256






def ident(value):
    try:
        return isinstance(value, str) and str(uuid.UUID(value)) == value
    except (ValueError, AttributeError):
        return False


def digest(value):
    return hashlib.sha256(value.encode('utf-8')).hexdigest()


def schema(data, required):
    if not isinstance(data, dict) or set(data) != set(required):
        raise ModError(400, 'Invalid Claude mod request fields.')


PATH = os.path        # the platform's path rules; simulated Windows tests swap in ntpath


def project_text(value):
    return isinstance(value, str) and 0 < len(value) <= 4096 and PATH.isabs(value) and '\x00' not in value


def project(value):
    return project_text(value) and PATH.realpath(value) == value


def _network(path):
    """A folder on a network share: a Windows UNC or long-path name (\\\\server\\share, \\\\?\\...) or a drive
    letter Windows reports as mapped to a share (the same test the folder window uses for its hint). Such a folder is
    never resolved, so an unreachable server cannot hold a check up. Mounted shares elsewhere cannot be told apart
    by name; they are resolved only on the resolver thread, never under a lock."""
    from duplum import windows_paths as windows
    return PATH.splitdrive(path)[0].startswith(('\\\\', '//')) or windows.remote_drive(path, windows.drive_type)


def _textually_inside(cwd, root):
    try:
        return PATH.commonpath((root, PATH.normpath(cwd))) == root
    except ValueError:
        return False


def folder_inside(cwd, root):
    """Whether `cwd` is an existing folder that is the canonical project `root` or inside it, links resolved.
    Touches the disk: call it only off every lock (the resolver thread does). A folder not inside by its name, or
    on a network share, is refused without any disk access; so is a folder that does not exist (realpath does not
    check that by itself), is not a directory, or whose real place cannot be found."""
    if not project_text(cwd) or not project_text(root):
        return False
    if not (cwd == root or _textually_inside(cwd, root)) or _network(cwd) or _network(root):
        return False
    try:
        real = PATH.realpath(cwd)
        return PATH.isabs(real) and PATH.commonpath((root, real)) == root and PATH.isdir(real)
    except (OSError, ValueError):
        return False


class FolderResolver:
    """Resolves working folders off every lock, so a check made under the store lock never waits on a disk.

    Each folder is resolved on its own daemon thread, at most MAX_ACTIVE at once and at most one per folder. A
    result is used while it is younger than KEEP seconds and refreshed once it is older than FRESH; until a folder's
    first result arrives it counts as outside. A resolution still running after DEADLINE seconds (a dead mount, for
    one) counts as outside and stops counting against MAX_ACTIVE, so it never holds up other folders; that folder is
    tried again only once its thread returns. At most MAX_THREADS threads exist, stuck ones included. New work is
    started under the lock whenever a folder is looked up or a resolution finishes, so no request is left waiting
    for a wake-up that never comes.

    Every resolution carries a number from one counter, taken when it starts. The cached answer serves readiness
    and listing only. Dispatching a claim needs `revalidate`, which accepts only a resolution numbered after the
    call began, so no earlier answer (whatever the clock read) can authorise it."""
    FRESH, KEEP, DEADLINE, REVALIDATE = 5.0, 60.0, 10.0, 2.0
    # If MAX_THREADS distinct folders all hang for good, no thread is left and every unresolved folder counts as
    # outside until the server restarts. That fails closed (those chats show unavailable) and needs that many dead
    # mounts at once, so it is accepted rather than spending more threads.
    MAX_PENDING, MAX_RESULTS, MAX_ACTIVE, MAX_THREADS = 256, 1024, 4, 64
    thread = threading.Thread

    def __init__(self, resolve=None, clock=time.monotonic):
        self.resolve, self.clock = resolve, clock
        self.changed = threading.Condition(threading.Lock())
        self.results, self.queue, self.queued = {}, collections.deque(), set()
        self.running = {}           # folder -> (start time, resolution number)
        self.issued = 0             # the last resolution number handed out
        self.wanted = {}            # folder -> a revalidation needs a resolution numbered above this

    def lookup(self, cwd, root):
        key = (cwd, root)
        with self.changed:
            now = self.clock()
            self._expire(now)
            hit = self.results.get(key)
            if (hit is None or now - hit[1] >= self.FRESH) and len(self.queued) < self.MAX_PENDING:
                self._queue(key)
            self._start(now)
            return hit is not None and now - hit[1] < self.KEEP and hit[0]

    def _queue(self, key):
        if key not in self.queued and key not in self.running:
            self.queued.add(key)
            self.queue.append(key)

    def _expire(self, now):
        for key, (started, number) in self.running.items():
            hit = self.results.get(key)
            if now - started >= self.DEADLINE and (hit is None or hit[2] < number):
                self._keep(key, False, started + self.DEADLINE, number)

    def _keep(self, key, inside, at, number):
        self.results.pop(key, None)
        self.results[key] = (inside, at, number)
        while len(self.results) > self.MAX_RESULTS:
            self.results.pop(next(iter(self.results)))
        self.changed.notify_all()

    def _start(self, now):
        while self.queue and len(self.running) < self.MAX_THREADS:
            if sum(1 for started, _ in self.running.values() if now - started < self.DEADLINE) >= self.MAX_ACTIVE:
                return
            key = self.queue.popleft()
            self.queued.discard(key)
            self.issued += 1
            self.running[key] = (now, self.issued)
            try:
                self.thread(target=self._work, args=(key, self.issued), name='claude-folder-resolver',
                            daemon=True).start()
            except Exception:
                # No thread could be started (the process is out of threads): that folder counts as outside now
                # and is tried again on a later lookup. Never raise into the caller, who holds the store lock.
                self.running.pop(key, None)
                self._keep(key, False, now, self.issued)
                return

    def _work(self, key, number):
        try:
            inside = bool((self.resolve or folder_inside)(*key))
        except Exception:
            inside = False
        with self.changed:
            now = self.clock()
            started, _ = self.running.pop(key, (now, number))
            self._keep(key, inside, started, number)
            if key in self.wanted and self.wanted[key] >= number:
                # A revalidation began after this resolution was numbered: resolve the folder again for it.
                self._queue(key)
            self._start(now)

    def revalidate(self, cwd, root, timeout=None):
        """For a caller that holds no lock, before dispatch: wait up to `timeout` seconds for a resolution of the
        folder numbered after this call began. Without one in time, or if it says outside, the folder is outside."""
        timeout = self.REVALIDATE if timeout is None else timeout
        key, end = (cwd, root), time.monotonic() + timeout
        with self.changed:
            floor = self.issued                     # any resolution numbered above this started after this call
            self.wanted[key] = max(self.wanted.get(key, floor), floor)
            self._queue(key)
            self._start(self.clock())
            try:
                while True:
                    self._expire(self.clock())
                    hit = self.results.get(key)
                    if hit is not None and hit[2] > floor:
                        return hit[0]
                    left = end - time.monotonic()
                    if left <= 0:
                        return False
                    self.changed.wait(left)
            finally:
                if self.wanted.get(key) == floor:
                    del self.wanted[key]

    def prime(self, cwd, root, timeout=2.0):
        """For a caller that holds no lock (registration): look the folder up, then wait up to `timeout` seconds
        for a fresh result. A folder still unresolved by then counts as outside."""
        key, end = (cwd, root), time.monotonic() + timeout
        self.lookup(cwd, root)
        with self.changed:
            while True:
                hit = self.results.get(key)
                if hit is not None and self.clock() - hit[1] < self.FRESH:
                    return hit[0]
                left = end - time.monotonic()
                if left <= 0:
                    return False
                self.changed.wait(left)

    def settle(self, timeout=5.0):
        """Tests: wait until every queued folder has been resolved, or has passed its deadline."""
        end = time.monotonic() + timeout
        with self.changed:
            while True:
                now = self.clock()
                self._expire(now)
                self._start(now)
                if not self.queue and all(now - started >= self.DEADLINE for started, _ in self.running.values()):
                    return True
                left = end - time.monotonic()
                if left <= 0:
                    return False
                self.changed.wait(min(left, 0.05))


RESOLVER = FolderResolver()


def within_project(cwd, root):
    """Whether a chat's current working folder is its enrolled project or a folder inside it. No disk access.

    A Claude chat that changes directory into a subfolder stays the same chat in the same project; its transcript
    records that folder as `cwd`. `root` is the enrolled project, already canonical (`project`). The exact folder
    passes at once. A folder not inside the project by its name, or on a network share, is outside at once. Any
    other folder is answered from the resolver's last result (links resolved off the lock), so `..` or a link that
    leads out of the project, a sibling folder, another drive, or a folder not resolved yet is outside it.
    """
    if not project_text(cwd) or not project_text(root):
        return False
    if cwd == root:
        return True
    if not _textually_inside(cwd, root) or _network(cwd) or _network(root):
        return False
    return RESOLVER.lookup(cwd, root)


def recorded_parent(item):
    """Guessed display links do not make a chat a sub-run."""
    return bool(item.get('parent') and not item.get('soft'))


def local_parent(agent, item):
    """Local observation is required; registration never creates room members."""
    return (isinstance(agent, str) and agent.startswith('c:') and ident(agent[2:])
            and isinstance(item, dict) and item.get('runtime') == 'Claude'
            and not any(item.get(k) for k in ('observed', 'sub'))
            and (not recorded_parent(item)
                 or item.get('how') == 'reported' or item.get('via') == 'launched by it in Claude Desktop'))


def eligible(agent, item):
    return local_parent(agent, item) and project_text(item.get('cwd'))


class ClaudeMod:
    def __init__(self, store):
        self.store, self.db = store, store.db
        self.shared = self.peers = self.reply_delivery = None
        self.room_snapshot = None
        # Today's reads go through the stage shape with today's callables; a stage handed in (tests; the
        # switch-on) answers instead. One decision per site and thread (the D5 census).
        self.stage, self._scopes = None, threading.local()
        self.attachment_mount = None
        DeliveryRecords._borrowed(self.db).claude_create_pairs()
        DeliveryRecords._borrowed(self.db).claude_create_enrollments()
        columns = {r[1] for r in DeliveryRecords._borrowed(self.db).claude_enrollment_columns()}
        for name, kind in (('grant_id', 'TEXT'), ('client_id', 'TEXT'), ('connection_seq', 'INTEGER'),
                           ('peer_protocol', 'INTEGER NOT NULL DEFAULT 0'),
                           ('reply_notice_protocol', 'INTEGER NOT NULL DEFAULT 0'),
                           ('lifecycle_protocol', 'INTEGER NOT NULL DEFAULT 0'),
                           ('peer_envelope_limit', 'INTEGER NOT NULL DEFAULT 4000'),
                           # Release protocol 1: polls report saved receipts; answers list released attempts.
                           ('release_protocol', 'INTEGER NOT NULL DEFAULT 0'),
                           # Connected for an earlier folder's retained outcomes only: never given a claim.
                           ('receipt_only', 'INTEGER NOT NULL DEFAULT 0'),
                           # The owner decision this connection was made under (claude_mod_decisions.latest_seq).
                           ('decision_seq', 'INTEGER NOT NULL DEFAULT 0')):
            if name not in columns:
                DeliveryRecords._borrowed(self.db).claude_add_enrollment_column(name, kind)
        DeliveryRecords._borrowed(self.db).claude_create_agent_index()
        DeliveryRecords._borrowed(self.db).claude_create_active_agent_index()
        # The owner's connect and disconnect decisions for each chat, ordered here, whichever plugin copy or Claude
        # window sent them: one row per chat, written only inside the store's transactions. Absent means never
        # opted out, which is how every chat stood before this table existed.
        # latest_seq is the chat's last committed ticket. issued_seq is left from the earlier per-chat ledger: it is
        # no longer written, and is read only once, to start the shared counter above every ticket it issued.
        DeliveryRecords._borrowed(self.db).claude_create_decisions()
        if 'issued_seq' not in {r[1] for r in DeliveryRecords._borrowed(self.db).claude_decision_columns()}:
            DeliveryRecords._borrowed(self.db).claude_add_issued_column()
        # A pairing code holds the ticket reserved when the owner created it, so a pairing made before a later
        # opt-out cannot lift it.
        if 'decision_seq' not in {r[1] for r in DeliveryRecords._borrowed(self.db).claude_pair_columns()}:
            DeliveryRecords._borrowed(self.db).claude_add_pair_decision_column()
        # Tickets come from one counter for every chat, so a command can reserve its place before it knows which
        # chat it is for. The counter starts above every ticket an earlier per-chat ledger issued or committed.
        DeliveryRecords._borrowed(self.db).claude_create_counter()
        if not DeliveryRecords._borrowed(self.db).claude_counter_present().fetchone():
            start = max(DeliveryRecords._borrowed(self.db).claude_max_decision_seq().fetchone()[0],
                        DeliveryRecords._borrowed(self.db).claude_max_pair_decision_seq().fetchone()[0])
            DeliveryRecords._borrowed(self.db).claude_insert_counter(start)
        # A reservation is repeatable: the same owner command (its plugin copy and its number there) always gets the
        # same ticket back, so a lost answer and a retry never give an old command a newer place.
        DeliveryRecords._borrowed(self.db).claude_create_reservations()
        DeliveryRecords._borrowed(self.db).claude_create_reservation_index()
        DeliveryRecords._borrowed(self.db).claude_create_setup_codes()
        DeliveryRecords._borrowed(self.db).claude_create_grants()
        for table in ('claude_mod_setup_codes', 'claude_mod_grants'):
            columns = {r[1] for r in DeliveryRecords._borrowed(self.db).claude_setup_columns(table)}
            if 'peer_receive' not in columns:
                DeliveryRecords._borrowed(self.db).claude_add_receive_column(table)
        # Connections cannot survive a WATCH process restart. Original receipts do.
        DeliveryRecords._borrowed(self.db).claude_reset_connections()
        for row in self.rows():
            if row.get('launched') and not row.get('settled') and row['state'] not in ('answered', 'failed'):
                row.update(state='unknown', error='Motet restarted after a Claude mod claim. It will not resubmit.')
                self.put(row, hold_observed=False)
        DeliveryRecords._borrowed(self.db).claude_startup_commit()

    def rows(self):
        return [r for r in self.store.requests.rows() if r.get('transport') == TRANSPORT
                and (r.get('origin') in (None, 'owner') or self.peer_row(r))]

    def peer_row(self, row):
        # Origin in a mutable JSON payload alone never authorizes shared receiving.
        if (row.get('origin') != 'peer' or row.get('bridge_version') != 2
                or row.get('runtime') != 'claude' or row.get('transport') != TRANSPORT
                or row.get('mod_project') != row.get('target_project')):
            return False
        ledger = DeliveryRecords._borrowed(self.db).claude_peer_target(row['request_id']).fetchone()
        return bool(ledger and ledger[0] == row.get('agent') and ident(row.get('mod_enrollment')))

    def put(self, row, *, hold_observed=False):
        if self.store.requests.mode == 'split':
            outcome = self.store.requests.write_in(row, hold_observed=hold_observed)
            if outcome not in ('saved', 'unchanged', 'pruned'):
                raise RequestStorageError(REQUEST_LAYOUT_UNAVAILABLE)
            return outcome
        peer_lifecycle.reconcile(self.db, row, hold_observed=hold_observed)
        self.store.requests.put(row)
        peer_progress.ensure(self.store, row)

    def active_ids(self):
        """Read-only enrollment IDs; the caller owns the delivery lock."""
        return tuple(row[0] for row in DeliveryRecords._borrowed(self.db).claude_readiness_enrollment_ids())

    def bind_bridges(self, *, shared, peers, reply_delivery):
        self.shared, self.peers, self.reply_delivery = shared, peers, reply_delivery

    @property
    def attachment_mount(self):
        return self.store.attachments.mount()

    @attachment_mount.setter
    def attachment_mount(self, value):
        self.store.attachments.bind(value)

    def uncertain(self, enrollment, reason):
        for row in self.rows():
            if row.get('mod_enrollment') == enrollment and row.get('launched') and row['state'] in ('sending', 'queued', 'awaiting_reply'):
                row.update(state='unknown', error=reason)
                self.put(row, hold_observed=True)

    def maintain(self):
        now = time.time()
        DeliveryRecords._borrowed(self.db).claude_delete_expired_pairs(now)
        DeliveryRecords._borrowed(self.db).claude_delete_expired_setup_codes(now)
        DeliveryRecords._borrowed(self.db).claude_delete_expired_reservations(now - RESERVATION_TTL)
        for eid, in DeliveryRecords._borrowed(self.db).claude_expired_connections(now - LEASE).fetchall():
            self.uncertain(eid, 'The Claude mod disconnected. Delivery is unknown; nothing was resubmitted.')
            DeliveryRecords._borrowed(self.db).claude_expire_generation(eid)
        for row in self.rows():
            if row.get('settled') or row['state'] in ('answered', 'failed'):
                continue
            if not row.get('launched') and now >= row['created'] + TTL:
                row.update(state='failed', error='This message expired before a Claude mod claimed it. Nothing was submitted.')
                self.put(row)
            # This reply deadline applies to the owner Desk.
            elif (row.get('origin') in (None, 'owner') and row.get('launched')
                    and row['state'] in ('queued', 'awaiting_reply') and now >= row['created'] + TTL):
                row.update(state='expired', error='No matching reply yet. Native input may still run; Motet will not resubmit.')
                self.put(row)

    def pair(self, agent, agents, port):
        item = agents.get(agent) if isinstance(agent, str) else None
        if not eligible(agent, item) or not project(item['cwd']):
            raise ModError(400, 'Choose an existing local parent Claude chat with a known project.')
        code, expiry = secrets.token_urlsafe(24), time.time() + PAIR_TTL
        with self.store.reservation.host_scope(), self.store.lock, DeliveryRecords._borrowed(self.db).claude_connection_context(self.store.requests.mode):
            self.maintain()
            if DeliveryRecords._borrowed(self.db).claude_pair_count().fetchone()[0] >= 32:
                raise ModError(429, 'Too many pending Claude pairing codes.')
            DeliveryRecords._borrowed(self.db).claude_delete_agent_pairs(agent)
            DeliveryRecords._borrowed(self.db).claude_insert_pair(digest(code), agent, item['cwd'], expiry, self.reserve())
        return dict(agent=agent, port=port, pair_code=code, expires_at=expiry, command=f'/watch-connect {port}:{code}')

    def session(self, entry):
        # Notice negotiation is historical ACK cleanup only; polls never create
        # or claim notice prompts. Retained old clients can drain their receipts.
        result = dict(version=1, native_id=entry['agent'][2:], generation=entry['generation'], heartbeat_interval_ms=2000, lease_seconds=LEASE, peer_protocol=entry['peer_protocol'],
                      reply_notice_protocol=entry['reply_notice_protocol'], supported_reply_notice_protocol=1,
                      lifecycle_protocol=entry['lifecycle_protocol'], supported_lifecycle_protocol=2,
                      peer_envelope_limit=entry['peer_envelope_limit'], supported_peer_envelope_limit=100000,
                      folder_protocol=1, decision_protocol=1,
                      release_protocol=entry['release_protocol'], supported_release_protocol=1)
        if entry['grant_id']:
            result.update(grant_id=entry['grant_id'], client_id=entry['client_id'], connection_seq=entry['connection_seq'])
        return result

    def get(self, eid):
        fields = ('id', 'agent', 'project', 'generation', 'last_seen', 'active', 'grant_id', 'client_id', 'connection_seq', 'peer_protocol', 'reply_notice_protocol', 'lifecycle_protocol', 'peer_envelope_limit', 'receipt_only', 'decision_seq', 'release_protocol')
        row = DeliveryRecords._borrowed(self.db).claude_enrollment(eid).fetchone()
        return dict(zip(fields, row)) if row else None

    def setup_code(self, port, peer_receive=False):
        if type(peer_receive) is not bool:
            raise ModError(400, 'Invalid Claude peer receiving consent.')
        code, expiry = secrets.token_urlsafe(24), time.time() + PAIR_TTL
        with self.store.reservation.host_scope(), self.store.lock, DeliveryRecords._borrowed(self.db).claude_connection_context(self.store.requests.mode):
            self.maintain()
            if DeliveryRecords._borrowed(self.db).claude_setup_code_count().fetchone()[0] >= 32:
                raise ModError(429, 'Too many pending Claude setup codes.')
            DeliveryRecords._borrowed(self.db).claude_insert_setup_code(digest(code), expiry, int(peer_receive))
        return dict(version=1, port=port, pair_code=code, expires_at=expiry, command=f'/watch-setup {port}:{code}', peer_receive=peer_receive)

    def setup_present(self):
        """Read the existing connection hint without maintenance or a commit."""
        return bool(DeliveryRecords._borrowed(self.db).claude_setup_presence().fetchone())

    def setup_status(self, agents=None):
        with self.store.reservation.host_scope(), self.store.lock, DeliveryRecords._borrowed(self.db).claude_connection_context(self.store.requests.mode):
            self.maintain()
            grant = DeliveryRecords._borrowed(self.db).claude_active_grant_receive().fetchone()
            authorized = bool(grant)
            entries = [self.get(r[0]) for r in DeliveryRecords._borrowed(self.db).claude_connected_derived_ids()]
            # A receipt-only connection reports earlier outcomes; it does not count as a receiving chat.
            try:                                        # one answer for every enrollment's veto (D3)
                with self._stage_scope(HostDecision(site='setup status'), True, [e['agent'] for e in entries]):
                    connected = sum(1 for e in entries if not self.store.worker_failed and e['last_seen'] > time.time() - LEASE
                                    and not e['receipt_only']
                                    and DeliveryRecords._borrowed(self.db).claude_grant_active(e['grant_id']).fetchone()
                                    and not self.room_veto(e['agent'], e['project']) and
                                    (agents is None or e['agent'] not in agents or eligible(e['agent'], agents[e['agent']])
                                     and within_project(agents[e['agent']]['cwd'], e['project'])))
            except HostNotAnswering as error:
                failed = error                          # the maintenance stays; the status is undone
            else:
                return dict(version=1, authorized=authorized, connected_chats=connected, peer_receive=bool(grant and grant[0] == 1))
        raise failed

    def _fail_unclaimed(self, enrollments, error):
        """Requests provably never handed to the plugin (not launched, still sending): fail them, saying so."""
        for row in self.rows():
            if row.get('mod_enrollment') in enrollments and not row.get('launched') and row['state'] == 'sending':
                row.update(state='failed', error=error)
                self.put(row)

    def _unsettled(self, entry):
        """Whether a request already handed to this enrollment, or held for its chat, is still open."""
        for row in self.rows():
            if (row.get('mod_enrollment') == entry['id'] and row.get('launched') and not row.get('settled')
                    and not peer_lifecycle.is_terminal(self.db, row['request_id'])):
                return True
        if any(state != 'reserved' for _, state, _ in peer_lifecycle.blockers(self.db, entry['agent'])):
            return True
        return self.attachment_busy(entry['agent'])

    def _receipt_only(self, eid, on):
        """Record, on the enrollment itself, whether its current connection is for receipts only."""
        DeliveryRecords._borrowed(self.db).claude_set_receipt_only(1 if on else 0, eid)

    def _move_ready(self, entry):
        """A chat moves to its project folder only with nothing in flight; requests not yet handed over fail."""
        if self._unsettled(entry):
            raise ModError(409, 'This chat has an earlier Motet request still open. It moves to its project folder '
                                'once the plugin has reported that request\'s outcome from its earlier folder.',
                           'move_pending')
        self._fail_unclaimed({entry['id']}, 'This chat moved to its project folder before the request was claimed. '
                                            'Nothing was submitted.')

    def _revoke(self):
        entries = [r[0] for r in DeliveryRecords._borrowed(self.db).claude_active_derived_ids()]
        for eid in entries:
            self.uncertain(eid, 'Automatic Claude access was revoked. Earlier input may still run; nothing was resubmitted.')
        self._fail_unclaimed(set(entries), 'Automatic Claude access was revoked before claim. Nothing was submitted.')
        DeliveryRecords._borrowed(self.db).claude_revoke_grants()
        DeliveryRecords._borrowed(self.db).claude_revoke_derived_enrollments()
        DeliveryRecords._borrowed(self.db).claude_delete_setup_codes()

    def revoke(self):
        with self.store.reservation.host_scope(), self.store.lock, DeliveryRecords._borrowed(self.db).claude_connection_context(self.store.requests.mode):
            self._revoke()
        return dict(version=1, revoked=True)

    def setup(self, data, port):
        schema(data, ('code',))
        code = data['code']
        if not isinstance(code, str) or not 16 <= len(code) <= 100:
            raise ModError(403, 'Claude setup code is expired or used.', 'access_denied')
        row = DeliveryRecords._borrowed(self.db).claude_setup_code(digest(code)).fetchone()
        if not row or row[0] <= time.time():
            raise ModError(403, 'Claude setup code is expired or used.', 'access_denied')
        # Issuing a code is harmless; only its explicit consumption replaces access.
        self._revoke()
        gid, grant = str(uuid.uuid4()), secrets.token_hex(32)
        DeliveryRecords._borrowed(self.db).claude_insert_grant(gid, digest(grant), time.time(), row[1])
        return dict(version=1, grant_id=gid, grant=grant, port=port)

    # --- Owner decisions -------------------------------------------------------------------------------------
    # Each owner /watch-connect, /watch-setup or /watch-disconnect reserves a ticket here the moment it starts (its
    # place in the owner's order), and commits its decision later under that ticket. Tickets come from one counter for
    # every chat, so a command can reserve before it knows its chat; decisions are compared per chat. A commit takes
    # effect only if its ticket is newer than the chat's last committed one, so a command that finishes late
    # cannot undo a decision the owner made after it began. While the chat is opted out, every new connection is
    # refused, ticketed or not, before any membership or lease exists; a later committed reconnect lifts it.

    def _decision(self, agent):
        row = DeliveryRecords._borrowed(self.db).claude_decision(agent).fetchone()
        return (row[0], bool(row[1]), row[2]) if row else (0, False, 0)

    def _store_decision(self, agent, latest, opted_out, opted_out_seq):
        DeliveryRecords._borrowed(self.db).claude_store_decision(agent, latest, int(opted_out), opted_out_seq)

    def _issued(self):
        return DeliveryRecords._borrowed(self.db).claude_issued().fetchone()[0]

    def reserve(self, command_id=None):
        if command_id is not None:
            row = DeliveryRecords._borrowed(self.db).claude_command_reservation(command_id).fetchone()
            if row:
                return row[0]
        issued = self._issued() + 1
        DeliveryRecords._borrowed(self.db).claude_set_issued(issued)
        if command_id is not None:
            DeliveryRecords._borrowed(self.db).claude_insert_reservation(command_id, issued, time.time())
            # Bounded: past the limit the oldest are forgotten (a forgotten command can then only be placed afresh).
            DeliveryRecords._borrowed(self.db).claude_trim_reservations(RESERVATION_LIMIT)
        return issued

    def _valid_ticket(self, seq):
        if seq is None:
            return
        if type(seq) is not int or seq < 1:
            raise ModError(400, 'Invalid Claude owner decision.')
        if seq > self._issued():
            # A well-formed ticket this Motet never issued: its data was reset since, or another Motet issued it. It
            # can never be accepted here, so the plugin stops offering it (unknown_ticket) instead of retrying it.
            # Still a 400, so an older plugin that does not know the code treats it as before.
            raise ModError(400, 'Motet never issued this owner decision ticket.', 'unknown_ticket')

    def decision_gate(self, agent, seq=None):
        """Refuse a new connection while the owner has this chat opted out; return the decision it stands on."""
        self._valid_ticket(seq)
        latest, opted_out, _ = self._decision(agent)
        if opted_out:
            raise ModError(409, 'This chat was disconnected by its owner.', 'decision_superseded')
        return latest

    def _end_connections(self, agent, reason):
        rows = DeliveryRecords._borrowed(self.db).claude_active_agent_enrollments(agent).fetchall()
        for eid, in rows:
            self.uncertain(eid, reason)
            DeliveryRecords._borrowed(self.db).claude_clear_connection(eid)
        self._fail_unclaimed({eid for eid, in rows}, 'Its owner disconnected this Claude chat before the message was '
                                                     'claimed. Nothing was submitted.')

    def connection_decision(self, entry):
        """A connection made before the owner's latest opt-out is no longer the owner's: refuse its polls."""
        _, opted_out, opted_out_seq = self._decision(entry['agent'])
        if opted_out and opted_out_seq > entry['decision_seq']:
            raise ModError(409, 'This chat was disconnected by its owner after this connection.', 'decision_superseded')

    def decision_access(self, data, token):
        """The chat named (None for a reservation that names none), for the chat's own enrollment token or the
        shared grant (which may set any chat's). A reservation names no chat: any active credential may take one."""
        reserve = isinstance(data, dict) and data.get('reserve') is True
        query = isinstance(data, dict) and data.get('query') is True
        named = isinstance(data, dict) and 'native_id' in data
        if reserve:
            schema(data, ('reserve',) + tuple(k for k in ('native_id', 'command_id', 'recover') if k in data))
            if 'command_id' in data and not (isinstance(data['command_id'], str) and COMMAND_ID.match(data['command_id'])):
                raise ModError(400, 'Invalid Claude owner decision.')
            if 'recover' in data and (data['recover'] is not True or 'command_id' not in data):
                raise ModError(400, 'Invalid Claude owner decision.')
        elif query:
            schema(data, ('native_id', 'query'))
        else:
            schema(data, ('native_id', 'opted_out') + (('decision_seq',) if isinstance(data, dict) and 'decision_seq' in data else ()))
        if (named or not reserve) and not ident(data['native_id']) or not (reserve or query) and type(data['opted_out']) is not bool:
            raise ModError(400, 'Invalid Claude owner decision.')
        agent = 'c:' + data['native_id'] if named else None
        if isinstance(token, str) and len(token) == 64:
            grant = DeliveryRecords._borrowed(self.db).claude_grant_by_token(digest(token)).fetchone()
            if grant:
                return agent
        row = DeliveryRecords._borrowed(self.db).claude_agent_by_token(digest(token if isinstance(token, str) else '')).fetchone()
        if not row or agent is not None and row[0] != agent:
            raise ModError(403, 'Claude owner decision access is invalid.', 'access_denied')
        return agent

    def decide(self, agent, opted_out, seq=None):
        """Commit a decision under its reserved ticket (or a fresh one); refused when a newer one was committed."""
        if seq is None:
            seq = self.reserve()
        self._valid_ticket(seq)
        latest, _, opted_out_seq = self._decision(agent)
        if seq <= latest:
            raise ModError(409, 'A newer owner decision for this chat was already made.', 'decision_superseded')
        if opted_out:
            opted_out_seq = seq
            self._end_connections(agent, 'Its owner disconnected this Claude chat. Earlier input may still run; '
                                         'nothing was resubmitted.')
        self._store_decision(agent, seq, opted_out, opted_out_seq)
        return dict(version=1, decision_protocol=1, decision_seq=seq, opted_out=opted_out)

    def decision_call(self, data, token):
        agent = self.decision_access(data, token)
        if data.get('reserve') is True:
            if data.get('recover') is True:
                # Only the ticket this command already holds: a command whose first request never arrived is not
                # given a new, later place under the same identity.
                row = DeliveryRecords._borrowed(self.db).claude_command_reservation(data['command_id']).fetchone()
                if not row:
                    raise ModError(409, 'Motet holds no reservation for this command.', 'not_reserved')
                return dict(version=1, decision_protocol=1, decision_seq=row[0], reserved=True)
            return dict(version=1, decision_protocol=1, decision_seq=self.reserve(data.get('command_id')), reserved=True)
        if data.get('query') is True:
            # The chat's latest committed decision, so a plugin copy with no decision of its own can check a stored one.
            latest, opted_out, _ = self._decision(agent)
            return dict(version=1, decision_protocol=1, decision_seq=latest, opted_out=opted_out, query=True)
        return self.decide(agent, data['opted_out'], data.get('decision_seq'))

    def registration_access(self, data, token):
        fields = ('native_id', 'project', 'client_id', 'connection_seq')
        schema(data, fields + tuple(k for k in ('peer_protocol', 'reply_notice_protocol', 'lifecycle_protocol', 'peer_envelope_limit', 'receipt_only', 'release_protocol') if isinstance(data, dict) and k in data))
        if type(data.get('release_protocol', 0)) is not int or data.get('release_protocol', 0) not in (0, 1):
            raise ModError(400, 'Unsupported Claude release protocol.')
        if data.get('receipt_only', True) is not True:
            raise ModError(400, 'Invalid Claude receipt-only registration.')
        if type(data.get('reply_notice_protocol', 0)) is not int or data.get('reply_notice_protocol', 0) not in (0, 1):
            raise ModError(400, 'Unsupported reply-notice protocol.')
        if type(data.get('lifecycle_protocol', 0)) is not int or data.get('lifecycle_protocol', 0) not in (0, 2):
            raise ModError(400, 'Unsupported Claude lifecycle protocol.')
        if type(data.get('peer_envelope_limit', 4000)) is not int or data.get('peer_envelope_limit', 4000) not in (4000, 100000):
            raise ModError(400, 'Unsupported Claude peer envelope capacity.')
        protocol = data.get('peer_protocol', 0)
        if type(protocol) is not int or protocol not in (0, 1):
            raise ModError(400, 'Unsupported Claude peer protocol.')
        if not isinstance(token, str) or len(token) != 64:
            raise ModError(403, 'Claude registration access is invalid.', 'access_denied')
        grant = DeliveryRecords._borrowed(self.db).claude_registration_grant(digest(token)).fetchone()
        if not grant or not hmac.compare_digest(grant[1], digest(token)):
            raise ModError(403, 'Claude registration access is invalid.', 'access_denied')
        seq = data['connection_seq']
        if (not ident(data['native_id']) or not ident(data['client_id']) or not project_text(data['project'])
                or type(seq) is not int or not 0 <= seq <= 9007199254740991):
            raise ModError(400, 'Invalid Claude registration identity.', 'identity_rejected')
        return grant

    @staticmethod
    def metadata_item(proof):
        return dict(runtime='Claude', cwd=proof['project'], name=proof['name'])

    def register(self, data, token, agents, proof=None):
        grant = self.registration_access(data, token)
        # Automatic registration carries no ticket: refused while the owner has this chat opted out.
        decision = self.decision_gate('c:' + data['native_id'])
        protocol, seq = data.get('peer_protocol', 0), data['connection_seq']
        aid, gid = 'c:'+data['native_id'], grant[0]
        item = agents.get(aid) if isinstance(agents, dict) else None
        receipts = data.get('receipt_only') is True
        if receipts:
            # Receipt-only: reconnect this chat's existing enrollment, for an earlier folder, unchanged, to report
            # the outcomes it retained. Its folder need not hold the chat now; it never receives a claim.
            if isinstance(agents, dict) and aid in agents:
                if not local_parent(aid, item):
                    raise ModError(409, 'This is not an eligible local parent Claude chat and project.', 'identity_rejected')
            elif not (proof and proof['agent'] == aid and self.shared.metadata_current(proof)
                      and (proof['project'] == data['project'] or _textually_inside(data['project'], proof['project']))):
                raise ModError(409, 'Waiting for verified local Claude parent metadata.', 'not_observed')
            current = DeliveryRecords._borrowed(self.db).claude_active_agent_enrollments(aid).fetchone()
            current = self.get(current[0]) if current else None
            if not current or current['grant_id'] != gid or current['project'] != data['project']:
                raise ModError(409, 'No earlier Motet connection of this chat holds that folder.', 'receipt_context_missing')
        elif isinstance(agents, dict) and aid in agents:
            if not local_parent(aid, item):
                raise ModError(409, 'This is not an eligible local parent Claude chat and project.', 'identity_rejected')
            if not item.get('cwd'):
                raise ModError(409, 'Waiting for Motet to observe this local Claude project.', 'not_observed')
            if not eligible(aid, item) or (item['cwd'] != data['project']
                                           and not _textually_inside(item['cwd'], data['project'])):
                raise ModError(409, 'This is not an eligible local parent Claude chat and project.', 'identity_rejected')
            if item['cwd'] != data['project']:
                # The chat works in a folder inside the named project. The plugin's word is not enough: the project
                # must be the chat's recorded launch folder (its transcript's first cwd), so a parent folder or '/'
                # is never accepted, and the working folder must really be inside it.
                if not self._launch_proven(aid, data['project'], proof):
                    raise ModError(409, 'Waiting for verified local Claude parent metadata.', 'not_observed')
                if not within_project(item['cwd'], data['project']):
                    # Not resolved yet, or it resolves outside: retry later rather than a final rejection.
                    raise ModError(409, 'Waiting for Motet to observe this local Claude project.', 'not_observed')
        elif (not proof or proof['agent'] != aid or proof['project'] != data['project']
              or not self.shared.metadata_current(proof)):
            raise ModError(409, 'Waiting for verified local Claude parent metadata.', 'not_observed')
        active = DeliveryRecords._borrowed(self.db).claude_active_agent_enrollments(aid).fetchone()
        entry = self.get(active[0]) if active else None
        if entry and not entry['grant_id']:
            raise ModError(409, 'This chat retains its manual Motet connection.', 'manual_conflict')
        if (entry and entry['grant_id'] == gid and entry['project'] != data['project']
                and _textually_inside(entry['project'], data['project'])):
            # Upgrade: the enrollment names a subfolder of the chat's launch folder, which the plugin now reports
            # (both canonical names, so their spelling settles containment). Replace it with one for the launch
            # folder, as a fresh registration would; never across hosts, and only from a newer registration
            # episode. Every check comes before any change, so a refused upgrade leaves the enrollment, its
            # connection and its requests exactly as they were. Proof that is not ready yet is retryable.
            if not self._launch_proven(aid, data['project'], proof):
                raise ModError(409, 'Waiting for verified local Claude parent metadata.', 'not_observed')
            if entry['client_id'] != data['client_id'] and entry['generation']:
                raise ModError(409, 'Another Claude host currently owns this chat connection.', 'host_conflict')
            if entry['client_id'] == data['client_id'] and seq <= entry['connection_seq']:
                raise ModError(409, 'This registration episode is stale.', 'stale_connection')
            self._move_ready(entry)
            self.uncertain(entry['id'], 'This Claude enrollment moved to its project folder. Earlier input may still run; nothing was resubmitted.')
            DeliveryRecords._borrowed(self.db).claude_deactivate_enrollment(entry['id'])
            entry = None
        if entry and (entry['grant_id'] != gid or entry['project'] != data['project']):
            raise ModError(409, 'This chat retains a different Motet enrollment.', 'identity_rejected')
        payload = json.dumps(['watch-claude-session-v1', data['native_id'], data['project']], separators=(',', ':'), ensure_ascii=True)
        service_token = hmac.new(token.encode('ascii'), payload.encode('utf-8'), hashlib.sha256).hexdigest()
        if entry:
            same_client = entry['client_id'] == data['client_id']
            if same_client and seq < entry['connection_seq']:
                raise ModError(409, 'This registration episode is stale.', 'stale_connection')
            if not same_client and entry['generation']:
                raise ModError(409, 'Another Claude host currently owns this chat connection.', 'host_conflict')
            if same_client and seq == entry['connection_seq'] and (protocol != entry['peer_protocol'] or data.get('reply_notice_protocol', 0) != entry['reply_notice_protocol'] or data.get('lifecycle_protocol', 0) != entry['lifecycle_protocol'] or data.get('peer_envelope_limit', 4000) != entry['peer_envelope_limit'] or data.get('release_protocol', 0) != entry['release_protocol']):
                raise ModError(409, 'This registration episode has a different peer protocol.', 'stale_connection')
            if not (same_client and seq == entry['connection_seq'] and entry['generation']):
                self.uncertain(entry['id'], 'Claude reconnected after an earlier claim. Delivery remains unknown; it will not resubmit.')
                DeliveryRecords._borrowed(self.db).claude_update_registration(str(uuid.uuid4()), data['client_id'], seq, time.time(), protocol, data.get('reply_notice_protocol', 0), data.get('lifecycle_protocol', 0), data.get('peer_envelope_limit', 4000), data.get('release_protocol', 0), entry['id'])
        else:
            if DeliveryRecords._borrowed(self.db).claude_active_enrollment_count().fetchone()[0] >= MAX_ENROLLMENTS:
                raise ModError(429, 'Too many active Claude connections.', 'connection_limit')
            eid = str(uuid.uuid4())
            DeliveryRecords._borrowed(self.db).claude_insert_derived_enrollment(eid, digest(service_token), aid, data['project'], str(uuid.uuid4()), time.time(), gid, data['client_id'], seq, protocol, data.get('reply_notice_protocol', 0), data.get('lifecycle_protocol', 0), data.get('peer_envelope_limit', 4000), data.get('release_protocol', 0))
            entry = self.get(eid)
        self._receipt_only(entry['id'], receipts)
        DeliveryRecords._borrowed(self.db).claude_set_decision_seq(decision, entry['id'])
        entry = self.get(entry['id'])
        peer_lifecycle.record_event(self.db, 'enrollment:' + entry['id'], 'registered', 'connection_episode', '', entry['generation'],
                                    event_id='register:' + entry['id'] + ':' + entry['generation'])
        return dict(self.session(entry), enrollment_id=entry['id'], token=service_token)

    def authenticate(self, token):
        if not isinstance(token, str) or len(token) != 64:
            raise ModError(403, 'Claude mod service access is invalid.')
        row = DeliveryRecords._borrowed(self.db).claude_enrollment_by_token(digest(token)).fetchone()
        if not row or not hmac.compare_digest(row[1], digest(token)):
            raise ModError(403, 'Claude mod service access is invalid.')
        return self.get(row[0])

    def native(self, entry, data, connected=True):
        if data.get('native_id') != entry['agent'][2:]:
            raise ModError(409, 'The enrolled Claude conversation does not match.')
        if connected and (not entry['generation'] or data.get('generation') != entry['generation']):
            raise ModError(409, 'Reconnect the Claude mod before receiving more messages.', 'stale_connection')
        if entry['grant_id'] and data.get('client_id') != entry['client_id']:
            raise ModError(409, 'Another Claude runtime owns this connection.', 'host_conflict')

    def fields(self, entry, fields):
        return fields + (('client_id',) if entry['grant_id'] else ())

    def _stage_agents(self, source, ids, site, *, decision=None, in_writer=False):
        """Today's agents read in the stage shape: ``source`` is today's callable (or copy) for this read, and None
        is today's empty room, read from nowhere. Inside a site's scope the read joins that site's decision."""
        if source is None:
            return None
        scope, union = getattr(self._scopes, 'current', None), ()
        if decision is None and scope is not None:
            decision, in_writer, union = scope
        decision = decision or HostDecision(site=site)
        read = source if callable(source) else (lambda: source)
        if self.stage is None:
            return InProcessStage(read, None).stage_agents(decision, ids, in_writer)['rows']
        # A writer names every ID its reads need before the first, so one answer serves them all.
        answer = self.stage.stage_agents(decision, list(dict.fromkeys(list(union) + list(ids))), in_writer)
        if answer['source'] == 'native':                # a clean "Motet is closed": this site's own facts
            return InProcessStage(read, None).stage_agents(decision, ids, in_writer)['rows']
        return {item: answer['rows'][item] for item in dict.fromkeys(ids) if item in answer['rows']}

    def _stage_scope(self, decision, in_writer, ids=()):
        """One site's reads on one thread: ``ids`` is the union its writer will read, named before the first."""
        mod = self

        class Scope:
            def __enter__(self):
                self.previous = getattr(mod._scopes, 'current', None)
                mod._scopes.current = (decision, in_writer, tuple(ids))
                return decision

            def __exit__(self, *failure):
                mod._scopes.current = self.previous
                if in_writer:
                    decision.writer.clear()             # the writer has ended: its answer is not kept (M4)
        return Scope()

    def room_veto(self, agent, project):
        """Trusted pure in-memory callback; no discovery or filesystem work (folders are resolved off the lock)."""
        current = self._stage_agents(self.room_snapshot, [agent], 'room veto') if self.room_snapshot else {}
        return agent in current and (not local_parent(agent, current[agent])
                                     or not within_project(current[agent].get('cwd'), project))

    def readiness_cause(self, agent, entry, item=None, *, peer=False):
        """Ordered transaction-owned facts only; no filesystem, maintenance, lock acquisition or commits."""
        if self._decision(agent)[1]:
            return 'owner_disconnected'
        if not entry or not entry['active']:
            if not peer and not DeliveryRecords._borrowed(self.db).claude_any_active_grant().fetchone():
                return 'not_set_up'
            return 'unverified'
        if peer:
            grant = (DeliveryRecords._borrowed(self.db).claude_grant_peer_receive(entry['grant_id']).fetchone() if entry['grant_id'] else None)
            if not grant or grant[0] != 1:
                return 'receiving_off'
        if entry['receipt_only']:
            return 'receipt_only'
        if peer and entry['peer_protocol'] != 1:
            return 'older_plugin'
        if self.room_veto(agent, entry['project']) or (item is not None and
                (not (local_parent(agent, item) if peer else eligible(agent, item))
                 or not within_project(item.get('cwd'), entry['project']))):
            return 'room_mismatch'
        if self.store.worker_failed:
            return 'worker_failed'
        if not entry['generation'] or entry['last_seen'] <= time.time() - LEASE:
            return 'lease_absent'
        return ''

    def capability(self, agent, item=None, *, preview=False):
        with self.store.reservation.host_scope(), self.store.lock, DeliveryRecords._borrowed(self.db).claude_connection_context(self.store.requests.mode):
            self.maintain()
            row = DeliveryRecords._borrowed(self.db).claude_active_agent_enrollments(agent).fetchone()
            entry = self.get(row[0]) if row else None
            try:
                with self._stage_scope(HostDecision(site='capability'), True, [agent]):
                    cause = self.readiness_cause(agent, entry, item)
            except HostNotAnswering as error:
                failed = error                          # the maintenance stays; the answer is undone
            else:
                if preview and cause == 'not_set_up':
                    return False, entry, 'Set up Claude once in Motet to connect eligible local chats.'
                reason = readiness_reason(cause) if preview else readiness_refusal(cause)
                return not cause, entry, reason
        raise failed

    def peer_ready(self, entry, item=None):
        """Transaction-owned facts only: no lock, filesystem, maintenance or commit."""
        return bool(entry and not self.readiness_cause(entry['agent'], entry, item, peer=True))

    def active_entry(self, agent):
        row = DeliveryRecords._borrowed(self.db).claude_active_agent_enrollments(agent).fetchone()
        return self.get(row[0]) if row else None

    def peer_capability(self, agent, item):
        with self.store.reservation.host_scope(), self.store.lock, DeliveryRecords._borrowed(self.db).claude_connection_context(self.store.requests.mode):
            self.maintain()
            row = DeliveryRecords._borrowed(self.db).claude_active_agent_enrollments(agent).fetchone()
            entry = self.get(row[0]) if row else None
            try:
                with self._stage_scope(HostDecision(site='peer capability'), True, [agent]):
                    cause = self.readiness_cause(agent, entry, item, peer=True)
            except HostNotAnswering as error:
                failed = error                          # the maintenance stays; the answer is undone
            else:
                return not cause, entry, readiness_refusal(cause)
        raise failed

    def any_ready(self):
        with self.store.reservation.host_scope(), self.store.lock, DeliveryRecords._borrowed(self.db).claude_connection_context(self.store.requests.mode):
            self.maintain()
            return not self.store.worker_failed and bool(DeliveryRecords._borrowed(self.db).claude_recent_connected(time.time()-LEASE).fetchone())

    @staticmethod
    def _claim_folder(entry, item, reported, observed):
        """The folder gate for a new claim. With folder protocol 1 the host reports where the chat is: the project
        itself, or that same folder resolved for this poll, existing and inside the project. An older plugin reports
        nothing and gets the project folder only, as the stage (or, idle, the launch folder) shows it; that plugin
        itself submits only in the project folder. Anything else refuses the claim; the poll still succeeds."""
        if reported is not None:
            if reported == entry['project']:
                return True
            return bool(observed) and observed[0] == reported and observed[1] == entry['project'] and observed[2] is True
        cwd = item.get('cwd')
        return project_text(cwd) and cwd == entry['project']

    def _launch_proof(self, aid, project):
        try:
            return self.shared.metadata_target(aid, project)
        except Exception:
            return None

    def _launch_proven(self, aid, project, proof):
        """The chat directory's fresh proof that `project` is this chat's launch folder (first transcript cwd)."""
        return bool(isinstance(proof, dict) and proof.get('agent') == aid and proof.get('project') == project
                    and self.shared.metadata_current(proof))

    def _pair(self, data):
        """The unexpired pairing for this code and chat, checked before any discovery; no filesystem work."""
        schema(data, ('code', 'native_id', 'project') + (('decision_seq',) if isinstance(data, dict) and 'decision_seq' in data else ()))
        if (not isinstance(data['code'], str) or len(data['code']) > 100 or not ident(data['native_id'])
                or not project_text(data['project'])):
            raise ModError(400, 'Invalid Claude enrollment identity.')
        pair = DeliveryRecords._borrowed(self.db).claude_pair(digest(data['code'])).fetchone()
        if not pair or pair[2] <= time.time() or pair[0] != 'c:'+data['native_id']:
            raise ModError(403, 'Claude pairing code is expired, used, or does not match this chat.')
        return pair

    def enroll(self, data, proof=None, canonical=None):
        pair = self._pair(data)
        if not (project(data['project']) if canonical is None else canonical):
            raise ModError(400, 'Invalid Claude enrollment identity.')
        # The room saw the chat in pair[1] (a canonical name). A different project named by the plugin must be the
        # chat's recorded launch folder and hold pair[1]; the plugin's report alone never widens the project.
        if pair[1] != data['project'] and not (_textually_inside(pair[1], data['project'])
                                               and self._launch_proven(pair[0], data['project'], proof)):
            raise ModError(403, 'Claude pairing code is expired, used, or does not match this chat.')
        # Pairing is the owner's reconnect. It takes its place from the plugin command's reserved ticket when one is
        # sent, else from the ticket its code took when the owner created it in Motet, and it is committed here, only
        # once the code has been accepted above: a code Motet refuses leaves the chat's decision exactly as it was.
        # A pairing placed before the chat's latest opt-out is refused before anything changes.
        self._valid_ticket(data.get('decision_seq'))
        place = max(pair[3], data.get('decision_seq') or 0)
        latest, opted_out, opted_out_seq = self._decision(pair[0])
        if opted_out and place < opted_out_seq:
            raise ModError(409, 'This chat was disconnected by its owner after this pairing code was made.', 'decision_superseded')
        for eid, in DeliveryRecords._borrowed(self.db).claude_active_agent_enrollments(pair[0]).fetchall():
            self.uncertain(eid, 'This Claude enrollment was replaced. Earlier input may still run; nothing was resubmitted.')
        DeliveryRecords._borrowed(self.db).claude_deactivate_agent(pair[0])
        if DeliveryRecords._borrowed(self.db).claude_active_enrollment_count().fetchone()[0] >= MAX_ENROLLMENTS:
            raise ModError(429, 'Too many active Claude connections.', 'connection_limit')
        eid, token, generation = str(uuid.uuid4()), secrets.token_hex(32), str(uuid.uuid4())
        decision = self.decide(pair[0], False, place)['decision_seq'] if place > latest else latest
        DeliveryRecords._borrowed(self.db).claude_insert_manual_enrollment(eid, digest(token), pair[0], data['project'], generation, time.time(), decision)
        DeliveryRecords._borrowed(self.db).claude_delete_pair(digest(data['code']))
        result = self.session(self.get(eid))
        return dict(result, enrollment_id=eid, token=token)

    def statuses(self, entry):
        notices = self.reply_delivery.statuses(entry) if self.reply_delivery is not None and entry['reply_notice_protocol'] == 1 else []
        return notices + [dict(request_id=r['request_id'], attempt_id=r['mod_attempt_id'], state=r['state'], turn_id=r.get('mod_turn', ''), error=r.get('error', ''))
                for r in sorted(self.rows(), key=lambda r: r['created']) if r.get('mod_enrollment') == entry['id'] and r.get('mod_attempt_id')][-32:]

    def recoverable_turns(self, entry):
        # No message content. A post-reload observer must also match its own
        # retained receipt to this authenticated original turn.
        if entry['lifecycle_protocol'] != 2 or not entry['grant_id']:
            return []
        project_digest = digest(entry['project'])
        turns = []
        for request_id, execution, created in peer_lifecycle.blockers(self.db, entry['agent']):
            if execution not in ('uncertain', 'running'):
                continue
            admission = peer_lifecycle.exact_admission(self.db, request_id)
            if (not admission or admission[:2] != (entry['agent'], created)
                    or admission[2] is None or admission[3] != 2):
                continue
            evidence = peer_lifecycle.get(self.db, request_id)['evidence']
            if (evidence.get('launched') is not True or evidence.get('lifecycle_protocol') != 2
                    or evidence.get('project_digest') != project_digest or evidence.get('mod_enrollment') != entry['id']
                    or not ident(evidence.get('mod_attempt_id')) or not ident(evidence.get('mod_generation'))
                    or not turn_id(evidence.get('mod_turn'))):
                continue
            turns.append(dict(request_id=request_id, attempt_id=evidence['mod_attempt_id'],
                              generation=evidence['mod_generation'], turn_id=evidence['mod_turn']))
            if len(turns) == 32:
                break
        return turns

    def validate_poll(self, entry, data):
        # Folder protocol 1: a poll may report the chat's current folder ('cwd'); an older plugin sends none.
        schema(data, self.fields(entry, ('generation', 'native_id', 'project', 'accept')
                                 + (('cwd',) if isinstance(data, dict) and 'cwd' in data else ())
                                 + (('pending_receipts',) if entry['release_protocol'] == 1 else ())))
        self.native(entry, data)
        if data['project'] != entry['project'] or type(data['accept']) is not bool:
            raise ModError(409, 'The enrolled Claude project does not match.')
        if 'cwd' in data and not project_text(data['cwd']):
            raise ModError(400, 'Invalid Claude working folder.')
        if entry['release_protocol'] == 1:
            pending = data['pending_receipts']
            if (not isinstance(pending, list) or len(pending) > 32 or len(set(map(str, pending))) != len(pending)
                    or not all(ident(value) for value in pending)):
                raise ModError(400, 'Invalid Claude pending receipts.')

    def attachment_entry(self, agent, item):
        """Current derived owner enrollment, without maintenance or discovery."""
        if not eligible(agent, item) or self.store.worker_failed:
            return None
        row = DeliveryRecords._borrowed(self.db).claude_main_enrollment_id(agent).fetchone()
        entry = self.get(row[0]) if row else None
        # Attachments are placed in the chat's current folder, so they keep the exact project match.
        if (not entry or entry['project'] != item['cwd'] or not ident(entry['grant_id'])
                or not ident(entry['client_id']) or not ident(entry['generation'])
                or entry['lifecycle_protocol'] != 2 or entry['last_seen'] <= time.time() - LEASE
                or entry['receipt_only'] or self.room_veto(agent, entry['project'])):
            return None
        grant = DeliveryRecords._borrowed(self.db).claude_main_grant_active(entry['grant_id']).fetchone()
        return entry if grant else None

    def attachment_claim_entry(self, mount, token, data, agents):
        """Called by the protected writer after file and namespace checks."""
        if self.attachment_mount is not mount:
            return None
        entry = self.authenticate(token)
        self.validate_poll(entry, data)
        # Attachments are placed in the chat's folder, so only the project folder itself may receive them. With
        # folder protocol 1 that is judged on the folder the host reports; the stage's or launch folder never
        # stands in for it. An older plugin reports none and keeps the stage's exact-project rule.
        if 'cwd' in data and data['cwd'] != entry['project']:
            return None
        if entry['receipt_only']:
            return None
        snapshot = agents() if callable(agents) else agents
        item = snapshot.get(entry['agent']) if isinstance(snapshot, dict) else None
        if not data['accept'] or self.attachment_entry(entry['agent'], item) != entry:
            return None
        if peer_lifecycle.blockers(self.db, entry['agent']):
            return None
        for row in self.rows():
            if row['agent'] != entry['agent'] or peer_lifecycle.is_terminal(self.db, row['request_id']):
                continue
            if (row.get('launched') and not row.get('settled') and row['state'] not in ('answered', 'failed')
                    or row.get('mod_enrollment') == entry['id'] and not row.get('launched')
                    and row['state'] == 'sending' and row['created'] + TTL > time.time()):
                return None
        return entry

    def attachment_event(self, mount, token, data):
        def recheck(*, native=True):
            if self.attachment_mount is not mount:
                raise ModError(409, 'Claude request does not match its original claim.')
            entry = self.authenticate(token)
            if native:
                self.native(entry, data)
                if entry['last_seen'] <= time.time() - LEASE:
                    raise ModError(409, 'Reconnect the Claude mod before reporting the original receipt.')
            return entry

        return self.store.attachments.event(mount, data, recheck=recheck)

    def poll_call(self, data, token, agents):
        # Preparation can read files/directory, so it cannot run under our SQLite
        # lock or transaction. It conveys evidence, never permission to dispatch.
        with self.store.reservation.host_scope(), self.store.lock, DeliveryRecords._borrowed(self.db).claude_connection_context(self.store.requests.mode):
            self.maintain()
            entry = self.authenticate(token)
            self.connection_decision(entry)
            self.validate_poll(entry, data)
            if data['accept'] and entry['receipt_only']:
                data = dict(data, accept=False)     # receipts only: heartbeats and outcomes, never a new claim
            new_rows = [r for r in self.rows() if data['accept'] and r.get('mod_enrollment') == entry['id']
                        and not r.get('launched') and r['state'] == 'sending']
            candidates = [r for r in new_rows if self.peer_row(r)]
            owner_pins = [r for r in new_rows if not self.peer_row(r) and r.get('directory_revision')]
        answering, preparation = True, HostDecision(site='Claude poll preparation')
        try:
            snapshot = self._stage_agents(agents, [entry['agent']], 'Claude poll', decision=preparation)
        except HostNotAnswering:
            answering, snapshot = False, None           # no claim this poll; heartbeats and receipts go on
        proof = None
        if answering and new_rows and (not isinstance(snapshot, dict) or entry['agent'] not in snapshot):
            try:
                proof = self.shared.metadata_target(entry['agent'], entry['project'])
            except Exception:
                pass  # Heartbeats and original receipts do not require new-claim evidence.
        prepared = {}
        for row in candidates:
            try:
                prepared[row['request_id']] = self.shared.prepare_mod_claim(row)
            except (peer_bridge.PeerRetry, HostNotAnswering):
                continue  # A later poll can verify the same unclaimed request before its deadline.
            except sqlite3.OperationalError as error:
                if self.store.requests.mode == 'split' and str(error).startswith((
                        'database is locked', 'database table is locked', 'database schema is locked', 'database is busy')):
                    raise  # A busy preparation is not a permanent authorization decision.
                prepared[row['request_id']] = None
            except Exception:
                prepared[row['request_id']] = None
        for row in owner_pins:
            try:
                prepared[row['request_id']] = self.store.owner_pin.prepare(row)
            except (peer_bridge.PeerRetry, sqlite3.OperationalError, RequestStorageError, HostNotAnswering):
                continue  # Transient preparation leaves the same row for a later poll.
            except Exception:
                prepared[row['request_id']] = False
        # A chat that reports working in a folder inside its project may receive a new claim only on a resolution
        # of that reported folder started for this poll, off the lock; a cached answer, the stage's last folder or
        # the launch folder never authorises it.
        observed = None
        reported = data.get('cwd')
        if (new_rows and project_text(reported) and reported != entry['project']
                and _textually_inside(reported, entry['project']) and not _network(reported)):
            observed = (reported, entry['project'], RESOLVER.revalidate(reported, entry['project']))
        decision = HostDecision(site='Claude poll',      # one answer serves every read in this writer
                                expect=(preparation.source, preparation.boot) if preparation.source else None)
        with self.store.reservation.host_scope(), self.store.lock, DeliveryRecords._borrowed(self.db).claude_connection_context(self.store.requests.mode):
            try:                                        # pure current room vetoes
                snapshot = (self._stage_agents(agents, [entry['agent']], 'Claude poll', decision=decision,
                                               in_writer=True) if answering else None)
            except HostNotAnswering:
                answering, snapshot = False, None
            snapshot = dict(snapshot) if isinstance(snapshot, dict) else {}
            if answering and entry['agent'] not in snapshot and proof and self.shared.metadata_current(proof):
                snapshot[entry['agent']] = self.metadata_item(proof)
            self.maintain()
            # Connection or grant replacement during preparation invalidates this
            # poll; retained original attempts can still recover after reconnect.
            entry = self.authenticate(token)
            self.connection_decision(entry)
            if entry['receipt_only'] or not answering:
                data = dict(data, accept=False)         # not answering: this poll issues no claim
            with self._stage_scope(decision, True, [entry['agent']]):
                result = self.poll(entry, data, snapshot, prepared, observed=observed)
            mount = self.attachment_mount
        if mount is None or not data['accept'] or result['claim'] is not None or entry['lifecycle_protocol'] != 2:
            return result
        result['claim'] = self.store.attachments.poll(
            mount, entry, recheck=lambda: self.attachment_claim_entry(mount, token, data, agents))
        return result

    def attachment_busy(self, agent):
        return self.store.attachments.busy(agent)

    def poll(self, entry, data, agents, prepared, notice_proofs=None, observed=None):
        self.validate_poll(entry, data)
        DeliveryRecords._borrowed(self.db).claude_heartbeat(time.time(), entry['id'])
        if entry['release_protocol'] == 1:
            self.note_pending_receipts(entry, data['pending_receipts'])
        rows = self.rows()
        busy = any(not peer_lifecycle.is_terminal(self.db, r['request_id']) and r.get('mod_enrollment') == entry['id'] and r.get('launched') and not r.get('settled') and r['state'] in ('queued', 'awaiting_reply') for r in rows)
        busy = busy or any(state != 'reserved' for _, state, _ in peer_lifecycle.blockers(self.db, entry['agent']))
        busy = busy or self.attachment_busy(entry['agent'])
        claim = None
        item = agents.get(entry['agent']) if isinstance(agents, dict) else None
        can_claim = local_parent(entry['agent'], item) and self._claim_folder(entry, item, data.get('cwd'), observed)
        if data['accept'] and can_claim and not busy and not self.store.worker_failed:
            for row in sorted(rows, key=lambda r: r['created']):
                if (peer_lifecycle.is_terminal(self.db, row['request_id']) or row.get('mod_enrollment') != entry['id']
                        or row.get('launched') or row['state'] != 'sending'):
                    continue
                # Deadline checked inside the same serialized reservation transaction.
                if row['created'] + TTL <= time.time():
                    row.update(state='failed', error='This message expired before claim. Nothing was submitted.')
                    self.put(row)
                    continue
                if self.peer_row(row):
                    if row['request_id'] not in prepared:
                        break  # Keep later requests behind the unverified reservation for this enrollment.
                    evidence = prepared[row['request_id']]
                    try:
                        if evidence is None:
                            raise ValueError('Claude peer preflight failed.')
                        self.shared.authorize_mod_claim_in_transaction(row, entry, evidence, item)
                    except (ValueError, peer_bridge.PeerError):
                        row.update(state='failed', error='Claude peer authorization changed before claim. Nothing was submitted.')
                        self.put(row)
                        continue
                elif row.get('directory_revision'):
                    if row['request_id'] not in prepared:
                        break  # A fresh owner pin is required; retry the same reservation later.
                    try:
                        if (prepared[row['request_id']] is not True or entry['agent'] != row['agent']
                                or entry['id'] != row.get('mod_enrollment') or entry['project'] != row.get('mod_project')):
                            raise ValueError('Claude owner preflight failed.')
                        self.store.owner_pin.check(row['agent'], row['directory_revision'])
                    except ValueError:
                        row.update(state='failed', error='The selected chat changed, so nothing was sent.')
                        self.put(row)
                        continue
                attempt = str(uuid.uuid4())
                row.update(launched=True, state='queued', mod_attempt_id=attempt, mod_generation=entry['generation'],
                           lifecycle_protocol=entry['lifecycle_protocol'], error='')
                saved = self.put(row)
                if self.store.requests.mode == 'split' and saved != 'saved':
                    raise RequestStorageError(REQUEST_LAYOUT_UNAVAILABLE)
                claim = dict(request_id=row['request_id'], attempt_id=attempt, native_id=entry['agent'][2:], generation=entry['generation'], envelope=row['envelope'], expires_at=row['created']+TTL, lifecycle_protocol=entry['lifecycle_protocol'])
                if row.get('origin') == 'peer':
                    claim['origin'] = 'peer'
                    peer_progress.observe(self.store, row, 'claim_issued')
                break
        result = dict(version=1, native_id=entry['agent'][2:], generation=entry['generation'], peer_protocol=entry['peer_protocol'], reply_notice_protocol=entry['reply_notice_protocol'], lifecycle_protocol=entry['lifecycle_protocol'], supported_lifecycle_protocol=2, peer_envelope_limit=entry['peer_envelope_limit'], supported_peer_envelope_limit=100000, claim=claim, requests=self.statuses(entry), recoverable_turns=self.recoverable_turns(entry))
        if entry['release_protocol'] == 1:
            result['released'] = self.released(entry)
        return result

    def note_pending_receipts(self, entry, pending):
        """A connected plugin still holds saved receipts for these requests: the release waits for them, once."""
        for request_id in pending:
            record = peer_lifecycle.get(self.db, request_id)
            if (not record or record['agent'] != entry['agent'] or record['execution'] not in peer_lifecycle.OPEN
                    or record['evidence'].get('mod_enrollment') != entry['id']):
                continue
            evidence = dict(record['evidence'])
            if peer_lifecycle.note_receipt_wait(evidence):
                DeliveryRecords._borrowed(self.db).claude_pending_evidence(json.dumps(evidence, sort_keys=True), request_id)

    def released(self, entry):
        """Attempts released for this enrollment in the last day, so its plugin can reopen its own gate."""
        return [dict(request_id=item['transport_id'], attempt_id=item['attempt_id'])
                for item in peer_lifecycle.recent_releases(self.db, time.time(), enrollment=entry['id'])
                if ident(item['attempt_id']) and item['agent'] == entry['agent']]

    def event(self, entry, data):
        self.native(entry, data)
        if self.reply_delivery is not None:
            try:
                result = self.reply_delivery.event_in_transaction(entry, data)
            except peer_bridge.PeerError as error:
                raise ModError(error.status, str(error)) from None
            if result is not None:
                return result
        kind = data.get('kind')
        extras = {'submitted': (), 'started': ('turn_id',), 'answered': ('turn_id', 'answer'), 'dropped': (), 'unknown': (),
                  'completed': ('turn_id', 'outcome', 'answer', 'event_id', 'occurred_at')}
        if kind not in extras:
            raise ReceiptError(400, 'Invalid Claude request event.')
        if set(data) != set(self.fields(entry, ('generation', 'native_id', 'request_id', 'attempt_id', 'kind') + extras[kind])):
            raise ReceiptError(400, 'Invalid Claude event fields.')
        if self.store.reservation.reserved(data['request_id']):
            raise ReceiptError(409, 'Claude request does not match its original claim.')
        lifecycle = peer_lifecycle.get(self.db, data['request_id'])
        row = next((r for r in self.rows() if r['request_id'] == data['request_id']), None)
        payload_expired = row is None
        if lifecycle and (payload_expired or lifecycle['execution'] in ('retired', 'dropped')):
            evidence = lifecycle['evidence']
            if evidence.get('project_digest') != digest(entry['project']):
                raise ReceiptError(409, 'Original Claude project evidence is unavailable.')
            row = dict(request_id=data['request_id'], agent=lifecycle['agent'], created=lifecycle['created'],
                       runtime='claude', transport=TRANSPORT, origin='peer', bridge_version=2,
                       mod_project=entry['project'], target_project=entry['project'], launched=bool(evidence.get('launched')),
                       state='unknown', reply='', error='', **{k:v for k,v in evidence.items() if k.startswith(('mod_', 'completion_', 'answer_')) or k == 'lifecycle_protocol'})
        if (not row or row.get('mod_enrollment') != entry['id'] or row.get('mod_project') != entry['project']
                or row.get('mod_attempt_id') != data['attempt_id'] or not ident(data['attempt_id'])
                or row['agent'] != entry['agent'] or not row.get('launched')):
            raise ReceiptError(409, 'Claude request does not match its original claim.')
        if self.peer_row(row):
            launched = DeliveryRecords._borrowed(self.db).claude_launch_receipt(row['request_id']).fetchone()
            if not launched or launched[0] is None or not ident(row.get('mod_generation')):
                raise ReceiptError(409, 'Claude peer claim has no original launch receipt.')
        if kind == 'completed':
            if entry['lifecycle_protocol'] != 2 or row.get('lifecycle_protocol') != 2:
                raise ModError(409, 'Claude lifecycle completion requires its original negotiated protocol.')
            if (data['outcome'] not in ('answered', 'unusable', 'aborted', 'withheld') or not ident(data['event_id'])
                    or type(data['occurred_at']) is not int or not 0 <= data['occurred_at'] <= 9007199254740991
                    or not isinstance(data['answer'], str) or data['outcome'] != 'answered' and data['answer'] != ''):
                raise ReceiptError(400, 'Invalid Claude completion outcome.')
        turn = data.get('turn_id')
        if kind in ('started', 'answered', 'completed'):
            if not turn_id(turn):
                raise ReceiptError(400, 'Invalid Claude turn identifier.')
            durable_turn = lifecycle['evidence'].get('mod_turn') if lifecycle else None
            if (row.get('mod_turn') and row['mod_turn'] != turn) or (durable_turn and durable_turn != turn):
                raise ReceiptError(409, 'Claude request is already bound to another turn.')
        if lifecycle and lifecycle['execution'] == 'retired':
            # Original identity, claim, protocol and turn checks above still apply.
            # Retirement is not a provider completion; never retain the late answer
            # or change immutable outcome evidence even on repeated v1/v2 reports.
            peer_lifecycle.record_event(self.db, row['request_id'], 'retired_late_event', kind,
                                        'retired', 'retired')
            return dict(request_id=row['request_id'], state='unknown', turn_id=row.get('mod_turn', ''),
                        retired=True, message=peer_lifecycle.retired_message(lifecycle))
        if lifecycle and lifecycle['execution'] == 'dropped':
            if kind in ('started', 'answered', 'completed'):
                raise ReceiptError(409, 'Claude execution contradicts a verified dropped submission.')
            # The row above is an authentication view of immutable receipts,
            # not a replacement payload. Late ACKs must neither erase a retained
            # envelope nor recreate one after pruning.
            peer_lifecycle.record_event(self.db, row['request_id'], 'dropped_late_event', kind,
                                        'dropped', 'dropped')
            return dict(request_id=row['request_id'], state='failed', turn_id='',
                        message=peer_lifecycle.DROP_MESSAGE)
        if self.peer_row(row):
            evidence = lifecycle['evidence'] if lifecycle else {}
            if kind == 'dropped' and (row.get('mod_turn') or row.get('bound_turn')
                    or row.get('execution_outcome') == 'completed' or row.get('state') in ('awaiting_reply', 'answered')
                    or evidence.get('mod_turn') or evidence.get('bound_turn')
                    or lifecycle and lifecycle['execution'] in ('running', 'completed')):
                raise ReceiptError(409, 'Claude input already has execution evidence; a pre-start drop is contradictory.')
        outcome = data.get('outcome', kind)
        answered = outcome == 'answered'
        reply = None
        if answered:
            try:
                reply = reply_text(data['answer'], row['request_id'])
            except ReceiptError as error:
                # Legacy senders emitted a marker-only answer for an already
                # bound turn. Acknowledge that exact terminal receipt as unusable.
                if kind != 'completed' and not (isinstance(error, EmptyReplyError) and
                                                (row.get('mod_turn') or durable_turn)):
                    raise
                # A valid terminal receipt already proves execution. Its answer
                # candidate can fail capture independently of that evidence.
                outcome, answered = 'unusable', False
        if answered and (row['state'] == 'answered' and row.get('reply') != reply
                         or lifecycle and lifecycle['evidence'].get('answer_digest') not in (None, digest(reply))):
            raise ReceiptError(409, 'A different Claude reply was already recorded.')
        before = lifecycle['execution'] if lifecycle else row.get('execution_outcome', row['state'])
        terminal = row.get('settled') or lifecycle and lifecycle['execution'] in peer_lifecycle.TERMINAL
        fresh_end = kind in ('answered', 'completed') and not terminal
        fresh_start = False
        withheld = row.get('capture_disposition') == 'withheld' or lifecycle and lifecycle['capture'] == 'withheld'
        fingerprint = ''
        if kind in ('answered', 'completed') and (row.get('execution_outcome') == 'dropped'
                or lifecycle and lifecycle['execution'] == 'dropped'):
            raise ReceiptError(409, 'Claude completion contradicts a verified dropped submission.')
        if kind == 'completed':
            # Connection generation is not event identity: retained events replay
            # on the current authenticated connection without resubmitting input.
            fingerprint = digest(json.dumps({k:data[k] for k in ('request_id','attempt_id','turn_id','outcome','answer','event_id','occurred_at')}, sort_keys=True))
            prior = DeliveryRecords._borrowed(self.db).claude_completion_receipt(data['event_id']).fetchone()
            if prior and (prior[0] != row['request_id'] or prior[1] != fingerprint):
                raise ReceiptError(409, 'Claude completion event conflicts with its original receipt.')
            evidence = lifecycle['evidence'] if lifecycle else row
            fresh_end = fresh_end and prior is None and not (evidence.get('completion_event_id') or evidence.get('answer_event_id'))
            for prefix in ('completion', 'answer'):
                if evidence.get(prefix+'_event_id') == data['event_id'] and evidence.get(prefix+'_fingerprint') != fingerprint:
                    raise ReceiptError(409, 'Claude completion event conflicts with its retained acknowledgment.')
            if not evidence.get('completion_event_id'):
                row.update(completion_event_id=data['event_id'], completion_fingerprint=fingerprint)
            elif evidence['completion_event_id'] != data['event_id'] and not answered:
                raise ReceiptError(409, 'This attempt already has its terminal completion receipt.')
            if answered:
                if evidence.get('answer_event_id') not in (None, data['event_id']):
                    raise ReceiptError(409, 'This attempt already has its answer completion receipt.')
                row.update(answer_event_id=data['event_id'], answer_fingerprint=fingerprint)
        if answered and not withheld and not payload_expired:
            row.update(state='answered', reply=reply, error='', mod_turn=turn,
                       execution_outcome='completed', settled=True, capture_disposition='captured')
        elif kind in ('answered', 'completed'):
            row.update(execution_outcome='completed', settled=True, mod_turn=turn)
            if row['state'] != 'answered':
                disposition = 'withheld' if withheld or outcome == 'withheld' else 'unusable'
                row.update(state='unknown', reply='', capture_disposition=disposition,
                           error=('The turn completed; its reply was withheld because conversation isolation could not be verified.'
                                  if disposition == 'withheld' else
                                  'The turn completed, but no usable reply was retained. The execution slot is released.'))
        elif not terminal and row['state'] != 'answered':
            if kind == 'started' and row['state'] != 'failed':
                fresh_start = not (row.get('mod_turn') or durable_turn)
                row.update(state='awaiting_reply', mod_turn=turn, error='')
            elif kind == 'dropped' and (self.peer_row(row) or row['state'] not in ('awaiting_reply', 'expired')):
                row.update(state='failed', execution_outcome='dropped', settled=True,
                           error='Native Claude input was dropped before it started. It was not resubmitted.')
            elif kind == 'unknown' and row['state'] != 'failed':
                row.update(state='unknown', error='Claude submission could not be confirmed. Nothing was resubmitted.')
        peer_lifecycle.project_terminal(self.db, row['request_id'], row)
        if row['state'] == 'answered':
            self.peers.owner_warning(row)
        if payload_expired:
            # Only an explicit authenticated unknown receipt observes a hold.
            # The synthesized unknown body used for other late events is not one.
            peer_lifecycle.reconcile(self.db, row, hold_observed=kind == 'unknown')
        else:
            self.put(row, hold_observed=kind == 'unknown')
            if fresh_start or fresh_end:
                peer_progress.observe(self.store, row, 'started' if fresh_start else 'ended')
                peer_progress.observe(self.store, row, 'checked')
        after = peer_lifecycle.get(self.db, row['request_id'])
        peer_lifecycle.record_event(self.db, row['request_id'], kind, outcome, before,
                                    after['execution'] if after else row.get('execution_outcome', row['state']),
                                    event_id=data.get('event_id'), occurred=data.get('occurred_at'), fingerprint=fingerprint)
        return dict(request_id=row['request_id'], state=row['state'], turn_id=row.get('mod_turn', ''))

    def call(self, method, data, token='', agents=None, port=None):
        if callable(agents):
            self.room_snapshot = agents
        if method == 'poll':
            return self.poll_call(data, token, agents)
        if method == 'decision':
            with self.store.reservation.host_scope(), self.store.lock, DeliveryRecords._borrowed(self.db).claude_connection_context(self.store.requests.mode):
                self.maintain()
                return self.decision_call(data, token)
        if method == 'register':
            with self.store.reservation.host_scope(), self.store.lock, DeliveryRecords._borrowed(self.db).claude_connection_context(self.store.requests.mode):
                self.maintain()
                self.registration_access(data, token)
                aid = 'c:' + data['native_id']
                stored = DeliveryRecords._borrowed(self.db).claude_derived_project(aid).fetchone()
            # Receipts only, for exactly the folder this chat's existing enrollment names: that is historical
            # evidence, so today's filesystem need not still spell it canonically (the folder may have been renamed
            # or replaced). It still receives no claim. Every other registration names a canonical folder now.
            historical = data.get('receipt_only') is True and stored is not None and stored[0] == data['project']
            if not historical and not project(data['project']):
                raise ModError(409, 'The Claude project is not canonical.', 'identity_rejected')
            first = HostDecision(site='registration')
            try:
                snapshot = self._stage_agents(agents, [aid], 'registration', decision=first)
            except HostNotAnswering:
                raise ModError(409, NOT_ANSWERING, 'not_observed') from None   # nothing written
            proof = None
            observed = snapshot.get(aid) if isinstance(snapshot, dict) else None
            cwd = observed.get('cwd') if isinstance(observed, dict) else None
            if data.get('receipt_only') is True:
                if not isinstance(snapshot, dict) or aid not in snapshot:
                    proof = self._launch_proof(aid, None)
            elif not isinstance(snapshot, dict) or aid not in snapshot:
                try:
                    proof = self.shared.metadata_target(aid, data['project'])
                except Exception:
                    raise ModError(409, 'Waiting for verified local Claude parent metadata.', 'not_observed') from None
            elif (data.get('receipt_only') is not True and project_text(cwd) and cwd != data['project']
                  and _textually_inside(cwd, data['project'])):
                # Outside the store lock: prove the launch folder and resolve the working folder.
                proof = self._launch_proof(aid, data['project'])
                RESOLVER.prime(cwd, data['project'])
            stored = stored[0] if stored else None
            if (data.get('receipt_only') is not True and project_text(stored) and stored != data['project']
                    and _textually_inside(stored, data['project'])):
                # An enrollment made from a subfolder by an earlier plugin names that subfolder; the plugin now
                # names the chat's project root. Prove the root is the launch folder before moving the enrollment.
                proof = proof or self._launch_proof(aid, data['project'])
            with self.store.reservation.host_scope(), self.store.lock, DeliveryRecords._borrowed(self.db).claude_connection_context(self.store.requests.mode):
                self.maintain()
                final = HostDecision(site='registration', expect=(first.source, first.boot) if first.source else None)
                try:                                    # pure room snapshot only; a restart since is HostSwitched
                    current = self._stage_agents(agents, [aid], 'registration', decision=final, in_writer=True)
                except HostNotAnswering:
                    pass                                # leave the writer so the maintenance commits
                else:
                    return self.register(data, token, current, proof)
            raise ModError(409, NOT_ANSWERING, 'not_observed')
        mount = self.attachment_mount
        if method == 'event' and mount is not None:
            result = self.attachment_event(mount, token, data)
            if result is not None:
                return result
        agents = agents() if callable(agents) else agents
        manual_move = None
        if method == 'connect':
            # Authenticate before any discovery. Only a genuine move of this manual pairing to a folder holding its
            # own is proved, off the lock; the pinned enrollment is checked again before anything changes.
            with self.store.reservation.host_scope(), self.store.lock, DeliveryRecords._borrowed(self.db).claude_connection_context(self.store.requests.mode):
                self.maintain()
                pinned = self.authenticate(token)
            if (not pinned['grant_id'] and isinstance(data, dict) and isinstance(data.get('project'), str)
                    and data['project'] != pinned['project'] and data.get('native_id') == pinned['agent'][2:]
                    and _textually_inside(pinned['project'], data['project']) and project(data['project'])):
                manual_move = (pinned['id'], pinned['project'], self._launch_proof(pinned['agent'], data['project']))
        proof, canonical = None, False
        if method == 'enroll':
            # Check the one-time code first; prove a wider project only when the pairing folder differs from it.
            with self.store.reservation.host_scope(), self.store.lock, DeliveryRecords._borrowed(self.db).claude_connection_context(self.store.requests.mode):
                self.maintain()
                pair = self._pair(data)
            canonical = project(data['project'])
            if canonical and pair[1] != data['project'] and _textually_inside(pair[1], data['project']):
                proof = self._launch_proof(pair[0], data['project'])
        with self.store.reservation.host_scope(), self.store.lock, DeliveryRecords._borrowed(self.db).claude_connection_context(self.store.requests.mode):
            self.maintain()
            if method == 'enroll':
                return self.enroll(data, proof, canonical)
            if method == 'setup':
                return self.setup(data, port)
            entry = self.authenticate(token)
            if method == 'connect':
                if entry['grant_id']:
                    raise ModError(409, 'Automatic Claude connections reconnect through registration.', 'register_required')
                schema(data, ('native_id', 'project') + tuple(k for k in ('receipt_only', 'decision_seq')
                                                               if isinstance(data, dict) and k in data))
                self.native(entry, data, connected=False)
                # Refused before any lease exists when the owner disconnected this chat after the command's ticket.
                decision = self.decision_gate(entry['agent'], data.get('decision_seq'))
                receipts = data.get('receipt_only', False)
                if receipts not in (True, False) or 'receipt_only' in data and receipts is not True:
                    raise ModError(400, 'Invalid Claude receipt-only connection.')
                moved = data['project'] != entry['project']
                if receipts and moved:
                    raise ModError(409, 'No earlier Motet connection of this chat holds that folder.', 'receipt_context_missing')
                # A manual pairing made from a subfolder by an earlier plugin may move to the chat's project folder:
                # only on this manual credential, only to the proven launch folder, only from a folder inside it,
                # and only with nothing in flight. It stays a manual, owner-only connection.
                if moved and not (manual_move and manual_move[:2] == (entry['id'], entry['project'])
                                  and self._launch_proven(entry['agent'], data['project'], manual_move[2])):
                    raise ModError(409, 'The enrolled Claude project does not match.')
                if moved:
                    self._move_ready(entry)
                self.uncertain(entry['id'], 'Claude reconnected after an earlier claim. Delivery remains unknown; it will not resubmit.')
                generation = str(uuid.uuid4())
                DeliveryRecords._borrowed(self.db).claude_reconnect(generation, time.time(), decision, entry['id'])
                if moved:
                    DeliveryRecords._borrowed(self.db).claude_set_project(data['project'], entry['id'])
                self._receipt_only(entry['id'], receipts)
                return self.session(self.get(entry['id']))
            if method == 'event':
                return self.event(entry, data)
            if method == 'disconnect':
                schema(data, self.fields(entry, ('generation', 'native_id')))
                self.native(entry, data)
                self.uncertain(entry['id'], 'The Claude mod disconnected. Delivery remains unknown; nothing was resubmitted.')
                DeliveryRecords._borrowed(self.db).claude_clear_connection(entry['id'])
                return {'disconnected': True}
            raise ModError(404, 'Unknown Claude mod operation.')


def handle_http(handler, service, agents):
    """Dedicated purpose-scoped service routes; owner key is never accepted."""
    handler.connection.settimeout(10)
    method = handler.path.removeprefix('/claude-mod/')
    body_limit = 100000 if method == 'event' else 16384
    handler.request_body_limit = body_limit
    try:
        port = handler.server.server_address[1]
        if (method not in ('setup', 'register', 'enroll', 'connect', 'poll', 'event', 'disconnect', 'decision')
                or handler.headers.get_all('Host') != [f'127.0.0.1:{port}']
                or handler.headers.get('Origin') is not None or handler.headers.get('Transfer-Encoding') is not None
                or len(handler.headers.get_all('Content-Length') or []) != 1):
            raise ModError(403, 'Invalid Claude mod service request.')
        try:
            size = int(handler.headers.get('Content-Length', ''))
        except ValueError:
            raise ModError(400, 'Invalid Claude mod request size.') from None
        # JSON escaping can take up to six bytes per allowed reply codepoint.
        if size < 2 or size > body_limit:
            handler.request_body_rejected = True
            raise ModError(400, 'Invalid Claude mod request size.')
        raw = handler.rfile.read(size)
        if len(raw) != size:
            raise ModError(400, 'Incomplete Claude mod request.')
        try:
            data = json.loads(raw)
        except (ValueError, RecursionError):
            raise ModError(400, 'Invalid Claude mod request JSON.') from None
        if not isinstance(data, dict):
            raise ModError(400, 'Invalid Claude mod request.')
        auth = handler.headers.get_all('Authorization') or []
        if method not in ('setup', 'enroll') and (len(auth) != 1 or not auth[0].startswith('Bearer ')):
            raise ModError(403, 'Claude mod service access is required.')
        if method in ('setup', 'enroll') and auth:
            raise ModError(403, 'Claude setup and pairing use one-time codes only.')
        result = service.call(method, data, auth[0][7:] if auth else '', agents=agents, port=port)
        status = 200
    except ModError as error:
        status, result = error.status, {'error': str(error), 'error_code': error.code}
    except Exception:
        status, result = 503, {'error': 'Claude mod service is temporarily unavailable. Retry the same request later.'}
    handler.close_connection = True
    return handler.send(status, json.dumps(result).encode(), 'application/json')
