"""Purpose-specific provider statements and existing progress savepoint boundaries."""
from contextlib import ExitStack
import importlib.util
from pathlib import Path
import sqlite3
import sys
import unittest
from unittest.mock import patch
import uuid
from duplum import antigravity_delivery as adapter, delivery_records, peer_bridge, peer_lifecycle, peer_progress


def sibling(stem):
    spec = importlib.util.spec_from_file_location('_provider_storage_' + stem, Path(__file__).with_name(stem + '.py'))
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


fixtures = sibling('test_antigravity_delivery')


class StatementCases(unittest.TestCase):
    def test_provider_queries_keep_exact_statements_bindings_and_raw_rows(self):
        marker, calls = object(), []
        class Cursor:
            def fetchone(self):
                return marker
        class Connection:
            def execute(self, sql, parameters=()):
                calls.append((sql, parameters))
                return Cursor()
        view = delivery_records.DeliveryRecords._borrowed(Connection())
        ident = object()
        cases = (
            ('progress_execution', (ident,), 'SELECT agent,created,execution,capture,evidence FROM peer_execution WHERE request_id=?', (ident,)),
            ('codex_shared_client', (ident,), 'SELECT client_id FROM shared_bridge_requests WHERE transport_id=?', (ident,)),
            ('shared_envelope_key', (), 'SELECT ledger_key FROM shared_bridge_service WHERE singleton=1', ()),
            ('codex_legacy_envelope', (ident,), 'SELECT sender,target,payload_hash FROM peer_requests WHERE transport_id=?', (ident,)),
            ('antigravity_claim_definition', (ident,), 'SELECT type,sql FROM main.sqlite_master WHERE name=? COLLATE NOCASE', (ident,)),
            ('antigravity_claim_shadow', (ident,), 'SELECT 1 FROM temp.sqlite_master WHERE name=? COLLATE NOCASE OR tbl_name=? COLLATE NOCASE', (ident, ident)),
            ('antigravity_claim_triggers', (ident,), "SELECT 1 FROM main.sqlite_master WHERE type='trigger' AND tbl_name=? COLLATE NOCASE", (ident,)),
            ('antigravity_peer_claim', (ident,), 'SELECT credential_id,launched FROM shared_bridge_requests WHERE transport_id=?', (ident,)),
            ('antigravity_claim_result', (ident,), 'SELECT token,result FROM antigravity_message_claims WHERE id=?', (ident,)),
        )
        for method, arguments, sql, bindings in cases:
            with self.subTest(method=method):
                calls.clear()
                try:
                    found = getattr(view, method)(*arguments)
                except Exception as error:
                    self.fail('The named query changed its result: ' + type(error).__name__)
                self.assertIs(found, marker)
                self.assertEqual(calls, [(sql, bindings)])

    def test_provider_writes_and_savepoints_return_exact_cursor_without_another_statement(self):
        cursor, calls = object(), []
        class Connection:
            def execute(self, sql, parameters=()):
                calls.append((sql, parameters))
                return cursor
        view = delivery_records.DeliveryRecords._borrowed(Connection())
        cases = (
            ('progress_savepoint', ('fictional_point',), 'SAVEPOINT fictional_point', ()),
            ('progress_release', ('fictional_point',), 'RELEASE SAVEPOINT fictional_point', ()),
            ('progress_rollback', ('fictional_point',), 'ROLLBACK TO SAVEPOINT fictional_point', ()),
            ('create_antigravity_claims', (), 'CREATE TABLE antigravity_message_claims (id TEXT PRIMARY KEY, token TEXT NOT NULL, result TEXT)', ()),
            ('antigravity_launch', (100.25, 'id'), 'UPDATE shared_bridge_requests SET launched=? WHERE transport_id=?', (100.25, 'id')),
            ('antigravity_insert_claim', ('id', 'opaque-token'), 'INSERT INTO antigravity_message_claims VALUES (?,?,NULL)', ('id', 'opaque-token')),
            ('antigravity_record_result', ('unknown', 'id'), 'UPDATE antigravity_message_claims SET result=? WHERE id=?', ('unknown', 'id')),
        )
        for method, arguments, sql, bindings in cases:
            with self.subTest(method=method):
                calls.clear()
                try:
                    found = getattr(view, method)(*arguments)
                except Exception as error:
                    self.fail('The named boundary changed its result: ' + type(error).__name__)
                self.assertIs(found, cursor)
                self.assertEqual(calls, [(sql, bindings)])

        calls.clear()
        replacement = 'CREATE TABLE fictional_claims (value TEXT)'
        with patch.object(adapter, 'SCHEMA', replacement):
            self.assertIs(view.create_antigravity_claims(), cursor)
        self.assertEqual(calls, [(replacement, ())])

    def test_all_provider_operations_propagate_the_same_database_error_instance(self):
        error = sqlite3.OperationalError('Fictional unavailable statement.')
        class Connection:
            def execute(self, *args):
                raise error
        view = delivery_records.DeliveryRecords._borrowed(Connection())
        cases = {'progress_execution': ('id',), 'progress_savepoint': ('point',), 'progress_release': ('point',),
                 'progress_rollback': ('point',), 'codex_shared_client': ('id',), 'shared_envelope_key': (),
                 'codex_legacy_envelope': ('id',), 'antigravity_claim_definition': ('table',),
                 'antigravity_claim_shadow': ('table',), 'antigravity_claim_triggers': ('table',),
                 'create_antigravity_claims': (), 'antigravity_peer_claim': ('id',),
                 'antigravity_launch': (1, 'id'), 'antigravity_insert_claim': ('id', 'token'),
                 'antigravity_claim_result': ('id',), 'antigravity_record_result': ('unknown', 'id')}
        for method, arguments in cases.items():
            with self.subTest(method=method), self.assertRaises(sqlite3.OperationalError) as caught:
                getattr(view, method)(*arguments)
            self.assertIs(caught.exception, error)

    def test_savepoint_release_and_rollback_keep_the_existing_outer_transaction_rules(self):
        with sqlite3.connect(':memory:') as db:
            db.execute('CREATE TABLE fictional (value TEXT)')
            view = delivery_records.DeliveryRecords._borrowed(db)
            view.progress_savepoint('fictional_point')
            self.assertTrue(db.in_transaction)
            db.execute('INSERT INTO fictional VALUES (?)', ('discard',))
            view.progress_rollback('fictional_point')
            self.assertEqual(db.execute('SELECT * FROM fictional').fetchall(), [])
            self.assertTrue(db.in_transaction)
            view.progress_release('fictional_point')
            self.assertFalse(db.in_transaction)
            db.execute('BEGIN')
            view.progress_savepoint('fictional_point')
            db.execute('INSERT INTO fictional VALUES (?)', ('outer',))
            view.progress_release('fictional_point')
            self.assertTrue(db.in_transaction)
            db.rollback()
            self.assertEqual(db.execute('SELECT * FROM fictional').fetchall(), [])

    def test_progress_snapshot_calls_named_execution_read_after_real_admission_validation(self):
        with sqlite3.connect(':memory:') as db:
            peer_bridge.shared_schema(db)
            identity, agent = str(uuid.uuid4()), 'x:' + str(uuid.uuid4())
            row = dict(request_id=identity, agent=agent, created=100, origin='peer', bridge_version=2,
                       runtime='codex', launched=True, state='queued', error='', reply='', bound_turn='fictional-turn')
            db.execute('INSERT INTO shared_bridge_requests VALUES (?,?,?,?,?,?,?,?,?)',
                       (str(uuid.uuid4()), agent, '{}', 'hash', identity, 'credential', 100, 101, 'preview'))
            peer_lifecycle.reconcile(db, row)
            db.commit()
            original, seen = delivery_records.DeliveryRecords.progress_execution, []
            def read(view, ident):
                self.assertIs(view.db, db)
                self.assertEqual(ident, identity)
                seen.append(ident)
                return original(view, ident)
            with patch.object(delivery_records.DeliveryRecords, 'progress_execution', read):
                snapshot = peer_progress._snapshot(db, identity)
            self.assertEqual(seen, [identity])
            self.assertEqual(snapshot[0][:2], (agent, 100.0))
            self.assertFalse(db.in_transaction)


