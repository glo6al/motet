"""Dormant two-file intents compared with the unchanged owner session."""
from contextlib import ExitStack, closing, contextmanager
import copy
import json
import os
from pathlib import Path
import sqlite3
import subprocess
import sys
import tempfile
import threading
from types import SimpleNamespace
import unittest
from unittest.mock import patch
import uuid

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / 'src'))
import officer_actions
import officer_conversation
import officer_messaging as messaging
import officer_owner_admission as host_module
import server
import attachments_owner_guards as guards
from attachments_owner_marker import sqlite_marker_available
from attachments_owner_transport import OwnerAttachmentLedger, OrdinaryChanges
from duplum.owner_protocol import BridgeAdmissions, Identity, ProtocolError, Refusal
from duplum.owner_protocol import initialize as initialize_bridge

BaseSession = officer_actions.Session
NOW = 100000.0
AGENT = 'x:' + str(uuid.UUID(int=90))
SOURCE, REQUEST = str(uuid.UUID(int=1)), str(uuid.UUID(int=2))
WORDS = 'Motet: Check the fictional parser.'
REASON = 'The fictional admission was refused.'


def ident(number):
    return str(uuid.UUID(int=number))


def native_supported():
    with closing(sqlite3.connect(':memory:')) as db:
        return sqlite_marker_available(db)


class RankedLock:
    """Reject a new inverted acquisition while allowing recursive ownership."""
    thread_state = threading.local()

    def __init__(self, rank):
        self.rank, self.raw = rank, threading.RLock()

    def __enter__(self):
        held = getattr(self.thread_state, 'held', [])
        if not self.raw._is_owned() and any(lock.rank > self.rank for lock in held):
            raise AssertionError('Owner locks must be acquired host before bridge.')
        self.raw.acquire()
        self.thread_state.held = [*held, self]
        return self

    def __exit__(self, *args):
        if not self.thread_state.held or self.thread_state.held[-1] is not self:
            raise AssertionError('Owner locks must unwind in acquisition order.')
        self.thread_state.held = self.thread_state.held[:-1]
        self.raw.release()

    def _is_owned(self):
        return self.raw._is_owned()


class CommitConnection(sqlite3.Connection):
    exit_before_commit = False
    exit_after_commit = False

    def commit(self):
        if self.exit_before_commit:
            os._exit(72)
        super().commit()
        if self.exit_after_commit:
            os._exit(72)


class IntentFixture:
    def __init__(self, root, *, guarded=False):
        self.root = Path(root)
        self.root.mkdir(parents=True, exist_ok=True)
        self.sessions = self.root / 'sessions'
        self.sessions.mkdir(exist_ok=True)
        self.state = self.root / 'state'
        self.store = messaging.MessagingStore(str(self.state), str(self.sessions))
        self.native = None
        if guarded:
            OwnerAttachmentLedger(self.store.db, self.store.lock)
            self.store.db.execute('BEGIN IMMEDIATE')
            try:
                guards.install_for_test(self.store.db)
                self.store.db.commit()
            except BaseException:
                self.store.db.rollback()
                raise
            self.store.close()
            self.store = messaging.MessagingStore(str(self.state), str(self.sessions))
        if not guarded:
            self.store.lock = RankedLock(1)
        self.store.available, self.store.reason = True, ''
        self.store.owner_capabilities = lambda *a, **k: {'actions': {'queue': {'available': True}}}
        self.store._queue_row = self.queue_row
        if guarded:
            self.native = OwnerAttachmentLedger(self.store.db, self.store.lock,
                guard=self.store._attachment_guard, maintenance_only=True)
            self.store._native_owner_runtime = SimpleNamespace(ledger=self.native, stop=lambda: None)
        host_module.initialize(self.store)
        self.bridge_db = sqlite3.connect(str(self.root / 'bridge.sqlite3'), check_same_thread=False,
                                        factory=CommitConnection)
        initialize_bridge(self.bridge_db)
        self.bridge = BridgeAdmissions(self.bridge_db, RankedLock(2))
        self.fence = dict(identity='fictional-start', erasure=0)
        self.now = NOW

    def close(self):
        self.bridge_db.close()
        self.store.close()

    @contextmanager
    def runtime(self):
        with ExitStack() as stack:
            stack.enter_context(patch.multiple(server, MESSAGING=self.store, HISTORY=None,
                AGENTS={AGENT: dict(runtime='Codex', name='Orchard')}))
            stack.enter_context(patch.object(server, 'officer_context_fence',
                                            side_effect=lambda: copy.deepcopy(self.fence)))
            stack.enter_context(patch.object(server, 'officer_message_target',
                                            side_effect=lambda *a, **k: (AGENT, None, None)))
            stack.enter_context(patch('time.time', side_effect=lambda: self.now))
            yield

    def row(self, request_id=REQUEST, question=WORDS, *, state='sending', created=None):
        return dict(request_id=request_id, agent=AGENT, question=question, name='Orchard',
            state=state, created=self.now if created is None else created, launched=False,
            runtime='codex', transport='fictional-queue', envelope='Fictional envelope: ' + question,
            author='motet', reply='', error='')

    def queue_row(self, agent, agents, request_id, question, name, now, *args, **kwargs):
        return self.row(request_id, question, created=now)

    def session(self, request_id=REQUEST, *, retry=False):
        text = 'try again' if retry else 'Tell Orchard: check the fictional parser.'
        scope = {'scope': 'room'}
        captured = officer_conversation.read_snapshot(None, scope, request_id)
        return BaseSession(server, request_id, text, scope, captured, authorized=True)

    def call(self, request_id=REQUEST, *, retry=False, failure=None):
        session = self.session(request_id, retry=retry)
        args = {} if retry else dict(agent='Orchard', question=WORDS)
        if failure is None:
            return session.call('retry_unsent' if retry else 'relay_question', args)
        with patch.object(self.store, '_write_request', side_effect=failure):
            return session.call('retry_unsent' if retry else 'relay_question', args)

    def seed_unsent(self):
        self.now = NOW - 2
        result = self.call(SOURCE, failure=messaging.MessageNotSubmitted(409, 'Fictional original refusal.'))
        if result.get('delivery') != 'not_submitted':
            raise AssertionError(result)
        self.now = NOW
        return self.source_raw()

    def source_raw(self):
        with self.store.lock:
            row = self.store.db.execute('SELECT decision FROM asks WHERE id=?', (SOURCE,)).fetchone()
            return None if row is None else row[0]

    def asks(self):
        with self.store.lock:
            return self.store.db.execute('SELECT id,user_text,created,decision FROM asks ORDER BY id').fetchall()

    def prepare(self, request_id=REQUEST, *, retry=False):
        session = self.session(request_id, retry=retry)
        self.store.claim_ask(request_id, session.user_text)
        decision = session._decision('retry_unsent' if retry else 'relay_question',
                                    {} if retry else dict(agent='Orchard', question=WORDS))
        self.store.decide_ask(request_id, decision)
        session.decision = decision
        host = host_module.HostAdmissions(server, session.scope, session.conversation)
        identity = Identity(self.row(request_id, decision['question']))
        host.begin(identity, decision, now=self.now)
        return host, identity, decision


