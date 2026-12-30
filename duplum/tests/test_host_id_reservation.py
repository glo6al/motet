"""5c0: the bridge's host-ID operations, dormant. A host ID (a control, or a managed decision or stop) is reserved
on the bridge before the host writes it, and its status can be read first. An unsent ask never reserves: it only
reads the status, since its retry later sends that same ID as a bridge delivery. SQLite and the
bridge package only; fixture databases, fictional IDs."""
import hashlib
import json
from pathlib import Path
import re
import sqlite3
import sys
import tempfile
import threading
import unittest
from unittest import mock

PACKAGE = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(PACKAGE / 'src'))
from duplum import namespace  # noqa: E402

ROOT = PACKAGE.parent
FREE, OTHER, THIRD = ('fictional-host-id-1', 'fictional-host-id-2', 'fictional-host-id-3')
# The namespace's table and trigger SQL, as at the base: attachment reservations are guarded exactly as before.
SCHEMA_PIN = '23492d5e0e807846f3572df330ceb633c471e07db3bf39119f6a13e03b1ad219'


def tables(db):
    db.execute('CREATE TABLE requests (id TEXT PRIMARY KEY, data TEXT NOT NULL)')
    for table, column in namespace.BRIDGE_COLUMNS:
        db.execute(f'CREATE TABLE {table} ({column} TEXT)')
    db.execute('BEGIN IMMEDIATE')
    namespace.schema(db)
    db.commit()


