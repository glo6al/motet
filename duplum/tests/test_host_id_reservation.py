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
from duplum import namespace, storage  # noqa: E402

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

    def folder(self):
        """A temporary folder removed only after every connection opened in it is closed: clean-ups run last
        registered first, and Windows cannot remove a file SQLite still holds open."""
        folder = tempfile.TemporaryDirectory(prefix='fictional-5c0-')
        self.addCleanup(folder.cleanup)
        return folder.name

    def connected(self, folder, timeout=0):
        db = sqlite3.connect(Path(folder) / 'fictional-bridge.sqlite3', timeout=timeout, check_same_thread=False)
        self.addCleanup(db.close)
        return db

    def test_both_facts_are_read_in_one_snapshot(self):
        folder = self.folder()
        first = self.connected(folder)
        tables(first)
        first.execute('INSERT INTO requests VALUES (?, ?)', (FREE, 'fictional payload'))
        first.commit()
        other = self.connected(folder)
        existing, outcome = namespace.NamespaceOperations.existing_class, []

        class Read:
            def __init__(self, row):
                self.row = row

            def fetchone(self):
                return self.row

        def between(operations, ident):                # after the first read, before the second
            row = existing(operations, ident).fetchone()
            try:                                       # in one commit: reserve the ID and drop its request row
                other.execute('BEGIN IMMEDIATE')
                other.execute("INSERT INTO foreign_ids VALUES (?, 'attachment')", (FREE,))
                other.execute('DELETE FROM requests WHERE id=?', (FREE,))
                other.commit()
                outcome.append('committed')
            except sqlite3.OperationalError:
                other.rollback()
                outcome.append('held off')
            return Read(row)
        ns = namespace.Namespace(first, threading.RLock())
        with mock.patch.object(namespace.NamespaceOperations, 'existing_class', autospec=True, side_effect=between):
            status = ns.host_id_status(FREE)
        self.assertNotEqual(status, 'free', 'occupied throughout: never free')
        self.assertEqual((status, outcome), ('delivery', ['held off']), 'one snapshot: no commit between the reads')
        self.assertFalse(first.in_transaction, 'the read transaction is ended')

    def test_two_connections_reserving_one_host_id_have_exactly_one_winner(self):
        for first_class, second_class, expected in (('control', 'control', [False, True]),
                                                    ('control', 'managed', ['class_conflict', True])):
            with self.subTest(first=first_class, second=second_class):
                folder = self.folder()
                tables(self.connected(folder))
                one = namespace.Namespace(self.connected(folder, timeout=10), threading.RLock())
                two = namespace.Namespace(self.connected(folder, timeout=10), threading.RLock())
                insert, inside, go, results = namespace.NamespaceOperations.insert_foreign, threading.Event(), \
                    threading.Event(), []
                begin, lookup, trying = (namespace.NamespaceOperations.begin_reservation,
                                         namespace.NamespaceOperations.existing_class, threading.Event())

                def begins(operations):                    # the other connection is about to take its writer
                    if threading.current_thread().name == 'second':
                        trying.set()
                    return begin(operations)

                def looks(operations, ident):              # or, with no writer of its own, has read already
                    found = lookup(operations, ident)
                    if threading.current_thread().name == 'second':
                        trying.set()
                    return found

                def held(operations, ident, category):
                    found = insert(operations, ident, category)
                    if threading.current_thread().name == 'first':
                        inside.set()
                        go.wait(10)                        # the winner holds its writer while the other tries
                    return found

                def reserve(ns, category):
                    try:
                        results.append(ns.reserve(FREE, category))
                    except namespace.NamespaceError as error:
                        results.append(error.code)
                with mock.patch.object(namespace.NamespaceOperations, 'insert_foreign', autospec=True, side_effect=held), \
                        mock.patch.object(namespace.NamespaceOperations, 'begin_reservation', autospec=True,
                                          side_effect=begins), \
                        mock.patch.object(namespace.NamespaceOperations, 'existing_class', autospec=True,
                                          side_effect=looks):
                    winner = threading.Thread(target=reserve, args=(one, first_class), name='first')
                    winner.start()
                    self.assertTrue(inside.wait(10))
                    loser = threading.Thread(target=reserve, args=(two, second_class), name='second')
                    loser.start()
                    self.assertTrue(trying.wait(10), 'the other connection is inside its reservation')
                    go.set()
                    winner.join(10)
                    loser.join(20)
                self.assertEqual(sorted(results, key=str), sorted(expected, key=str))
                self.assertEqual(self.rows(self.connected(folder)), [(FREE, first_class)])

    def free_lock(self, folder):
        """The file's writer lock can be taken at once by another connection: nobody left it held."""
        probe = self.connected(folder)
        probe.execute('BEGIN IMMEDIATE')
        probe.rollback()

    @unittest.skipUnless(hasattr(sqlite3, 'LEGACY_TRANSACTION_CONTROL'),
                         'connections opened with autocommit= exist from Python 3.12; before it, every connection '
                         'uses the legacy transaction control these methods end by commit() and rollback()')
    def test_an_autocommit_connection_is_refused_and_left_as_it_was(self):
        folder = self.folder()
        tables(self.connected(folder))
        db = sqlite3.connect(Path(folder) / 'fictional-bridge.sqlite3', timeout=0, autocommit=True)
        self.addCleanup(db.close)
        ns = namespace.Namespace(db, threading.RLock())
        with self.assertRaises(namespace.NamespaceError) as status:
            ns.host_id_status(FREE)
        self.assertEqual(status.exception.code, 'unavailable', 'its own transaction could not be ended')
        self.assertFalse(db.in_transaction)
        self.free_lock(folder)
        for category in namespace.HOST_CLASSES:
            with self.subTest(category=category):
                with self.assertRaises(namespace.NamespaceError) as reserved:
                    ns.reserve(FREE, category)
                self.assertEqual(reserved.exception.code, 'unavailable', 'its commit would not be durable')
                self.assertFalse(db.in_transaction)
                self.free_lock(folder)
                self.assertEqual(self.rows(self.connected(folder)), [], 'nothing written')

    @unittest.skipUnless(hasattr(sqlite3, 'LEGACY_TRANSACTION_CONTROL'),
                         'connections opened with autocommit= exist from Python 3.12')
    def test_a_connection_that_always_holds_a_transaction_reads_in_it_and_never_reserves(self):
        folder = self.folder()
        tables(self.connected(folder))
        db = sqlite3.connect(Path(folder) / 'fictional-bridge.sqlite3', timeout=0, autocommit=False)
        self.addCleanup(db.close)
        ns = namespace.Namespace(db, threading.RLock())
        self.assertEqual(ns.host_id_status(FREE), 'free')
        self.assertTrue(db.in_transaction, "the caller's transaction is left open, as it was found")
        self.free_lock(folder)
        for category in namespace.HOST_CLASSES:
            with self.subTest(category=category):
                with self.assertRaises(namespace.NamespaceError) as reserved:
                    ns.reserve(FREE, category)
                self.assertEqual(reserved.exception.code, 'transaction_active')
                self.assertEqual(self.rows(self.connected(folder)), [], 'nothing written')

    def test_the_status_read_relies_on_the_delete_journal_the_storage_requires(self):
        """The contract names DELETE: there a caller's open read keeps every other commit out. The bridge's
        storage refuses any other journal, so a caller can never hold an older snapshot that still says free."""
        self.assertIn('DELETE journal mode', ' '.join(namespace.Namespace.host_id_status.__doc__.split()))
        folder = self.folder()
        db = self.connected(folder)
        self.assertEqual(db.execute('PRAGMA main.journal_mode').fetchone(), ('delete',))
        storage._delete_mode(db)
        self.assertEqual(db.execute('PRAGMA main.journal_mode=WAL').fetchone(), ('wal',))
        with self.assertRaises(storage.StorageError) as wal:
            storage._delete_mode(db)
        self.assertEqual(wal.exception.kind, 'journal_mode')

    def test_the_attachment_statements_are_the_bases_exactly(self):
        """The statements a new, a repeated and a conflicting attachment reservation run, as traced at 7cf18b6.
        Bound values are written as ?, so the comparison holds however a SQLite version prints them."""
        db, ns = self.fresh()
        db.execute('INSERT INTO requests VALUES (?, ?)', (OTHER, 'fictional payload'))
        db.commit()
        seen = []
        db.set_trace_callback(lambda sql: seen.append(re.sub(r"'(?:[^']|'')*'", '?', re.sub(r'\s+', ' ', sql)).strip()))
        conflict = ("SELECT 1 FROM main.requests WHERE id=? UNION ALL SELECT 1 FROM main.peer_requests WHERE "
                    "transport_id=? UNION ALL SELECT 1 FROM main.shared_bridge_requests WHERE transport_id=? UNION ALL "
                    "SELECT 1 FROM main.peer_execution WHERE request_id=? UNION ALL SELECT 1 FROM "
                    "main.peer_execution_events WHERE request_id=? UNION ALL SELECT 1 FROM main.peer_reply_admissions "
                    "WHERE request_id=? LIMIT 1")
        lookup, tables_read = 'SELECT class FROM main.foreign_ids WHERE id=?', "SELECT name FROM main.sqlite_master WHERE type=?"
        for call, result, statements in (
                (lambda: ns.reserve(FREE), True, ['BEGIN IMMEDIATE', lookup, tables_read, conflict,
                                                  'INSERT INTO main.foreign_ids VALUES (?,?)', 'COMMIT']),
                (lambda: ns.reserve(FREE), False, ['BEGIN IMMEDIATE', lookup, 'COMMIT']),
                (lambda: ns.reserve(OTHER), 'namespace_conflict', ['BEGIN IMMEDIATE', lookup, tables_read, conflict,
                                                                   'ROLLBACK'])):
            seen.clear()
            try:
                got = call()
            except namespace.NamespaceError as error:
                got = error.code
            self.assertEqual((got, seen), (result, statements))

    def test_an_owner_admission_reads_as_delivery_as_a_reservation_refuses_it(self):
        db = sqlite3.connect(':memory:')
        self.addCleanup(db.close)
        db.execute('CREATE TABLE owner_admissions (id TEXT PRIMARY KEY)')
        tables(db)
        db.execute('INSERT INTO owner_admissions VALUES (?)', (FREE,))   # an owner send, accepted or refused
        db.commit()
        ns = namespace.Namespace(db, threading.RLock())
        self.assertEqual(ns.host_id_status(FREE), 'delivery')
        with self.assertRaises(namespace.NamespaceError) as refused:
            ns.reserve(FREE, 'control')
        self.assertEqual(refused.exception.code, 'namespace_conflict', 'the status agrees with the reservation')
        db.execute('INSERT INTO requests VALUES (?, ?)', (FREE, 'fictional payload'))   # not reserved: the triggers
        db.rollback()                                                                    # do not refuse it

    def test_ids_are_compared_exactly_as_stored_whatever_their_length(self):
        db, ns = self.fresh()
        ns.reserve(FREE, 'control')
        self.assertEqual(ns.host_id_status(FREE.upper()), 'free', 'no case folding: the host passes IDs as stored')
        for ident in ('x', 'y' * 301, FREE + ' '):
            with self.subTest(length=len(ident)):
                self.assertEqual(ns.host_id_status(ident), 'free')
                self.assertTrue(ns.reserve(ident, 'managed'))
                self.assertEqual(ns.host_id_status(ident), 'reserved:managed')

    def test_host_operations_have_only_the_declared_production_callers(self):
        callers = []
        for folder in (ROOT / 'src', PACKAGE / 'src' / 'duplum'):
            for path in sorted(folder.rglob('*.py')):
                text = path.read_text(encoding='utf-8')
                if 'host_id_status' in text or re.search(r"reserve\([^)]*'(control|managed|unsent)'", text):
                    callers.append(path.relative_to(ROOT).as_posix())
        self.assertEqual(callers, ['src/officer_messaging.py', 'duplum/src/duplum/namespace.py'],
                         'only the declared host endpoint and namespace implementation')


if __name__ == '__main__':
    unittest.main()
