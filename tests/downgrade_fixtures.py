"""Disposable current-writer fixtures for released-reader qualification.

Every binding is written by the current code's own writers: owner admissions
and refusals by BridgeAdmissions, foreign IDs by the real peer, shared bridge,
lifecycle, namespace and attachment writers, and historical import bindings by
row_import.plan_owner_import over a row the real host send path stored. No
product code creates historical bindings yet; the fixture inserts the planned
record into the table row_import declares, exactly as the import tests do.
The split-retention case exercises the product's real binding deletion.
"""
from contextlib import closing, contextmanager, ExitStack
import hashlib
import json
import os
from pathlib import Path
import sqlite3
import sys
import threading
from types import SimpleNamespace
from unittest.mock import patch
import uuid

import test_owner_intents as intents
import attachments_owner_guards as guards
import attachments_owner_transport as native
from attachments_owner_marker import sqlite_marker_available
from duplum import namespace, owner_protocol as protocol, peer_bridge, peer_lifecycle, row_import

ROOT = Path(__file__).resolve().parents[1]
CASES = ('accepted_retained', 'accepted_pruned', 'accepted_aged_out', 'unknown', 'refused_generic',
         'refused_not_submitted', 'refused_then_conflicting', 'deadline', 'conflicting_hash',
         'capacity_pending', 'capacity_history', 'capacity_recent', 'duplicate', 'refuse_missing',
         'foreign_peer_requests', 'foreign_shared_bridge_requests', 'foreign_peer_execution',
         'foreign_peer_execution_events', 'foreign_peer_reply_admissions', 'foreign_refuse_missing',
         'attachment', 'burned_prefix', 'held_peer_uncertain',
         'historical_retained', 'historical_pruned', 'historical_then_admitted', 'historical_split_pruned', 'mixed',
         'mixed_late_guard', 'inflight_unlaunched', 'inflight_launched', 'bound_live_control',
         'legacy_aged_out')
# Built on request only: one store holding every coverage route, for the stop-everywhere proofs.
EXTRA_CASES = ('every_route',)
# Live controls exist only on macOS, in both versions: elsewhere this store cannot be written.
PLATFORM_CASES = {'bound_live_control': 'darwin'}
CONTROL_AGENT = 'x:' + str(uuid.UUID(int=0xA11CE))
# These install the attachment guard themselves, after their other writes.
NATIVE_CASES = ('attachment', 'burned_prefix', 'mixed_late_guard')
LEDGER_TABLES = ('owner_admissions', 'owner_refusals', row_import.HISTORICAL_TABLE)
# Historical bindings are created by this fixture's import step (as in
# tests/test_row_import.py). Product deletion writers are found by running it:
# see tests/ledger_write_trace.py.
HISTORICAL_INSERT = 'INSERT INTO owner_historical_bindings VALUES (?,?)'


@contextmanager
def _fixture(root, *, guarded=False):
    # Keep the actual MessagingStore RLock that its facades were constructed
    # with; the intent test's ranked observer is not a general lock interface.
    constructor = intents.messaging.MessagingStore
    stores = []
    def constructed(*args, **kwargs):
        store = constructor(*args, **kwargs)
        stores.append(store)
        return store
    def lock(rank):
        return stores[-1].lock if rank == 1 else threading.RLock()
    with ExitStack() as stack:
        creating = patch.object(intents.messaging, 'MessagingStore', new=constructed)
        ranking = patch.object(intents, 'RankedLock', new=lock)
        creating.start()
        stack.callback(creating.stop)
        ranking.start()
        stack.callback(ranking.stop)
        current = stack.enter_context(intents.fixture(root=root, guarded=guarded))
        creating.stop()
        ranking.stop()
        yield current


def supported_native():
    with closing(sqlite3.connect(':memory:')) as db:
        return sqlite_marker_available(db)


def _walk(walk, way, identity, result):
    row = getattr(identity, 'row', None) or {}
    walk.append(dict(way=way, id=identity.id, hash=identity.digest, agent=row.get('agent'),
                     question=row.get('question'), outcome=result.get('outcome'), result=result))
    return result


