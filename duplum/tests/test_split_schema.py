"""Exact split schema checks against disposable already-split fixture pairs."""
from contextlib import closing
from pathlib import Path
import sqlite3
import runpy
import tempfile
import unittest

from duplum import storage
from duplum.production_schema import check_split_schema

# Like the journal fixture, this helper is test data, not an installed module.
build_split_pair = runpy.run_path(str(Path(__file__).with_name('split_fixture.py')))['build_split_pair']


class SplitSchemaTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.pair = build_split_pair(str(Path(self.temp.name).resolve() / 'fictional-host'))
        self.db = sqlite3.connect(self.pair['database'])
        self.addCleanup(self.db.close)
        self.db.execute('ATTACH DATABASE ? AS host', (str(self.pair['host']),))

    def check(self, host=True):
        return check_split_schema(self.db, host_schema='host' if host else None,
                                  expected_rebound=self.pair['expected_rebound'])

    def test_exact_fixture_and_attached_alias(self):
        self.assertIsNone(self.check())
        self.assertIsNone(self.check(False))
        self.db.close()
        with closing(sqlite3.connect(self.pair['host'])) as db:
            db.execute('ATTACH DATABASE ? AS duplum', (str(self.pair['database']),))
            self.assertIsNone(check_split_schema(db, 'duplum', host_schema='main',
                                                expected_rebound=self.pair['expected_rebound']))

    def test_opener_agrees_on_table_layout_and_markers(self):
        self.db.close()
        with storage.open_checked(str(self.pair['partner'])) as opened:
            self.assertEqual(opened.origin, self.pair['origin'])
        with closing(sqlite3.connect(self.pair['database'])) as db, db:
            db.execute('DROP TABLE owner_refusals')
        with self.assertRaises(storage.StorageError): storage.open_checked(str(self.pair['partner']))

    def test_missing_table(self):
        self.db.execute('DROP TABLE owner_refusals')
        self.assertEqual(self.check(), 'schema_tables')

    def test_extra_table(self):
        self.db.execute('CREATE TABLE fictional_extra (id INTEGER)')
        self.assertEqual(self.check(), 'schema_tables')

    def test_extra_view(self):
        self.db.execute('CREATE VIEW fictional_extra AS SELECT 1')
        self.assertEqual(self.check(), 'schema_tables')

    def test_changed_born_table(self):
        self.db.execute('ALTER TABLE owner_refusals ADD COLUMN fictional_extra TEXT')
        self.assertEqual(self.check(), 'schema_tables')

    def test_missing_explicit_index(self):
        self.db.execute('DROP INDEX peer_requests_target')
        self.assertEqual(self.check(), 'schema_indexes')

    def test_extra_explicit_index(self):
        self.db.execute('CREATE INDEX fictional_extra ON peer_requests(target)')
        self.assertEqual(self.check(), 'schema_indexes')

    def test_missing_table_declared_index(self):
        self.db.execute('DROP TABLE foreign_ids')
        self.db.execute('CREATE TABLE foreign_ids(id TEXT, class TEXT NOT NULL)')
        self.assertEqual(self.check(), 'schema_indexes')

    def test_explicit_index_bound_to_wrong_table(self):
        self.db.execute('DROP INDEX peer_requests_target')
        self.db.execute('CREATE INDEX peer_requests_target ON peer_principals(session)')
        self.assertEqual(self.check(False), 'schema_indexes')

    def test_changed_index_definition_against_host(self):
        self.db.execute('DROP INDEX peer_requests_target')
        self.db.execute('CREATE INDEX peer_requests_target ON peer_requests(sender)')
        self.assertEqual(self.check(), 'schema_host_text')

    def test_missing_trigger(self):
        self.db.execute('DROP TRIGGER duplum_foreign_ids_peer_requests_transport_id_insert')
        self.assertEqual(self.check(), 'schema_triggers')

    def test_extra_trigger(self):
        self.db.execute('CREATE TRIGGER fictional_extra BEFORE INSERT ON owner_changes BEGIN SELECT 1; END')
        self.assertEqual(self.check(), 'schema_triggers')

    def test_changed_namespace_trigger_body(self):
        name='duplum_foreign_ids_peer_requests_transport_id_insert'
        self.db.execute('DROP TRIGGER '+name)
        self.db.execute('CREATE TRIGGER '+name+' BEFORE INSERT ON peer_requests BEGIN SELECT 1; END')
        self.assertEqual(self.check(), 'schema_triggers')

    def test_changed_rebound_trigger_body(self):
        name=next(iter(self.pair['expected_rebound']))
        table=storage.TRIGGER_MAP[name].table
        event=name.rsplit('_',1)[1].upper()
        self.db.execute('DROP TRIGGER '+name)
        self.db.execute(f'CREATE TRIGGER {name} BEFORE {event} ON {table} BEGIN SELECT 1; END')
        self.assertEqual(self.check(), 'schema_triggers')

    def test_absent_or_incomplete_rebound_authority_fails_closed(self):
        self.assertEqual(check_split_schema(self.db), 'schema_triggers')
        self.assertEqual(storage.check_split_schema(self.db), 'schema_triggers')
        self.assertEqual(check_split_schema(self.db, expected_rebound={}), 'schema_triggers')

    def test_second_meta_row(self):
        self.db.execute('PRAGMA ignore_check_constraints=ON')
        self.db.execute("INSERT INTO duplum_meta SELECT 2,version,origin,min_reader,state FROM duplum_meta")
        self.assertEqual(self.check(), 'schema_meta')

    def test_missing_meta_row(self):
        self.db.execute('DELETE FROM duplum_meta')
        self.assertEqual(self.check(), 'schema_meta')

    def test_invalid_meta_version(self):
        self.db.execute('UPDATE duplum_meta SET version=99')
        self.assertEqual(self.check(), 'schema_meta')

    def test_wrong_origin(self):
        self.db.execute('PRAGMA application_id=171717')
        self.assertEqual(self.check(), 'schema_origin')

    def test_whole_table_text_differs_from_host(self):
        self.db.execute('ALTER TABLE peer_nonces ADD COLUMN fictional_extra TEXT')
        self.assertEqual(self.check(), 'schema_host_text')

    def test_altered_host_schema_is_preserved_not_recreated_from_creator(self):
        self.db.execute('ALTER TABLE peer_nonces ADD COLUMN fictional_extra TEXT')
        self.db.execute('ALTER TABLE host.peer_nonces ADD COLUMN fictional_extra TEXT')
        self.assertIsNone(self.check())

    def test_normalization_ignores_sql_whitespace_not_string_literals(self):
        name=next(iter(self.pair['expected_rebound']))
        sql=self.pair['expected_rebound'][name]
        self.db.execute('DROP TRIGGER '+name)
        self.db.execute(sql.replace(' BEFORE ', '\n BEFORE   '))
        self.assertIsNone(self.check())
        self.db.execute('DROP TRIGGER '+name)
        self.db.execute(sql.replace('fictional rebound guard','fictional REBOUND guard'))
        self.assertEqual(self.check(), 'schema_triggers')

    def test_unavailable_schema_and_unknown_alias_return_fixed_kind(self):
        self.assertEqual(check_split_schema(self.db,'not_attached'), 'schema_unavailable')
        self.assertEqual(check_split_schema(self.db,host_schema='duplum',expected_rebound=self.pair['expected_rebound']), 'schema_unavailable')


if __name__=='__main__':unittest.main()