class HostIdTests(unittest.TestCase):
    def fresh(self):
        db = sqlite3.connect(':memory:')
        self.addCleanup(db.close)
        tables(db)
        return db, namespace.Namespace(db, threading.RLock())

    def rows(self, db):
        return db.execute('SELECT id, class FROM foreign_ids ORDER BY id').fetchall()

    def test_each_host_class_reserves_once_and_again_is_idempotent(self):
        for category in namespace.HOST_CLASSES:
            with self.subTest(category=category):
                db, ns = self.fresh()
                self.assertEqual(ns.host_id_status(FREE), 'free')
                self.assertTrue(ns.reserve(FREE, category))
                self.assertFalse(ns.reserve(FREE, category), 'the same class again: already reserved')
                self.assertEqual(self.rows(db), [(FREE, category)])
                self.assertEqual(ns.host_id_status(FREE), 'reserved:' + category)
                self.assertFalse(db.in_transaction, 'committed in its own transaction')

    def test_another_class_refuses(self):
        for first, then in (('control', 'managed'), ('managed', 'control'), ('managed', 'attachment'),
                            ('attachment', 'control')):
            with self.subTest(first=first, then=then):
                db, ns = self.fresh()
                ns.reserve(FREE, first)
                with self.assertRaises(namespace.NamespaceError) as refused:
                    ns.reserve(FREE, then)
                self.assertEqual(refused.exception.code, 'class_conflict')
                self.assertEqual(self.rows(db), [(FREE, first)], 'unchanged')

    def test_a_request_row_refuses_and_reads_as_delivery(self):
        for table, column in (namespace.REQUEST_COLUMN,) + namespace.BRIDGE_COLUMNS:
            with self.subTest(table=table):
                db, ns = self.fresh()
                if table == 'requests':
                    db.execute('INSERT INTO requests VALUES (?, ?)', (FREE, 'fictional payload'))
                else:
                    db.execute(f'INSERT INTO {table} ({column}) VALUES (?)', (FREE,))
                db.commit()
                self.assertEqual(ns.host_id_status(FREE), 'delivery')
                for category in namespace.HOST_CLASSES:
                    with self.assertRaises(namespace.NamespaceError) as refused:
                        ns.reserve(FREE, category)
                    self.assertEqual(refused.exception.code, 'namespace_conflict')
                self.assertEqual(self.rows(db), [])
                self.assertEqual(ns.host_id_status(OTHER), 'free', 'another ID is still free')

    def test_the_triggers_refuse_a_later_bridge_row_with_a_reserved_host_id(self):
        for category in namespace.HOST_CLASSES:
            db, ns = self.fresh()
            ns.reserve(FREE, category)
            for table, column in (namespace.REQUEST_COLUMN,) + namespace.BRIDGE_COLUMNS:
                with self.subTest(category=category, table=table):
                    with self.assertRaises(sqlite3.IntegrityError):
                        if table == 'requests':
                            db.execute('INSERT INTO requests VALUES (?, ?)', (FREE, 'fictional payload'))
                        else:
                            db.execute(f'INSERT INTO {table} ({column}) VALUES (?)', (FREE,))
                    db.rollback()
                    if table == 'requests':
                        db.execute('INSERT INTO requests VALUES (?, ?)', (OTHER, 'fictional payload'))
                        with self.assertRaises(sqlite3.IntegrityError):
                            db.execute('UPDATE requests SET id=? WHERE id=?', (FREE, OTHER))
                        db.rollback()
            self.assertEqual(db.execute('SELECT COUNT(*) FROM requests').fetchone(), (0,))

    def test_a_failed_or_busy_read_never_answers_free(self):
        db, ns = self.fresh()
        with mock.patch.object(namespace.NamespaceOperations, 'existing_class',
                               side_effect=sqlite3.OperationalError('database is locked')):
            with self.assertRaises(namespace.NamespaceError) as busy:
                ns.host_id_status(FREE)
        self.assertEqual(busy.exception.code, 'unavailable')
        with mock.patch.object(namespace.NamespaceOperations, 'conflict',
                               side_effect=sqlite3.DatabaseError('file is not a database')):
            with self.assertRaises(namespace.NamespaceError) as unreadable:
                ns.host_id_status(FREE)
        self.assertEqual(unreadable.exception.code, 'unavailable')
        bare = sqlite3.connect(':memory:')                 # no namespace table at all
        self.addCleanup(bare.close)
        with self.assertRaises(namespace.NamespaceError) as missing:
            namespace.Namespace(bare, threading.RLock()).host_id_status(FREE)
        self.assertEqual(missing.exception.code, 'unavailable')
        db.close()
        with self.assertRaises(namespace.NamespaceError) as closed:
            ns.host_id_status(FREE)
        self.assertEqual(closed.exception.code, 'unavailable')

    def test_a_really_busy_file_never_answers_free(self):
        with tempfile.TemporaryDirectory(prefix='fictional-5c0-') as folder:
            path = Path(folder) / 'fictional-bridge.sqlite3'
            holder = sqlite3.connect(path, timeout=0)
            try:
                tables(holder)
                reader = sqlite3.connect(path, timeout=0)
                try:
                    holder.execute('BEGIN EXCLUSIVE')       # another writer holds the whole file
                    with self.assertRaises(namespace.NamespaceError) as busy:
                        namespace.Namespace(reader, threading.RLock()).host_id_status(FREE)
                    self.assertEqual(busy.exception.code, 'unavailable')
                    holder.rollback()
                    self.assertEqual(namespace.Namespace(reader, threading.RLock()).host_id_status(FREE), 'free')
                finally:
                    reader.close()
            finally:
                holder.close()

    def test_an_unknown_class_or_id_is_refused_and_a_writer_is_never_joined(self):
        db, ns = self.fresh()
        for category in ('unsent', 'legacy', '', None, 'Control'):
            with self.subTest(category=category), self.assertRaises(namespace.NamespaceError) as refused:
                ns.reserve(FREE, category)
            self.assertEqual(refused.exception.code, 'invalid_class')
        for ident in ('', None, 7):
            with self.subTest(ident=ident), self.assertRaises(namespace.NamespaceError) as refused:
                ns.host_id_status(ident)
            self.assertEqual(refused.exception.code, 'invalid_id')
        db.execute('BEGIN IMMEDIATE')
        with self.assertRaises(namespace.NamespaceError) as joined:
            ns.reserve(FREE, 'control')
        self.assertEqual(joined.exception.code, 'transaction_active')
        db.rollback()
        self.assertEqual(self.rows(db), [])

    def test_an_unsent_ask_never_reserves_and_its_retry_is_still_a_delivery(self):
        db, ns = self.fresh()
        self.assertEqual(namespace.HOST_CLASSES, ('control', 'managed'))
        with self.assertRaises(namespace.NamespaceError) as refused:
            ns.reserve(FREE, 'unsent')
        self.assertEqual(refused.exception.code, 'invalid_class')
        self.assertEqual(ns.host_id_status(FREE), 'free', 'the ask only reads the status')
        table, column = namespace.BRIDGE_COLUMNS[0]
        db.execute(f'INSERT INTO {table} ({column}) VALUES (?)', (FREE,))   # the retry's bridge delivery
        db.commit()
        self.assertEqual(ns.host_id_status(FREE), 'delivery')
        self.assertEqual(self.rows(db), [])

    def test_attachment_reservations_are_byte_for_byte_as_before(self):
        source = json.dumps([namespace.FOREIGN_SQL, sorted(namespace.trigger_definitions().items()),
                             sorted(namespace.trigger_definitions(include_owner_admissions=True).items())])
        self.assertEqual(hashlib.sha256(source.encode()).hexdigest(), SCHEMA_PIN, 'the guards are unchanged')
        db, ns = self.fresh()
        self.assertTrue(ns.reserve(FREE))
        self.assertFalse(ns.reserve(FREE, 'attachment'))
        db.execute('INSERT INTO requests VALUES (?, ?)', (OTHER, 'fictional payload'))
        db.commit()
        with self.assertRaises(namespace.NamespaceError) as taken:
            ns.reserve(OTHER)
        self.assertEqual(taken.exception.code, 'namespace_conflict')
        db.execute('BEGIN IMMEDIATE')
        self.assertEqual(ns.backfill([OTHER, THIRD]), 2, 'a backfill still allows its existing payload')
        db.commit()
        self.assertEqual([line for line in db.iterdump() if 'foreign_ids' in line and line.startswith('INSERT')], [
            'INSERT INTO "foreign_ids" VALUES(\'%s\',\'attachment\');' % FREE,
            'INSERT INTO "foreign_ids" VALUES(\'%s\',\'attachment\');' % OTHER,
            'INSERT INTO "foreign_ids" VALUES(\'%s\',\'attachment\');' % THIRD])

    def test_nothing_outside_this_test_calls_the_host_operations(self):
        callers = []
        for folder in (ROOT / 'src', PACKAGE / 'src' / 'duplum'):
            for path in sorted(folder.rglob('*.py')):
                text = path.read_text(encoding='utf-8')
                if 'host_id_status' in text or re.search(r"reserve\([^)]*'(control|managed|unsent)'", text):
                    callers.append(path.relative_to(ROOT).as_posix())
        self.assertEqual(callers, ['duplum/src/duplum/namespace.py'], 'dormant: defined, never called')


if __name__ == '__main__':
    unittest.main()
