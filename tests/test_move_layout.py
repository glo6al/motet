"""The dormant split manifest accounts for the real shared-file schemas."""
from contextlib import closing
import os
from pathlib import Path
import sqlite3
import sys
import tempfile
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'src'))
import officer_messaging as messaging
import officer_owner_admission
import attachments_native_namespace
import attachments_owner_guards
from attachments_bridge_namespace import bootstrap
from attachments_owner_marker import sqlite_marker_available
from duplum import owner_protocol, storage


def attachment_supported():
    with closing(sqlite3.connect(':memory:')) as conn:
        return sqlite_marker_available(conn)


class LayoutManifestTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        root = Path(os.path.realpath(temporary.name))
        sessions = root / 'sessions'
        sessions.mkdir()
        self.store = messaging.MessagingStore(str(root / 'state'), str(sessions))
        self.addCleanup(self.store.close)

    def schema(self):
        return self.store.db.execute(
            'SELECT type,name,tbl_name,sql FROM sqlite_schema ORDER BY type,name').fetchall()

    def assert_manifest(self):
        for kind, name, table, sql in self.schema():
            if kind == 'table':
                self.assertTrue(name in storage.TABLE_MAP, 'Unmapped table: ' + name)
            elif kind == 'index':
                self.assertTrue(name in storage.INDEX_MAP, 'Unmapped index: ' + name)
                rule = storage.INDEX_MAP[name]
                self.assertEqual(rule.table, table)
                self.assertEqual(rule.creation, 'table_declaration' if sql is None else 'explicit')
            elif kind == 'trigger':
                self.assertTrue(name in storage.TRIGGER_MAP, 'Unmapped trigger: ' + name)
                self.assertEqual(storage.TRIGGER_MAP[name].table, table)
            else:
                self.fail('An unaccounted schema object was created: ' + kind)

    def owner_tables(self):
        owner_protocol.initialize(self.store.db)
        officer_owner_admission.initialize(self.store)
        with self.store.db:
            self.store.db.execute('BEGIN IMMEDIATE')
            guarded = attachments_owner_guards.OwnerAttachmentGuard.probe(self.store.db, lock=self.store.lock)
            bootstrap(self.store.db, self.store.lock, protected_payloads=guarded is not None)

    def test_default_store_schema_is_fully_named_without_creating_dormant_tables(self):
        before = self.schema()
        self.assert_manifest()
        self.assertEqual(self.schema(), before)
        actual = {name for kind, name, _, _ in before if kind == 'table'}
        self.assertEqual(actual, storage.BRIDGE_TABLES | {
            'requests', 'controls', 'expired_controls', 'asks', 'request_fulfillments'})
        self.assertFalse(actual & {'owner_admissions', 'owner_changes', 'owner_intents', 'owner_copies'})

    def test_explicit_owner_protocol_schema_and_its_namespace_triggers_are_fully_named(self):
        self.owner_tables()
        self.assert_manifest()
        actual = {name for kind, name, _, _ in self.schema() if kind == 'table'}
        expected = {name for name, rule in storage.TABLE_MAP.items()
                    if rule.group in ('ordinary', 'owner_protocol')}
        self.assertEqual(actual, expected)

    @unittest.skipUnless(attachment_supported(), 'Installed safeguards require sqlite_marker_available')
    def test_real_attachment_install_and_owner_protocol_schema_are_fully_named(self):
        self.store.db.execute('PRAGMA synchronous=FULL')
        fence = attachments_native_namespace.NativeNamespaceFence(self.store.state_dir)
        fence.initialize_owner(self.store.db, self.store.lock)
        self.owner_tables()
        self.assert_manifest()
        actual = {name for kind, name, _, _ in self.schema() if kind == 'table'}
        self.assertEqual(actual, {name for name, rule in storage.TABLE_MAP.items() if rule.group != 'split'})
        triggers = {name for kind, name, _, _ in self.schema() if kind == 'trigger'}
        self.assertEqual(triggers, {name for name, rule in storage.TRIGGER_MAP.items()
                                   if rule.transfer != 'new_binding_namespace'})

    def test_new_real_schema_table_without_a_map_entry_fails_the_drift_check(self):
        with self.store.db:
            self.store.db.execute('CREATE TABLE future_unmapped_record (id INTEGER PRIMARY KEY)')
        with self.assertRaises(AssertionError):
            self.assert_manifest()

    def test_new_real_index_without_a_map_entry_fails_the_drift_check(self):
        with self.store.db:
            self.store.db.execute('CREATE INDEX future_unmapped_index ON controls(data)')
        with self.assertRaises(AssertionError):
            self.assert_manifest()

    def test_new_real_trigger_without_a_map_entry_fails_the_drift_check(self):
        with self.store.db:
            self.store.db.execute('CREATE TRIGGER future_unmapped_trigger AFTER INSERT ON controls BEGIN SELECT 1; END')
        with self.assertRaises(AssertionError):
            self.assert_manifest()


if __name__ == '__main__':
    unittest.main()