def _pin(f, native_id):
    path = f.sessions / ('rollout-' + native_id + '.jsonl')
    turn = intents.ident(404)
    records = [dict(type='session_meta', payload=dict(id=native_id, cwd=str(f.root), source='vscode')),
               dict(type='event_msg', payload=dict(type='task_started', turn_id=turn))]
    path.write_text(''.join(json.dumps(row) + '\n' for row in records), encoding='utf-8')
    if os.name != 'nt':
        path.chmod(0o600)
    st = path.stat()
    identity = dict(path=str(path), device=st.st_dev, inode=st.st_ino)
    return identity, dict(runtime='codex', **identity, cursor=st.st_size,
                         current_turn=turn, bound_turn='', final='')


def _owner_pin(f):
    _, transport = _pin(f, intents.AGENT[2:])
    original = f.row
    def row(*args, **kwargs):
        value = original(*args, **kwargs)
        value.pop('transport', None)
        value.update(transport)
        return value
    f.row = row


def _peer(f, *, shared=False):
    """Real admission writers; only provider/filesystem preflight is fictional."""
    if shared:
        issued = peer_bridge.initialize_service(f.store.db, {'history_days': 'all'})
        auth = peer_bridge.service_credential(f.store.db, issued['credential_id'])
        pin, transport = _pin(f, intents.AGENT[2:])
        target = dict(agent_id=intents.AGENT, native_id=intents.AGENT[2:], provider='codex',
            name='Orchard', project=str(f.root), project_id='b' * 64, project_label='Fictional',
            identity_revision='c' * 64, capability='reachable', identity=pin)
        client_id = str(uuid.uuid4())
        with patch.object(f.store.shared, '_resolve', return_value=target), \
                patch.object(f.store.shared, '_preflight', return_value=transport):
            response = f.store.shared.send(auth, target['agent_id'], target['identity_revision'],
                                          'A fictional peer question.', client_id)
        tid = f.store.db.execute('SELECT transport_id FROM shared_bridge_requests WHERE client_id=?',
                                (client_id,)).fetchone()[0]
    else:
        senders, transports = [], {}
        # Each peer send in one store uses its own pair of fictional chats.
        base = 401 + 2 * getattr(f, 'peer_sends', 0)
        f.peer_sends = getattr(f, 'peer_sends', 0) + 1
        for number in (base, base + 1):
            pin, transport = _pin(f, intents.ident(number))
            transports[intents.ident(number)] = transport
            issued = peer_bridge.enroll(f.store.db, 'Fictional endpoint', 'codex', intents.ident(number),
                                        str(f.root), pin)
            senders.append(peer_bridge.principal(f.store.db, issued['endpoint_id']))
        client_id = str(uuid.uuid4())
        # Only platform transport preparation is stubbed; pins name real fixture files.
        with patch.object(f.store.peers, '_preflight',
                          side_effect=lambda target, **kw: transports[target['session']]):
            f.store.peers.send(senders[0], senders[1]['id'], 'A fictional peer question.', client_id)
        tid = f.store.db.execute('SELECT transport_id FROM peer_requests WHERE sender=? AND client_id=?',
                                (senders[0]['id'], client_id)).fetchone()[0]
    return next(row for row in f.store._rows() if row['request_id'] == tid)


