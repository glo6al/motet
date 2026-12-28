"""Delivery facts and joint reads keep distinct ownership and snapshot rules."""
import sqlite3
import threading
import unittest
from unittest.mock import patch

from duplum import delivery_records, joint_records, namespace, owner_protocol, peer_bridge


class MembershipCases(unittest.TestCase):
    def setUp(self):
        self.db = sqlite3.connect(':memory:')
        self.addCleanup(self.db.close)
        peer_bridge.shared_schema(self.db)
        self.db.execute(namespace.FOREIGN_SQL)
        self.db.commit()
        self.lock = threading.RLock()
        self.reads = delivery_records.DeliveryRecords(self.db, self.lock)

    def seed(self, table, ident):
        if table == 'peer_requests':
            self.db.execute('INSERT INTO peer_requests VALUES (?,?,?,?,?,?,?)',
                            ('sender', 'client-' + str(ident), 'target', 'hash', ident, 100, None))
        elif table == 'shared_bridge_requests':
            self.db.execute('INSERT INTO shared_bridge_requests VALUES (?,?,?,?,?,?,?,?,?)',
                            ('shared-' + str(ident), 'x:native', '{}', 'hash', ident, 'credential', 100, None, 'preview'))
        elif table == 'peer_execution':
            self.db.execute('INSERT INTO peer_execution VALUES (?,?,?,?,?,?)',
                            (ident, 'x:native', 100, 'completed', 'captured', '{}'))
        elif table == 'peer_execution_events':
            self.db.execute('INSERT INTO peer_execution_events VALUES (?,?,?,?,?,?,?,?,?)',
                            ('event-' + str(ident), ident, 'completed', '', 100, None, 'running', 'completed', 'hash'))
        elif table == 'peer_reply_admissions':
            self.db.execute('INSERT INTO peer_reply_admissions VALUES (?,?)', (ident, 'hash'))
        else:
            self.fail('Unexpected fixture table.')

    def test_every_delivery_column_is_a_fact_without_a_host_payload(self):
        expected = frozenset({'peer_requests', 'shared_bridge_requests', 'peer_execution',
                              'peer_execution_events', 'peer_reply_admissions'})
        for table in expected:
            self.seed(table, 'shared-id')
        self.db.execute('DROP TABLE requests')
        self.db.commit()
        self.assertEqual(self.reads.delivery_membership(('shared-id', 'absent')), {
            'shared-id': {'class': None, 'tables': expected},
            'absent': {'class': None, 'tables': frozenset()}})

    def test_permanent_foreign_ids_are_facts_not_delivery_rejection(self):
        self.db.execute('INSERT INTO foreign_ids VALUES (?,?)', ('burned', 'attachment'))
        self.db.execute('INSERT INTO foreign_ids VALUES (?,?)', ('opaque', 'future-class'))
        self.db.execute('INSERT INTO requests VALUES (?,?)', ('burned', 'not decoded'))
        self.db.commit()
        self.assertEqual(self.reads.delivery_membership(('burned', 'opaque')), {
            'burned': {'class': 'attachment', 'tables': frozenset()},
            'opaque': {'class': 'future-class', 'tables': frozenset()}})

    def test_owner_admission_membership_is_optional_and_reads_its_id(self):
        self.assertEqual(self.reads.delivery_membership(('owner',))['owner']['tables'], frozenset())
        owner_protocol.initialize(self.db)
        self.db.execute('INSERT INTO owner_admissions VALUES (?,?,?,?,?)', ('owner', 'hash', 'accepted', 100, 1))
        self.db.commit()
        self.assertEqual(self.reads.delivery_membership(('owner',))['owner'],
                         {'class': None, 'tables': frozenset({'owner_admissions'})})

    def test_sqlite_left_column_affinity_and_opaque_input_keys_are_preserved(self):
        self.seed('peer_reply_admissions', '7')
        self.seed('peer_execution', b'binary')
        self.db.execute('INSERT INTO foreign_ids VALUES (?,?)', ('8', 'attachment'))
        self.db.commit()
        result = self.reads.delivery_membership(iter((7, '7', b'binary', 'binary', 8, None, 7)))
        self.assertEqual(set(result), {7, '7', b'binary', 'binary', 8, None})
        self.assertEqual(result[7]['tables'], frozenset({'peer_reply_admissions'}))
        self.assertEqual(result['7'], result[7])
        self.assertEqual(result[b'binary']['tables'], frozenset({'peer_execution'}))
        self.assertEqual(result['binary']['tables'], frozenset())
        self.assertEqual(result[8]['class'], 'attachment')
        self.assertEqual(result[None], {'class': None, 'tables': frozenset()})

    def test_bounded_batches_consume_a_generator_once_and_keep_each_answer(self):
        for number in range(65):
            self.seed('peer_reply_admissions', str(number))
        self.db.commit()
        trace, yielded = [], []
        def ids():
            for number in range(65):
                yielded.append(number)
                yield str(number)
        self.db.set_trace_callback(trace.append)
        try:
            result = self.reads.delivery_membership(ids())
        finally:
            self.db.set_trace_callback(None)
        self.assertEqual(yielded, list(range(65)))
        self.assertEqual(set(result), {str(number) for number in range(65)})
        self.assertTrue(all(value['tables'] == frozenset({'peer_reply_admissions'}) for value in result.values()))
        self.assertEqual(sum(sql.startswith('WITH wanted') for sql in trace), 2)

    def test_missing_delivery_or_foreign_ledger_never_means_absent(self):
        for table in ('peer_requests', 'shared_bridge_requests', 'peer_execution',
                      'peer_execution_events', 'peer_reply_admissions', 'foreign_ids'):
            declaration = self.db.execute('SELECT sql FROM sqlite_master WHERE name=?', (table,)).fetchone()[0]
            with self.subTest(table=table):
                self.db.execute('DROP TABLE ' + table)
                self.db.commit()
                try:
                    with self.assertRaises(sqlite3.OperationalError):
                        self.reads.delivery_membership(('absent',))
                finally:
                    self.db.execute(declaration)
                    self.db.commit()

    def test_delivery_read_never_reads_host_content_or_owns_a_transaction(self):
        self.seed('peer_reply_admissions', 'kept')
        self.db.commit()
        self.db.execute('BEGIN')
        self.db.execute('INSERT INTO requests VALUES (?,?)', ('host-only', 'private body'))
        calls = []
        def authorize(action, table, column, database, source):
            calls.append((action, table, column))
            if action == sqlite3.SQLITE_READ and table == 'requests':
                return sqlite3.SQLITE_DENY
            if (action == sqlite3.SQLITE_READ and table == 'shared_bridge_requests'
                    and column != 'transport_id'):
                return sqlite3.SQLITE_DENY
            if action in (sqlite3.SQLITE_INSERT, sqlite3.SQLITE_UPDATE, sqlite3.SQLITE_DELETE,
                          sqlite3.SQLITE_TRANSACTION, sqlite3.SQLITE_SAVEPOINT):
                return sqlite3.SQLITE_DENY
            return sqlite3.SQLITE_OK
        self.db.set_authorizer(authorize)
        try:
            found = self.reads.delivery_membership(('kept', 'host-only'))
            self.assertEqual(found['kept']['tables'], frozenset({'peer_reply_admissions'}))
            self.assertEqual(found['host-only']['tables'], frozenset())
            self.assertTrue(self.db.in_transaction)
        finally:
            self.db.set_authorizer(lambda *args: sqlite3.SQLITE_OK)
        self.db.rollback()
        self.assertIsNone(self.db.execute('SELECT 1 FROM requests WHERE id=?', ('host-only',)).fetchone())
        self.assertFalse(any(action == sqlite3.SQLITE_READ and table == 'requests' for action, table, _ in calls))

    def test_namespace_delivery_wrapper_uses_one_existing_lock_and_named_read(self):
        events = []
        class Lock:
            def __enter__(self):
                events.append('enter')
                return self
            def __exit__(self, *args):
                events.append('exit')
        lock = Lock()
        expected = {'id': {'class': 'opaque', 'tables': frozenset({'peer_execution'})}}
        def read(view, ids):
            self.assertIs(view.db, self.db)
            self.assertIs(view.lock, lock)
            self.assertEqual(tuple(ids), ('id',))
            self.assertEqual(events, ['enter'])
            return expected
        with patch.object(delivery_records.DeliveryRecords, 'delivery_membership', read):
            self.assertIs(namespace.Namespace(self.db, lock).delivery_membership(('id',)), expected)
        self.assertEqual(events, ['enter', 'exit'])


