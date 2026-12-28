"""Recovery gate limits and the three coordinator sites remain independently pinned."""
from contextlib import closing
import importlib.util
from pathlib import Path
import sqlite3
import sys
import unittest
from unittest.mock import patch
from duplum import storage


def _fixtures():
    path = Path(__file__).with_name('test_storage.py')
    spec = importlib.util.spec_from_file_location('_recovery_gate_fixtures', path)
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


class MetadataLimitTests(unittest.TestCase):
    def test_metadata_fetches_two_and_requires_exactly_one_kept_marker(self):
        with closing(sqlite3.connect(':memory:')) as db:
            db.execute('CREATE TABLE duplum_meta(id,version,origin,min_reader,state)')
            row = (1, storage.FORMAT_VERSION, 137, storage.CURRENT_READER, 'split')
            sizes = []
            class Cursor:
                def __init__(self, cursor):
                    self.cursor = cursor
                def fetchmany(self, size):
                    sizes.append(size)
                    return self.cursor.fetchmany(size)
            class Database:
                def execute(self, *args):
                    return Cursor(db.execute(*args))
            for count in (0, 1, 2, 3):
                with self.subTest(rows=count):
                    db.execute('DELETE FROM duplum_meta')
                    db.executemany('INSERT INTO duplum_meta VALUES (?,?,?,?,?)', [row] * count)
                    sizes.clear()
                    if count == 1:
                        marker = storage._read_meta(Database())
                        self.assertEqual((marker['origin'], marker['state']), (137, 'split'))
                    else:
                        with self.assertRaises(storage.StorageError) as caught:
                            storage._read_meta(Database())
                        self.assertEqual(caught.exception.kind, 'marker')
                    self.assertEqual(sizes, [2])


class RecoveryCoordinatorSiteTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.fixture = _fixtures().StorageTests()
        cls.addClassCleanup(cls.fixture.doCleanups)
        cls.fixture.setUp()
        cls.main, cls.partner = cls.fixture.pair()

    def _assert_site(self, operation, statement):
        connections, used, traced = [], [], []
        connect = storage._connect
        original = getattr(storage.StorageOperations, operation)
        def opening(*args, **kwargs):
            db = connect(*args, **kwargs)
            connections.append(db)
            db.set_trace_callback(traced.append)
            return db
        def checked(operations):
            used.append(operations.db)
            return original(operations)
        with patch.object(storage, '_connect', opening), patch.object(storage.StorageOperations, operation, checked):
            report = storage.recover(str(self.fixture.host))
        self.assertEqual(report['state'], 'split')
        self.assertEqual(len(connections), 1)
        self.assertEqual(used, connections)
        self.assertEqual(traced.count(statement), 1)
        with self.assertRaises(sqlite3.ProgrammingError):
            connections[0].execute('SELECT 1')

    def test_recovery_attaches_the_memory_scope_on_its_original_coordinator(self):
        self._assert_site('attach_recovery_scope', "ATTACH DATABASE ':memory:' AS recovery_scope")

    def test_recovery_reads_the_host_schema_on_its_original_coordinator(self):
        self._assert_site('host_schema_count', 'SELECT COUNT(*) FROM main.sqlite_schema')

    def test_recovery_reads_the_partner_schema_on_its_original_coordinator(self):
        self._assert_site('partner_schema_count', 'SELECT COUNT(*) FROM duplum.sqlite_schema')


if __name__ == '__main__':
    unittest.main()
