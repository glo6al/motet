"""Storage gate statements borrow the exact original connection and authority."""
from contextlib import closing
import importlib.util
from pathlib import Path
import sqlite3
import sys
import tempfile
import unittest
from unittest.mock import patch

from duplum import storage


def _sibling(stem):
    spec = importlib.util.spec_from_file_location('_storage_operation_' + stem, Path(__file__).with_name(stem + '.py'))
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


fixtures = _sibling('test_storage')
SCHEMA_STATEMENTS = (
    ('set_full_sync', 'PRAGMA ', '.synchronous=FULL'),
    ('synchronous', 'PRAGMA ', '.synchronous'),
    ('journal_mode', 'PRAGMA ', '.journal_mode'),
    ('metadata', 'SELECT id,version,origin,min_reader,state FROM ', '.duplum_meta'),
)
FIXED_STATEMENTS = (
    ('host_application_id', 'PRAGMA main.application_id'),
    ('host_user_version', 'PRAGMA main.user_version'),
    ('tables', "SELECT name FROM sqlite_master WHERE type='table'"),
    ('application_id', 'PRAGMA application_id'),
    ('secure_delete_on', 'PRAGMA secure_delete = ON'),
    ('attach_recovery_scope', "ATTACH DATABASE ':memory:' AS recovery_scope"),
    ('host_schema_count', 'SELECT COUNT(*) FROM main.sqlite_schema'),
    ('partner_schema_count', 'SELECT COUNT(*) FROM duplum.sqlite_schema'),
    ('partner_application_id', 'PRAGMA duplum.application_id'),
)


def statement_cases():
    for name,prefix,suffix in SCHEMA_STATEMENTS:
        for schema in ('main','temp','duplum','unknown_schema'):
            yield name,(schema,),(prefix+schema+suffix,)
    for name,sql in FIXED_STATEMENTS:
        yield name,(),(sql,)
    yield 'set_proof_origin',(137, ),('PRAGMA application_id = 137',)
    uri = b'opaque\x00-uri'
    yield 'attach_partner',(uri,),('ATTACH DATABASE ? AS duplum',(uri,))


class PrimitiveCases(unittest.TestCase):
    def test_every_storage_operation_keeps_the_original_statement_binding_and_raw_cursor(self):
        calls,cursor = [],object()
        class Database:
            def execute(self,*args):
                calls.append(args)
                return cursor
            def commit(self):
                raise AssertionError('No new commit owner.')
            def rollback(self):
                raise AssertionError('No new rollback owner.')
        operations = storage.StorageOperations(Database())
        for name,args,expected in statement_cases():
            with self.subTest(operation=name,args=args):
                calls.clear()
                self.assertIs(getattr(operations,name)(*args),cursor)
                self.assertEqual(calls,[expected])

    def test_every_storage_operation_preserves_the_database_error(self):
        failure = sqlite3.OperationalError('Fictional storage operation failure.')
        class Database:
            def execute(self,*args):
                raise failure
        operations = storage.StorageOperations(Database())
        for name,args,expected in statement_cases():
            with self.subTest(operation=name,args=args):
                with self.assertRaises(sqlite3.OperationalError) as caught:
                    getattr(operations,name)(*args)
                self.assertIs(caught.exception,failure)

    def test_bad_schema_types_keep_the_original_concatenation_error_before_sql(self):
        calls = []
        class Database:
            def execute(self,*args):
                calls.append(args)
        operations = storage.StorageOperations(Database())
        for name,prefix,suffix in SCHEMA_STATEMENTS:
            for schema in (None,17,b'main',object()):
                with self.subTest(operation=name,schema=type(schema).__name__):
                    expected = None
                    try:
                        prefix + schema + suffix
                    except BaseException as error:
                        expected = error
                    caught = None
                    try:
                        getattr(operations,name)(schema)
                    except BaseException as error:
                        caught = error
                    self.assertIsNotNone(caught)
                    self.assertIs(type(caught),type(expected))
                    self.assertEqual(caught.args,expected.args)
        self.assertEqual(calls,[])

    def test_origin_keeps_percent_d_formatting_for_good_and_bad_types(self):
        calls,cursor = [],object()
        class Database:
            def execute(self,*args):
                calls.append(args)
                return cursor
        class Integer:
            def __int__(self):
                return 23
        class Index:
            def __index__(self):
                return 29
        operations = storage.StorageOperations(Database())
        for origin in (True,False,137,-17,3.75,Integer(),Index(),'137',None,object()):
            with self.subTest(origin=type(origin).__name__):
                calls.clear()
                expected_error,expected_sql = None,None
                try:
                    expected_sql = 'PRAGMA application_id = %d' % origin
                except BaseException as error:
                    expected_error = error
                caught,result = None,None
                try:
                    result = operations.set_proof_origin(origin)
                except BaseException as error:
                    caught = error
                if expected_error is None:
                    self.assertIsNone(caught)
                    self.assertIs(result,cursor)
                    self.assertEqual(calls,[(expected_sql,)])
                else:
                    self.assertIs(type(caught),type(expected_error))
                    self.assertEqual(caught.args,expected_error.args)
                    self.assertEqual(calls,[])


