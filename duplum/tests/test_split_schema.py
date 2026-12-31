"""Exact split schema checks against disposable already-split fixture pairs."""
import ast
from contextlib import closing
from pathlib import Path
import sqlite3
import runpy
import tempfile
import unittest
from unittest.mock import patch

from duplum import move_digest, namespace, storage
from duplum.production_schema import check_split_schema

# Like the journal fixture, this helper is test data, not an installed module.
fixture = runpy.run_path(str(Path(__file__).with_name('split_fixture.py')))
build_split_pair = fixture['build_split_pair']


class SplitSchemaTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.pair = build_split_pair(str(Path(self.temp.name).resolve() / 'fictional-host'))
        self.db = sqlite3.connect(self.pair['database'])
        self.addCleanup(self.db.close)
        self.db.execute('ATTACH DATABASE ? AS host', (str(self.pair['host_text']),))

    def check(self, host=True):
        return check_split_schema(self.db, host_schema='host' if host else None)

    def test_exact_fixture_and_attached_alias(self):
        self.assertIsNone(self.check())
        self.assertIsNone(self.check(False))
        self.db.close()
        with closing(sqlite3.connect(self.pair['host_text'])) as db:
            db.execute('ATTACH DATABASE ? AS duplum', (str(self.pair['database']),))
            self.assertIsNone(check_split_schema(db, 'duplum', host_schema='main'))

    def test_explicit_host_rows_compare_two_unattached_snapshots(self):
        with closing(sqlite3.connect(self.pair['host_text'])) as host:
            rows = list(host.execute('SELECT type,name,tbl_name,sql FROM sqlite_master'))
        self.db.close()
        with closing(sqlite3.connect(self.pair['database'])) as bridge:
            self.assertEqual([row[1] for row in bridge.execute('PRAGMA database_list')], ['main'])
            self.assertIsNone(storage.check_split_schema(bridge, host_rows=iter(rows)))
            for broken_name in ('requests', 'peer_requests_target'):
                with self.subTest(name=broken_name):
                    changed = [(kind, name, table, sql + ' ' if name == broken_name else sql)
                               for kind, name, table, sql in rows]
                    self.assertEqual(storage.check_split_schema(bridge, host_rows=changed), 'schema_host_text')
            self.assertEqual(storage.check_split_schema(bridge, host_rows=[]), 'schema_host_text')

    def test_attached_host_schema_and_supplied_host_rows_are_exclusive(self):
        host_rows = list(self.db.execute('SELECT type,name,tbl_name,sql FROM host.sqlite_master'))
        self.assertIsNone(self.check())
        self.assertEqual(storage.check_split_schema(self.db, host_schema='host', host_rows=host_rows),
                         'schema_unavailable')

    def test_split_schema_build_validates_and_fences_writes_without_sqlite_json(self):
        def without_json(action, first, second, *_):
            if (action == sqlite3.SQLITE_FUNCTION and (second or '').startswith('json')
                    or action == sqlite3.SQLITE_READ and (first or '').startswith('json')):
                return sqlite3.SQLITE_DENY
            return sqlite3.SQLITE_OK

        pair = build_split_pair(Path(self.temp.name).resolve() / 'fictional-no-json',
                                bridge_authorizer=without_json)
        insert = 'INSERT INTO requests VALUES (?,?)'
        marked = r'{"x":"✓","\u0061ttachment_owner_version":null}'
        with closing(sqlite3.connect(pair['database'])) as db:
            db.set_authorizer(without_json)
            with self.assertRaises(sqlite3.OperationalError):
                db.execute("SELECT json_valid('{}')")
            with self.assertRaisesRegex(sqlite3.OperationalError, 'duplum_bridge_attachment_state'):
                db.execute(insert, ('unbound', '{}'))
            self.assertIsNone(check_split_schema(db))
            ordinary = r'{"x":"✓","attachment_owner_version\u0000":null}'
            db.execute(insert, ('ordinary', ordinary))
            db.commit()
            with self.assertRaisesRegex(sqlite3.IntegrityError, namespace.CONFLICT):
                db.execute(insert, ('marked', marked))
            for broken in (b'\xc0\x80', b'\xed\xa0\x80', b'\xf4\x90\x80\x80'):
                with self.assertRaisesRegex(sqlite3.IntegrityError, namespace.CONFLICT):
                    db.execute('INSERT INTO requests VALUES (?,CAST(? AS TEXT))', ('broken', b'{"x":"' + broken + b'"}'))
            self.assertEqual(db.execute('SELECT id,data FROM requests').fetchall(), [('ordinary', ordinary)])
        with closing(sqlite3.connect(pair['database'])) as db:
            db.set_authorizer(without_json)
            with self.assertRaisesRegex(sqlite3.OperationalError, 'duplum_bridge_attachment_state'):
                db.execute('UPDATE requests SET data=? WHERE id=?', ('{}', 'ordinary'))
            self.assertEqual(db.execute('SELECT data FROM requests WHERE id=?', ('ordinary',)).fetchone(),
                             (ordinary,))
        with storage.open_checked(str(pair['partner'])) as opened:
            opened.db.set_authorizer(without_json)
            for sql, args in ((insert, ('marked', marked)), ('UPDATE requests SET data=?', (marked,))):
                with self.assertRaisesRegex(sqlite3.IntegrityError, namespace.CONFLICT):
                    opened.db.execute(sql, args)

    def test_split_guard_pins_nesting_limit_without_attachment_marker(self):
        self.assertIsNone(self.check())
        def body(depth):
            return '{"ordinary":' + '[' * depth + 'null' + ']' * depth + '}'

        self.db.execute('INSERT INTO requests VALUES (?,?)', ('deep', body(1022)))
        self.db.commit()
        with self.assertRaisesRegex(sqlite3.IntegrityError, namespace.CONFLICT):
            self.db.execute('INSERT INTO requests VALUES (?,?)', ('too-deep', body(1023)))
        self.assertEqual(self.db.execute('SELECT * FROM requests').fetchall(), [('deep', body(1022))])

    def test_split_schema_rebinding_requires_finished_cursors(self):
        self.assertIsNone(self.check())
        with closing(self.db.execute('SELECT 1 UNION ALL SELECT 2')) as cursor:
            self.assertEqual(cursor.fetchone(), (1,))
            self.assertEqual(self.check(), 'schema_marker_unavailable')
        self.assertIsNone(self.check())

    def test_fixture_has_real_tombstones_host_tables_and_empty_log_frontier(self):
        with closing(sqlite3.connect(self.pair['host'])) as host:
            tables = dict(host.execute("SELECT name,sql FROM sqlite_schema WHERE type='table'"))
            for name, sql in storage.TOMBSTONES.items():
                self.assertEqual(tables[name], sql)
                with self.assertRaises(sqlite3.IntegrityError):
                    host.execute('INSERT INTO ' + name + ' VALUES (1)')
            expected_host = {name for name, rule in storage.TABLE_MAP.items() if rule.owner == 'host'}
            self.assertEqual(set(fixture['HOST_TABLE_SQL']) | {'duplum_partner_digest'}, expected_host)
            self.assertTrue(expected_host <= set(tables))
            self.assertEqual(tables['duplum_partner_digest'],
                             'CREATE TABLE duplum_partner_digest (digest TEXT NOT NULL, tables INTEGER NOT NULL, '
                             'rows INTEGER NOT NULL)')
            self.assertEqual(host.execute('SELECT * FROM duplum_partner_digest').fetchall(),
                             [move_digest.digest_d(self.db)])
            self.assertIn('requests', tables)
            self.assertFalse(storage._OWNER_PROTOCOL_TABLES & set(tables))
            self.assertIsNone(host.execute("SELECT seq FROM sqlite_sequence WHERE name='owner_changes'").fetchone())
            self.assertEqual(host.execute('SELECT * FROM controls').fetchall(),
                             [('fictional-host-control', 'fictional host data')])
        self.assertIsNone(self.db.execute(
            "SELECT 1 FROM host.sqlite_master WHERE name='duplum_partner_digest'").fetchone())
        self.assertIsNone(self.db.execute(
            "SELECT 1 FROM main.sqlite_master WHERE name='duplum_partner_digest'").fetchone())
        self.assertEqual(self.db.execute('SELECT COUNT(*) FROM owner_changes').fetchone(), (0,))
        self.assertEqual(self.db.execute("SELECT seq FROM sqlite_sequence WHERE name='owner_changes'").fetchone(),
                         (fixture['OWNER_CHANGE_FRONTIER'],))

    def test_fixture_mirror_declarations_match_host_source(self):
        source = Path(__file__).resolve().parents[2] / 'src' / 'officer_owner_mirror.py'
        declaration, = (
            node.value for node in ast.parse(source.read_text(encoding='utf-8')).body
            if isinstance(node, ast.Assign)
            and any(isinstance(target, ast.Name) and target.id == '_DDL' for target in node.targets)
        )
        for name, sql in ast.literal_eval(declaration).items():
            with self.subTest(table=name):
                self.assertEqual(fixture['HOST_TABLE_SQL'][name], sql)

    def test_fixture_validates_against_host_before_tombstones(self):
        observed = []
        original = storage.check_split_schema
        def check(db, *args, **kwargs):
            host_tables = dict(db.execute("SELECT name,sql FROM host.sqlite_schema WHERE type='table'"))
            self.assertTrue(all(host_tables[name] != sql for name, sql in storage.TOMBSTONES.items()))
            self.assertEqual(db.execute('SELECT state FROM duplum_meta').fetchone(), ('prepared',))
            observed.append(True)
            return original(db, *args, **kwargs)
        with patch.object(storage, 'check_split_schema', check):
            build_split_pair(str(Path(self.temp.name) / 'fictional-second-host'))
        self.assertEqual(observed, [True])

    def test_prepared_state_validates_but_does_not_claim_split(self):
        self.db.execute("UPDATE duplum_meta SET state='prepared'")
        self.assertIsNone(self.check())
        self.assertEqual(self.db.execute('SELECT state FROM duplum_meta').fetchone(), ('prepared',))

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

    def test_exact_born_text_refuses_glued_column_and_changed_case(self):
        sql = storage.BORN_TABLE_SQL['owner_refusals']
        for changed in (sql.replace('status INTEGER', 'statusINTEGER'),
                        sql.replace('status INTEGER', 'STATUS INTEGER')):
            with self.subTest(sql=changed):
                self.assertNotEqual(changed, sql)
                self.db.execute('DROP TABLE owner_refusals')
                self.db.execute(changed)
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

    def test_explicit_index_text_compares_exact_case_and_spacing(self):
        sql = self.db.execute("SELECT sql FROM sqlite_schema WHERE name='peer_requests_target'").fetchone()[0]
        for changed in (sql.replace('(target,created)', '(TARGET,created)'),
                        sql.replace(' ON peer_requests', ' ON  peer_requests')):
            with self.subTest(sql=changed):
                self.db.execute('DROP INDEX peer_requests_target')
                self.assertNotEqual(changed, sql)
                self.db.execute(changed)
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

    def test_old_request_policy_is_not_the_canonical_split_guard(self):
        from duplum.namespace import trigger_definitions
        for event in ('insert', 'update'):
            with self.subTest(event=event):
                self.db.execute('SAVEPOINT old_policy')
                name = 'duplum_foreign_ids_requests_id_' + event
                self.db.execute('DROP TRIGGER ' + name)
                self.db.execute(trigger_definitions()[name])
                self.assertEqual(self.check(), 'schema_triggers')
                self.db.execute('ROLLBACK TO old_policy')
                self.db.execute('RELEASE old_policy')

    def test_marker_unavailable_refuses_the_actual_split_schema(self):
        def without_marker(action, first, second, *_):
            if action == sqlite3.SQLITE_FUNCTION and second == 'duplum_bridge_attachment_state':
                return sqlite3.SQLITE_DENY
            return sqlite3.SQLITE_OK

        self.db.set_authorizer(without_marker)
        self.assertEqual(self.check(), 'schema_marker_unavailable')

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

    def test_exact_whole_table_text_refuses_glued_column_and_changed_case(self):
        sql = self.db.execute("SELECT sql FROM sqlite_schema WHERE name='peer_nonces'").fetchone()[0]
        for changed in (sql.replace('created REAL', 'createdREAL'),
                        sql.replace('nonce TEXT', 'NONCE TEXT')):
            with self.subTest(sql=changed):
                self.assertNotEqual(changed, sql)
                self.db.execute('DROP TABLE peer_nonces')
                self.db.execute(changed)
                self.assertEqual(self.check(), 'schema_host_text')

    def test_altered_host_schema_is_preserved_not_recreated_from_creator(self):
        self.db.execute('ALTER TABLE peer_nonces ADD COLUMN fictional_extra TEXT')
        self.db.execute('ALTER TABLE host.peer_nonces ADD COLUMN fictional_extra TEXT')
        self.assertIsNone(self.check())

    def test_normalization_ignores_sql_whitespace_not_string_literals(self):
        name = 'duplum_foreign_ids_requests_id_insert'
        sql, = self.db.execute('SELECT sql FROM sqlite_schema WHERE name=?', (name,)).fetchone()
        self.db.execute('DROP TRIGGER '+name)
        self.db.execute(sql.replace(' BEFORE ', '\n BEFORE   '))
        self.assertIsNone(self.check())
        self.db.execute('DROP TRIGGER '+name)
        self.db.execute(sql.replace('storage protection conflict', 'Storage Protection Conflict'))
        self.assertEqual(self.check(), 'schema_triggers')

    def test_unavailable_schema_and_unknown_alias_return_fixed_kind(self):
        self.assertEqual(check_split_schema(self.db,'not_attached'), 'schema_unavailable')
        self.assertEqual(check_split_schema(self.db, host_schema='duplum'), 'schema_unavailable')


if __name__=='__main__':unittest.main()
