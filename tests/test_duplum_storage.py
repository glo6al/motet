"""Storage preparation leaves ordinary messaging and its native fence intact."""
from contextlib import closing, ExitStack, redirect_stderr, redirect_stdout
import hashlib
import io
import json
import os
from pathlib import Path
import runpy
import sqlite3
import sys
import tempfile
import unittest
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / 'src'))
import officer_messaging as messaging
import attachments_native_namespace as namespace
from attachments_owner_marker import sqlite_marker_available
from duplum import storage
from duplum.__main__ import main

JOURNALS = runpy.run_path(str(ROOT / 'duplum' / 'tests' / 'storage_journal_fixture.py'))


def native_supported():
    with closing(sqlite3.connect(':memory:')) as db:
        return sqlite_marker_available(db)


class StorageHostTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name).resolve()
        self.state, self.sessions = self.root / 'state', self.root / 'sessions'
        self.sessions.mkdir(mode=0o700)
        with closing(self.open_store()):
            pass

    def open_store(self):
        return messaging.MessagingStore(str(self.state), str(self.sessions))

    def files(self):
        return {str(path.relative_to(self.state)): hashlib.sha256(path.read_bytes()).hexdigest()
                for path in self.state.rglob('*') if path.is_file()}

    def schema(self):
        path = self.state / storage.HOST_DATABASE
        with closing(sqlite3.connect(path.as_uri() + '?mode=ro', uri=True)) as db:
            return db.execute('SELECT type,name,tbl_name,sql FROM sqlite_schema ORDER BY type,name').fetchall()

    def marker(self, state, reader=storage.CURRENT_READER):
        with closing(sqlite3.connect(str(self.state / storage.HOST_DATABASE))) as db:
            for name, value in storage.encode_host_marker(1793821, reader, state).items():
                db.execute('PRAGMA %s=%d' % (name, value))

    def test_unmarked_start_preserves_files_schema_and_existing_component_order(self):
        before, schema = self.files(), self.schema()
        order = []
        import claude_mod
        import antigravity_messages
        import peer_reply_delivery
        originals = (
            (messaging.peer_bridge, 'shared_schema'),
            (messaging.peer_inbox, 'schema'),
            (claude_mod, 'ClaudeMod'),
            (messaging.peer_bridge, 'PeerBridge'),
            (antigravity_messages, 'Messages'),
            (messaging.peer_bridge, 'SharedBridge'),
            (peer_reply_delivery, 'ReplyDelivery'),
        )
        connect = sqlite3.connect
        def traced(original, name):
            def invoke(*args, **kwargs):
                order.append(name)
                return original(*args, **kwargs)
            return invoke
        with ExitStack() as stack:
            for module, name in originals:
                stack.enter_context(patch.object(module, name, traced(getattr(module, name), name)))
            no_partner = stack.enter_context(patch.object(storage, 'open_checked', side_effect=AssertionError('No partner opener')))
            no_recovery = stack.enter_context(patch.object(storage, 'recover', side_effect=AssertionError('No recovery coordinator')))
            no_recovered_marker = stack.enter_context(patch.object(storage, 'read_host_marker',
                side_effect=AssertionError('No extra SQLite read without a journal')))
            connections = stack.enter_context(patch.object(sqlite3, 'connect', wraps=connect))
            with closing(self.open_store()):
                pass
        self.assertEqual(order, ['shared_schema', 'schema', 'ClaudeMod', 'PeerBridge', 'Messages',
                                 'SharedBridge', 'ReplyDelivery'])
        self.assertEqual(connections.call_count, 1)
        self.assertEqual(connections.call_args.args[0], str(self.state / storage.HOST_DATABASE))
        no_partner.assert_not_called()
        no_recovery.assert_not_called()
        no_recovered_marker.assert_not_called()
        self.assertFalse((self.state / 'duplum').exists())
        self.assertEqual(self.files(), before)
        self.assertEqual(self.schema(), schema)

    def test_hot_journal_restoring_a_marker_refuses_before_host_writes(self):
        database = self.state / storage.HOST_DATABASE
        for state, reader in (('prepared', storage.CURRENT_READER), ('split', storage.CURRENT_READER),
                              ('split', storage.CURRENT_READER + 1)):
            with self.subTest(state=state, reader=reader):
                self.marker(state, reader)
                committed = database.read_bytes()
                with closing(sqlite3.connect(str(database))) as db:
                    db.execute('PRAGMA application_id=0')
                    db.execute('PRAGMA user_version=0')
                JOURNALS['write_hot_journal'](str(database), committed)
                statements = []
                connect = sqlite3.connect
                def traced(*args, **kwargs):
                    db = connect(*args, **kwargs)
                    db.set_trace_callback(statements.append)
                    return db
                reason = storage.READER_REFUSAL if reader > storage.CURRENT_READER else storage.HOST_START_REFUSED
                with patch.object(sqlite3, 'connect', side_effect=traced), \
                        patch.object(messaging.peer_bridge, 'shared_schema',
                                     side_effect=AssertionError('No host schema after rollback')):
                    with self.assertRaisesRegex(messaging.MessagingStorageUnavailable, reason):
                        self.open_store()
                self.assertEqual(database.read_bytes(), committed)
                self.assertFalse(Path(str(database) + '-journal').exists())
                self.assertTrue(statements)
                self.assertTrue(all(sql in ('PRAGMA main.application_id', 'PRAGMA main.user_version')
                                    for sql in statements), statements)

    def test_hot_journal_without_a_marker_recovers_on_the_existing_start_path(self):
        database = self.state / storage.HOST_DATABASE
        committed = database.read_bytes()
        with closing(sqlite3.connect(str(database))) as db:
            db.execute('PRAGMA user_version=9')
        JOURNALS['write_hot_journal'](str(database), committed)
        with patch.object(storage, 'read_host_marker', wraps=storage.read_host_marker) as recovered_marker:
            with closing(self.open_store()) as store:
                self.assertEqual(store.db.execute('PRAGMA user_version').fetchone(), (0,))
                self.assertEqual(store._rows(), [])
        recovered_marker.assert_called_once()
        self.assertFalse(Path(str(database) + '-journal').exists())

    def test_prepared_or_split_start_refuses_before_sqlite_opens_or_changes_records(self):
        for state in ('prepared', 'split'):
            with self.subTest(state=state):
                self.marker(state)
                before = self.files()
                with patch.object(sqlite3, 'connect', side_effect=AssertionError('SQLite must not open marked storage')):
                    with self.assertRaisesRegex(messaging.MessagingStorageUnavailable, storage.HOST_START_REFUSED):
                        self.open_store()
                self.assertEqual(self.files(), before)
                self.assertFalse((self.state / 'duplum').exists())

    def test_higher_reader_has_the_same_fixed_refusal_without_opening_sqlite(self):
        self.marker('split', storage.CURRENT_READER + 1)
        before = self.files()
        with patch.object(sqlite3, 'connect', side_effect=AssertionError('No reader may open this format')):
            with self.assertRaisesRegex(messaging.MessagingStorageUnavailable, storage.READER_REFUSAL):
                self.open_store()
        self.assertEqual(self.files(), before)

    def test_status_command_is_read_only_and_has_no_move_or_fold_back_command(self):
        before, schema = self.files(), self.schema()
        output = io.StringIO()
        with redirect_stdout(output):
            self.assertEqual(main(['storage', 'status', '--state-dir', str(self.state)]), 0)
        report = json.loads(output.getvalue())
        self.assertEqual(report['state'], 'unsplit')
        self.assertIsNone(report['origin_match'])
        self.assertEqual(report['reader'], storage.CURRENT_READER)
        for action in ('migrate', 'fold-back'):
            with self.subTest(action=action), redirect_stderr(io.StringIO()), self.assertRaises(SystemExit) as error:
                main(['storage', action, '--state-dir', str(self.state)])
            self.assertEqual(error.exception.code, 2)
        self.assertEqual(self.files(), before)
        self.assertEqual(self.schema(), schema)

    @unittest.skipUnless(native_supported(), 'Native namespace checks require sqlite_marker_available')
    def test_coordinator_connection_is_rejected_by_the_unchanged_native_fence(self):
        fence = namespace.NativeNamespaceFence(str(self.state))
        with closing(self.open_store()) as ordinary:
            ordinary.db.execute('PRAGMA synchronous=FULL')
            fence.initialize_owner(ordinary.db, ordinary.lock)
            with fence.owner_open() as expected:
                fence.require_owner_connection(ordinary.db, expected)
        seen = []
        full_sync = storage._full_sync
        def separate(db, schemas=('main',)):
            seen.append(db)
            with self.assertRaises(namespace.NamespaceError):
                fence.require_owner_connection(db, expected)
            return full_sync(db, schemas)
        with patch.object(storage, '_full_sync', separate):
            report = storage.recover(str(self.state))
        self.assertEqual(report['state'], 'unsplit')
        self.assertEqual(len(seen), 1)
        with self.assertRaises(sqlite3.ProgrammingError):
            seen[0].execute('SELECT 1')
        with closing(self.open_store()) as ordinary:
            with fence.owner_open() as expected:
                fence.require_owner_connection(ordinary.db, expected)


if __name__ == '__main__':
    unittest.main()
