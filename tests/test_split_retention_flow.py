"""Real store D-first retention and H fulfilment recovery on fixture files.

Connection-reopen proofs use new SQLite handles/views/cache while the original
idle handles keep the fixture's lifetime lock. They do not claim production
split startup, which belongs to a later build. No threads or child processes.
"""
from contextlib import ExitStack, closing, contextmanager, redirect_stderr
import json
import io
from pathlib import Path
import sqlite3
import sys
import unittest
import uuid
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'src'))
import officer_messaging as messaging
import attachments_owner_guards as guards
from attachments_owner_transport import OrdinaryChanges
from duplum import owner_protocol, peer_bridge, peer_lifecycle, row_import
from duplum.delivery_records import DeliveryRecords
from duplum.namespace import Namespace
from duplum.owner_records import OwnerOperations
from duplum.storage_views import StorageViews
import test_split_retention as unit
import test_split_request_storage as request_fixture
import test_peer_ordered_regions as peers
import test_peer_progress as progress_fixture
import test_worker_wake_ordered_regions as worker
from test_owner_intents import fixture as native_fixture, native_supported
from test_attachments_owner_guards import held_key

NOW, OLD = unit.NOW, unit.OLD


def damaged_shared_peer_case(split, runtime, damage):
    """Real reader/prune comparison; only fixture UUIDs and clock are fixed."""
    with worker.worker_fixture(split) as f:
        healthy = f.db.execute('SELECT data FROM requests WHERE id=?', (f.ident,)).fetchone()
        revision = (f.db.execute('SELECT rev FROM owner_admissions WHERE id=?', (f.ident,)).fetchone()
                    if split else None)
        old = f.now - messaging.RETENTION - 1
        identifiers = iter(f'{number:08x}-1111-4111-8111-111111111111' for number in range(1, 17))
        builder = progress_fixture.ProgressTests('runTest')
        builder.db = f.db
        with f.h, f.d, patch.object(progress_fixture, 'CREATED', old), \
                patch.object(progress_fixture, 'uid', side_effect=lambda: next(identifiers)), \
                patch('time.time', return_value=old + 2):
            _, peer = builder.admit(runtime=runtime, turn='fictional-turn')
        ident = peer['request_id']
        raw = {'raw-bad-json': '{"broken":', 'valid-empty-object': '{}',
               'explicit-marker': json.dumps(dict(peer, attachment_owner_version=1))}[damage]
        with f.h, f.d, f.db:
            f.db.execute('UPDATE requests SET data=? WHERE id=?', (raw, ident))
        # The exact selected host classifier supplies the mechanical guard
        # result; raw malformed JSON is never assumed to be clear here.
        expression = f.store._uninstalled_payload_state('captured.data')
        verdict = f.store.db.execute('WITH captured(data) AS (SELECT ?) SELECT ' + expression +
                                    ' FROM captured', (raw,)).fetchone()[0]
        before_admission = f.db.execute('SELECT * FROM shared_bridge_requests WHERE transport_id=?', (ident,)).fetchone()
        before_life = peer_lifecycle.get(f.db, ident)
        result = dict(runtime=runtime, damage=damage, verdict=verdict, raw=raw,
                      admission=before_admission, lifecycle=before_life, passes=[])
        for _ in range(3):
            # The real worker caller holds H across its read and prune.
            with f.h:
                selected = f.store._rows()
                before_changes = f.db.total_changes
                retained = f.store._prune(selected, f.now)
            result['passes'].append(dict(
                healthy_selected=any(row['request_id'] == f.ident for row in selected),
                damaged_omitted=all(row['request_id'] != ident for row in selected),
                healthy_retained=any(row['request_id'] == f.ident for row in retained),
                healthy_unchanged=f.db.execute('SELECT data FROM requests WHERE id=?', (f.ident,)).fetchone() == healthy,
                healthy_revision_unchanged=(not split or f.db.execute('SELECT rev FROM owner_admissions WHERE id=?',
                                                                      (f.ident,)).fetchone() == revision),
                body=f.db.execute('SELECT data FROM requests WHERE id=?', (ident,)).fetchone(),
                admission=f.db.execute('SELECT * FROM shared_bridge_requests WHERE transport_id=?', (ident,)).fetchone(),
                lifecycle=peer_lifecycle.get(f.db, ident), changes=f.db.total_changes - before_changes,
                host_idle=not f.store.db.in_transaction, delivery_idle=not f.db.in_transaction))
        return result


