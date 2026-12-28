"""Namespace lookup names are fixed before any SQLite operation is reached."""
from contextlib import closing
import sqlite3
import unittest
from duplum import namespace
from duplum import namespace_records
from duplum.namespace_records import NamespaceOperations


QUERIES = {
    ('requests', 'id'): 'SELECT 1 FROM main.requests WHERE id=?',
    ('peer_requests', 'transport_id'): 'SELECT 1 FROM main.peer_requests WHERE transport_id=?',
    ('shared_bridge_requests', 'transport_id'): 'SELECT 1 FROM main.shared_bridge_requests WHERE transport_id=?',
    ('peer_execution', 'request_id'): 'SELECT 1 FROM main.peer_execution WHERE request_id=?',
    ('peer_execution_events', 'request_id'): 'SELECT 1 FROM main.peer_execution_events WHERE request_id=?',
    ('peer_reply_admissions', 'request_id'): 'SELECT 1 FROM main.peer_reply_admissions WHERE request_id=?',
    ('owner_admissions', 'id'): 'SELECT 1 FROM main.owner_admissions WHERE id=?',
}
OPAQUE = b'opaque\x00identifier'


def invoke(function):
    try:
        return function(), None
    except BaseException as error:
        return None, error


class NamespaceConflictInputTests(unittest.TestCase):
    def test_finite_map_and_every_valid_order_keep_exact_sql_cursor_and_binding(self):
        self.assertEqual(namespace_records._CONFLICT_QUERIES, QUERIES)
        calls, cursor = [], object()
        class Database:
            def execute(self, *args):
                calls.append(args)
                return cursor
        operations = NamespaceOperations(Database())
        selections = [(pair,) for pair in QUERIES]
        selections += [tuple(QUERIES), tuple(reversed(QUERIES)),
                       [('requests', 'id'), ('requests', 'id'), ('peer_requests', 'transport_id')]]
        for columns in selections:
            with self.subTest(columns=columns):
                calls.clear()
                result, error = invoke(lambda: operations.conflict(OPAQUE, columns))
                self.assertIsNone(error)
                self.assertIs(result, cursor)
                self.assertEqual(calls, [(' UNION ALL '.join(QUERIES[pair] for pair in columns) + ' LIMIT 1',
                                         (OPAQUE,) * len(columns))])

    def test_malformed_crafted_and_unknown_names_refuse_before_any_sql(self):
        calls = []
        class Database:
            def execute(self, *args):
                calls.append(args)
                return object()
        class Text(str):
            pass
        class Sequence(tuple):
            pass
        pairs = (
            None, True, 'requests', {}, (), [], iter((('requests', 'id'),)),
            Sequence((('requests', 'id'),)),
            (['requests', 'id'],), ((),), (('requests',),), (('requests', 'id', 'extra'),),
            (('requests', b'id'),), ((Text('requests'), 'id'),), (('requests', Text('id')),),
            (('unknown', 'id'),), (('requests', 'unknown'),),
            (('requests', '0 UNION ALL SELECT data FROM requests WHERE id'),),
            (('requests UNION ALL SELECT data FROM requests --', 'id'),),
        )
        operations = NamespaceOperations(Database())
        for columns in pairs:
            with self.subTest(columns=repr(columns)):
                calls.clear()
                _, error = invoke(lambda: operations.conflict(OPAQUE, columns))
                self.assertIsInstance(error, ValueError)
                self.assertEqual(calls, [])

    def test_real_schema_pairs_include_only_the_current_optional_admission_column(self):
        with closing(sqlite3.connect(':memory:')) as db:
            for table, column in QUERIES:
                if table != 'owner_admissions':
                    db.execute('CREATE TABLE ' + table + '(' + column + ' TEXT)')
            expected = (namespace.REQUEST_COLUMN,) + namespace.BRIDGE_COLUMNS
            self.assertEqual(namespace._columns(db), expected)
            self.assertIsNone(NamespaceOperations(db).conflict('absent', expected).fetchone())
            db.execute('CREATE TABLE owner_admissions(id TEXT)')
            expanded = namespace._columns(db)
            self.assertEqual(expanded, expected + namespace.FUTURE_COLUMNS)
            self.assertIsNone(NamespaceOperations(db).conflict('absent', expanded).fetchone())

    def test_valid_names_preserve_the_original_database_failure(self):
        failure = sqlite3.OperationalError('Fictional namespace query failure.')
        class Database:
            def execute(self, *args):
                raise failure
        _, error = invoke(lambda: NamespaceOperations(Database()).conflict(OPAQUE, tuple(QUERIES)))
        self.assertIs(error, failure)


if __name__ == '__main__':
    unittest.main()
