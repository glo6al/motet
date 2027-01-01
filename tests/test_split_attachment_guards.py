"""Exercise the shared and split attachment guards on two disposable databases."""
from contextlib import nullcontext
import os
from pathlib import Path
import sqlite3
import sys
import tempfile
from types import SimpleNamespace
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'src'))
import attachments_owner_guards as guards
from duplum.attachment_marker import CLEAR, bridge_payload_state
import officer_messaging as messaging
import officer_move_preflight
from duplum import move_coordinator, move_import, namespace, owner_protocol, private_storage, split_guards, storage
from test_attachments_owner_guards import fixture_row, held_key, insert, uid


MARKED = '{"attachment_owner_version":1}'
ESCAPED_MARKER = r'{"\u0061ttachment_owner_version":null}'


class SplitGuardTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        root = Path(temporary.name).resolve()
        sessions = root / 'sessions'
        sessions.mkdir()
        self.store = messaging.MessagingStore(str(root / 'state'), str(sessions))
        self.addCleanup(self.store.close)
        self.host = self.store.db
        path = root / 'fictional-bridge.sqlite3'
        os.close(private_storage.create_private_file(str(path)))
        self.bridge = sqlite3.connect(str(path))
        self.addCleanup(self.bridge.close)
        owner_protocol.initialize(self.bridge)
        self.bridge.execute(namespace.HISTORICAL_SQL)
        self.bridge.execute(namespace.FOREIGN_SQL)
        for table, _ in namespace.BRIDGE_COLUMNS:
            statement, = self.host.execute("SELECT sql FROM sqlite_schema WHERE name=?", (table,)).fetchone()
            self.bridge.execute(statement)
        self.bridge_triggers = split_guards.bridge_trigger_definitions(self.bridge)
        for statement in self.bridge_triggers.values():
            self.bridge.execute(statement)
        self.bridge.commit()

    def install_host_guard(self):
        with self.host:
            self.host.execute('BEGIN IMMEDIATE')
            self.store._attachment_guard = guards.OwnerAttachmentGuard.install(self.host, self.store.lock)
        return self.store._attachment_guard

    def split_host(self):
        """Exercise just the shared-trigger drop and the later tombstone boundary."""
        with self.host:
            self.host.execute('BEGIN IMMEDIATE')
            guards.drop_shared_request_namespace_guards(self.host)
            for table, statement in storage.TOMBSTONES.items():
                self.host.execute('DROP TABLE ' + table)
                self.host.execute(statement)
        return guards.OwnerAttachmentGuard.probe_split(self.host, lock=self.store.lock)

    def reserve(self, db, ident):
        self.assertTrue(namespace.Namespace(db, self.store.lock).reserve(ident))

    def assert_guard_refusal(self, db, statement, parameters=()):
        with self.assertRaisesRegex(sqlite3.IntegrityError, namespace.CONFLICT):
            db.execute(statement, parameters)

    def host_attachment_triggers(self):
        return dict(self.host.execute("SELECT name,sql FROM sqlite_schema WHERE type='trigger' "
                                      'AND substr(name,1,?)=?', (len(guards.TRIGGER_PREFIX), guards.TRIGGER_PREFIX)))

    def plan(self):
        with officer_move_preflight.inspection_window(self.store, nullcontext()) as evidence:
            return move_import.plan_import(self.host, evidence, payload_sql=self.store.host_protection,
                host_reader=lambda rows: officer_move_preflight.read_host_facts(self.host, rows), now=1000)

    def test_split_host_keeps_exact_guard_sql_and_original_permit_checks(self):
        guard = self.install_host_guard()
        before = self.host_attachment_triggers()
        protected = uid()
        with self.host:
            held_key(self.host, protected)
            held_key(self.host, protected, table=guards.OUTCOMES)
        self.reserve(self.host, protected)
        self.reserve(self.bridge, protected)
        with self.host:
            self.host.execute('BEGIN IMMEDIATE')
            guard.write_payload('I', protected, MARKED)
        plan = self.plan()
        self.assertEqual(plan.summary.kinds, (('attachment', 1),))
        self.assertEqual(plan.inverse.requests, ())
        guard = self.split_host()
        after = self.host_attachment_triggers()
        self.assertEqual(len(after), 15)
        self.assertEqual(after, {name: before[name] for name in after})
        self.assertEqual(guards._request_namespace_guards(self.host), {})
        self.assert_guard_refusal(self.host, 'INSERT INTO requests VALUES (?,?)', (protected, MARKED))
        self.assert_guard_refusal(self.host, 'UPDATE requests SET data=? WHERE id=?', ('{}', protected))
        self.assert_guard_refusal(self.host, 'DELETE FROM requests WHERE id=?', (protected,))
        rowid, = self.host.execute('SELECT rowid FROM requests WHERE id=?', (protected,)).fetchone()
        self.assert_guard_refusal(self.host, 'INSERT OR REPLACE INTO requests(rowid,id,data) VALUES (?,?,?)',
                                  (rowid, uid(), '{}'))
        with self.host:
            self.host.execute('BEGIN IMMEDIATE')
            guard.write_payload('D', protected)
            guard.write_payload('I', protected, MARKED)
            guard.write_payload('U', protected, ESCAPED_MARKER)
            guard.write_payload('D', protected)
            guard.require_neutral()
            insert(self.host, 'requests', fixture_row('requests', uid()))

    def test_retained_host_control_guards_reject_insert_update_and_delete(self):
        self.install_host_guard()
        self.split_host()
        for table, columns, _ in guards.SPLIT_HOST_KEYS[1:]:
            with self.subTest(table=table):
                protected = uid()
                values = fixture_row(table, protected)
                with self.host:
                    # Seed a pre-existing contradictory H row before recording its protection.
                    insert(self.host, table, values)
                    old, = self.host.execute('SELECT last_insert_rowid()').fetchone()
                    held_key(self.host, protected)
                parameters = fixture_row(table, protected)
                self.assert_guard_refusal(self.host, f'INSERT INTO {table} VALUES ({",".join("?" for _ in parameters)})',
                                          parameters)
                self.assert_guard_refusal(self.host, f'UPDATE {table} SET {columns[0]}=? WHERE rowid=?', (uid(), old))
                self.assert_guard_refusal(self.host, f'DELETE FROM {table} WHERE rowid=?', (old,))
                with self.host:
                    insert(self.host, table, fixture_row(table, uid()))

    def test_host_requires_writer_and_refuses_missing_or_altered_namespace_trigger(self):
        with self.assertRaisesRegex(guards.OwnerGuardError, 'requires a writer'):
            guards.drop_shared_request_namespace_guards(self.host)
        for changed in ('missing', 'altered'):
            with self.subTest(changed=changed):
                self.host.execute('BEGIN IMMEDIATE')
                name = guards.SHARED_REQUEST_NAMESPACE[0]
                self.host.execute('DROP TRIGGER ' + name)
                if changed == 'altered':
                    self.host.execute(f'CREATE TRIGGER {name} BEFORE INSERT ON requests BEGIN SELECT 1; END')
                before = guards._request_namespace_guards(self.host)
                try:
                    with self.assertRaisesRegex(guards.OwnerGuardError, 'triggers are unavailable'):
                        guards.drop_shared_request_namespace_guards(self.host)
                    self.assertEqual(guards._request_namespace_guards(self.host), before)
                finally:
                    self.host.rollback()

    def test_host_without_attachments_drops_only_the_two_request_namespace_triggers(self):
        before = dict(self.host.execute("SELECT name,sql FROM sqlite_schema WHERE type='trigger'"))
        self.assertIsNone(guards.OwnerAttachmentGuard.probe(self.host))
        self.assertTrue(set(guards.SHARED_REQUEST_NAMESPACE) <= before.keys())
        with self.host:
            self.host.execute('BEGIN IMMEDIATE')
            guards.drop_shared_request_namespace_guards(self.host)
        after = dict(self.host.execute("SELECT name,sql FROM sqlite_schema WHERE type='trigger'"))
        self.assertEqual(after, {name: sql for name, sql in before.items()
                                 if name not in guards.SHARED_REQUEST_NAMESPACE})

    def test_split_host_requires_its_retained_guard_set_and_no_request_namespace_triggers(self):
        self.install_host_guard()
        with self.assertRaisesRegex(guards.OwnerGuardError, 'triggers are unavailable'):
            guards.OwnerAttachmentGuard.probe_split(self.host)
        self.split_host()
        with self.host:
            self.host.execute('DROP TRIGGER owner_attachment_guard_v1_requests_delete')
        with self.assertRaisesRegex(guards.OwnerGuardError, 'triggers are unavailable'):
            guards.OwnerAttachmentGuard.probe_split(self.host)

    def test_move_switch_checks_the_real_retained_guard_layout(self):
        self.install_host_guard()
        self.split_host()
        before = self.host_attachment_triggers()
        digest = ('1' * 64, 5, 12)
        origin = 392
        with self.host:
            self.host.execute('BEGIN IMMEDIATE')
            for table in storage._OWNER_PROTOCOL_TABLES:
                self.host.execute('DROP TABLE IF EXISTS ' + table)
            self.host.execute(storage.PARTNER_DIGEST_SQL)
            ops = move_coordinator.MoveCoordinatorOperations(self.host)
            ops.save_partner_digest(digest)
            ops.write_host_marker(origin)
        inputs = SimpleNamespace(check_host_guards=lambda db: guards.OwnerAttachmentGuard.probe_split(
            db, lock=self.store.lock) is not None)

        with self.assertRaisesRegex(guards.OwnerGuardError, 'triggers are unavailable'), self.host:
            self.host.execute('BEGIN IMMEDIATE')
            move_coordinator._verify_switched_host(self.host, inputs, origin, digest, storage.CURRENT_READER)
            self.host.execute('DROP TRIGGER owner_attachment_guard_v1_requests_delete')
            move_coordinator._verify_switched_host(self.host, inputs, origin, digest, storage.CURRENT_READER)
        self.assertEqual(self.host_attachment_triggers(), before)

    def test_bridge_request_triggers_pin_the_bound_marker_expression(self):
        for event in ('insert', 'update'):
            name = 'duplum_foreign_ids_requests_id_' + event
            self.assertIn('OR ' + bridge_payload_state('NEW.data') + f' <> {CLEAR}', self.bridge_triggers[name])
        normal = uid()
        with self.bridge:
            self.bridge.execute('INSERT INTO requests VALUES (?,?)', (normal, r'{"nested":{"attachment_owner_version":null}}'))
        for payload in (MARKED, ESCAPED_MARKER):
            with self.subTest(payload=payload):
                self.assert_guard_refusal(self.bridge, 'INSERT INTO requests VALUES (?,?)', (uid(), payload))
                self.assert_guard_refusal(self.bridge, 'UPDATE requests SET data=? WHERE id=?', (payload, normal))
        reserved = uid()
        self.reserve(self.bridge, reserved)
        self.assert_guard_refusal(self.bridge, 'INSERT INTO requests VALUES (?,?)', (reserved, '{}'))
        self.assert_guard_refusal(self.bridge, 'UPDATE requests SET id=? WHERE id=?', (reserved, normal))
        with self.bridge:
            self.bridge.execute('UPDATE requests SET data=? WHERE id=?',
                                (r'{"attachment_owner_version\u0000":null}', normal))
            self.bridge.execute('UPDATE requests SET data=? WHERE id=?', ('{"text":"Fictional ✓"}', normal))
            self.bridge.execute('DELETE FROM requests WHERE id=?', (normal,))

    def test_bridge_refuses_reserved_memberships_on_insert_update_and_replace(self):
        for table, column in namespace.BRIDGE_COLUMNS:
            with self.subTest(table=table):
                protected, ordinary = uid(), uid()
                self.reserve(self.bridge, protected)
                values = fixture_row(table, protected)
                self.assert_guard_refusal(self.bridge, f'INSERT INTO {table} VALUES ({",".join("?" for _ in values)})',
                                          values)
                with self.bridge:
                    insert(self.bridge, table, fixture_row(table, ordinary), rowid=75)
                self.assert_guard_refusal(self.bridge, f'UPDATE {table} SET {column}=? WHERE rowid=75', (protected,))
                with self.assertRaisesRegex(sqlite3.IntegrityError, namespace.CONFLICT):
                    insert(self.bridge, table, values, rowid=75, replace_row=True)
                with self.assertRaises(namespace.NamespaceError) as caught:
                    self.reserve(self.bridge, ordinary)
                self.assertEqual(caught.exception.code, 'namespace_conflict')
                self.assertEqual(self.bridge.execute(f'SELECT {column} FROM {table} WHERE rowid=75').fetchall(),
                                 [(ordinary,)])

    def test_bridge_refuses_unclear_nonobjects_and_keeps_valid_unmarked_unicode(self):
        ordinary = uid()
        with self.bridge:
            self.bridge.execute('INSERT INTO requests VALUES (?,?)', (ordinary, '{}'))
        cases = {
            'nan': '{"attachment_owner_version":1,"value":NaN}',
            'infinity': '{"attachment_owner_version":1,"value":Infinity}',
            'deep': '{"attachment_owner_version":1,"value":' + '[' * 10000 + '0' + ']' * 10000 + '}',
            'blob': MARKED.encode('ascii'),
            'malformed': '{"value":}',
            'array': '[]',
            'nul': '{}\x00',
        }
        for case, payload in cases.items():
            with self.subTest(case=case):
                ident = uid()
                self.assert_guard_refusal(self.bridge, 'INSERT INTO requests VALUES (?,?)', (ident, payload))
                self.assert_guard_refusal(self.bridge, 'UPDATE requests SET data=? WHERE id=?', (payload, ordinary))
                with self.bridge:
                    self.assertEqual(self.bridge.execute('DELETE FROM requests WHERE id=?', (ident,)).rowcount, 0)
                    self.assertEqual(self.bridge.execute('SELECT data FROM requests WHERE id=?',
                                                         (ordinary,)).fetchone(), ('{}',))

        for payload in ('{"text":"é"}', '{"text":"\x7f"}'):
            with self.subTest(payload=payload), self.bridge:
                ident = uid()
                self.bridge.execute('UPDATE requests SET data=? WHERE id=?', (payload, ordinary))
                self.bridge.execute('INSERT INTO requests VALUES (?,?)', (ident, payload))
                self.assertEqual(self.bridge.execute('SELECT data FROM requests WHERE id=?',
                                                     (ident,)).fetchone(), (payload,))
                self.assertEqual(self.bridge.execute('DELETE FROM requests WHERE id=?', (ident,)).rowcount, 1)

    def test_move_refuses_legacy_protected_bridge_columns_without_carrying_them(self):
        self.install_host_guard()
        for table, column in namespace.BRIDGE_COLUMNS:
            for membership in (guards.LINKS, guards.OUTCOMES):
                with self.subTest(table=table, membership=membership):
                    ident = uid()
                    self.host.execute('BEGIN IMMEDIATE')
                    try:
                        insert(self.host, table, fixture_row(table, ident), rowid=75)
                        held_key(self.host, ident, table=membership)
                        with self.assertRaises(move_import.MoveImportRefused) as caught:
                            self.plan()
                        self.assertEqual(caught.exception.reason, 'not_quiet')
                        self.assertEqual(caught.exception.counts, (('cross_column_quarantine', 1),))
                        self.assertEqual(self.host.execute(f'SELECT {column} FROM {table} WHERE rowid=75').fetchall(),
                                         [(ident,)])
                        self.assertEqual(self.bridge.execute(f'SELECT count(*) FROM {table}').fetchone(), (0,))
                    finally:
                        self.host.rollback()

    def test_move_requires_an_attachment_reservation_for_each_retained_link_or_outcome(self):
        self.install_host_guard()
        ident = uid()
        with self.host:
            held_key(self.host, ident, table=guards.OUTCOMES)
        with self.assertRaises(move_import.MoveImportRefused) as caught:
            self.plan()
        self.assertEqual(caught.exception.reason, 'attachment_namespace_unprepared')
        self.reserve(self.host, ident)
        self.assertEqual(self.plan().inverse.requests, ())
        self.reserve(self.bridge, ident)
        self.assert_guard_refusal(self.bridge, 'INSERT INTO requests VALUES (?,?)', (ident, '{}'))

    def test_move_refuses_an_uncertain_source_payload_before_copying(self):
        with self.host:
            self.host.execute('INSERT INTO requests VALUES (?,?)', (uid(), '{"unverified":'))
        with self.assertRaises(move_import.MoveImportRefused) as caught:
            self.plan()
        self.assertEqual(caught.exception.reason, 'classification_refused')
        self.assertEqual(caught.exception.counts, (('payload_uncertain', 1),))
        self.assertEqual(self.bridge.execute('SELECT count(*) FROM requests').fetchone(), (0,))


if __name__ == '__main__':
    unittest.main()
