"""Namespace guarantees with only SQLite and the bridge package."""
from pathlib import Path
import sqlite3
import tempfile
import threading
import unittest
from unittest.mock import patch

from duplum import namespace, peer_bridge, peer_lifecycle, storage


EXCEPTIONS = {
    'INSERT': "EXISTS (SELECT 1 FROM fixture_permit WHERE id=NEW.id AND verb='I')",
    'UPDATE': "OLD.rowid=NEW.rowid AND OLD.id=NEW.id AND EXISTS "
              "(SELECT 1 FROM fixture_permit WHERE id=NEW.id AND verb='U')",
}


class NamespaceTests(unittest.TestCase):
    def fresh(self, *, future=False, exceptions=None):
        db = sqlite3.connect(':memory:')
        self.addCleanup(db.close)
        db.execute('CREATE TABLE requests (id TEXT PRIMARY KEY, data TEXT NOT NULL)')
        for table, column in namespace.BRIDGE_COLUMNS:
            db.execute(f'CREATE TABLE {table} ({column} TEXT)')
        if future:
            db.execute('CREATE TABLE owner_admissions (id TEXT PRIMARY KEY)')
        db.execute('CREATE TABLE fixture_permit (id TEXT, verb TEXT)')
        db.execute('BEGIN IMMEDIATE')
        namespace.schema(db, exceptions)
        db.commit()
        return db, namespace.Namespace(db, threading.RLock())

    @staticmethod
    def insert(db, table, column, ident):
        if table == 'requests':
            db.execute('INSERT INTO requests VALUES (?,?)', (ident, 'fixture payload'))
        else:
            db.execute(f'INSERT INTO {table} ({column}) VALUES (?)', (ident,))

    def test_foreign_ids_belongs_to_the_production_storage_and_tombstone_maps(self):
        self.assertIn(namespace.FOREIGN_TABLE, storage.BRIDGE_TABLES)
        self.assertIn(namespace.FOREIGN_TABLE, storage.PRODUCTION_LAYOUT.tables)
        self.assertIn(namespace.FOREIGN_TABLE, storage.TOMBSTONES)
        self.assertNotIn(namespace.FOREIGN_TABLE, storage.PROOF_LAYOUT.tables)
        self.assertEqual(len(storage.PROOF_LAYOUT.tables), 13)
        db = sqlite3.connect(':memory:')
        self.addCleanup(db.close)
        db.execute(storage.TOMBSTONES[namespace.FOREIGN_TABLE])
        self.assertEqual(db.execute('PRAGMA table_info(foreign_ids)').fetchall()[0][1], 'unavailable')
        with self.assertRaises(sqlite3.IntegrityError):
            db.execute('INSERT INTO foreign_ids VALUES (1)')
        db.rollback()
        self.assertEqual(db.execute('SELECT COUNT(*) FROM foreign_ids').fetchone(), (0,))

    def test_reserve_holds_the_write_reservation_before_reading_any_id(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        path = Path(temporary.name) / 'fictional-namespace.sqlite3'
        contender = sqlite3.connect(path, timeout=0)
        self.addCleanup(contender.close)
        contender.execute('CREATE TABLE requests (id TEXT PRIMARY KEY, data TEXT NOT NULL)')
        for table, column in namespace.BRIDGE_COLUMNS:
            contender.execute(f'CREATE TABLE {table} ({column} TEXT)')
        contender.execute('BEGIN IMMEDIATE')
        namespace.schema(contender)
        contender.commit()
        entered, proceed = threading.Event(), threading.Event()
        results = []
        reserve = namespace.Namespace._reserve

        def pause_before_read(service, *args, **kwargs):
            entered.set()
            if not proceed.wait(10):
                raise AssertionError('The contender must finish before the reservation reads IDs.')
            return reserve(service, *args, **kwargs)

        def reserve_on_its_connection():
            db = sqlite3.connect(path, timeout=0)
            try:
                pool = namespace.Namespace(db, threading.RLock())
                results.append(('reserved', pool.reserve('contended-id')))
            except BaseException as error:
                results.append(('error', error))
            finally:
                db.close()

        denied = None
        with patch.object(namespace.Namespace, '_reserve', new=pause_before_read):
            worker = threading.Thread(target=reserve_on_its_connection)
            worker.start()
            try:
                self.assertTrue(entered.wait(10), 'The reservation must reach its first read.')
                try:
                    contender.execute('INSERT INTO peer_reply_admissions VALUES (?)', ('contended-id',))
                    contender.commit()
                except sqlite3.Error as error:
                    denied = error
                    contender.rollback()
            finally:
                proceed.set()
                worker.join(10)
        self.assertFalse(worker.is_alive())
        self.assertIsInstance(denied, sqlite3.OperationalError)
        self.assertIn('locked', str(denied))
        self.assertEqual(results, [('reserved', True)])
        self.assertEqual(contender.execute('SELECT id,class FROM foreign_ids').fetchall(),
                         [('contended-id', 'attachment')])
        self.assertEqual(contender.execute('SELECT request_id FROM peer_reply_admissions').fetchall(), [])

    def test_shared_admission_presence_keeps_the_classifier_predicate(self):
        db = sqlite3.connect(':memory:')
        self.addCleanup(db.close)
        peer_bridge.shared_schema(db)
        db.execute('INSERT INTO shared_bridge_requests VALUES (?,?,?,?,?,?,?,?,?)',
                   ('client', 'x:fictional', '{}', 'hash', 'admitted', 'credential', 1, None, ''))
        db.execute('INSERT INTO peer_requests VALUES (?,?,?,?,?,?,?)',
                   ('sender', 'legacy-client', 'missing-principal', 'hash', 'admitted', 1, None))
        db.execute('INSERT INTO shared_bridge_requests VALUES (?,?,?,?,?,?,?,?,?)',
                   ('blob-client', 'x:fictional', '{}', 'hash', b'blob-admitted', 'credential', 1, None, ''))
        self.assertIsNone(peer_lifecycle.exact_admission(db, 'admitted'))
        original = peer_lifecycle.metadata
        with patch.object(peer_lifecycle, 'metadata', wraps=original) as read:
            self.assertFalse(peer_lifecycle.has_admission(db, None))
            read.assert_not_called()
            self.assertTrue(peer_lifecycle.has_admission(db, 'admitted'))
            read.assert_called_once_with(db, 'admitted')
        self.assertTrue(peer_lifecycle.has_admission(db, b'blob-admitted'))
        self.assertFalse(peer_lifecycle.has_admission(db, 'absent'))
        error = sqlite3.OperationalError('fixture read fault')
        with patch.object(peer_lifecycle, 'metadata', side_effect=error):
            with self.assertRaises(sqlite3.OperationalError) as raised:
                peer_lifecycle.has_admission(db, 'admitted')
        self.assertIs(raised.exception, error)

    def test_reservation_checks_every_current_and_future_bridge_id_column(self):
        for table, column in (namespace.REQUEST_COLUMN,) + namespace.BRIDGE_COLUMNS + namespace.FUTURE_COLUMNS:
            with self.subTest(table=table):
                db, pool = self.fresh(future=True)
                self.insert(db, table, column, 'occupied')
                db.commit()
                with self.assertRaises(namespace.NamespaceError) as refused:
                    pool.reserve('occupied')
                self.assertEqual(refused.exception.code, 'namespace_conflict')
                self.assertEqual(db.execute('SELECT COUNT(*) FROM foreign_ids').fetchone(), (0,))
                self.assertFalse(db.in_transaction)

    def test_every_insert_trigger_refuses_a_reserved_id(self):
        for table, column in (namespace.REQUEST_COLUMN,) + namespace.BRIDGE_COLUMNS + namespace.FUTURE_COLUMNS:
            with self.subTest(table=table):
                db, pool = self.fresh(future=True)
                self.assertTrue(pool.reserve('reserved'))
                with self.assertRaises(sqlite3.IntegrityError) as refused:
                    self.insert(db, table, column, 'reserved')
                self.assertEqual(str(refused.exception), namespace.CONFLICT)
                self.assertEqual(pool.lookup(('reserved',))['reserved']['class'], 'attachment')

    def test_every_update_trigger_refuses_a_reserved_id(self):
        for table, column in (namespace.REQUEST_COLUMN,) + namespace.BRIDGE_COLUMNS + namespace.FUTURE_COLUMNS:
            with self.subTest(table=table):
                db, pool = self.fresh(future=True)
                self.insert(db, table, column, 'original')
                db.commit()
                pool.reserve('reserved')
                with self.assertRaises(sqlite3.IntegrityError) as refused:
                    db.execute(f'UPDATE {table} SET {column}=? WHERE {column}=?', ('reserved', 'original'))
                self.assertEqual(str(refused.exception), namespace.CONFLICT)
                self.assertEqual(db.execute(f'SELECT {column} FROM {table}').fetchall(), [('original',)])

    def test_explicit_payload_permit_and_same_class_replay_work_together(self):
        db, pool = self.fresh(exceptions=EXCEPTIONS)
        pool.reserve('attachment')
        db.execute('INSERT INTO fixture_permit VALUES (?,?)', ('attachment', 'I'))
        self.insert(db, 'requests', 'id', 'attachment')
        db.commit()
        before = db.total_changes
        self.assertFalse(pool.reserve('attachment'))
        self.assertEqual(db.total_changes, before)
        db.execute("UPDATE fixture_permit SET verb='U'")
        db.execute("UPDATE requests SET data='changed' WHERE id='attachment'")
        db.commit()
        db.execute("UPDATE fixture_permit SET verb='-'")
        db.commit()
        with self.assertRaises(sqlite3.IntegrityError):
            db.execute("UPDATE requests SET data='unpermitted' WHERE id='attachment'")

    def test_foreign_class_is_not_a_bridge_membership_and_opaque_keys_are_preserved(self):
        db, pool = self.fresh()
        for ident in ('not-a-uuid', b'fictional-binary-key', 17):
            pool.reserve(ident)
            found = pool.lookup((ident,))[ident]
            self.assertEqual(found, {'class': 'attachment', 'tables': frozenset()})
        self.insert(db, 'peer_requests', 'transport_id', b'bridge-key')
        db.commit()
        self.assertEqual(pool.lookup((b'bridge-key',))[b'bridge-key'],
                         {'class': None, 'tables': frozenset({'peer_requests'})})

    def test_foreign_class_is_one_read_without_writes_or_schema_side_effects(self):
        db, pool = self.fresh()
        pool.reserve('reserved')
        before = db.total_changes
        queries = []
        db.set_trace_callback(queries.append)
        try:
            self.assertEqual(pool.foreign_class('reserved'), 'attachment')
        finally:
            db.set_trace_callback(None)
        self.assertEqual(len(queries), 1)
        self.assertTrue(queries[0].startswith('SELECT class FROM main.foreign_ids WHERE id='))
        self.assertIsNone(pool.foreign_class('absent'))
        self.assertEqual(db.total_changes, before)
        self.assertFalse(db.in_transaction)
        db.execute('DROP TABLE foreign_ids')
        with self.assertRaises(sqlite3.OperationalError):
            pool.foreign_class('reserved')

    def test_lookup_retains_each_column_source_and_never_writes(self):
        db, pool = self.fresh(future=True)
        for table, column in (namespace.REQUEST_COLUMN,) + namespace.BRIDGE_COLUMNS + namespace.FUTURE_COLUMNS:
            self.insert(db, table, column, 'same-key')
        db.commit()
        before = db.total_changes
        found = pool.lookup(('same-key', 'absent'))
        self.assertEqual(found['same-key']['tables'], frozenset({'requests', 'peer_requests',
            'shared_bridge_requests', 'peer_execution', 'peer_execution_events', 'peer_reply_admissions', 'owner_admissions'}))
        self.assertEqual(found['absent'], {'class': None, 'tables': frozenset()})
        self.assertEqual(db.total_changes, before)
        self.assertFalse(db.in_transaction)

    def test_lookup_batches_64_keys_and_retains_null_blob_and_text_affinities(self):
        db, pool = self.fresh()
        self.insert(db, 'requests', 'id', 'key-0')
        self.insert(db, 'peer_requests', 'transport_id', b'bridge-key')
        db.commit()
        pool.reserve('key-1')
        pool.reserve(17)
        ids = tuple('key-' + str(number) for number in range(64))
        statements = []
        db.set_trace_callback(statements.append)
        try:
            found = pool.lookup(ids)
        finally:
            db.set_trace_callback(None)
        self.assertEqual(len(statements), 2)  # One table catalogue, one bounded values query.
        self.assertEqual(found['key-0']['tables'], frozenset({'requests'}))
        self.assertEqual(found['key-1']['class'], 'attachment')
        self.assertEqual(found['key-63'], {'class': None, 'tables': frozenset()})
        statements.clear()
        db.set_trace_callback(statements.append)
        try:
            self.assertEqual(len(pool.lookup(ids + ('next-key',))), 65)
        finally:
            db.set_trace_callback(None)
        self.assertEqual(len(statements), 3)  # A 65th key starts a second bounded batch.
        actual = pool.lookup((None, b'bridge-key', 17, '17'))
        self.assertEqual(actual[None], {'class': None, 'tables': frozenset()})
        self.assertEqual(actual[b'bridge-key']['tables'], frozenset({'peer_requests'}))
        self.assertEqual(actual[17]['class'], 'attachment')
        self.assertEqual(actual['17']['class'], 'attachment')

    def test_a_different_foreign_class_refuses_without_replacing_it(self):
        db, pool = self.fresh()
        db.execute('INSERT INTO foreign_ids VALUES (?,?)', ('reserved', 'other'))
        db.commit()
        with self.assertRaises(namespace.NamespaceError) as refused:
            pool.reserve('reserved')
        self.assertEqual(refused.exception.code, 'class_conflict')
        self.assertEqual(db.execute('SELECT class FROM foreign_ids').fetchall(), [('other',)])
        with self.assertRaises(namespace.NamespaceError) as refused:
            pool.reserve('new', 'other')
        self.assertEqual(refused.exception.code, 'invalid_class')

    def test_a_null_reservation_cannot_persist_and_null_lookup_is_still_absent(self):
        db, pool = self.fresh()
        with self.assertRaises(sqlite3.IntegrityError):
            pool.reserve(None)
        self.assertFalse(db.in_transaction)
        self.assertEqual(db.execute('SELECT COUNT(*) FROM foreign_ids').fetchone(), (0,))
        with self.assertRaises(sqlite3.IntegrityError):
            db.execute('INSERT INTO foreign_ids VALUES (?,?)', (None, 'attachment'))
        db.rollback()
        self.assertEqual(db.execute('SELECT COUNT(*) FROM foreign_ids').fetchone(), (0,))
        self.assertEqual(pool.lookup((None,))[None], {'class': None, 'tables': frozenset()})

    def test_reserve_refuses_a_callers_active_transaction(self):
        db, pool = self.fresh()
        db.execute('BEGIN IMMEDIATE')
        with self.assertRaises(namespace.NamespaceError) as refused:
            pool.reserve('reserved')
        self.assertEqual(refused.exception.code, 'transaction_active')
        self.assertTrue(db.in_transaction)
        db.rollback()

    def test_backfill_allows_its_existing_payload_and_keeps_the_callers_writer(self):
        db, pool = self.fresh()
        self.insert(db, 'requests', 'id', 'attachment')
        db.commit()
        db.execute('BEGIN IMMEDIATE')
        self.assertEqual(pool.backfill(('attachment',)), 1)
        self.assertEqual(pool.backfill(('attachment',)), 0)
        self.assertTrue(db.in_transaction)
        db.rollback()
        self.assertEqual(db.execute('SELECT COUNT(*) FROM foreign_ids').fetchone(), (0,))
        with self.assertRaises(namespace.NamespaceError) as refused:
            pool.backfill(('attachment',))
        self.assertEqual(refused.exception.code, 'writer_required')

    def test_backfill_refuses_every_bridge_ledger_collision(self):
        for table, column in namespace.BRIDGE_COLUMNS + namespace.FUTURE_COLUMNS:
            with self.subTest(table=table):
                db, pool = self.fresh(future=True)
                self.insert(db, table, column, 'occupied')
                db.commit()
                db.execute('BEGIN IMMEDIATE')
                with self.assertRaises(namespace.NamespaceError) as refused:
                    pool.backfill(('occupied',))
                self.assertEqual(refused.exception.code, 'namespace_conflict')
                db.rollback()

    def test_schema_is_idempotent_and_only_deny_all_can_upgrade(self):
        db, _ = self.fresh()
        def catalogue():
            return db.execute("SELECT name,sql FROM sqlite_master ORDER BY name").fetchall()
        first = catalogue()
        db.execute('BEGIN IMMEDIATE'); namespace.schema(db); db.commit()
        self.assertEqual(catalogue(), first)
        db.execute('BEGIN IMMEDIATE'); namespace.schema(db, EXCEPTIONS); db.commit()
        upgraded = catalogue()
        self.assertNotEqual(upgraded, first)
        db.execute('BEGIN IMMEDIATE'); namespace.schema(db, EXCEPTIONS); db.commit()
        self.assertEqual(catalogue(), upgraded)
        db.execute('BEGIN IMMEDIATE')
        with self.assertRaises(namespace.NamespaceError):
            namespace.schema(db)
        db.rollback()
        self.assertEqual(catalogue(), upgraded)

    def test_optional_admission_table_gets_its_two_triggers_without_creating_it(self):
        db, _ = self.fresh()
        self.assertNotIn('owner_admissions', {name for name, in db.execute("SELECT name FROM sqlite_master WHERE type='table'")})
        self.assertEqual(len(namespace.trigger_definitions()), 12)
        db.execute('CREATE TABLE owner_admissions (id TEXT PRIMARY KEY)')
        db.execute('BEGIN IMMEDIATE'); namespace.schema(db); db.commit()
        actual = {name for name, in db.execute("SELECT name FROM sqlite_master WHERE type='trigger'")}
        self.assertEqual(actual, set(namespace.trigger_definitions(include_owner_admissions=True)))

    def test_schema_refuses_missing_or_changed_protection(self):
        for alteration in ('missing', 'changed', 'extra', 'foreign_trigger', 'table'):
            with self.subTest(alteration=alteration):
                db, _ = self.fresh()
                name = next(iter(namespace.trigger_definitions()))
                if alteration == 'missing':
                    db.execute('DROP TRIGGER ' + name)
                elif alteration == 'changed':
                    db.execute('DROP TRIGGER ' + name)
                    db.execute(f'CREATE TRIGGER {name} BEFORE INSERT ON requests BEGIN SELECT 1; END')
                elif alteration == 'extra':
                    db.execute('CREATE TRIGGER duplum_foreign_ids_extra BEFORE INSERT ON requests BEGIN SELECT 1; END')
                elif alteration == 'foreign_trigger':
                    db.execute('CREATE TRIGGER fixture_foreign_change AFTER INSERT ON foreign_ids BEGIN SELECT 1; END')
                else:
                    db.execute('ALTER TABLE foreign_ids ADD COLUMN extra TEXT')
                db.execute('BEGIN IMMEDIATE')
                with self.assertRaises(namespace.NamespaceError) as refused:
                    namespace.schema(db)
                self.assertEqual(refused.exception.code, 'schema_unavailable')
                db.rollback()

    def test_schema_requires_a_writer_complete_bridge_tables_and_exact_policy_keys(self):
        db, _ = self.fresh()
        with self.assertRaises(namespace.NamespaceError) as refused:
            namespace.schema(db)
        self.assertEqual(refused.exception.code, 'writer_required')
        db.execute('BEGIN IMMEDIATE')
        for policy in ({'INSERT': '0'}, {'INSERT': '', 'UPDATE': '0'}, {'INSERT': 0, 'UPDATE': '0'}):
            with self.subTest(policy=policy):
                with self.assertRaises(namespace.NamespaceError) as refused:
                    namespace.schema(db, policy)
                self.assertEqual(refused.exception.code, 'invalid_request_policy')
        db.rollback()
        db.execute('DROP TABLE peer_execution')
        db.execute('BEGIN IMMEDIATE')
        with self.assertRaises(namespace.NamespaceError) as refused:
            namespace.schema(db)
        self.assertEqual(refused.exception.code, 'schema_unavailable')
        db.rollback()


if __name__ == '__main__':
    unittest.main()