def _foreign(f, case, walk):
    row = _peer(f, shared=case == 'foreign_shared_bridge_requests')
    tid = row['request_id']
    if case == 'held_peer_uncertain':
        row['question'] = 'A fictional caf\u00e9 question.'
        with f.store.lock, f.store.db:
            f.store.db.execute('UPDATE requests SET data=? WHERE id=?',
                               (json.dumps(row, ensure_ascii=False), tid))
        if f.store._peer_payload(tid)[0] != 'uncertain':
            raise AssertionError('The real guard must hold the damaged peer body.')
    else:
        if case == 'foreign_peer_execution':
            row.update(state='failed', execution_outcome='dropped')
            with f.store.lock:
                f.store._save(row)
        if case == 'foreign_peer_execution_events':
            with f.store.lock, f.store.db:
                peer_lifecycle.record_event(f.store.db, tid, 'owner_retirement',
                                            'fixture_retained_event', 'uncertain', 'retired')
        kept = 'foreign_peer_requests' if case == 'foreign_refuse_missing' else case
        with f.store.lock, f.store.db:
            for table, column, retained in (
                    ('peer_requests', 'transport_id', 'foreign_peer_requests'),
                    ('shared_bridge_requests', 'transport_id', 'foreign_shared_bridge_requests'),
                    ('peer_execution', 'request_id', 'foreign_peer_execution'),
                    ('peer_execution_events', 'request_id', 'foreign_peer_execution_events')):
                if kept != retained:
                    f.store.db.execute('DELETE FROM ' + table + ' WHERE ' + column + '=?', (tid,))
            f.store.db.execute('DELETE FROM requests WHERE id=?', (tid,))
            if case == 'foreign_peer_reply_admissions':
                # No current producer remains: explicit damaged retained legacy shape.
                f.store.db.execute('INSERT INTO peer_reply_admissions VALUES (?,?)', (tid, 'd' * 64))
    identity = protocol.Identity(f.row(tid))
    if case == 'foreign_refuse_missing':
        result = f.bridge.refuse_missing((tid, identity.digest),
            protocol.Refusal('not_submitted', 409, 'The fictional foreign send was never submitted.'), now=f.now)
    else:
        result = f.bridge.admit(identity, now=f.now)
    _walk(walk, case, identity, result)
    if result['outcome'] != 'refused' or f.store.db.execute(
            'SELECT 1 FROM owner_admissions WHERE id=?', (tid,)).fetchone():
        raise AssertionError('A foreign refusal must not adopt the foreign identifier.')
    return tid


def _install_native_guard(f):
    native.OwnerAttachmentLedger(f.store.db, f.store.lock)
    with f.store.lock, f.store.db:
        f.store.db.execute('BEGIN IMMEDIATE')
        guards.install_for_test(f.store.db)
    f.store._attachment_guard = guards.OwnerAttachmentGuard.probe(f.store.db, lock=f.store.lock)
    return native.OwnerAttachmentLedger(f.store.db, f.store.lock, guard=f.store._attachment_guard)


def _native(f, case, guarded, walk, rid=None):
    if guarded:
        ledger = _install_native_guard(f)
    else:
        ledger = native.OwnerAttachmentLedger(f.store.db, f.store.lock)
    rid = rid or intents.ident(500)
    if case == 'burned_prefix':
        namespace.Namespace(f.store.db, f.store.lock).reserve(rid, 'attachment')
    else:
        envelope = 'Fictional attachment envelope.'
        value = native.Admission(rid, 'fictional-attachment', 'fictional-claim', 'e' * 64,
            'f' * 64, hashlib.sha256(envelope.encode()).hexdigest(), 'codex', 'fictional-profile',
            'v1', 'd' * 64, intents.AGENT, 'Review the fictional note.', envelope, 'Orchard')
        ledger.admit(value, now_ms=int(f.now * 1000))
    identity = protocol.Identity(f.row(rid))
    _walk(walk, case, identity, f.bridge.admit(identity, now=f.now))
    return rid


def _answered(f, identity):
    row = identity.row
    row.update(state='answered', launched=True, reply='The fictional retained answer.')
    f.bridge.save(identity.id, identity.digest, row)