class GateCases(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name).resolve()
        self.db = sqlite3.connect(str(self.root/'main.sqlite3'))
        self.addCleanup(self.db.close)

    def test_full_sync_sets_then_reads_every_schema_on_the_existing_connection(self):
        self.db.execute('ATTACH DATABASE ? AS duplum',(str(self.root/'partner.sqlite3'),))
        statements = []
        self.db.set_trace_callback(statements.append)
        try:
            storage._full_sync(self.db,('main','duplum'))
        finally:
            self.db.set_trace_callback(None)
        self.assertEqual(statements,['PRAGMA main.synchronous=FULL','PRAGMA main.synchronous',
                                     'PRAGMA duplum.synchronous=FULL','PRAGMA duplum.synchronous'])
        self.assertFalse(self.db.in_transaction)

    def test_delete_gate_only_reads_and_never_changes_a_retained_wal_mode(self):
        self.assertEqual(self.db.execute('PRAGMA journal_mode=WAL').fetchone(),('wal',))
        statements = []
        self.db.set_trace_callback(statements.append)
        try:
            with self.assertRaises(storage.StorageError) as caught:
                storage._delete_mode(self.db)
        finally:
            self.db.set_trace_callback(None)
        self.assertEqual(caught.exception.kind,'journal_mode')
        self.assertEqual(statements,['PRAGMA main.journal_mode'])
        self.assertEqual(self.db.execute('PRAGMA journal_mode').fetchone(),('wal',))
        self.assertFalse(self.db.in_transaction)

    def test_header_and_metadata_gates_keep_the_original_marker_checks(self):
        origin = 137
        for name,value in storage.encode_host_marker(origin,storage.CURRENT_READER,'split').items():
            self.db.execute('PRAGMA '+name+'=%d' % value)
        marker = storage.read_host_marker(self.db)
        self.assertEqual((marker['origin'],marker['state']),(origin,'split'))
        self.db.execute(storage.META_SQL)
        self.db.execute('INSERT INTO duplum_meta VALUES (1,?,?,?,?)',
                        (storage.FORMAT_VERSION,origin,storage.CURRENT_READER,'split'))
        self.assertEqual(storage._read_meta(self.db),marker)
        for schema in ('temp','unknown_schema',None,17):
            with self.subTest(schema=schema):
                caught = None
                try:
                    storage._read_meta(self.db,schema=schema)
                except BaseException as error:
                    caught = error
                self.assertIsInstance(caught,storage.StorageError)
                self.assertEqual(caught.kind,'marker')
        self.db.rollback()