def legacy_retention_case(split, shape, *, launched=True, young_admission=False):
    """Real version1 admission, real reader and real prune; no helper process."""
    old = OLD if not young_admission else NOW - 10
    with patch('time.time', return_value=old), peers.peer_fixture(split, 'legacy') as f:
        ident = f.db.execute('SELECT transport_id FROM peer_requests WHERE client_id=?',
                             (f.legacy_id,)).fetchone()[0]
        row = json.loads(f.db.execute('SELECT data FROM requests WHERE id=?', (ident,)).fetchone()[0])
        if launched:
            row.update(launched=True, state='queued', bound_turn='fictional-turn')
            with f.h, f.d, f.db:
                f.db.execute('UPDATE peer_requests SET launched=? WHERE transport_id=?', (old + 1, ident))
                peer_lifecycle.reconcile(f.db, row)
            with f.h, f.d:
                f.store._save(row)
        if shape == 'unknown-field':
            row['fictional_extra'] = True
        elif shape == 'nul-text':
            row['question'] += '\x00'
        elif shape == 'launched-mismatch':
            row['launched'] = not launched
        elif shape == 'created-mismatch':
            row['created'] = OLD - 10
        raw = ('{"broken":' if shape == 'invalid-json' else '{}' if shape == 'empty-object'
               else json.dumps(dict(row, attachment_owner_version=1)) if shape == 'protected' else json.dumps(row))
        with f.h, f.d, f.db:
            f.db.execute('UPDATE requests SET data=? WHERE id=?', (raw, ident))
        admission = f.db.execute('SELECT * FROM peer_requests WHERE transport_id=?', (ident,)).fetchone()
        passes = []
        for _ in range(3):
            with f.h:
                selected = f.store._rows()
                f.store._prune(selected, NOW)
            body = f.db.execute('SELECT data FROM requests WHERE id=?', (ident,)).fetchone()
            state = peer_lifecycle.get(f.db, ident)
            if state is not None:
                state = dict(state)
                state.pop('request_id'); state.pop('agent')
                if 'hold' in state['evidence']:
                    state['evidence']['hold'] = dict(state['evidence']['hold'], episode_id='fictional-episode')
            passes.append(dict(body_present=body is not None, exact_body=body is None or body[0] == raw,
                               admission_unchanged=f.db.execute('SELECT * FROM peer_requests WHERE transport_id=?',
                                                              (ident,)).fetchone() == admission,
                               lifecycle=state, host_idle=not f.store.db.in_transaction,
                               delivery_idle=not f.db.in_transaction))
        return passes


def damaged_admission_worker_case(split, damage, *, failing_sink=False, version=2, body=False):
    """Five real worker ticks, recording sends without starting a provider."""
    with worker.worker_fixture(split, 'W04') as f:
        old = f.now - messaging.RETENTION - 10
        if version == 2:
            builder = progress_fixture.ProgressTests('runTest'); builder.db = f.db
            with f.h, f.d, patch.object(progress_fixture, 'CREATED', old), \
                    patch('time.time', return_value=old + 2):
                _, row = builder.admit(turn='fictional-turn')
            table = 'shared_bridge_requests'
        else:
            with patch('time.time', return_value=old):
                principals = []
                with f.h, f.d:
                    for name in ('source', 'target'):
                        endpoint = peer_bridge.enroll(f.db, 'Fictional ' + name, 'codex', str(uuid.uuid4()),
                            str(f.root), dict(path=str(f.root / (name + '.jsonl')), inode=1, device=1))
                        principals.append(peer_bridge.principal(f.db, endpoint['endpoint_id']))
                transport = dict(runtime='codex', path=str(f.root / 'fictional-peer.jsonl'), inode=1, device=1,
                                 cursor=0, current_turn='', bound_turn='', final='')
                client = str(uuid.uuid4())
                with patch.object(f.store.peers, '_preflight', return_value=transport):
                    f.store.peers.send(principals[0], principals[1]['id'], 'A fictional legacy message.', client)
                ident = f.db.execute('SELECT transport_id FROM peer_requests WHERE client_id=?', (client,)).fetchone()[0]
                row = json.loads(f.db.execute('SELECT data FROM requests WHERE id=?', (ident,)).fetchone()[0])
            table = 'peer_requests'
        ident = row['request_id']
        if damage in ('dual', 'dual-id-text'):
            # Both admissions are made by their normal writers before the
            # fixture damages their immutable ID membership into an alias.
            builder = progress_fixture.ProgressTests('runTest'); builder.db = f.db
            with f.h, f.d, patch.object(progress_fixture, 'CREATED', old), patch('time.time', return_value=old + 2):
                _, other = builder.admit(turn='fictional-second-turn')
            with f.h, f.d, f.db:
                f.db.execute('DELETE FROM requests WHERE id=?', (other['request_id'],))
                f.db.execute('UPDATE shared_bridge_requests SET transport_id=? WHERE transport_id=?',
                             (ident, other['request_id']))
        with f.h, f.d, f.db:
            if not body:
                f.db.execute('DELETE FROM requests WHERE id=?', (ident,))
            if damage == 'target':
                f.db.execute("UPDATE shared_bridge_requests SET target='x:nope' WHERE transport_id=?", (ident,))
            elif damage == 'launch':
                f.db.execute("UPDATE shared_bridge_requests SET launched='bad' WHERE transport_id=?", (ident,))
            elif damage in ('id-text', 'id-upper', 'id-empty'):
                changed = {'id-text': 'fictional-damaged-transport', 'id-upper': ident.upper(), 'id-empty': ''}[damage]
                f.db.execute('UPDATE ' + table + ' SET transport_id=? WHERE transport_id=?', (changed, ident))
                if body:
                    f.db.execute('UPDATE requests SET id=? WHERE id=?', (changed, ident))
                ident = changed
            elif damage == 'dual-id-text':
                changed = 'fictional-dual-admission'
                f.db.execute('UPDATE peer_requests SET transport_id=? WHERE transport_id=?', (changed, ident))
                f.db.execute('UPDATE shared_bridge_requests SET transport_id=? WHERE transport_id=?', (changed, ident))
                ident = changed
        before = f.db.execute('SELECT * FROM ' + table + ' WHERE transport_id=?', (ident,)).fetchone()
        before_body = f.db.execute('SELECT data FROM requests WHERE id=?', (ident,)).fetchone()
        state = peer_lifecycle.get(f.db, ident)
        sink = io.StringIO(); calls = []
        def refuse_log(text):
            calls.append(text)
            raise OSError('Fictional diagnostic sink refusal.')
        with redirect_stderr(sink), ExitStack() as stack:
            if failing_sink:
                stack.enter_context(patch.object(sink, 'write', side_effect=refuse_log))
            for index in range(5):
                with patch('time.time', return_value=f.now + index):
                    f.store.tick()
        retained = f.db.execute('SELECT * FROM ' + table + ' WHERE transport_id=?', (ident,)).fetchone()
        after_body = f.db.execute('SELECT data FROM requests WHERE id=?', (ident,)).fetchone()
        # The ruled exclusion may keep the old preview. The immutable cells,
        # lifecycle and absence of a body must remain unchanged.
        return dict(sent=sum(kind == 'send' for kind, _ in f.detached),
                    fixed_unchanged=retained[:8] == before[:8],
                    lifecycle_unchanged=peer_lifecycle.get(f.db, ident) == state,
                    absent=f.db.execute('SELECT 1 FROM requests WHERE id=?', (ident,)).fetchone() is None,
                    idle=not f.store.db.in_transaction and not f.db.in_transaction,
                    diagnostic=sink.getvalue(), diagnostic_calls=calls, ident=ident,
                    body_unchanged=before_body == after_body, admission_unchanged=retained == before)