def _owner(f, case, walk, rid=intents.REQUEST):
    host, identity, _ = f.prepare(rid)
    if case in ('refused_generic', 'refused_not_submitted', 'refused_then_conflicting'):
        kind = 'not_submitted' if case == 'refused_not_submitted' else 'generic'
        result = f.bridge.admit(identity, now=f.now,
                                refusal=protocol.Refusal(kind, 409, 'The fictional send was refused.'))
    elif case == 'deadline':
        result = f.bridge.admit(identity, now=identity.deadline)
    elif case == 'refuse_missing':
        result = f.bridge.refuse_missing((identity.id, identity.digest),
                    protocol.Refusal('not_submitted', 409, 'The fictional send was never submitted.'), now=f.now)
    else:
        result = f.bridge.admit(identity, now=f.now)
    _walk(walk, 'admit' if case != 'refuse_missing' else 'refuse_missing', identity, result)
    replay = f.bridge.admit(identity, now=f.now + 1)
    if replay != result:
        raise AssertionError('An exact replay must preserve its durable receipt.')
    _walk(walk, 'replay', identity, replay)
    # A refusal request never replaces an already accepted same-hash receipt.
    if result['outcome'] == 'accepted':
        missing = f.bridge.refuse_missing((identity.id, identity.digest),
                    protocol.Refusal('generic', 409, 'A fictional later refusal.'), now=f.now)
        if missing != result:
            raise AssertionError('Accepted authority must survive refuse_missing.')
        _walk(walk, 'refuse_missing_accepted', identity, missing)
    if case in ('accepted_retained', 'accepted_aged_out'):
        _answered(f, identity)
    elif case == 'inflight_launched':
        # Dispatch started and not finished when the file is folded back.
        row = identity.row
        row.update(launched=True)
        f.bridge.save(identity.id, identity.digest, row)
    elif case in ('accepted_pruned', 'bound_live_control'):
        _walk(walk, 'prune', identity, f.bridge.prune(identity.id, identity.digest))
        repeated = _walk(walk, 'pruned_replay', identity, f.bridge.admit(identity, now=f.now + 2))
        if repeated['outcome'] != 'admitted_but_pruned' or f.store.db.execute(
                'SELECT 1 FROM requests WHERE id=?', (identity.id,)).fetchone():
            raise AssertionError('An accepted pruned binding cannot create another payload.')
    elif case == 'unknown':
        host.transport_failed(identity.id)
        row = identity.row
        row.update(state='unknown', launched=True)
        f.bridge.save(identity.id, identity.digest, row)
    elif case in ('conflicting_hash', 'refused_then_conflicting'):
        changed = protocol.Identity(f.row(identity.id, 'A changed fictional payload.'))
        changed_result = _walk(walk, 'conflicting_hash', changed, f.bridge.admit(changed, now=f.now))
        if changed_result['outcome'] != 'refused':
            raise AssertionError('A second payload for a bound ID must be refused.')
    host.settle(identity.id, f.bridge, now=f.now)
    if case == 'bound_live_control':
        live_control(f, identity.id)
    if case == 'accepted_aged_out':
        # The bridge's own retention removes the payload inside a later admission.
        f.now += protocol.RETENTION + 1
        later = _owner(f, 'accepted_retained', walk, intents.ident(700))
        if f.bridge.lookup(identity.id, identity.digest)['outcome'] != 'admitted_but_pruned':
            raise AssertionError('Admission-time retention must keep the accepted binding.')
        return [identity.id, later[0]]
    return [identity.id]


def live_control(f, ident):
    """Today's control writer records a control with an ID the ledger already holds.

    It does not consult the dormant ledger. The target chat has no transcript,
    so the writer records a refused preflight, as a live control that will be
    expired by retention; no desktop program is called.
    """
    if sys.platform != 'darwin':
        raise ValueError('Live controls exist only on macOS.')
    agents = {CONTROL_AGENT: dict(runtime='Codex', name='Fictional control target')}
    def refused(*args, **kwargs):
        raise AssertionError('A fixture control must not reach the desktop program.')
    f.store.submit_control('steer', CONTROL_AGENT, 'A fictional control.', ident, agents, execute=refused)
    if not f.store.db.execute('SELECT 1 FROM controls WHERE id=?', (ident,)).fetchone():
        raise AssertionError('Today\'s control writer did not keep the control.')