class EntryCases(unittest.TestCase):
    def fixture(self):
        value = fixtures.StorageTests()
        self.addCleanup(value.doCleanups)
        value.setUp()
        return value

    def assert_closed(self,db):
        with self.assertRaises(sqlite3.ProgrammingError):
            db.execute('SELECT 1')

    def test_proof_initializer_and_opener_use_their_own_connections_and_old_close_route(self):
        fixture = self.fixture()
        initialized = []
        original = storage.StorageOperations.set_proof_origin
        def origin(operations,value):
            initialized.append((operations.db,value))
            return original(operations,value)
        with patch.object(storage.StorageOperations,'set_proof_origin',origin):
            path = fixture.proof()
        self.assertEqual(len(initialized),1)
        self.assert_closed(initialized[0][0])
        seen = []
        original_tables = storage.StorageOperations.tables
        def tables(operations):
            seen.append(operations.db)
            return original_tables(operations)
        with patch.object(storage.StorageOperations,'tables',tables):
            with closing(storage.open_checked(str(path),layout=storage.PROOF_LAYOUT)) as opened:
                self.assertEqual(seen,[opened.db])
                self.assertEqual(opened.origin,initialized[0][1])
                saved = opened.db
        self.assert_closed(saved)
        with closing(storage.open_checked(str(path),layout=storage.PROOF_LAYOUT)):
            pass

    def test_hot_partner_refusal_and_recovery_keep_the_separate_coordinator_connection(self):
        fixture = self.fixture()
        main,partner = fixture.pair()
        fixture.rollback_change(partner,"UPDATE duplum_meta SET state='bogus'")
        with patch.object(storage,'_connect',side_effect=AssertionError('A hot production journal must refuse before SQLite.')):
            with self.assertRaises(storage.StorageError) as refused:
                storage.open_checked(str(fixture.partner))
        self.assertEqual(refused.exception.kind,'recovery')
        connected,used = [],[]
        connect,initialize = storage._connect,storage.StorageOperations.__init__
        def opening(*args,**kwargs):
            db = connect(*args,**kwargs)
            connected.append((args,kwargs,db))
            return db
        def constructed(operations,db):
            used.append(db)
            initialize(operations,db)
        with patch.object(storage,'_connect',opening),patch.object(storage.StorageOperations,'__init__',constructed):
            report = storage.recover(str(fixture.host))
        self.assertEqual(report['state'],'split')
        self.assertEqual(len(connected),1)
        self.assertEqual(Path(connected[0][0][0]),main)
        self.assertTrue(used)
        self.assertTrue(all(db is connected[0][2] for db in used))
        self.assert_closed(connected[0][2])
        self.assertEqual(storage.status(str(fixture.host)),report)
        with closing(storage.open_checked(str(fixture.partner))):
            pass
        with closing(sqlite3.connect(str(partner))) as db:
            self.assertEqual(db.execute('SELECT state FROM duplum_meta').fetchone(),('split',))

    def test_unmarked_hot_host_recovers_alone_without_creating_or_opening_a_partner(self):
        fixture = self.fixture()
        main = fixture.database(fixture.host/storage.HOST_DATABASE)
        fixture.private_bytes(fixture.host/storage.HOST_LOCK,b'')
        fixture.rollback_change(main,'UPDATE requests SET value=1')
        with patch.object(storage,'_connect',wraps=storage._connect) as connect:
            report = storage.recover(str(fixture.host))
        self.assertEqual(report['state'],'unsplit')
        self.assertEqual(len(connect.call_args_list),1)
        self.assertEqual(Path(connect.call_args.args[0]),main)
        self.assertEqual(fixture.values(main),[0])
        self.assertFalse(fixture.partner.exists())
        self.assertEqual(storage.status(str(fixture.host)),report)

    def test_recovery_statement_failure_keeps_its_error_and_closes_its_original_connection(self):
        fixture = self.fixture()
        main,_ = fixture.pair()
        failure = sqlite3.OperationalError('Fictional partner schema read failure.')
        connected = []
        original = storage._connect
        def opening(*args,**kwargs):
            db = original(*args,**kwargs)
            connected.append((args,db))
            return db
        with patch.object(storage,'_connect',opening),patch.object(storage.StorageOperations,'partner_schema_count',side_effect=failure):
            with self.assertRaises(sqlite3.OperationalError) as caught:
                storage.recover(str(fixture.host))
        self.assertIs(caught.exception,failure)
        self.assertEqual(len(connected),1)
        self.assertEqual(Path(connected[0][0][0]),main)
        self.assert_closed(connected[0][1])
        self.assertEqual(storage.status(str(fixture.host))['state'],'split')


if __name__ == '__main__':
    unittest.main()