class JointCases(unittest.TestCase):
    setUp = MembershipCases.setUp
    seed = MembershipCases.seed

    def test_joint_object_has_only_the_two_named_reads_and_construction_has_no_io(self):
        kind = joint_records.JointRecords
        self.assertEqual({name for name in vars(kind) if not name.startswith('_') and callable(getattr(kind, name))},
                         {'protected_payload', 'namespace_membership', 'reserved', 'lifecycle_protocol_payloads'})
        marker = object()
        with patch.object(threading, 'RLock', side_effect=AssertionError('No replacement lock.')), \
                patch.object(sqlite3, 'connect', side_effect=AssertionError('No database open.')), \
                patch('builtins.open', side_effect=AssertionError('No file open.')):
            value = kind(marker)
        self.assertIs(value.db, marker)
        self.assertFalse(hasattr(value, 'lock'))

    def test_joint_namespace_keeps_request_membership_without_guessing_or_refusing(self):
        self.seed('peer_reply_admissions', 'overlap')
        self.db.execute('INSERT INTO requests VALUES (?,?)', ('overlap', 'body is not decoded'))
        self.db.execute('INSERT INTO requests VALUES (?,?)', ('ordinary-owner', '{}'))
        self.db.execute('INSERT INTO foreign_ids VALUES (?,?)', ('burned', 'attachment'))
        self.db.commit()
        self.assertEqual(joint_records.JointRecords(self.db).namespace_membership(
            ('overlap', 'ordinary-owner', 'burned')), {
                'overlap': {'class': None, 'tables': frozenset({'requests', 'peer_reply_admissions'})},
                'ordinary-owner': {'class': None, 'tables': frozenset({'requests'})},
                'burned': {'class': 'attachment', 'tables': frozenset()}})

    def test_joint_namespace_wrapper_keeps_the_old_route_and_lock(self):
        expected = {'id': {'class': None, 'tables': frozenset({'requests'})}}
        def read(view, ids):
            self.assertTrue(self.lock._is_owned())
            self.assertIs(view.db, self.db)
            self.assertEqual(tuple(ids), ('id',))
            return expected
        with patch.object(joint_records.JointRecords, 'namespace_membership', read):
            self.assertIs(namespace.Namespace(self.db, self.lock).lookup(('id',)), expected)

    def test_protected_body_and_classification_are_one_raw_sql_snapshot(self):
        self.db.executemany('INSERT INTO requests VALUES (?,?)',
                            (('clear', b'opaque-body'), ('protected', 'never selected')))
        self.db.commit()
        state = "CASE WHEN candidate.id='protected' THEN 1 ELSE 0 END"
        trace = []
        self.db.set_trace_callback(trace.append)
        try:
            reads = joint_records.JointRecords(self.db)
            self.assertEqual(reads.protected_payload('clear', state), (0, b'opaque-body'))
            self.assertEqual(reads.protected_payload('protected', state), (1, None))
            self.assertEqual(reads.protected_payload('absent', state), (0, None))
        finally:
            self.db.set_trace_callback(None)
        self.assertEqual(len(trace), 3)
        self.assertTrue(all(sql.startswith('WITH selected AS (') for sql in trace))
        self.assertFalse(self.db.in_transaction)

    def test_joint_reads_do_not_commit_rollback_or_translate_database_errors(self):
        failure = sqlite3.OperationalError('Fictional unavailable snapshot.')
        class Unavailable:
            def execute(self, *args):
                raise failure
        reads = joint_records.JointRecords(Unavailable())
        for call in (lambda: reads.namespace_membership(('id',)),
                     lambda: reads.protected_payload('id', '0')):
            with self.subTest(call=call), self.assertRaises(sqlite3.OperationalError) as caught:
                call()
            self.assertIs(caught.exception, failure)
        self.db.execute('BEGIN')
        self.db.execute('INSERT INTO requests VALUES (?,?)', ('uncommitted', 'body'))
        reads = joint_records.JointRecords(self.db)
        self.assertEqual(reads.protected_payload('uncommitted', '0'), (0, 'body'))
        self.assertIn('requests', reads.namespace_membership(('uncommitted',))['uncommitted']['tables'])
        self.assertTrue(self.db.in_transaction)
        self.db.rollback()
        self.assertIsNone(self.db.execute('SELECT 1 FROM requests WHERE id=?', ('uncommitted',)).fetchone())


if __name__ == '__main__':
    unittest.main()