def _every_route(f, walk):
    """Every coverage route in one small store; the guard is installed last."""
    ids = []
    steps = [(_owner, 'accepted_retained', intents.ident(800)), (_owner, 'refused_generic', intents.ident(801)),
             (_historical, 'historical_retained', intents.ident(850))]
    if sys.platform == 'darwin':
        steps.append((_owner, 'bound_live_control', intents.ident(802)))
    for number, (writer, case, rid) in enumerate(steps):
        with patch.object(intents, 'WORDS', 'Motet: Check fictional route ' + str(number) + '.'):
            ids += writer(f, case, walk, rid)
    ids.append(_foreign(f, 'foreign_refuse_missing', walk))
    # An entry that was already there before the fold-back.
    with f.store.lock, f.store.db:
        f.store.db.execute('INSERT INTO expired_controls VALUES (?)', (intents.ident(801),))
    if supported_native():
        ids.append(_native(f, 'attachment', True, walk, intents.ident(860)))
    return ids


def _capacity(f, case, walk):
    if case == 'capacity_pending':
        f.bridge = protocol.BridgeAdmissions(f.store.db, f.store.lock, {'max_pending': 1, 'max_records': 4})
    elif case == 'capacity_history':
        f.bridge = protocol.BridgeAdmissions(f.store.db, f.store.lock, {'max_pending': 4, 'max_records': 1})
    count = 10 if case == 'capacity_recent' else 1
    if case == 'capacity_recent':
        f.bridge = protocol.BridgeAdmissions(f.store.db, f.store.lock, {'max_pending': 20, 'max_records': 20})
    accepted = []
    for number in range(count):
        identity = protocol.Identity(f.row(intents.ident(600 + number), 'Prior fictional question ' + str(number)))
        _walk(walk, 'seed_admit', identity, f.bridge.admit(identity, now=f.now))
        accepted.append(identity)
        if case not in ('capacity_pending', 'duplicate'):
            _answered(f, identity)
    question = identity.row['question'] if case == 'duplicate' else intents.WORDS
    fresh = protocol.Identity(f.row(intents.REQUEST, question))
    result = _walk(walk, case, fresh, f.bridge.admit(fresh, now=f.now))
    words = {
        'capacity_pending': 'Too many unresolved message deliveries are being tracked. Older messages may still run; no new message was sent.',
        'capacity_history': 'Message history is at its storage limit. No new message was sent.',
        'capacity_recent': 'Too many messages were submitted in the last minute. No new message was sent.',
        'duplicate': 'This same message is still unresolved for that agent and may still run. Motet will not send it twice; no new message was sent.',
    }
    expected = dict(kind='generic', status=409 if case == 'duplicate' else 429, message=words[case])
    if result['outcome'] != 'refused' or result['refusal'] != expected:
        raise AssertionError('The exact real capacity or duplicate counter must decide.')
    # Smoke must not itself hit the deliberately padded capacity. Prune payloads
    # through their real writer, retaining every permanent binding for the archive.
    for identity in accepted:
        _walk(walk, 'prune_capacity_seed', identity, f.bridge.prune(identity.id, identity.digest))
    return [identity.id for identity in accepted] + [fresh.id]


def _legacy_aged_out(f, walk):
    """An unbound host send is still kept when the bridge admits a later one past retention.

    The bridge's own retention then removes the unbound row and its identity
    companion, a writer of owner_record_identity no other way reaches.
    """
    legacy = intents.ident(720)
    sent = f.call(legacy)
    if sent.get('error') or not f.store.db.execute('SELECT 1 FROM requests WHERE id=?', (legacy,)).fetchone():
        raise AssertionError('The unbound host send must be kept.')
    f.now += protocol.RETENTION + 1
    identity = protocol.Identity(f.row(intents.ident(721), 'Motet: A later fictional question.'))
    result = _walk(walk, 'admit_after_unbound_retention', identity, f.bridge.admit(identity, now=f.now))
    if result['outcome'] != 'accepted' or f.store.db.execute('SELECT 1 FROM requests WHERE id=?', (legacy,)).fetchone():
        raise AssertionError('The bridge\'s retention must remove the aged unbound row.')
    _answered(f, identity)
    return [identity.id]