class HostCommitConnection(sqlite3.Connection):
    lose_next_commit = False
    def commit(self):
        super().commit()
        if self.lose_next_commit:
            self.lose_next_commit = False
            raise sqlite3.OperationalError('Fictional lost host retention commit answer.')


class SplitRetentionFlowTests(unittest.TestCase):
    def test_version_one_odd_bodies_keep_shared_retention_and_hold_results(self):
        cases = [(shape, launched, False) for shape in
                 ('unknown-field', 'nul-text', 'launched-mismatch', 'created-mismatch')
                 for launched in (False, True)]
        cases += [('created-mismatch', True, True)]
        cases += [(shape, True, False) for shape in ('invalid-json', 'empty-object', 'protected')]
        for shape, launched, young in cases:
            with self.subTest(shape=shape, launched=launched, young_admission=young):
                shared = legacy_retention_case(False, shape, launched=launched, young_admission=young)
                split = legacy_retention_case(True, shape, launched=launched, young_admission=young)
                self.assertEqual(split, shared)
                self.assertEqual([item['body_present'] for item in split],
                                 [shape in ('invalid-json', 'empty-object', 'protected')] * 3)
                self.assertTrue(all(item['exact_body'] and item['admission_unchanged']
                                    and item['host_idle'] and item['delivery_idle'] for item in split))

    def test_damaged_peer_metadata_never_stops_an_unrelated_real_worker_send(self):
        line = 'Peer retention metadata damaged; skipped.\n'
        for damage in (None, 'target', 'launch'):
            with self.subTest(damage=damage):
                shared = damaged_admission_worker_case(False, damage)
                split = damaged_admission_worker_case(True, damage)
                self.assertEqual((shared['sent'], split['sent']), (1, 1))
                self.assertTrue(split['fixed_unchanged'] and split['absent'] and split['idle'])
                self.assertEqual(split['lifecycle_unchanged'], shared['lifecycle_unchanged'])
                if damage is not None:
                    self.assertTrue(split['lifecycle_unchanged'])
                self.assertEqual(split['diagnostic'], line if damage is not None else '')
                self.assertNotIn(split['ident'], split['diagnostic'])
        broken_sink = damaged_admission_worker_case(True, 'target', failing_sink=True)
        self.assertEqual(broken_sink['sent'], 1)
        self.assertTrue(broken_sink['idle'])
        self.assertEqual(broken_sink['diagnostic_calls'], [line])

    def test_damaged_admission_ids_leave_the_record_alone_and_send_the_healthy_message_once(self):
        cases = [(version, damage, False) for version in (1, 2)
                 for damage in ('id-text', 'id-upper', 'id-empty')]
        cases += [(version, damage, True) for version in (1, 2) for damage in ('id-text', 'id-upper')]
        for version, damage, body in cases:
            with self.subTest(version=version, damage=damage, body=body):
                shared = damaged_admission_worker_case(False, damage, version=version, body=body)
                split = damaged_admission_worker_case(True, damage, version=version, body=body)
                self.assertEqual((shared['sent'], split['sent']), (1, 1))
                self.assertTrue(split['admission_unchanged'] and split['body_unchanged'] and split['idle'])
                self.assertTrue(split['lifecycle_unchanged'])
                self.assertEqual(split['diagnostic'],
                                 'Peer retention metadata damaged; skipped.\n' if version == 2 or body else '')
                if split['ident']:
                    self.assertNotIn(split['ident'], split['diagnostic'])

    def test_one_id_in_both_admission_tables_keeps_the_existing_refusal(self):
        for damage in ('dual', 'dual-id-text'):
            with self.subTest(damage=damage):
                with self.assertRaises(messaging.peer_admin.ReadUnavailable):
                    damaged_admission_worker_case(True, damage, version=1)

    # Reuse the real two-file preparation without inheriting its test methods.
    setUpClass = classmethod(unit.SplitRetentionTests.setUpClass.__func__)
    tearDownClass = classmethod(unit.SplitRetentionTests.tearDownClass.__func__)
    prepared_owner = unit.SplitRetentionTests.prepared_owner
    owner = unit.SplitRetentionTests.owner
    read_other = unit.SplitRetentionTests.read_other

    def setUp(self):
        unit.SplitRetentionTests.setUp(self)
        self.bindings = ExitStack()
        self.during_h = []
        self.record_flow = False
        self.bindings.enter_context(self.bound_store(self.store, self.views))
        self.watch_d(self.delivery)

    def tearDown(self):
        try:
            self.assertEqual(self.during_h, [], 'A D statement ran inside H\'s writer.')
        finally:
            self.bindings.close()
            unit.SplitRetentionTests.tearDown(self)

    @contextmanager
    def bound_store(self, store, views):
        original = type(store)._storage_views
        with ExitStack() as stack:
            stack.enter_context(patch.object(type(store), '_storage_views', property(
                lambda current: views if current is store else original.__get__(current, type(current)))))
            stack.enter_context(patch.object(store, '_split_requests_entry', None))
            stack.enter_context(peers.bind_bridge_fixture_connections(store, views.bridge.db))
            yield

    def watch_d(self, db):
        db.set_trace_callback(lambda sql: self.during_h.append(sql)
                              if self.record_flow and self.store.db.in_transaction else None)

    def host_unsent(self, created=OLD):
        # Only fixture preparation uses the unchanged shared ingress; split
        # owner sends remain refused until 5c.
        with patch.object(type(self.store), '_storage_views', property(
                lambda current: StorageViews.shared(current.db, current.lock))):
            return unit.SplitRetentionTests.host_unsent(self, created)

    def fulfillment(self, ident, confirmed, control=None):
        control = control or unit.uid()
        with self.h, self.store.db:
            self.store.db.execute('INSERT INTO request_fulfillments VALUES (?,?,?)', (ident, control, confirmed))
        return control

    def fulfilled(self, ident):
        return self.store.db.execute('SELECT control_request_id,confirmed_at FROM request_fulfillments WHERE request_id=?',
                                     (ident,)).fetchone()

    def prune(self, rows=(), now=NOW):
        self.record_flow = True
        try:
            with patch('time.time', return_value=now):
                return self.store._prune(list(rows), now)
        finally:
            self.record_flow = False

    def idle(self):
        self.assertFalse(self.store.db.in_transaction, 'Flow left H in a transaction.')
        self.assertFalse(self.delivery.in_transaction, 'Flow left D in a transaction.')

    @contextmanager
    def reopen_connections(self, host_factory=sqlite3.Connection):
        """Fresh SQL handles and participant, not application startup."""
        self.idle()
        hpath = next(row[2] for row in self.store.db.execute('PRAGMA database_list') if row[1] == 'main')
        with ExitStack() as stack:
            h = stack.enter_context(closing(sqlite3.connect(hpath, timeout=.05, check_same_thread=False,
                                                           factory=host_factory)))
            d = stack.enter_context(closing(sqlite3.connect(str(self.delivery_path), timeout=.05, check_same_thread=False)))
            selected = guards.bind_uninstalled_payload_state(h)
            views = StorageViews.split(h, self.h, d, self.d)
            stack.enter_context(patch.object(self.store, 'db', h))
            stack.enter_context(patch.object(self.store, '_uninstalled_payload_state', selected))
            stack.enter_context(patch.object(self, 'delivery', d))
            stack.enter_context(patch.object(self, 'views', views))
            stack.enter_context(self.bound_store(self.store, views))
            self.watch_d(d)
            try:
                yield
                self.idle()
            finally:
                d.set_trace_callback(None)
                if d.in_transaction:
                    d.rollback()
                if h.in_transaction:
                    h.rollback()

    def test_delivery_commit_precedes_host_begin_and_only_exact_expired_ids_get_the_fast_sweep(self):
        fresh_identity, fresh = self.owner(created=NOW)
        old_identity, old = self.owner()
        self.assertEqual(self.read_other('SELECT rev FROM owner_admissions WHERE id=?', (old_identity.id,)), [(1,)])
        self.assertTrue(self.read_other('SELECT data FROM requests WHERE id=?', (old_identity.id,)))
        self.fulfillment(old_identity.id, NOW)
        self.fulfillment(fresh_identity.id, OLD)
        events = []
        real_commit = OwnerOperations.commit_transaction
        def delivery_commit(operations):
            if operations.db is self.delivery:
                self.assertFalse(self.store.db.in_transaction)
                self.assertIsNotNone(self.fulfilled(old_identity.id))
                self.assertEqual(self.read_other('SELECT rev FROM owner_admissions WHERE id=?', (old_identity.id,)), [(1,)])
                events.append('D-commit')
            return real_commit(operations)
        def host_trace(sql):
            if sql.upper().startswith('BEGIN'):
                events.append(('H-begin', self.read_other('SELECT rev FROM owner_admissions WHERE id=?', (old_identity.id,)),
                               self.read_other('SELECT data FROM requests WHERE id=?', (old_identity.id,))))
        self.store.db.set_trace_callback(host_trace)
        try:
            with patch.object(OwnerOperations, 'commit_transaction', delivery_commit):
                retained = self.prune([old, fresh])
        finally:
            self.store.db.set_trace_callback(None)
        self.assertEqual(retained, [fresh])
        self.assertEqual(events, ['D-commit', ('H-begin', [(2,)], [])])
        self.assertIsNone(self.fulfilled(old_identity.id), 'Fresh confirmation hid the exact successful D expiry receipt.')
        self.assertIsNotNone(self.fulfilled(fresh_identity.id), 'Old confirmation deleted a live D body\'s fulfilment.')
        self.assertEqual(self.read_other('SELECT rev FROM owner_admissions WHERE id=?', (fresh_identity.id,)), [(1,)])
        self.idle()

    def lose_delivery_answer(self, rows):
        real_commit = OwnerOperations.commit_transaction
        lost = []
        def commit_then_lose(operations):
            result = real_commit(operations)
            if operations.db is self.delivery:
                lost.append(True)
                raise sqlite3.OperationalError('Fictional lost D retention answer.')
            return result
        with patch.object(OwnerOperations, 'commit_transaction', commit_then_lose):
            with self.assertRaisesRegex(sqlite3.OperationalError, 'Fictional lost D retention answer'):
                self.prune(rows)
        self.assertEqual(lost, [True])
        self.idle()

    def test_lost_delivery_answer_reopens_connections_and_uses_only_the_strict_confirmation_age(self):
        identity, row = self.owner()
        confirmed = NOW - 30
        self.fulfillment(identity.id, confirmed)
        self.lose_delivery_answer([row])
        self.assertIsNotNone(self.fulfilled(identity.id))
        self.assertEqual(self.read_other('SELECT rev FROM owner_admissions WHERE id=?', (identity.id,)), [(2,)])
        # No selected row or in-memory expired-ID receipt survives this reopen.
        with self.reopen_connections():
            self.assertEqual(self.prune([], NOW), [])
            self.assertIsNotNone(self.fulfilled(identity.id))
            boundary = confirmed + messaging.RETENTION
            self.assertEqual(boundary - confirmed, 86400)
            self.assertEqual(self.prune([], boundary), [])
            self.assertIsNotNone(self.fulfilled(identity.id), 'A confirmation at the exact cutoff is retained.')
            self.assertEqual(self.prune([], boundary + 1), [])
            self.assertIsNone(self.fulfilled(identity.id))
            for _ in range(2):
                self.assertEqual(self.prune([], boundary + 1), [])
                self.assertEqual(self.read_other('SELECT rev FROM owner_admissions WHERE id=?', (identity.id,)), [(2,)])
            self.assertEqual(boundary + 1 - confirmed, 86401)

    def test_already_old_confirmation_recovers_immediately_after_a_lost_delivery_answer(self):
        identity, row = self.owner()
        self.fulfillment(identity.id, NOW - messaging.RETENTION - 1)
        self.lose_delivery_answer([row])
        self.assertIsNotNone(self.fulfilled(identity.id))
        with self.reopen_connections():
            for _ in range(2):
                self.assertEqual(self.prune([], NOW), [])
                self.assertIsNone(self.fulfilled(identity.id))
                self.assertEqual(self.read_other('SELECT rev FROM owner_admissions WHERE id=?', (identity.id,)), [(2,)])

    def test_lost_host_commit_answer_keeps_both_commits_and_two_repeats_do_not_recreate(self):
        identity, row = self.owner()
        self.fulfillment(identity.id, NOW)
        with self.reopen_connections(host_factory=HostCommitConnection):
            self.store.db.lose_next_commit = True
            with self.assertRaisesRegex(sqlite3.OperationalError, 'Fictional lost host retention commit answer'):
                self.prune([row])
            self.assertIsNone(self.fulfilled(identity.id))
            self.assertEqual(self.read_other('SELECT data FROM requests WHERE id=?', (identity.id,)), [])
            self.assertEqual(self.read_other('SELECT rev FROM owner_admissions WHERE id=?', (identity.id,)), [(2,)])
            self.idle()
            for _ in range(2):
                self.assertEqual(self.prune([]), [])
                self.assertIsNone(self.fulfilled(identity.id))
            self.assertEqual(self.delivery.execute("SELECT COUNT(*) FROM owner_changes WHERE id=? AND kind='delete'",
                                                  (identity.id,)).fetchone(), (1,))

    def test_host_delete_failure_rolls_back_only_host_and_later_repair_never_restores_delivery(self):
        identity, row = self.owner()
        self.fulfillment(identity.id, OLD)
        with self.h, self.store.db:
            self.store.db.execute("CREATE TRIGGER fictional_host_retention_fault AFTER DELETE ON request_fulfillments "
                "BEGIN SELECT RAISE(ABORT,'Fictional host retention fault'); END")
        try:
            with self.assertRaisesRegex(sqlite3.IntegrityError, 'Fictional host retention fault'):
                self.prune([row])
            self.assertIsNotNone(self.fulfilled(identity.id))
            self.assertEqual(self.read_other('SELECT data FROM requests WHERE id=?', (identity.id,)), [])
            self.assertEqual(self.read_other('SELECT rev FROM owner_admissions WHERE id=?', (identity.id,)), [(2,)])
            self.idle()
        finally:
            with self.h, self.store.db:
                self.store.db.execute('DROP TRIGGER fictional_host_retention_fault')
        for _ in range(2):
            self.assertEqual(self.prune([]), [])
            self.assertIsNone(self.fulfilled(identity.id))
            self.assertEqual(self.read_other('SELECT rev FROM owner_admissions WHERE id=?', (identity.id,)), [(2,)])

    def test_live_delivery_and_host_bodies_keep_their_fulfilments_despite_old_confirmations(self):
        identity, delivery = self.owner(created=NOW)
        host = self.host_unsent(created=NOW)
        for ident in (identity.id, host['request_id']):
            self.fulfillment(ident, OLD)
        self.assertEqual(self.prune([delivery, host]), [delivery, host])
        for ident in (identity.id, host['request_id']):
            self.assertIsNotNone(self.fulfilled(ident))
        self.assertEqual(self.read_other('SELECT rev FROM owner_admissions WHERE id=?', (identity.id,)), [(1,)])
        self.assertIsNotNone(self.store.db.execute('SELECT data FROM requests WHERE id=?', (host['request_id'],)).fetchone())
        self.idle()

    def test_host_sweep_reads_current_host_age_instead_of_the_selected_rows_age(self):
        current = self.host_unsent(created=NOW)
        self.fulfillment(current['request_id'], OLD)
        selected = dict(current, created=OLD)
        changes = self.store.db.total_changes
        self.assertEqual(self.prune([selected]), [current])
        self.assertEqual(self.store.db.total_changes, changes)
        self.assertIsNotNone(self.fulfilled(current['request_id']))

    def test_delivery_only_foreign_reservation_protects_each_fulfilment_column_with_no_host_fact(self):
        for column in ('request', 'control'):
            with self.subTest(column=column):
                ident, control = unit.uid(), unit.uid()
                protected = ident if column == 'request' else control
                self.fulfillment(ident, OLD, control)
                self.assertTrue(Namespace(self.delivery, self.d).reserve(protected))
                self.assertIsNone(Namespace(self.store.db, self.h).foreign_class(protected))
                self.assertIsNone(self.store.db.execute('SELECT data FROM requests WHERE id=?', (protected,)).fetchone())
                before = self.store.db.total_changes
                self.assertEqual(self.prune([]), [])
                self.assertIsNotNone(self.fulfilled(ident))
                self.assertEqual(self.store.db.total_changes, before)

    def test_host_canonical_control_marker_protects_a_confirmation_orphan(self):
        clear = self.host_unsent(created=NOW)
        control = unit.uid()
        marked = dict(clear, request_id=control, attachment_owner_version=1)
        with self.h, self.store.db:
            self.store.db.execute('INSERT INTO requests VALUES (?,?)', (control, json.dumps(marked)))
        ident = unit.uid()
        self.fulfillment(ident, OLD, control)
        self.assertIsNone(Namespace(self.delivery, self.d).foreign_class(control))
        self.assertEqual(self.prune([]), [])
        self.assertIsNotNone(self.fulfilled(ident))
        self.assertIsNone(self.store.db.execute('SELECT data FROM requests WHERE id=?', (ident,)).fetchone())

    def test_failed_delivery_presence_query_after_its_commit_does_not_delete_any_host_fulfilment(self):
        identity, row = self.owner()
        self.fulfillment(identity.id, OLD)
        before_h = self.store.db.total_changes
        real_commit = OwnerOperations.commit_transaction
        renamed = []
        def commit_then_hide_body_table(operations):
            result = real_commit(operations)
            if operations.db is self.delivery:
                self.assertFalse(self.store.db.in_transaction)
                self.delivery.execute('ALTER TABLE requests RENAME TO fictional_unreadable_requests')
                renamed.append(True)
            return result
        try:
            with patch.object(OwnerOperations, 'commit_transaction', commit_then_hide_body_table):
                with self.assertRaisesRegex(sqlite3.OperationalError, 'no such table'):
                    self.prune([row])
            self.assertEqual(renamed, [True])
            self.assertIsNotNone(self.fulfilled(identity.id))
            self.assertEqual(self.store.db.total_changes, before_h, 'A failed D membership read authorized H cleanup.')
            self.assertEqual(self.read_other('SELECT rev FROM owner_admissions WHERE id=?', (identity.id,)), [(2,)])
            self.idle()
        finally:
            if renamed:
                with self.h, self.d, self.delivery:
                    self.delivery.execute('ALTER TABLE fictional_unreadable_requests RENAME TO requests')
        self.assertEqual(self.read_other('SELECT data FROM requests WHERE id=?', (identity.id,)), [])

    @unittest.skipUnless(native_supported(), 'Native attachment markers are unavailable.')
    def test_native_host_sweep_counts_only_its_own_cursors_and_keeps_both_protected_columns(self):
        with native_fixture(guarded=True) as f:
            peer_bridge.shared_schema(f.bridge_db)
            f.bridge_db.commit()
            with f.bridge_db:
                f.bridge_db.execute('CREATE TABLE foreign_ids (id TEXT PRIMARY KEY NOT NULL,class TEXT NOT NULL)')
                f.bridge_db.execute(row_import.HISTORICAL_SQL)
            f.bridge.lock = request_fixture.BoundedRankedLock('D-native-flow', 2)
            views = StorageViews.split(f.store.db, f.store.lock, f.bridge_db, f.bridge.lock)
            old = f.row(request_id=unit.uid(), created=f.now - messaging.RETENTION - 1)
            identity = owner_protocol.Identity(old)
            f.bridge.admit(identity, now=old['created'])
            host = self.host_unsent(created=f.now - messaging.RETENTION - 1)
            with f.native.ordinary_writer() as preparation:
                f.store._write_request(host, preparation)
                self.assertEqual(preparation.changes, 1)
            protected_request, protected_control = unit.uid(), unit.uid()
            control_request = unit.uid()
            with f.store.lock, f.store.db:
                # Fixed held-link fixtures assert only native namespace protection,
                # never attachment status or an authority to launch anything.
                f.store.db.execute('INSERT INTO request_fulfillments VALUES (?,?,?)', (identity.id, unit.uid(), f.now))
                f.store.db.execute('INSERT INTO request_fulfillments VALUES (?,?,?)',
                                   (protected_request, unit.uid(), f.now - messaging.RETENTION - 1))
                f.store.db.execute('INSERT INTO request_fulfillments VALUES (?,?,?)',
                                   (control_request, protected_control, f.now - messaging.RETENTION - 1))
                held_key(f.store.db, protected_request)
                held_key(f.store.db, protected_control)
            cursors, proofs, during_h = [], [], []
            original_record = OrdinaryChanges.record
            def recorded(proof, cursor):
                self.assertIs(cursor.connection, f.store.db, 'A D cursor entered the native H change counter.')
                cursors.append(cursor.rowcount)
                proofs.append(proof)
                return original_record(proof, cursor)
            f.bridge_db.set_trace_callback(lambda sql: during_h.append(sql) if f.store.db.in_transaction else None)
            try:
                with self.bound_store(f.store, views), patch.object(OrdinaryChanges, 'record', recorded):
                    retained = f.store._prune([old, host], f.now)
                self.assertEqual(retained, [])
                self.assertTrue(proofs, 'The real native H writer produced no proof.')
                self.assertTrue(all(proof is proofs[0] for proof in proofs))
                self.assertEqual(proofs[0].changes, 2, 'The H proof must count its host body and fulfilment deletions.')
                self.assertEqual(sum(cursors), 2)
                self.assertTrue(proofs[0].eligible)
                self.assertEqual(during_h, [], 'A D query ran while the native H writer was active.')
                self.assertIsNone(f.bridge_db.execute('SELECT data FROM requests WHERE id=?', (identity.id,)).fetchone())
                self.assertEqual(f.bridge_db.execute('SELECT rev FROM owner_admissions WHERE id=?', (identity.id,)).fetchone(), (2,))
                self.assertIsNone(f.store.db.execute('SELECT data FROM requests WHERE id=?', (host['request_id'],)).fetchone())
                remaining = set(f.store.db.execute('SELECT request_id,control_request_id FROM request_fulfillments'))
                self.assertEqual({ident for ident, _ in remaining}, {protected_request, control_request})
                self.assertIn((control_request, protected_control), remaining)
                self.assertFalse(f.store.db.in_transaction or f.bridge_db.in_transaction)
            finally:
                f.bridge_db.set_trace_callback(None)


    def test_namespace_read_failure_after_delivery_commit_never_authorizes_host_cleanup(self):
        identity, row = self.owner()
        self.fulfillment(identity.id, OLD)
        before_h = unit.snapshot(self.store.db)
        real_commit = OwnerOperations.commit_transaction
        renamed = []
        def committed_then_hide_namespace(operations):
            result = real_commit(operations)
            if operations.db is self.delivery:
                self.assertFalse(self.store.db.in_transaction)
                self.delivery.execute('ALTER TABLE foreign_ids RENAME TO fictional_unreadable_foreign_ids')
                renamed.append(True)
            return result
        try:
            with patch.object(OwnerOperations, 'commit_transaction', committed_then_hide_namespace):
                with self.assertRaisesRegex(sqlite3.OperationalError, 'no such table'):
                    self.prune([row])
            self.assertEqual(renamed, [True])
            self.assertEqual(unit.snapshot(self.store.db), before_h)
            self.assertIsNotNone(self.fulfilled(identity.id))
            self.assertEqual(self.read_other('SELECT data FROM requests WHERE id=?', (identity.id,)), [])
            self.assertEqual(self.read_other('SELECT rev FROM owner_admissions WHERE id=?', (identity.id,)), [(2,)])
            self.idle()
        finally:
            if renamed:
                with self.h, self.d, self.delivery:
                    self.delivery.execute('ALTER TABLE fictional_unreadable_foreign_ids RENAME TO foreign_ids')


    def test_old_damaged_peer_guard_and_retention_match_shared_for_codex_and_claude(self):
        for runtime in ('codex', 'claude'):
            for damage in ('raw-bad-json', 'valid-empty-object', 'explicit-marker'):
                with self.subTest(runtime=runtime, damage=damage):
                    outcomes = [damaged_shared_peer_case(split, runtime, damage) for split in (False, True)]
                    self.assertEqual(outcomes[0], outcomes[1], 'Split reader/retention differs from the actual shared path.')
                    result = outcomes[0]
                    self.assertIn(result['verdict'], (0, 1, 2))
                    protected = result['verdict'] != messaging.CLEAR
                    expected_life = dict(result['lifecycle'])
                    expected_life['evidence'] = dict(expected_life['evidence'])
                    if not protected and runtime == 'codex':
                        expected_life.update(execution='uncertain', capture='withheld')
                        expected_life['evidence']['codex_retention_hold'] = peer_lifecycle.CODEX_RETENTION_HOLD
                    for index, observed in enumerate(result['passes']):
                        for fact in ('healthy_selected', 'damaged_omitted', 'healthy_retained',
                                     'healthy_unchanged', 'healthy_revision_unchanged', 'host_idle', 'delivery_idle'):
                            self.assertTrue(observed[fact], fact)
                        self.assertEqual(observed['body'], (result['raw'],) if protected else None)
                        self.assertEqual(observed['admission'][:-1], result['admission'][:-1])
                        self.assertEqual(observed['admission'][-1], result['admission'][-1] if protected else '')
                        self.assertEqual(observed['lifecycle'], expected_life)
                        self.assertIsNone(peer_lifecycle.hold_episode(observed['lifecycle']),
                                          'A skipped body invented an observed hold-start date.')
                        self.assertNotIn('hold', observed['lifecycle']['evidence'])
                        if index:
                            self.assertEqual(observed['changes'], 0, 'Repeat rewrote a retained body, admission or hold.')


if __name__ == '__main__':
    unittest.main()