@contextmanager
def fixture(*, guarded=False, root=None):
    with ExitStack() as stack:
        if root is None:
            root = stack.enter_context(tempfile.TemporaryDirectory())
        f = IntentFixture(root, guarded=guarded)
        stack.callback(f.close)
        stack.enter_context(f.runtime())
        yield f


class OwnerIntentTests(unittest.TestCase):
    def test_fresh_profiles_match_real_session_and_stored_asks(self):
        for kind, error in (('generic', messaging.MessagingError), ('not_submitted', messaging.MessageNotSubmitted)):
            with self.subTest(kind=kind):
                with fixture() as old:
                    result = old.call(failure=error(409, REASON))
                    expected = old.asks()
                    self.assertEqual(old.store.db.execute('SELECT id,data FROM requests').fetchall(), [])
                with fixture() as new:
                    host, identity, _ = new.prepare()
                    new.bridge.admit(identity, now=NOW, refusal=Refusal(kind, 409, REASON))
                    self.assertEqual(host.settle(identity.id, new.bridge, now=NOW), result)
                    self.assertEqual(new.asks(), expected)
                    self.assertEqual(new.store.db.execute('SELECT id,data FROM requests').fetchall(), [])
                    self.assertIsNone(host.mirror.copy(identity.id))

    def test_retry_profiles_match_real_source_cas_rollback_and_refresh(self):
        for kind, error in (('generic', messaging.MessagingError), ('not_submitted', messaging.MessageNotSubmitted)):
            with self.subTest(kind=kind):
                with fixture() as old:
                    before = old.seed_unsent()
                    with patch.object(server, 'officer_retry_admission', wraps=server.officer_retry_admission) as gate:
                        result = old.call(retry=True, failure=error(429, REASON))
                    self.assertEqual(gate.call_count, 1)
                    expected = old.asks()
                    self.assertEqual(old.store.db.execute('SELECT id,data FROM requests').fetchall(), [])
                    if kind == 'generic':
                        self.assertEqual(old.source_raw(), before)
                    else:
                        self.assertEqual(json.loads(old.source_raw())['unsent']['reason'], REASON)
                with fixture() as new:
                    new.seed_unsent()
                    host, identity, _ = new.prepare(retry=True)
                    self.assertEqual(json.loads(new.source_raw())['unsent']['state'], 'retrying')
                    self.assertIsNone(server.officer_last_unsent(exclude=identity.id))
                    new.bridge.admit(identity, now=NOW, refusal=Refusal(kind, 429, REASON))
                    self.assertEqual(host.settle(identity.id, new.bridge, now=NOW), result)
                    self.assertEqual(new.asks(), expected)
                    self.assertEqual(new.store.db.execute('SELECT id,data FROM requests').fetchall(), [])
                    once = new.asks()
                    host.settle(identity.id, new.bridge, now=NOW + 1)
                    self.assertEqual(new.asks(), once)

    def test_same_status_and_words_do_not_erase_profile_type(self):
        results = []
        for kind in ('generic', 'not_submitted'):
            with fixture() as f:
                host, identity, _ = f.prepare()
                f.bridge.admit(identity, now=NOW, refusal=Refusal(kind, 409, REASON))
                results.append(host.settle(identity.id, f.bridge, now=NOW))
        self.assertEqual(results[0], {'error': REASON})
        self.assertEqual(results[1]['delivery'], 'not_submitted')

    def test_empty_or_failed_lookup_never_compensates(self):
        for failed in (False, True):
            with self.subTest(failed=failed), fixture() as f:
                f.seed_unsent()
                host, identity, _ = f.prepare(retry=True)
                reserved = f.source_raw()
                if failed:
                    error = sqlite3.OperationalError('Fictional failed receipt read.')
                    with patch.object(f.bridge, 'lookup', side_effect=error):
                        with self.assertRaises(sqlite3.OperationalError) as caught:
                            host.settle(identity.id, f.bridge, now=NOW)
                        self.assertIs(caught.exception, error)
                        self.assertEqual(host.recover(f.bridge, now=NOW), [{'error': host_module.UNCERTAIN}])
                else:
                    self.assertEqual(host.settle(identity.id, f.bridge, now=NOW), {'error': host_module.UNCERTAIN})
                self.assertEqual(f.source_raw(), reserved)
                self.assertEqual(host.mirror.copy(identity.id)['state'], 'unknown')
                self.assertEqual(host._intent(identity.id)['phase'], 'pending')
                self.assertIsNone(server.officer_last_unsent(exclude=identity.id))
                self.assertFalse(f.store.db.in_transaction)

    def test_answered_revision_survives_failed_recovery_and_bridge_pruning(self):
        with fixture() as f:
            f.seed_unsent()
            host, identity, _ = f.prepare(retry=True)
            reserved = f.source_raw()
            f.bridge.admit(identity, now=NOW)
            row = identity.row
            row.update(launched=True, state='awaiting_reply')
            f.bridge.save(identity.id, identity.digest, row)
            row.update(state='answered', reply='The fictional parser is fine.')
            f.bridge.save(identity.id, identity.digest, row)
            host.mirror.refresh(f.bridge, NOW + 1)
            answered = host.mirror.copy(identity.id)
            revision = host.mirror.raw(identity.id)['rev']
            self.assertEqual((answered['state'], answered['reply']),
                             ('answered', 'The fictional parser is fine.'))
            self.assertGreater(revision, 0)
            with patch.object(f.bridge, 'lookup', side_effect=sqlite3.OperationalError('Fictional locked receipt.')):
                self.assertEqual(host.recover(f.bridge, now=NOW + 2), [{'error': host_module.UNCERTAIN}])
            self.assertEqual(host.mirror.copy(identity.id), answered)
            self.assertEqual(host.mirror.raw(identity.id)['rev'], revision)
            self.assertEqual(f.source_raw(), reserved)
            self.assertEqual(host._intent(identity.id)['phase'], 'pending')
            host.mirror.refresh(f.bridge, NOW + 3)
            self.assertEqual(host.mirror.copy(identity.id), answered)
            f.bridge.prune(identity.id, identity.digest)
            self.assertEqual([out['outcome'] for out in host.recover(f.bridge, now=NOW + 4)],
                             ['admitted_but_pruned'])
            self.assertEqual(host.mirror.copy(identity.id), answered)
            self.assertGreater(host.mirror.raw(identity.id)['rev'], revision)
            self.assertEqual(host._intent(identity.id)['phase'], 'admitted_but_pruned')
            self.assertEqual(json.loads(f.source_raw())['unsent']['state'], 'retried')
            self.assertEqual(f.bridge_db.execute('SELECT count(*) FROM requests').fetchone()[0], 0)
            host.mirror.refresh(f.bridge, NOW + 5)
            self.assertEqual(host.mirror.copy(identity.id), answered)
            self.assertEqual(host.recover(f.bridge, now=NOW + 6), [])

    def test_recovery_reports_poisoned_intent_and_continues_with_healthy_intent(self):
        for side in ('bridge', 'host'):
            with self.subTest(side=side), fixture() as f:
                f.seed_unsent()
                host, poisoned, _ = f.prepare(retry=True)
                reserved = f.source_raw()
                healthy = Identity(f.row(ident(3), 'A different fictional question.'))
                host.begin(healthy, {}, now=NOW)
                for identity in (poisoned, healthy):
                    f.bridge.admit(identity, now=NOW)
                answered = healthy.row
                answered.update(state='answered', launched=True, reply='The healthy fictional answer.')
                f.bridge.save(healthy.id, healthy.digest, answered)
                corrupt = poisoned.row
                corrupt['delivery_warning'] = None
                # Model already persisted damage, never a new validated save.
                if side == 'bridge':
                    with f.bridge.lock, f.bridge_db:
                        f.bridge_db.execute('UPDATE requests SET data=? WHERE id=?',
                                            (json.dumps(corrupt), poisoned.id))
                else:
                    with f.store.lock, f.store.db:
                        f.store.db.execute('UPDATE owner_copies SET data=? WHERE id=?',
                                           (json.dumps(corrupt), poisoned.id))
                recovered = host.recover(f.bridge, now=NOW + 1)
                self.assertEqual(len(recovered), 2)
                self.assertNotIn('error', recovered[0])
                self.assertEqual(recovered[0]['outcome'], 'accepted')
                self.assertNotIn('delivery', recovered[0])
                self.assertEqual(recovered[1]['outcome'], 'accepted')
                self.assertEqual(host._intent(poisoned.id)['phase'], 'accepted')
                self.assertEqual(host._intent(healthy.id)['phase'], 'accepted')
                self.assertNotEqual(f.source_raw(), reserved)
                self.assertEqual(json.loads(f.source_raw())['unsent']['state'], 'retried')
                self.assertEqual(json.loads(f.source_raw())['unsent']['retried_by'], poisoned.id)
                self.assertIsNone(server.officer_last_unsent(exclude=poisoned.id))
                self.assertEqual(host.mirror.copy(healthy.id)['reply'], 'The healthy fictional answer.')
                self.assertEqual(host.mirror.copy(healthy.id)['state'], 'answered')
                self.assertEqual(f.bridge_db.execute('SELECT count(*) FROM requests').fetchone()[0], 2)
                self.assertFalse(f.store.db.in_transaction)
                repeated = host.recover(f.bridge, now=NOW + 2)
                self.assertEqual(repeated, [])
                self.assertEqual(json.loads(f.source_raw())['unsent']['state'], 'retried')
                self.assertEqual(json.loads(f.source_raw())['unsent']['retried_by'], poisoned.id)
                self.assertEqual([(item['request_id'], item['reason']) for item in host.mirror.reports(NOW + 2)],
                                 [(poisoned.id, 'invalid_record')])

    def test_retention_policy_matches_real_submit_for_expired_and_boundary_rows(self):
        cases = (
            ('old_pending', 8, 'unknown', 2 * messaging.RETENTION, False, None),
            ('old_history', messaging.MAX_RECORDS, 'answered', messaging.RETENTION + 1, False, None),
            ('old_duplicate', 1, 'unknown', messaging.RETENTION + 1, True, None),
            ('boundary_pending', 8, 'unknown', messaging.RETENTION, False, 429),
            ('boundary_history', messaging.MAX_RECORDS, 'answered', messaging.RETENTION, False, 429),
            ('boundary_duplicate', 1, 'unknown', messaging.RETENTION, True, 409),
        )
        for label, count, state, age, duplicate, status in cases:
            with self.subTest(case=label):
                with fixture() as old:
                    rows = [old.row(ident(1000 + number), WORDS if duplicate else
                                    'A prior fictional question ' + str(number),
                                    state=state, created=NOW - age)
                            for number in range(count)]
                    for row in rows:
                        row['launched'] = True
                    # Keep each seed group in one commit; submit owns real pruning.
                    with old.store.lock, old.store.db:
                        for row in rows:
                            old.store._save(row, commit=False)
                    expected = old.call()
                    expected_payload_ids = {row[0] for row in old.store.db.execute('SELECT id FROM requests')}
                    if status is None:
                        self.assertNotIn('error', expected)
                        self.assertEqual([row['request_id'] for row in expected['messages']], [REQUEST])
                    else:
                        self.assertIn('error', expected)
                        self.assertNotIn('delivery', expected)
                with fixture() as new:
                    # Persist the same admitted payloads and immutable bindings as
                    # one historical group, without one transaction per record.
                    with new.bridge.lock, new.bridge_db:
                        for row in rows:
                            saved = Identity(row)
                            new.bridge_db.execute('INSERT INTO requests VALUES (?,?)',
                                                  (saved.id, json.dumps(row)))
                            new.bridge_db.execute('INSERT INTO owner_admissions VALUES (?,?,?,?,1)',
                                                  (saved.id, saved.digest, 'accepted', saved.created))
                            new.bridge_db.execute('INSERT INTO owner_record_identity VALUES (?,?)',
                                                  (saved.id, json.dumps(saved.dump())))
                            new.bridge_db.execute("INSERT INTO owner_changes(id,hash,rev,kind) VALUES (?,?,1,'update')",
                                                  (saved.id, saved.digest))
                    result = new.bridge.admit(Identity(new.row()), now=NOW)
                    self.assertEqual(result['outcome'], 'accepted' if status is None else 'refused')
                    if status is not None:
                        self.assertEqual(result['refusal'], dict(kind='generic', status=status,
                                                                message=expected['error']))
                    actual_ids = {row[0] for row in new.bridge_db.execute('SELECT id FROM requests')}
                    self.assertEqual(actual_ids, expected_payload_ids)
                    retained = {row['request_id'] for row in rows if age <= messaging.RETENTION}
                    self.assertEqual(actual_ids, retained | ({REQUEST} if status is None else set()))

    def test_transport_exception_class_never_authorizes_not_sent(self):
        with fixture() as f:
            f.seed_unsent()
            host, identity, _ = f.prepare(retry=True)
            reserved = f.source_raw()
            result = host.transport_failed(identity.id, messaging.MessageNotSubmitted(409, REASON))
            self.assertEqual(result, {'error': host_module.UNCERTAIN})
            self.assertNotIn('delivery', result)
            self.assertEqual(f.source_raw(), reserved)

    def test_accepted_and_pruned_consume_retry_only_once(self):
        for pruned in (False, True, 'after_lookup'):
            with self.subTest(pruned=pruned), fixture() as f:
                f.seed_unsent()
                host, identity, _ = f.prepare(retry=True)
                f.bridge.admit(identity, now=NOW)
                if pruned is True:
                    f.bridge.prune(identity.id, identity.digest)
                with ExitStack() as changes:
                    if pruned == 'after_lookup':
                        original = f.bridge.record
                        def prune_before_record(*args):
                            f.bridge.prune(identity.id, identity.digest)
                            return original(*args)
                        changes.enter_context(patch.object(f.bridge, 'record', side_effect=prune_before_record))
                    out = host.settle(identity.id, f.bridge, now=NOW)
                self.assertEqual(out['outcome'], 'admitted_but_pruned' if pruned else 'accepted')
                source = json.loads(f.source_raw())['unsent']
                self.assertEqual((source['state'], source['retried_by']), ('retried', identity.id))
                self.assertNotIn('retrying_by', source)
                once = f.source_raw()
                host.settle(identity.id, f.bridge, now=NOW + 1)
                f.bridge.admit(identity, now=NOW + 120)
                self.assertEqual(f.source_raw(), once)
                self.assertEqual(f.bridge_db.execute('SELECT count(*) FROM requests').fetchone()[0], 0 if pruned else 1)
                self.assertEqual(host.recover(f.bridge, now=NOW + 2), [])
                self.assertEqual(host._intent(identity.id)['phase'], 'admitted_but_pruned' if pruned else 'accepted')
                retained = host.mirror.copy(identity.id)
                self.assertIsNotNone(retained)
                self.assertEqual(retained['question'], WORDS)
                self.assertEqual(retained['state'], 'unknown' if pruned else 'sending')
                if pruned:
                    host.mirror.prune(identity.created + 86401)
                    self.assertIsNone(host.mirror.copy(identity.id))

    def test_accepted_lookup_without_authoritative_record_cannot_settle(self):
        with fixture() as f:
            f.seed_unsent()
            host, identity, _ = f.prepare(retry=True)
            reserved = f.source_raw()
            f.bridge.admit(identity, now=NOW)
            with patch.object(f.bridge, 'record', return_value=None):
                with self.assertRaises(ProtocolError):
                    host.settle(identity.id, f.bridge, now=NOW)
            self.assertEqual(f.source_raw(), reserved)
            self.assertEqual(host._intent(identity.id)['phase'], 'pending')
            self.assertEqual(f.bridge_db.execute('SELECT count(*) FROM requests').fetchone()[0], 1)

    def test_changed_source_or_context_is_not_overwritten(self):
        for changed in ('source', 'identity', 'erasure', 'history'):
            with self.subTest(changed=changed), fixture() as f, ExitStack() as changes:
                f.seed_unsent()
                host, identity, _ = f.prepare(retry=True)
                if changed == 'source':
                    saved = json.loads(f.source_raw())
                    saved['unsent'].update(state='retried', retried_by=ident(77))
                    with f.store.lock, f.store.db:
                        f.store.db.execute('UPDATE asks SET decision=? WHERE id=?', (json.dumps(saved, sort_keys=True), SOURCE))
                elif changed == 'history':
                    changes.enter_context(patch.object(server, 'HISTORY', object()))
                else:
                    f.fence[changed] = 'fictional-restart' if changed == 'identity' else 1
                expected = f.source_raw()
                f.bridge.admit(identity, now=NOW, refusal=Refusal('not_submitted', 409, REASON))
                host.settle(identity.id, f.bridge, now=NOW)
                self.assertEqual(f.source_raw(), expected)

    def test_newer_original_send_or_expiry_prevents_restoration(self):
        for changed in ('newer', 'expired'):
            with self.subTest(changed=changed), fixture() as f:
                f.seed_unsent()
                host, identity, _ = f.prepare(retry=True)
                reserved = f.source_raw()
                if changed == 'newer':
                    f.now += 1
                    f.call(ident(3), failure=messaging.MessagingError(429, 'Fictional newer generic refusal.'))
                else:
                    f.now += 1801
                f.bridge.admit(identity, now=f.now, refusal=Refusal('generic', 429, REASON))
                host.settle(identity.id, f.bridge, now=f.now)
                self.assertEqual(f.source_raw(), reserved)
                self.assertIsNone(server.officer_last_unsent(exclude=identity.id))

    def test_begin_rechecks_context_before_any_local_intent(self):
        with fixture() as f:
            captured = officer_conversation.read_snapshot(None, {'scope': 'room'})
            host = host_module.HostAdmissions(server, {'scope': 'room'}, captured)
            f.fence['erasure'] = 1
            with self.assertRaises(messaging.MessageNotSubmitted):
                host.begin(Identity(f.row()), {}, now=NOW)
            self.assertEqual(f.store.db.execute('SELECT count(*) FROM owner_intents').fetchone()[0], 0)
            self.assertEqual(f.store.db.execute('SELECT count(*) FROM owner_copies').fetchone()[0], 0)

    def check_pending_capacities(self, guarded):
        for boundary in ('pending', 'history', 'rate', 'duplicate'):
            with self.subTest(guarded=guarded, boundary=boundary), fixture(guarded=guarded) as f:
                host, identity, decision = f.prepare()
                self.assertEqual(host.mirror.copy(identity.id)['state'], 'admitting')
                question = WORDS if boundary == 'duplicate' else 'A distinct fictional instruction.'
                limit = patch.object(messaging, 'MAX_PENDING', 1) if boundary == 'pending' else (
                    patch.object(messaging, 'MAX_RECORDS', 1) if boundary == 'history' else patch.object(messaging, 'MAX_PENDING', 8))
                if boundary == 'rate':
                    for number in range(3, 12):
                        row = f.row(ident(number), 'Fictional completed ' + str(number), state='answered')
                        with host._writer() as proof:
                            host.mirror.stage(Identity(row), row, state='answered', proof=proof)
                with limit, patch.object(f.store, '_check_owner_slots', wraps=f.store._check_owner_slots) as checked:
                    with self.assertRaises(messaging.MessagingError) as caught:
                        host.begin(Identity(f.row(ident(20), question)), decision, now=NOW)
                self.assertEqual(caught.exception.status, 409 if boundary == 'duplicate' else 429)
                self.assertEqual(checked.call_count, 0 if boundary == 'duplicate' else 1)
                self.assertEqual(f.store.db.execute('SELECT count(*) FROM owner_intents').fetchone()[0], 1)

    def test_plain_admitting_counts_in_pending_history_rate_and_duplicate(self):
        self.check_pending_capacities(False)

    def check_storage_error_profiles(self, guarded):
        for error_type in (guards.OwnerCapacityUnavailable, guards.OwnerGuardError):
            with self.subTest(guarded=guarded, error=error_type.__name__), fixture(guarded=guarded) as f:
                error = error_type('Fictional storage refusal.')
                @contextmanager
                def refused(reservation, now):
                    raise error
                    yield
                host = host_module.HostAdmissions(server, {'scope': 'room'},
                    officer_conversation.read_snapshot(None, {'scope': 'room'}))
                with patch.object(messaging._Reservation, 'owner_slots', refused):
                    with self.assertRaises(Exception) as base:
                        f.store.submit(AGENT, WORDS, REQUEST, {AGENT: dict(runtime='Codex', name='Orchard')})
                    with self.assertRaises(Exception) as new:
                        host.prepare(lambda: f.row(), {}, now=NOW, _hint=f.row())
                self.assertIs(type(new.exception), type(base.exception))
                self.assertEqual(str(new.exception), str(base.exception))
                self.assertEqual(getattr(new.exception, 'status', None), getattr(base.exception, 'status', None))
                if not guarded:
                    self.assertIs(base.exception, error)
                    self.assertIs(new.exception, error)
                elif error_type is guards.OwnerCapacityUnavailable:
                    self.assertIsInstance(new.exception, messaging.MessageNotSubmitted)
                    self.assertEqual(str(new.exception), 'Motet could not check the message queue for Orchard, so nothing was sent.')
                else:
                    self.assertIs(type(new.exception), messaging.MessagingError)
                    self.assertEqual(str(new.exception), 'Owner attachment capacity is unavailable.')

    def test_plain_storage_errors_keep_base_identity_and_profile(self):
        self.check_storage_error_profiles(False)

    def test_existing_control_expiry_and_attachment_ids_precede_admission(self):
        for kind in ('control', 'expired', 'attachment'):
            with self.subTest(kind=kind), fixture() as f:
                if kind == 'attachment':
                    f.store.reservation.reserve(REQUEST)
                else:
                    with f.store.lock, f.store.db:
                        if kind == 'control':
                            f.store.db.execute('INSERT INTO controls VALUES (?,?)', (REQUEST, '{}'))
                        else:
                            f.store.db.execute('INSERT INTO expired_controls VALUES (?)', (REQUEST,))
                host = host_module.HostAdmissions(server, {'scope': 'room'},
                    officer_conversation.read_snapshot(None, {'scope': 'room'}))
                with patch.object(f.store, '_check_owner_slots', side_effect=AssertionError('ID must decide first')):
                    with self.assertRaises(messaging.MessagingError) as caught:
                        host.begin(Identity(f.row()), {}, now=NOW)
                self.assertEqual(caught.exception.status, 409)
                if kind == 'control':
                    self.assertEqual(str(caught.exception), 'That request identifier already belongs to a live control.')
                self.assertEqual(f.store.db.execute('SELECT count(*) FROM owner_intents').fetchone()[0], 0)
                self.assertEqual(f.bridge_db.execute('SELECT count(*) FROM requests').fetchone()[0], 0)

    def test_expired_copy_keeps_pending_capacity_and_unknown_does_not_resurrect_it(self):
        with fixture() as f:
            host, identity, _ = f.prepare()
            f.now += 86401
            with patch.object(messaging, 'MAX_PENDING', 1):
                with self.assertRaises(messaging.MessagingError) as caught:
                    host.begin(Identity(f.row(ident(3), 'A different fictional message.')), {}, now=f.now)
            self.assertEqual(caught.exception.status, 429)
            self.assertEqual(host._intent(identity.id)['phase'], 'pending')
            self.assertIsNone(host.mirror.copy(identity.id))
            self.assertEqual(host.transport_failed(identity.id), {'error': host_module.UNCERTAIN})
            self.assertIsNone(host.mirror.copy(identity.id))

    def test_no_host_sql_inside_bridge_calls_and_lock_order_is_host_first(self):
        with fixture() as f:
            host, identity, _ = f.prepare()
            f.bridge.admit(identity, now=NOW)
            forbidden, calls = [], []
            original_lookup, original_record = f.bridge.lookup, f.bridge.record
            def checked(method):
                def invoke(*args, **kwargs):
                    self.assertTrue(f.store.lock._is_owned())
                    self.assertTrue(f.bridge.lock._is_owned())
                    self.assertFalse(f.store.db.in_transaction)
                    calls.append(method.__name__)
                    def deny(*event):
                        forbidden.append(event)
                        return sqlite3.SQLITE_DENY
                    f.store.db.set_authorizer(deny)
                    try:
                        return method(*args, **kwargs)
                    finally:
                        f.store.db.set_authorizer(lambda *event: sqlite3.SQLITE_OK)
                return invoke
            with patch.object(f.bridge, 'lookup', side_effect=checked(original_lookup)), \
                    patch.object(f.bridge, 'record', side_effect=checked(original_record)):
                host.settle(identity.id, f.bridge, now=NOW)
            self.assertEqual(calls, ['lookup', 'record'])
            self.assertEqual(forbidden, [])

    def test_caller_transactions_are_not_adopted(self):
        with fixture() as f:
            host, identity, _ = f.prepare()
            for db in (f.store.db, f.bridge_db):
                with self.subTest(side='host' if db is f.store.db else 'bridge'):
                    db.execute('BEGIN IMMEDIATE')
                    try:
                        with patch.object(f.bridge, 'lookup', wraps=f.bridge.lookup) as lookup, \
                                patch.object(f.bridge, 'record', wraps=f.bridge.record) as record:
                            with self.assertRaises(ProtocolError):
                                host.settle(identity.id, f.bridge, now=NOW)
                        if db is f.store.db:
                            lookup.assert_not_called()
                            record.assert_not_called()
                        self.assertTrue(db.in_transaction)
                    finally:
                        db.rollback()

    def test_prepared_identity_replay_and_existing_owner_record_are_bound(self):
        with fixture() as f:
            host = host_module.HostAdmissions(server, {'scope': 'room'},
                officer_conversation.read_snapshot(None, {'scope': 'room'}))
            with self.assertRaises(ProtocolError):
                host.begin(f.row(), {}, now=NOW)
            self.assertEqual(f.store.db.execute('SELECT count(*) FROM owner_intents').fetchone()[0], 0)
            identity = Identity(f.row())
            host.begin(identity, {}, now=NOW)
            before = f.store.db.execute('SELECT * FROM owner_intents').fetchall()
            replay = host.begin(identity, {'different': 'ignored'}, now=NOW + 1)
            self.assertEqual(replay.dump(), identity.dump())
            self.assertEqual(f.store.db.execute('SELECT * FROM owner_intents').fetchall(), before)
            with self.assertRaises(ProtocolError):
                host.begin(Identity(f.row(question='A changed fictional payload.')), {}, now=NOW)
            self.assertEqual(f.store.db.execute('SELECT * FROM owner_intents').fetchall(), before)
        with fixture() as f:
            old = f.row(state='answered')
            with f.store.lock, f.store.db:
                f.store.db.execute('INSERT INTO requests VALUES (?,?)', (REQUEST, json.dumps(old)))
            host = host_module.HostAdmissions(server, {'scope': 'room'},
                officer_conversation.read_snapshot(None, {'scope': 'room'}))
            with self.assertRaises(ProtocolError):
                host.begin(Identity(f.row(question='A distinct fictional payload.')), {}, now=NOW)
            self.assertEqual(f.store.db.execute('SELECT count(*) FROM owner_intents').fetchone()[0], 0)
            self.assertEqual(json.loads(f.store.db.execute('SELECT data FROM requests WHERE id=?',
                (REQUEST,)).fetchone()[0]), old)

    def test_hard_exit_at_real_commit_boundaries_recovers_once(self):
        for stage in ('after_host', 'before_bridge', 'after_bridge'):
            with self.subTest(stage=stage), tempfile.TemporaryDirectory() as root:
                child = subprocess.run([sys.executable, str(Path(__file__).resolve()),
                    '--intent-crash', root, stage], capture_output=True, text=True, timeout=30)
                self.assertEqual(child.returncode, 72, child.stdout + child.stderr)
                with fixture(root=root) as f:
                    identity = Identity(f.row())
                    self.assertEqual(json.loads(f.source_raw())['unsent']['state'], 'retrying')
                    self.assertEqual(f.bridge.lookup(identity.id, identity.digest) is not None, stage == 'after_bridge')
                    host = host_module.HostAdmissions(server, {'scope': 'room'},
                        officer_conversation.read_snapshot(None, {'scope': 'room'}))
                    self.assertEqual([r['outcome'] for r in host.recover(f.bridge, now=NOW + 1)], ['accepted'])
                    self.assertEqual(host.recover(f.bridge, now=NOW + 2), [])
                    self.assertEqual(f.bridge_db.execute('SELECT count(*) FROM requests').fetchone()[0], 1)
                    self.assertEqual(json.loads(f.source_raw())['unsent']['state'], 'retried')

    def test_two_fresh_preparations_hold_store_lock_during_duplicate_check(self):
        with fixture() as f:
            captured = officer_conversation.read_snapshot(None, {'scope': 'room'})
            host = host_module.HostAdmissions(server, {'scope': 'room'}, captured)
            start = threading.Barrier(3)
            observed, results, errors = [], [], []
            recording = threading.Lock()
            original_copies, original_rows = host._copies, f.store._rows

            def checked_rows():
                self.assertTrue(f.store.lock._is_owned(), 'Prepare must own the store before its first read.')
                return original_rows()

            def checked_copies(now):
                with recording:
                    observed.append(f.store.lock._is_owned())
                return original_copies(now)

            def prepare(request_id):
                try:
                    start.wait(10)
                    row = f.row(request_id)
                    # Call prepare directly: begin's outer lock must not mask it.
                    identity = host.prepare(lambda: row, {}, now=NOW, _hint=row)
                    with recording:
                        results.append(identity.id)
                except BaseException as error:
                    with recording:
                        errors.append(error)

            workers = [threading.Thread(target=prepare, args=(request_id,))
                       for request_id in (REQUEST, ident(3))]
            with patch.object(f.store, '_rows', side_effect=checked_rows), \
                    patch.object(host, '_copies', side_effect=checked_copies):
                for worker in workers:
                    worker.start()
                try:
                    start.wait(10)
                finally:
                    for worker in workers:
                        worker.join(15)
            self.assertFalse(any(worker.is_alive() for worker in workers))
            self.assertEqual(observed, [True, True], 'Duplicate scans require the outer store lock.')
            self.assertEqual(len(results), 1, repr(errors))
            self.assertEqual(len(errors), 1)
            self.assertIsInstance(errors[0], messaging.MessagingError)
            self.assertEqual(errors[0].status, 409)
            with f.store.lock:
                self.assertEqual(f.store.db.execute('SELECT id FROM owner_intents').fetchall(),
                                 [(results[0],)])
                self.assertEqual(f.store.db.execute('SELECT count(*) FROM owner_copies').fetchone()[0], 1)
            self.assertEqual(f.bridge_db.execute('SELECT count(*) FROM requests').fetchone()[0], 0)

    def test_two_same_source_retries_admit_only_one_identity(self):
        with fixture() as f:
            f.seed_unsent()
            prepared = []
            for request_id in (REQUEST, ident(3)):
                session = f.session(request_id, retry=True)
                f.store.claim_ask(request_id, session.user_text)
                decision = session._decision('retry_unsent', {})
                f.store.decide_ask(request_id, decision)
                prepared.append((host_module.HostAdmissions(server, session.scope, session.conversation),
                                 Identity(f.row(request_id)), decision))
            start = threading.Barrier(3)
            results, errors = [], []
            recording = threading.Lock()

            def admit(item):
                host, identity, decision = item
                try:
                    start.wait(10)
                    host.begin(identity, decision, now=NOW)
                    with f.store.lock, f.bridge.lock:
                        f.bridge.admit(identity, now=NOW)
                    result = host.settle(identity.id, f.bridge, now=NOW)
                    with recording:
                        results.append((identity.id, result))
                except messaging.MessagingError as error:
                    with recording:
                        errors.append(error)
                except BaseException as error:
                    with recording:
                        errors.append(error)

            workers = [threading.Thread(target=admit, args=(item,)) for item in prepared]
            for worker in workers:
                worker.start()
            try:
                start.wait(10)
            finally:
                for worker in workers:
                    worker.join(15)
            self.assertFalse(any(worker.is_alive() for worker in workers))
            self.assertEqual(len(results), 1, repr(errors))
            self.assertEqual(len(errors), 1)
            self.assertIsInstance(errors[0], messaging.MessagingError)
            winner, result = results[0]
            self.assertEqual(result['outcome'], 'accepted')
            with f.store.lock:
                source = json.loads(f.source_raw())['unsent']
                self.assertEqual((source['state'], source['retried_by']), ('retried', winner))
                self.assertEqual(f.store.db.execute('SELECT count(*) FROM owner_intents').fetchone()[0], 1)
            with f.bridge.lock:
                self.assertEqual(f.bridge_db.execute('SELECT id FROM requests').fetchall(), [(winner,)])