def _payload_facts(f, rid):
    with f.store.lock:
        state = guards.bind_uninstalled_payload_state(f.store.db)('data')
        raw, verdict = f.store.db.execute('SELECT data,' + state + ' FROM requests WHERE id=?', (rid,)).fetchone()
        return raw, verdict, peer_lifecycle.metadata(f.store.db, rid).get(rid)


def _historical(f, case, walk, rid=intents.REQUEST):
    """A retained row from today's host send path, imported as past-only evidence."""
    sent = f.call(rid)
    if sent.get('error') or f.store.db.execute('SELECT 1 FROM owner_admissions WHERE id=?', (rid,)).fetchone():
        raise AssertionError('The historical source must be an ordinary unbound host send.')
    raw, verdict, admission = _payload_facts(f, rid)
    plan = row_import.plan_owner_import(rid, raw, payload_state=verdict, admission=admission)
    record = plan['bridge']['historical_binding'].dump()
    if plan['bridge']['admission'] is not None or record['stored_text'] != raw:
        raise AssertionError('Only an unbound kept row becomes a historical binding.')
    with f.store.lock, f.store.db:
        if not f.store.db.execute('SELECT 1 FROM sqlite_master WHERE name=?', (row_import.HISTORICAL_TABLE,)).fetchone():
            f.store.db.execute(row_import.HISTORICAL_SQL)
        f.store.db.execute(HISTORICAL_INSERT, (rid, json.dumps(record)))
    _walk(walk, 'historical_import', SimpleNamespace(id=rid, digest=record['record_hash']),
          dict(outcome='historical'))
    ids = [rid]
    if case in ('historical_pruned', 'historical_then_admitted'):
        f.now += protocol.RETENTION + 1
        with f.store.lock:
            f.store._prune(f.store._rows(), f.now)
        if f.store.db.execute('SELECT 1 FROM requests WHERE id=?', (rid,)).fetchone():
            raise AssertionError('The host retention must remove the kept row.')
    if case == 'historical_then_admitted':
        # The import plan's ruled policy: after retention the ID may carry a new
        # ordinary send. Both the historical and the new binding are kept.
        identity = protocol.Identity(f.row(rid, 'A later fictional question.'))
        result = _walk(walk, 'admit_after_historical', identity, f.bridge.admit(identity, now=f.now))
        if result['outcome'] != 'accepted':
            raise AssertionError('A historical binding never blocks or grants a later admission.')
        _answered(f, identity)
    return ids


def _historical_split_pruned(f, walk):
    """The real split retention writer removes past-only text before export."""
    from host_protection import HostProtection
    from duplum.split_requests import SplitRequestStore
    from duplum.storage_views import StorageViews

    rid = intents.ident(870)
    _historical(f, 'historical_retained', walk, rid)
    with f.store.lock:
        row = next(value for value in f.store._rows() if value['request_id'] == rid)
        unchanged = {table: f.store.db.execute('SELECT * FROM ' + table).fetchall()
                     for table in ('owner_admissions', 'owner_refusals', 'owner_record_identity', 'owner_changes')}
    # The output records file is D for this operation. A second real, empty
    # MessagingStore supplies H and its canonical host protection operation.
    # No copied body or mock SQL result stands in for the product deletion.
    host = intents.messaging.MessagingStore(str(f.root / 'historical-split-host'), str(f.sessions))
    try:
        views = StorageViews.split(host.db, host.lock, f.store.db, f.store.lock)
        entry = SplitRequestStore(views, HostProtection(host, views))
        f.now += protocol.RETENTION + 1
        retained, expired = entry.prune([row], f.now)
        if retained or expired != frozenset((rid,)):
            raise AssertionError('Split historical retention must report exactly its removed body.')
        if (f.store.db.execute('SELECT 1 FROM requests WHERE id=?', (rid,)).fetchone()
                or f.store.db.execute('SELECT 1 FROM owner_historical_bindings WHERE id=?', (rid,)).fetchone()):
            raise AssertionError('Historical body and full-text binding must both be absent after the D commit.')
        for table, before in unchanged.items():
            if f.store.db.execute('SELECT * FROM ' + table).fetchall() != before:
                raise AssertionError('Past-only retention must mint no admission, identity, revision or change.')
        if host.db.in_transaction or f.store.db.in_transaction:
            raise AssertionError('The owned split retention boundary must leave both connections idle.')
    finally:
        host.close()
    # Give the prepared file a healthy retained binding to qualify through the
    # old reader. The deleted historical ID itself has nothing to fold back.
    return _owner(f, 'accepted_retained', walk, intents.ident(871))


