"""Authoritative bridge reads on disposable stores; no provider processes."""
from contextlib import contextmanager
import json
from pathlib import Path
import sqlite3
import sys
import tempfile
import unittest
from unittest.mock import Mock, patch
import uuid

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'src'))
import antigravity_messages
import officer_messaging as messaging
import officer_wake
import peer_admin
import peer_bridge
import test_antigravity_messages as antigravity_fixture
import test_codex_waiting as waiting_fixture
import test_officer_fulfillment as fulfillment_fixture
import test_peer_bridge as peer_fixture


@contextmanager
def fixture(case):
    if getattr(case, '__unittest_skip__', False):
        raise unittest.SkipTest(case.__unittest_skip_why__)
    current = case(methodName='runTest')
    current.setUp()
    try:
        yield current
    finally:
        try:
            current.tearDown()
        finally:
            current.doCleanups()


class OwnerReadTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        root = Path(temporary.name).resolve()
        sessions = root / 'sessions'
        sessions.mkdir()
        self.store = messaging.MessagingStore(str(root / 'state'), str(sessions))
        self.addCleanup(self.store.close)

    def test_ordinary_row_uses_the_authoritative_id_read_and_never_defaults_on_failure(self):
        identity = str(uuid.uuid4())
        row = dict(request_id=identity, origin='owner')
        with patch.object(peer_admin, 'peer_ids', return_value={}) as read:
            self.assertTrue(self.store._ordinary_row(row))
            read.assert_called_once_with(self.store.bridge_host, (identity,))
        with patch.object(peer_admin, 'peer_ids', return_value={identity: {}}):
            self.assertFalse(self.store._ordinary_row(row))
        with patch.object(peer_admin, 'peer_ids', side_effect=peer_admin.ReadUnavailable('Fictional read unavailable.')):
            with self.assertRaises(peer_admin.ReadUnavailable):
                self.store._ordinary_row(row)

    def test_row_enumeration_does_not_turn_an_unavailable_peer_read_into_no_peers(self):
        with patch.object(peer_admin, 'peer_ids', side_effect=peer_admin.ReadUnavailable('Fictional read unavailable.')):
            with self.assertRaises(peer_admin.ReadUnavailable):
                self.store._rows()

    def test_record_read_preserves_the_protected_lookup_pair_and_is_read_only(self):
        identity = str(uuid.uuid4())
        agent = 'x:' + str(uuid.uuid4())
        self.store.submit(agent, 'A fictional note.', identity, {agent: dict(runtime='Codex', name='Atlas')},
                          failure=dict(name='Atlas', reason='Fictional admission refusal.'))
        expected = self.store.reservation.payload(identity)
        statements = []
        before = self.store.db.total_changes
        self.store.db.set_trace_callback(statements.append)
        try:
            self.assertEqual(peer_admin.record(self.store, identity), expected)
            self.assertEqual(peer_admin.record(self.store, str(uuid.uuid4())), ('clear', None))
        finally:
            self.store.db.set_trace_callback(None)
        self.assertEqual(self.store.db.total_changes, before)
        self.assertFalse(self.store.db.in_transaction)
        self.assertTrue(statements)
        self.assertTrue(all(query.lstrip().upper().startswith(('SELECT', 'WITH')) for query in statements))
        unavailable = sqlite3.OperationalError('Fictional read unavailable.')
        with patch.object(type(self.store.reservation), 'payload', side_effect=unavailable):
            with self.assertRaises(sqlite3.OperationalError) as caught:
                peer_admin.record(self.store, identity)
        self.assertIs(caught.exception, unavailable)

    def test_unavailable_record_cannot_open_or_retire_an_otherwise_openable_request(self):
        with fixture(waiting_fixture.WaitingTests) as current:
            _, row, _ = current.queued()
            item = current.waiting()[0]
            before = current.store.db.total_changes
            with patch.object(peer_admin, 'record', side_effect=peer_admin.ReadUnavailable('Fictional record unavailable.')):
                self.assertEqual(peer_admin.open_waiting(current.store, {'item_id': item['item_id']})['status'], 'not_opened')
                with self.assertRaises(peer_admin.ReadUnavailable):
                    peer_admin.retire(current.store, dict(transport_id=row['request_id'], agent=row['agent'],
                                                         confirm=peer_admin.CONFIRM))
                with self.assertRaises(peer_admin.ReadUnavailable):
                    peer_admin.inspect(current.store, {'transport_id': row['request_id']})
            self.assertEqual(current.opened, [])
            self.assertEqual(current.store.db.total_changes, before)
            self.assertEqual(peer_admin.open_waiting(current.store, {'item_id': item['item_id']}),
                             dict(status='opened', message=''))
            self.assertEqual(current.opened, ['codex://threads/' + row['agent'][2:]])

    def test_peer_id_read_preserves_metadata_and_is_read_only(self):
        with fixture(peer_fixture.PeerTests) as current:
            current.send()
            row = current.row()
            identity = row['request_id']
            expected = peer_bridge.transport_metadata(current.store.db, transport_ids=(identity,))
            statements = []
            current.store.db.set_trace_callback(statements.append)
            try:
                self.assertEqual(peer_admin.peer_ids(current.store, (identity,)), expected)
                self.assertEqual(peer_admin.peer_ids(current.store, ()), {})
            finally:
                current.store.db.set_trace_callback(None)
            self.assertFalse(current.store.db.in_transaction)
            self.assertTrue(statements)
            self.assertTrue(all(query.lstrip().upper().startswith('SELECT') for query in statements))

    def test_a_missing_admission_table_is_unavailable_never_an_empty_peer_answer(self):
        identity = str(uuid.uuid4())
        for table in ('peer_requests', 'shared_bridge_requests'):
            with self.subTest(table=table):
                schema = self.store.db.execute('SELECT sql FROM sqlite_master WHERE name=?', (table,)).fetchone()[0]
                with self.store.db:
                    self.store.db.execute('DROP TABLE ' + table)
                try:
                    with self.assertRaises(peer_admin.ReadUnavailable):
                        peer_admin.peer_ids(self.store, (identity,))
                    with self.assertRaises(peer_admin.ReadUnavailable):
                        peer_admin.launches(self.store, 'x:' + identity, 0)
                    with self.assertRaises(peer_admin.ReadUnavailable):
                        self.store._ordinary_row(dict(request_id=identity, origin='owner'))
                    with self.assertRaises(peer_admin.ReadUnavailable):
                        self.store._rows()
                finally:
                    with self.store.db:
                        self.store.db.execute(schema)

    def test_a_damaged_peer_principal_does_not_hide_its_admission_presence(self):
        with fixture(peer_fixture.PeerTests) as current:
            current.send()
            identity = current.row()['request_id']
            with current.store.db:
                current.store.db.execute('DELETE FROM peer_principals WHERE id=?', (current.b['id'],))
            self.assertIn(identity, peer_admin.peer_ids(current.store, (identity,)))
            self.assertFalse(current.store._ordinary_row(dict(request_id=identity, origin='owner')))

    def test_unavailable_peer_ids_prevent_both_fulfillment_and_idle_open(self):
        with fixture(fulfillment_fixture.FulfillmentTests) as current:
            current.source()
            with patch.object(current.store, '_reconcile_fulfillments'):
                current.interrupt()
            opened = Mock()
            current.store.codex_wake_open = opened
            with patch.object(peer_admin, 'peer_ids', side_effect=peer_admin.ReadUnavailable('Fictional read unavailable.')):
                with self.assertRaises(peer_admin.ReadUnavailable):
                    current.reconcile()
                with patch.object(officer_wake.sys, 'platform', 'darwin'), \
                        patch.object(officer_wake, 'idle_seconds', return_value=900):
                    with self.assertRaises(peer_admin.ReadUnavailable):
                        officer_wake.tick(current.store)
            self.assertEqual(current.store.db.execute('SELECT COUNT(*) FROM request_fulfillments').fetchone(), (0,))
            opened.assert_not_called()
            current.reconcile()
            self.assertEqual(current.store.db.execute('SELECT COUNT(*) FROM request_fulfillments').fetchone(), (1,))

    def test_unavailable_launch_read_blocks_a_real_otherwise_valid_fulfillment(self):
        with fixture(fulfillment_fixture.FulfillmentTests) as current:
            current.source()
            with patch.object(peer_admin, 'launches', side_effect=peer_admin.ReadUnavailable('Fictional launch read unavailable.')) as read:
                current.interrupt()
                self.assertGreater(read.call_count, 0)
                self.assertEqual(current.store.db.execute('SELECT COUNT(*) FROM request_fulfillments').fetchone(), (0,))
            current.reconcile()
            self.assertEqual(current.store.db.execute('SELECT COUNT(*) FROM request_fulfillments').fetchone(), (1,))

    def test_setup_hint_reads_the_existing_adapter_state_and_does_not_guess_when_unavailable(self):
        self.store.reason = messaging.CODEX_NEEDS_MAC
        self.assertFalse(peer_admin.claude_setup_present(self.store.mods))
        self.assertEqual(self.store._unavailable_reason(), messaging.CODEX_NEEDS_MAC + ' ' + messaging.CLAUDE_SETUP_HINT)
        code = self.store.mods.setup_code(19001)
        self.store.mods.call('setup', {'code': code['pair_code']}, agents={}, port=19001)
        self.assertTrue(peer_admin.claude_setup_present(self.store.mods))
        self.assertEqual(self.store._unavailable_reason(), messaging.CODEX_NEEDS_MAC + ' ' + messaging.CLAUDE_CONNECT_HINT)
        with patch.object(peer_admin, 'claude_setup_present', side_effect=peer_admin.ReadUnavailable('Fictional setup read unavailable.')):
            with self.assertRaises(peer_admin.ReadUnavailable):
                self.store._unavailable_reason()

    def test_antigravity_policy_command_keeps_the_existing_writer_and_changes_only_once(self):
        sentinel = object()
        self.store.shared.directory = sentinel
        peer_admin.enable_antigravity(self.store, self.store.shared, antigravity_messages.writer)
        self.assertIs(self.store.shared.directory, sentinel)
        peer_bridge.initialize_service(self.store.db, {'providers': ['codex', 'claude'], 'history_days': 'all'})
        entries = []

        @contextmanager
        def writer(store):
            self.assertIs(store, self.store)
            with antigravity_messages.writer(store) as proof:
                self.assertTrue(store.db.in_transaction)
                entries.append('writer')
                yield proof

        peer_admin.enable_antigravity(self.store, self.store.shared, writer)
        saved = self.store.db.execute('SELECT policy FROM shared_bridge_service WHERE singleton=1').fetchone()[0]
        self.assertEqual(json.loads(saved)['providers'], ['codex', 'claude', 'antigravity'])
        self.assertIsNone(self.store.shared.directory)
        self.store.shared.directory = sentinel
        peer_admin.enable_antigravity(self.store, self.store.shared, writer)
        self.assertEqual(self.store.db.execute('SELECT policy FROM shared_bridge_service WHERE singleton=1').fetchone()[0], saved)
        self.assertIs(self.store.shared.directory, sentinel)
        self.assertEqual(entries, ['writer', 'writer'])
        self.assertFalse(self.store.db.in_transaction)

    def test_unavailable_antigravity_policy_command_keeps_the_existing_http_refusal(self):
        with fixture(antigravity_fixture.AntigravityMessagesTests) as current:
            with current.http_fixture() as (port, _), \
                    patch.object(peer_admin, 'enable_antigravity', side_effect=peer_admin.ReadUnavailable('Fictional policy read unavailable.')):
                status, body = current.http(port, '/antigravity-messages/setup',
                    headers=(('X-Live-Room-Key', 'fictional-owner-key'),))
            self.assertEqual((status, body), (503, 'Antigravity messaging setup unavailable.'))
            self.assertEqual(current.store._rows(), [])


if __name__ == '__main__':
    unittest.main()