@unittest.skipUnless(native_supported(), 'This positive needs the installed native owner guard.')
class GuardedOwnerIntentTests(unittest.TestCase):
    def test_guarded_admitting_counts_use_the_real_slot_checker(self):
        OwnerIntentTests.check_pending_capacities(self, True)

    def test_guarded_storage_errors_keep_base_status_words_and_type(self):
        OwnerIntentTests.check_storage_error_profiles(self, True)

    def test_native_writer_records_exact_changes_before_rebasing(self):
        with fixture(guarded=True) as f:
            events = []
            original = OrdinaryChanges.record
            def recorded(proof, cursor):
                events.append(cursor.rowcount)
                return original(proof, cursor)
            with patch.object(OrdinaryChanges, 'record', recorded):
                host, identity, _ = f.prepare()
                self.assertTrue(f.native.directory.matches(f.native.directory.epoch()))
                f.bridge.admit(identity, now=NOW)
                host.settle(identity.id, f.bridge, now=NOW)
            self.assertTrue(events)
            self.assertTrue(all(count >= 0 for count in events))
            self.assertTrue(f.native.directory.matches(f.native.directory.epoch()))
            self.assertFalse(f.store.db.in_transaction)


def crash_child(root, stage):
    with fixture(root=root) as f:
        f.seed_unsent()
        _, identity, _ = f.prepare(retry=True)
        if stage == 'after_host':
            os._exit(72)
        f.bridge_db.exit_before_commit = stage == 'before_bridge'
        f.bridge_db.exit_after_commit = stage == 'after_bridge'
        f.bridge.admit(identity, now=NOW)
    raise AssertionError('The requested hard-exit checkpoint did not run.')


if __name__ == '__main__':
    if len(sys.argv) == 4 and sys.argv[1] == '--intent-crash':
        crash_child(sys.argv[2], sys.argv[3])
    else:
        unittest.main()