def _mixed(f, walk, late_guard):
    """Many ways at once, each under its own ID, in one store."""
    ids = []
    steps = [(_owner, case, intents.ident(800 + number)) for number, case in enumerate((
        'accepted_retained', 'accepted_pruned', 'refused_generic', 'refused_not_submitted',
        'conflicting_hash', 'refuse_missing'))] + [(_historical, 'historical_retained', intents.ident(850))]
    for number, (writer, case, rid) in enumerate(steps):
        # A distinct question for each send keeps the real duplicate check out of the way.
        with patch.object(intents, 'WORDS', 'Motet: Check fictional item ' + str(number) + '.'):
            ids += writer(f, case, walk, rid)
    ids.append(_foreign(f, 'foreign_peer_requests', walk))
    ids.append(_foreign(f, 'foreign_refuse_missing', walk))
    if late_guard:
        # Attachments installed later in the store's life: one ID then has
        # only the release's own protection beside the expiry-covered ones.
        ids.append(_native(f, 'attachment', True, walk, intents.ident(860)))
    return ids


def build(root, case, *, guarded=False):
    """Build, close, and return paths: no live store crosses into the old child."""
    if case not in CASES + EXTRA_CASES:
        raise ValueError('Unknown downgrade fixture.')
    root = Path(root).resolve()
    cohort, nonce = 'fixture-' + uuid.uuid4().hex, uuid.uuid4().hex
    walk = []
    native_case = case in NATIVE_CASES or case == 'every_route'
    guarded = guarded or native_case
    with _fixture(root, guarded=guarded and not native_case and case != 'held_peer_uncertain') as f:
        _owner_pin(f)
        protocol.initialize(f.store.db)
        f.bridge = protocol.BridgeAdmissions(f.store.db, f.store.lock)
        if case.startswith('foreign_') or case == 'held_peer_uncertain':
            _foreign(f, case, walk)
            if case == 'held_peer_uncertain' and guarded:
                _install_native_guard(f)
        elif case == 'mixed_late_guard':
            _mixed(f, walk, True)
        elif case == 'every_route':
            _every_route(f, walk)
        elif case == 'legacy_aged_out':
            _legacy_aged_out(f, walk)
        elif native_case:
            _native(f, case, guarded, walk)
        elif case.startswith('capacity_') or case == 'duplicate':
            _capacity(f, case, walk)
        elif case == 'historical_split_pruned':
            _historical_split_pruned(f, walk)
        elif case.startswith('historical_'):
            _historical(f, case, walk)
        elif case == 'mixed':
            _mixed(f, walk, False)
        else:
            _owner(f, case, walk)
        with f.store.lock, f.store.db:
            if f.store.db.execute("SELECT 1 FROM owner_intents WHERE phase='pending'").fetchone():
                raise AssertionError('Qualification cannot discard pending host intent authority.')
            # These fixtures qualify permanent bindings, not a host-intent importer.
            # Every intent above has settled; remove its obsolete local text copies.
            f.store.db.execute('DELETE FROM owner_copies')
            f.store.db.execute('DELETE FROM owner_intents')
            admissions = [list(row) for row in f.store.db.execute('SELECT * FROM owner_admissions ORDER BY id')]
            refusals = [list(row) for row in f.store.db.execute('SELECT * FROM owner_refusals ORDER BY id,hash')]
            historical = ([list(row) for row in f.store.db.execute('SELECT * FROM owner_historical_bindings ORDER BY id')]
                          if f.store.db.execute('SELECT 1 FROM sqlite_master WHERE name=?',
                                                (row_import.HISTORICAL_TABLE,)).fetchone() else [])
            identities = [list(row) for row in f.store.db.execute('SELECT id,identity FROM owner_record_identity ORDER BY id')]
            retained = {}
            for ident, raw in f.store.db.execute('SELECT id,data FROM requests'):
                try:
                    retained[ident] = json.loads(raw)
                except ValueError:
                    retained[ident] = None  # an attachment marker, not a readable row
            payload_ids = sorted(retained)
        ids = sorted({row[0] for row in admissions + refusals + historical})
        # Repeat each ID with the words it was first written with: its kept row,
        # else its first walked send, else (an ID first written by another
        # operation) words of its own, so no other repeat can shadow it.
        repeat_rows, admitted = {}, {row[0] for row in admissions}
        for ident in ids:
            kept = retained.get(ident)
            first = next((step for step in walk if step['id'] == ident and step['question']), None)
            repeat_rows[ident] = (dict(agent=kept['agent'], question=kept['question'])
                                  if type(kept) is dict and kept.get('origin') != 'peer' and 'agent' in kept
                                  else dict(agent=first['agent'], question=first['question'])
                                  if first is not None and ident in admitted
                                  else dict(agent=intents.AGENT, question='Motet: Repeat fictional request ' + ident + '.'))
        descriptor = dict(case=case, guarded=guarded, fixture_root=str(root), fixture_nonce=nonce,
            state_dir=str(f.state), sessions_dir=str(f.sessions),
            database=str(f.state / 'officer-messages.sqlite3'), now=f.now, cohort=cohort,
            ids=ids, repeat_rows=repeat_rows,
            expected_data=dict(admissions=admissions, refusals=refusals, historical=historical, identities=identities),
            payload_ids=payload_ids, walk=walk)
    (root / '.downgrade-fixture.json').write_text(json.dumps(dict(version=1, nonce=nonce,
        cohort=cohort, root=str(root))), encoding='utf-8')
    return descriptor




