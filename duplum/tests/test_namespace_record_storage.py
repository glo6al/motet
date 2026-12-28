"""Permanent-ID statements keep the original planner and reservation boundaries."""
from pathlib import Path
import sqlite3
import tempfile
import threading
import unittest
from unittest.mock import patch

from duplum import namespace
from duplum.namespace_records import NamespaceOperations


OPAQUE = b'opaque\x00value'
COLUMNS = (('requests', 'id'), ('peer_requests', 'transport_id'), ('owner_admissions', 'id'))
CASES = (
    ('tables', (), ("SELECT name FROM main.sqlite_master WHERE type='table'",)),
    ('schema_object', (OPAQUE,), ('SELECT type,sql FROM main.sqlite_master WHERE name=?', (OPAQUE,))),
    ('schema_triggers', ('fixture_',), ("SELECT name,sql FROM main.sqlite_master WHERE type='trigger' "
        'AND substr(name,1,?)=?', (8, 'fixture_'))),
    ('foreign_triggers', (OPAQUE,), ("SELECT 1 FROM main.sqlite_master WHERE type='trigger' AND tbl_name=? LIMIT 1", (OPAQUE,))),
    ('create_foreign_table', (), ('CREATE TABLE foreign_ids (id TEXT PRIMARY KEY NOT NULL, class TEXT NOT NULL)',)),
    ('install_trigger_change', (OPAQUE,), (OPAQUE,)),
    ('existing_class', (OPAQUE,), ('SELECT class FROM main.foreign_ids WHERE id=?', (OPAQUE,))),
    ('conflict', (OPAQUE, COLUMNS), ('SELECT 1 FROM main.requests WHERE id=? UNION ALL '
        'SELECT 1 FROM main.peer_requests WHERE transport_id=? UNION ALL '
        'SELECT 1 FROM main.owner_admissions WHERE id=? LIMIT 1', (OPAQUE,) * 3)),
    ('insert_foreign', (OPAQUE, 'attachment'), ('INSERT INTO main.foreign_ids VALUES (?,?)', (OPAQUE, 'attachment'))),
    ('begin_reservation', (), ('BEGIN IMMEDIATE',)),
)


class NamespacePrimitiveTests(unittest.TestCase):
    def test_statements_keep_exact_sql_opaque_bindings_and_raw_cursor(self):
        calls, cursor = [], object()
        class Database:
            def execute(self, *args):
                calls.append(args)
                return cursor
            def commit(self):
                raise AssertionError('Statement cannot commit.')
            def rollback(self):
                raise AssertionError('Statement cannot roll back.')
        operations = NamespaceOperations(Database())
        for method, args, expected in CASES:
            with self.subTest(method=method):
                calls.clear()
                self.assertIs(getattr(operations, method)(*args), cursor)
                self.assertEqual(calls, [expected])
        columns = tuple(pair for pair in COLUMNS if pair != ('requests', 'id'))
        operations.conflict(OPAQUE, columns)
        self.assertEqual(calls[-1], ('SELECT 1 FROM main.peer_requests WHERE transport_id=? UNION ALL '
                                    'SELECT 1 FROM main.owner_admissions WHERE id=? LIMIT 1', (OPAQUE, OPAQUE)))

    def test_each_statement_preserves_the_original_database_exception(self):
        failure = sqlite3.OperationalError('Fictional namespace statement failure.')
        class Database:
            def execute(self, *args):
                raise failure
        operations = NamespaceOperations(Database())
        for method, args, _ in CASES:
            with self.subTest(method=method):
                with self.assertRaises(sqlite3.OperationalError) as caught:
                    getattr(operations, method)(*args)
                self.assertIs(caught.exception, failure)

    def test_boundaries_return_exact_result_and_propagate_original_error(self):
        result, failure = object(), RuntimeError('Fictional namespace boundary failure.')
        class Database:
            fail = False
            def boundary(self):
                if self.fail:
                    raise failure
                return result
            commit = rollback = boundary
        db = Database()
        for method in ('commit_reservation', 'rollback_reservation'):
            with self.subTest(method=method):
                db.fail = False
                self.assertIs(getattr(NamespaceOperations(db), method)(), result)
                db.fail = True
                with self.assertRaises(RuntimeError) as caught:
                    getattr(NamespaceOperations(db), method)()
                self.assertIs(caught.exception, failure)

    def test_transaction_state_preserves_property_value_access_and_error(self):
        value, failure, calls = object(), RuntimeError('Fictional state failure.'), []
        class Database:
            fail = False
            @property
            def in_transaction(self):
                calls.append('state')
                if self.fail:
                    raise failure
                return value
        db = Database()
        self.assertIs(NamespaceOperations(db).transaction_active(), value)
        self.assertEqual(calls, ['state'])
        db.fail = True
        with self.assertRaises(RuntimeError) as caught:
            NamespaceOperations(db).transaction_active()
        self.assertIs(caught.exception, failure)
        self.assertEqual(calls, ['state', 'state'])

    def test_schema_keeps_public_planner_calls_and_exact_statement_objects_in_order(self):
        first, second, denied_first, denied_second = object(), object(), object(), object()
        calls, changes = [], []
        class Database:
            in_transaction = True
        db = Database()
        def definitions(policy=None, *, include_owner_admissions=False):
            calls.append((policy, include_owner_admissions))
            return {'first': first, 'second': second} if len(calls) == 1 else {'first': denied_first, 'second': denied_second}
        def install(operations, statement):
            self.assertIs(operations.db, db)
            changes.append(statement)
        class Cursor:
            def fetchone(self):
                return None
        policy = {'INSERT': 'fixture', 'UPDATE': 'fixture'}
        with patch.object(namespace, '_tables', return_value={'owner_admissions'}), \
                patch.object(namespace, 'trigger_definitions', side_effect=definitions), \
                patch.object(NamespaceOperations, 'schema_object', return_value=Cursor()), \
                patch.object(NamespaceOperations, 'schema_triggers', return_value=()), \
                patch.object(NamespaceOperations, 'foreign_triggers', return_value=Cursor()), \
                patch.object(NamespaceOperations, 'create_foreign_table', side_effect=lambda: changes.append('table')), \
                patch.object(NamespaceOperations, 'install_trigger_change', new=install):
            namespace.schema(db, policy)
        self.assertEqual(calls, [(policy, True), (None, True)])
        self.assertEqual(changes, ['table', first, second])
        self.assertIs(changes[1], first)
        self.assertIs(changes[2], second)


class NamespaceReservationTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        path = Path(temporary.name) / 'namespace.sqlite3'
        self.db = sqlite3.connect(path, timeout=0)
        self.other = sqlite3.connect(path, timeout=0)
        self.addCleanup(self.other.close)
        self.addCleanup(self.db.close)
        self.db.execute('CREATE TABLE requests (id TEXT PRIMARY KEY,data TEXT)')
        for table, column in namespace.BRIDGE_COLUMNS:
            self.db.execute(f'CREATE TABLE {table} ({column} TEXT)')
        self.db.execute('BEGIN IMMEDIATE')
        namespace.schema(self.db)
        self.db.commit()
        self.pool = namespace.Namespace(self.db, threading.RLock())

    def test_reservation_keeps_immediate_writer_and_commits_visible_to_second_connection(self):
        reserve = namespace.Namespace._reserve
        attempts = []
        def inspect(pool, ident, category, **kwargs):
            self.assertTrue(pool.db.in_transaction)
            try:
                self.other.execute('INSERT INTO peer_execution VALUES (?)', ('contender',))
            except sqlite3.OperationalError:
                attempts.append('locked')
                self.other.rollback()
            else:
                attempts.append('wrote')
                self.other.commit()
            return reserve(pool, ident, category, **kwargs)
        with patch.object(namespace.Namespace, '_reserve', new=inspect):
            self.assertTrue(self.pool.reserve('owned'))
        self.assertEqual(attempts, ['locked'])
        self.assertFalse(self.db.in_transaction)
        self.assertEqual(self.other.execute('SELECT * FROM foreign_ids').fetchall(), [('owned', 'attachment')])
        self.assertFalse(self.pool.reserve('owned'))
        self.assertEqual(self.other.execute('SELECT * FROM foreign_ids').fetchall(), [('owned', 'attachment')])

    def test_base_exception_after_insert_rolls_back_and_releases_second_connection(self):
        class Interrupted(BaseException):
            pass
        failure = Interrupted('Fictional interrupted reservation.')
        def interrupt(pool, ident, category, **kwargs):
            NamespaceOperations(pool.db).insert_foreign(ident, category)
            raise failure
        with patch.object(namespace.Namespace, '_reserve', new=interrupt):
            with self.assertRaises(Interrupted) as caught:
                self.pool.reserve('interrupted')
        self.assertIs(caught.exception, failure)
        self.assertFalse(self.db.in_transaction)
        self.assertEqual(self.other.execute('SELECT * FROM foreign_ids').fetchall(), [])
        self.other.execute('INSERT INTO peer_execution VALUES (?)', ('other',))
        self.other.commit()

    def test_commit_failure_rolls_back_and_preserves_the_original_exception(self):
        failure = sqlite3.OperationalError('Fictional commit failure.')
        db = self.db
        class Connection:
            def __getattr__(self, name):
                return getattr(db, name)
            def commit(self):
                raise failure
        self.pool.db = Connection()
        with self.assertRaises(sqlite3.OperationalError) as caught:
            self.pool.reserve('uncommitted')
        self.assertIs(caught.exception, failure)
        self.assertFalse(self.db.in_transaction)
        self.assertEqual(self.other.execute('SELECT * FROM foreign_ids').fetchall(), [])
        self.other.execute('INSERT INTO peer_execution VALUES (?)', ('other',))
        self.other.commit()

    def test_mixed_conflict_keeps_requests_and_optional_admissions_and_backfill_exception(self):
        self.db.execute('CREATE TABLE owner_admissions (id TEXT PRIMARY KEY)')
        self.db.execute('INSERT INTO requests VALUES (?,?)', ('host', 'kept body'))
        self.db.execute('INSERT INTO owner_admissions VALUES (?)', ('admitted',))
        self.db.commit()
        for ident in ('host', 'admitted'):
            with self.subTest(ident=ident):
                with self.assertRaises(namespace.NamespaceError) as caught:
                    self.pool.reserve(ident)
                self.assertEqual(caught.exception.code, 'namespace_conflict')
        self.db.execute('BEGIN IMMEDIATE')
        self.assertEqual(self.pool.backfill(('host',)), 1)
        self.db.commit()
        self.assertEqual(self.other.execute('SELECT * FROM requests').fetchall(), [('host', 'kept body')])
        self.assertEqual(self.other.execute('SELECT * FROM foreign_ids').fetchall(), [('host', 'attachment')])

    def test_reserve_uses_current_connection_only_after_entering_the_existing_lock(self):
        db = self.db
        old = object()
        class Lock:
            entered = False
            def __enter__(lock):
                lock.entered = True
                self.pool.db = db
            def __exit__(lock, *exc):
                lock.entered = False
        lock = Lock()
        self.pool.db, self.pool.lock = old, lock
        begin = NamespaceOperations.begin_reservation
        def entered(operations):
            self.assertTrue(lock.entered)
            self.assertIs(operations.db, db)
            return begin(operations)
        with patch.object(NamespaceOperations, 'begin_reservation', new=entered):
            self.assertTrue(self.pool.reserve('current'))
        self.assertFalse(lock.entered)
        self.assertEqual(self.other.execute('SELECT * FROM foreign_ids').fetchall(), [('current', 'attachment')])

    def test_all_three_guard_paths_consult_the_named_state_before_downstream_work(self):
        class Cursor:
            def fetchone(self):
                return None
        cases = (
            ('schema', True, False, 'writer_required', lambda: namespace.schema(self.db)),
            ('reserve', False, True, 'transaction_active', lambda: self.pool.reserve('guarded')),
            ('backfill', True, False, 'writer_required', lambda: self.pool.backfill(('guarded',))),
        )
        for name, actual, reported, reason, action in cases:
            with self.subTest(path=name):
                if actual:
                    self.db.execute('BEGIN IMMEDIATE')
                with patch.object(NamespaceOperations, 'transaction_active', return_value=reported) as state, \
                        patch.object(NamespaceOperations, 'begin_reservation'), \
                        patch.object(NamespaceOperations, 'commit_reservation'), \
                        patch.object(namespace.Namespace, '_reserve', return_value=False), \
                        patch.object(namespace, '_tables', return_value=set()), \
                        patch.object(namespace, 'trigger_definitions', return_value={}), \
                        patch.object(NamespaceOperations, 'schema_object', return_value=Cursor()), \
                        patch.object(NamespaceOperations, 'schema_triggers', return_value=()), \
                        patch.object(NamespaceOperations, 'foreign_triggers', return_value=Cursor()), \
                        patch.object(NamespaceOperations, 'create_foreign_table'):
                    with self.assertRaises(namespace.NamespaceError) as caught:
                        action()
                    self.assertEqual(caught.exception.code, reason)
                    state.assert_called_once_with()
                self.db.rollback()

    def test_live_foreign_table_and_columns_remain_patchable_inputs_to_named_operations(self):
        with patch.object(namespace, 'FOREIGN_SQL', 'CREATE TABLE fixture_foreign (id TEXT)'), \
                patch.object(namespace, '_columns', return_value=(('requests', 'id'),)):
            NamespaceOperations(self.db).create_foreign_table()
            self.assertIsNone(NamespaceOperations(self.db).conflict('absent', namespace._columns(self.db)).fetchone())
        self.assertEqual(self.db.execute('SELECT name FROM sqlite_master WHERE name=?', ('fixture_foreign',)).fetchone(),
                         ('fixture_foreign',))


if __name__ == '__main__':
    unittest.main()
