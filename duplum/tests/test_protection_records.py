"""Typed protection delegates policy; payload reads retain physical cells."""
from contextlib import closing
import importlib.util
from pathlib import Path
import sqlite3
import unittest
from unittest.mock import patch

from duplum import protection, storage_access
from duplum.move_records import MoveInspectionOperations


TYPE_SQL = ("CASE typeof(data) WHEN 'null' THEN 0 WHEN 'text' THEN 1 "
            "WHEN 'blob' THEN 2 WHEN 'integer' THEN 3 WHEN 'real' THEN 4 END")
CELL_SQL = 'SELECT ' + TYPE_SQL + ',CAST(data AS BLOB) FROM main.requests WHERE requests.id=?'
CELLS_SQL = 'SELECT id,' + TYPE_SQL + ',CAST(data AS BLOB) FROM main.requests'


def checker():
    path = Path(__file__).with_name('test_delivery_storage_contract.py')
    spec = importlib.util.spec_from_file_location('payload_contract_checker', path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


class PayloadRecordTests(unittest.TestCase):
    def test_public_surface_and_passive_construction_are_exact(self):
        self.assertEqual({name for name, value in vars(protection.PayloadRecords).items()
                          if not name.startswith('_') and callable(value)}, {'cell', 'cells', 'encoding'})
        self.assertEqual(protection.PayloadRecords.__slots__, ('db',))
        self.assertEqual({name for name, value in vars(protection.HostProtectionOperation).items()
                          if not name.startswith('_') and callable(value)}, {'classified_rows'})
        marker = object()
        with patch.object(sqlite3, 'connect', side_effect=AssertionError('No opener.')), \
                patch('builtins.open', side_effect=AssertionError('No file access.')):
            records = protection.PayloadRecords(marker)
        self.assertIs(records.db, marker)

    def test_exact_statements_bind_the_id_and_preserve_rows_and_raw_cursor(self):
        calls, row, cursor = [], (1, b'fictional'), object()
        class Result:
            def fetchone(self):
                return row
        class Database:
            def execute(self, *args):
                calls.append(args)
                return cursor if args[0] == CELLS_SQL else Result()
            def commit(self):
                raise AssertionError('The caller commits.')
            def rollback(self):
                raise AssertionError('The caller rolls back.')
        records = protection.PayloadRecords(Database())
        ident = b"opaque\x00' OR 1"
        self.assertIs(records.cell(ident), row)
        self.assertEqual(calls, [(CELL_SQL, (ident,))])
        calls.clear()
        self.assertIs(records.cells(), cursor)
        self.assertEqual(calls, [(CELLS_SQL,)])
        calls.clear()
        self.assertEqual(records.encoding(), row[0])
        self.assertEqual(calls, [('PRAGMA encoding',)])

    def test_cell_reads_capture_type_and_raw_bytes_in_one_main_statement(self):
        with closing(sqlite3.connect(':memory:')) as db:
            db.execute('CREATE TABLE requests (id TEXT PRIMARY KEY,data)')
            db.executemany('INSERT INTO requests VALUES (?,?)',
                           [('null', None), ('text', 'Fictional \u03c0'), ('blob', b'\x00\xff'), ('integer', 17), ('real', 1.25)])
            db.execute("INSERT INTO requests VALUES ('damaged',CAST(x'ff' AS TEXT))")
            db.execute('CREATE TEMP TABLE requests (id TEXT PRIMARY KEY,data)')
            db.execute("INSERT INTO temp.requests VALUES ('text','Wrong temporary body')")
            db.commit()
            records = protection.PayloadRecords(db)
            expected = {'null': (0, None), 'text': (1, 'Fictional \u03c0'.encode('utf-8')),
                        'blob': (2, b'\x00\xff'), 'integer': (3, b'17'), 'real': (4, b'1.25'), 'damaged': (1, b'\xff')}
            statements = []
            db.set_trace_callback(statements.append)
            try:
                for ident, cell in expected.items():
                    with self.subTest(ident=ident):
                        statements.clear()
                        self.assertEqual(records.cell(ident), cell)
                        self.assertEqual(len(statements), 1)
                        self.assertTrue(statements[0].startswith('SELECT '))
                statements.clear()
                self.assertIsNone(records.cell('absent'))
                self.assertEqual(len(statements), 1)
                statements.clear()
                self.assertEqual({ident: (code, raw) for ident, code, raw in records.cells()}, expected)
                self.assertEqual(statements, [CELLS_SQL])
                self.assertFalse(db.in_transaction)
            finally:
                db.set_trace_callback(None)

    def test_encoding_reports_the_database_without_reencoding_the_cell(self):
        for encoding, codec in [('UTF-8', 'utf-8'), ('UTF-16le', 'utf-16le'), ('UTF-16be', 'utf-16be')]:
            with self.subTest(encoding=encoding), closing(sqlite3.connect(':memory:')) as db:
                db.execute("PRAGMA encoding='" + encoding + "'")
                db.execute('CREATE TABLE requests (id TEXT,data)')
                db.execute('INSERT INTO requests VALUES (?,?)', ('text', 'Fictional \u03c0'))
                db.commit()
                records = protection.PayloadRecords(db)
                self.assertEqual(records.encoding(), encoding)
                self.assertEqual(records.cell('text'), (1, 'Fictional \u03c0'.encode(codec)))
                self.assertFalse(db.in_transaction)

    def test_errors_keep_the_original_database_exception(self):
        failure = sqlite3.OperationalError('Fictional payload read failure.')
        class Database:
            def execute(self, *args):
                raise failure
        records = protection.PayloadRecords(Database())
        for name, args in [('cell', ('id',)), ('cells', ()), ('encoding', ())]:
            with self.subTest(name=name), self.assertRaises(sqlite3.OperationalError) as refused:
                getattr(records, name)(*args)
            self.assertIs(refused.exception, failure)

    def test_typed_projection_preserves_database_cursor_and_failure(self):
        marker, cursor, calls = object(), object(), []
        class FixtureProtection(protection.HostProtectionOperation):
            def classified_rows(self, db):
                calls.append(db)
                return cursor
        self.assertIs(MoveInspectionOperations(marker).classified_payloads(FixtureProtection()), cursor)
        self.assertEqual(calls, [marker])
        failure = sqlite3.OperationalError('Fictional host protection failure.')
        class Unavailable(protection.HostProtectionOperation):
            def classified_rows(self, db):
                raise failure
        with self.assertRaises(sqlite3.OperationalError) as refused:
            MoveInspectionOperations(marker).classified_payloads(Unavailable())
        self.assertIs(refused.exception, failure)

    def test_projection_refuses_expression_and_duck_types_before_database_use(self):
        class Database:
            def execute(self, *args):
                raise AssertionError('A refused operation cannot query.')
        class Duck:
            def classified_rows(self, db):
                raise AssertionError('A duck operation cannot run.')
        records = MoveInspectionOperations(Database())
        for value in (None, '0', object(), Duck(), lambda db: ()):
            with self.subTest(kind=type(value).__name__), self.assertRaises(TypeError):
                records.classified_payloads(value)
        with self.assertRaises(NotImplementedError):
            records.classified_payloads(protection.HostProtectionOperation())

    def test_only_three_named_payload_readers_and_one_typed_wrapper_are_declared(self):
        expected = {('duplum/src/duplum/protection.py', 'PayloadRecords.' + name)
                    for name in ('cell', 'cells', 'encoding')}
        self.assertEqual(storage_access.PROTECTION_IMPLEMENTATION_READERS, expected)
        wrapper = ('duplum/src/duplum/move_records.py', 'MoveInspectionOperations.classified_payloads')
        self.assertIn(wrapper, storage_access.CLOSED_READERS)
        self.assertEqual(storage_access.CLOSED_CALLS[wrapper], {'isinstance', 'TypeError', 'protection.classified_rows'})
        self.assertEqual(storage_access.CLOSED_CALLS['src/officer_messaging.py', 'MessagingStore._peer_payload'],
                         {'self._attachment_reservation_sql', 'JointRecords', 'JointRecords().protected_payload',
                          'self.host_protection.point'})
        source = Path(protection.__file__).read_text(encoding='utf-8')
        filename = 'duplum/src/duplum/protection.py'
        options = dict(remaining={}, implementation=expected, closed=set(), allowed_calls={})
        check = checker()
        self.assertEqual(check.check_storage_access({filename: source}, **options), [])
        changed = source + '\ndef unlisted(db):\n    return db.execute("SELECT data FROM requests")\n'
        self.assertIn('unclassified_raw_access', {kind for kind, _ in check.check_storage_access({filename: changed}, **options)})

    def test_payload_reader_calls_belong_to_exact_host_operations(self):
        expected = {('src/host_protection.py', 'HostProtection.__init__'): (
                        'PayloadRecords(self.views.host.db).encoding()', 'PayloadRecords(self.views.bridge.db).encoding()'),
                    ('src/host_protection.py', 'HostProtection.point'): (
                        'PayloadRecords(self.views.bridge.db).cell(key)',
                        'PayloadRecords(self.views.host.db).encoding()', 'PayloadRecords(self.views.bridge.db).encoding()'),
                    ('src/host_protection.py', 'HostProtection.classified_rows'): (
                        'PayloadRecords(self.views.bridge.db).cells()',
                        'PayloadRecords(self.views.host.db).encoding()', 'PayloadRecords(self.views.bridge.db).encoding()')}
        self.assertEqual(storage_access.PAYLOAD_READ_CALLS, expected)
        check = checker()
        for (path, owner), calls in expected.items():
            name = owner.split('.')[-1]
            clean = 'class HostProtection:\n    def ' + name + '(self, key):\n' + ''.join('        ' + call + '\n' for call in calls)
            with self.subTest(owner=owner):
                self.assertEqual(check._payload_read_authority_failures(clean, path), [])
                self.assertIn('payload_read_cardinality', {kind for kind, _ in check._payload_read_authority_failures(
                    clean.replace('        ' + calls[0] + '\n', '        pass\n'), path)})
                self.assertIn('payload_read_cardinality', {kind for kind, _ in check._payload_read_authority_failures(
                    clean + '        ' + calls[0] + '\n', path)})
        for expression in ('PayloadRecords(db).cell(key)', 'PayloadRecords(db).cells()',
                           'PayloadRecords(db).encoding()', 'PayloadRecords',
                           'records.PayloadRecords(db).cell(key)', "getattr(records, 'PayloadRecords')",
                           "records.__dict__['PayloadRecords'](db).cell(key)",
                           "vars(records)['PayloadRecords'](db).cell(key)",
                           "records.__dict__['PayloadRecords']", "vars(records)['PayloadRecords']"):
            source = 'def other(db, key):\n    return ' + expression + '\n'
            with self.subTest(expression=expression):
                self.assertIn('payload_read_authority', {kind for kind, _ in check._payload_read_authority_failures(
                    source, 'duplum/src/duplum/fictional.py')})
                self.assertIn('payload_read_authority', {kind for kind, _ in check.check_storage_access(
                    {'duplum/src/duplum/fictional.py': source}, remaining={}, implementation=set(),
                    closed=set(), allowed_calls={}, include_host=False)})
        alias = 'from duplum.protection import PayloadRecords as Alias\n'
        self.assertIn('payload_read_alias', {kind for kind, _ in check._payload_read_authority_failures(alias, 'duplum/src/duplum/fictional.py')})


if __name__ == '__main__':
    unittest.main()