class AdapterCases(unittest.TestCase):
    setUp = fixtures.DeliveryTests.setUp
    service = fixtures.DeliveryTests.service
    claim = fixtures.DeliveryTests.claim

    def test_constructor_schema_queries_and_creation_keep_the_original_writer_context(self):
        names = ('antigravity_claim_definition', 'antigravity_claim_shadow', 'antigravity_claim_triggers', 'create_antigravity_claims')
        seen = []
        with ExitStack() as stack:
            for name in names:
                original = getattr(delivery_records.DeliveryRecords, name)
                def call(view, *args, original=original, name=name):
                    self.assertIs(view.db, self.db)
                    self.assertTrue(self.lock._is_owned())
                    self.assertTrue(self.db.in_transaction)
                    seen.append(name)
                    return original(view, *args)
                stack.enter_context(patch.object(delivery_records.DeliveryRecords, name, call))
            self.service()
        self.assertEqual(seen, list(names[:3]) * 2 + [names[3]])
        self.assertFalse(self.db.in_transaction)
        self.assertFalse(self.proof.eligible)

    def test_real_report_routes_lookup_and_update_inside_the_existing_writer(self):
        service, request_id, _ = self.claim()
        names = ('antigravity_claim_result', 'antigravity_record_result')
        seen = []
        with ExitStack() as stack:
            for name in names:
                original = getattr(delivery_records.DeliveryRecords, name)
                def call(view, *args, original=original, name=name):
                    self.assertIs(view.db, self.db)
                    self.assertTrue(self.lock._is_owned())
                    self.assertTrue(self.db.in_transaction)
                    seen.append(name)
                    return original(view, *args)
                stack.enter_context(patch.object(delivery_records.DeliveryRecords, name, call))
            service.report(request_id, 'a' * 64, 'unknown')
        self.assertEqual(seen, list(names))
        self.assertFalse(self.db.in_transaction)
        self.assertEqual(self.db.execute('SELECT result FROM antigravity_message_claims').fetchone(), ('unknown',))
        self.assertEqual(self.requests.saves[-1][0]['state'], 'unknown')


if __name__ == '__main__':
    unittest.main()