def error_walk(root):
    """No-entry error paths remain outside the permanent archive union."""
    records = []
    for kind in ('unbound_payload', 'outstanding_execution'):
        with _fixture(root=Path(root) / kind) as f:
            _owner_pin(f)
            protocol.initialize(f.store.db)
            bridge = protocol.BridgeAdmissions(f.store.db, f.store.lock)
            if kind == 'unbound_payload':
                result = f.call()
                if result.get('error'):
                    raise AssertionError(result)
                rid = intents.REQUEST
            else:
                row = _peer(f)
                rid = row['request_id']
                with f.store.lock, f.store.db:
                    f.store.db.execute('DELETE FROM requests WHERE id=?', (rid,))
                    f.store.db.execute('DELETE FROM peer_requests WHERE transport_id=?', (rid,))
            identity = protocol.Identity(f.row(rid))
            for operation in ('admit', 'refuse_missing'):
                try:
                    if operation == 'admit':
                        bridge.admit(identity, now=f.now)
                    else:
                        bridge.refuse_missing((rid, identity.digest),
                            protocol.Refusal('generic', 409, 'A fictional business refusal.'), now=f.now)
                except protocol.AdmissionUnavailable as error:
                    records.append(dict(kind=kind, way=operation, id=rid, error=str(error)))
                else:
                    raise AssertionError('Unresolved execution or payload cannot prove a refusal.')
                if f.store.db.execute('SELECT 1 FROM owner_admissions UNION ALL SELECT 1 FROM owner_refusals').fetchone():
                    raise AssertionError('A failed authority read cannot add an archived binding.')
    return records
