"""Native source pins, read-only opens and recovery's inventory bound stay in callers."""
from contextlib import closing
import json
import os
from pathlib import Path
import sqlite3
import tempfile
import unittest
from unittest.mock import patch
import uuid

from duplum import antigravity, codex_transcript, peer_bridge, peer_recovery, private_storage
from duplum.delivery_records import DeliveryRecords
from duplum.native_records import NativeOperations


def outcome(function):
    try:
        return function(), None
    except BaseException as error:
        return None, error


def identifier(number):
    return str(uuid.UUID(int=number))


class NativeReaderBoundaryTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name).resolve()

    def codex_file(self, path, names, *, wal=False):
        with closing(sqlite3.connect(str(path))) as db:
            if wal:
                self.assertEqual(db.execute('PRAGMA journal_mode=WAL').fetchone(), ('wal',))
            db.execute('CREATE TABLE threads(id,rollout_path,cwd,archived,source)')
            db.executemany('INSERT INTO threads VALUES (?,?,?,?,?)',
                           [(name, name + '.jsonl', str(self.root), 0, 'cli') for name in names])
            db.commit()

    def antigravity_files(self, *, wal=False):
        home = self.root / 'fixture-home'
        root = home / '.gemini' / 'antigravity'
        native = root / 'brain' / identifier(17) / '.system_generated' / 'logs' / 'transcript.jsonl'
        native.parent.mkdir(parents=True)
        native.write_bytes(b'Fictional native source.\n')
        database = root / 'conversation_summaries.db'
        with closing(sqlite3.connect(str(database))) as db:
            if wal:
                self.assertEqual(db.execute('PRAGMA journal_mode=WAL').fetchone(), ('wal',))
            db.execute('CREATE TABLE conversation_summaries(conversation_id,title,workspace_uris,status,'
                       'agent_name,parent_conversation_id,not_fully_idle,project_id,nesting_depth,last_modified_time)')
            db.execute('INSERT INTO conversation_summaries VALUES (?,?,?,?,?,?,?,?,?,?)',
                       (identifier(17), 'Fictional metadata', json.dumps([self.root.as_uri()]),
                        'CASCADE_RUN_STATUS_IDLE', '', '', 0, 'fictional-project', 0, '2026-01-01T00:00:00Z'))
            db.commit()
        return home, native, database

    @unittest.skipUnless(private_storage.folder_walk_available(),
                         'Native index validation requires the existing no-link folder walk.')
    def test_index_refuses_replacement_rows_after_the_original_source_is_pinned(self):
        path, replacement, pinned = (self.root / name for name in
                                      ('state_5.sqlite', 'replacement.sqlite', 'pinned-original.sqlite'))
        self.codex_file(path, ['original'])
        replacement_names = ['replacement-' + str(number) for number in range(5)]
        self.codex_file(replacement, replacement_names)
        opened, rows_read = [], []
        real_open, real_rows = codex_transcript.open_regular, NativeOperations.thread_rows
        def opening(root, selected):
            source, stamp = real_open(root, selected)
            opened.append(str(selected))
            if len(opened) == 1:
                # Close before renaming so the same race fixture also works on Windows.
                source.close()
                path.replace(pinned)
                replacement.replace(path)
                source, kept = real_open(root, pinned)
                self.assertEqual((stamp.st_dev, stamp.st_ino), (kept.st_dev, kept.st_ino))
            return source, stamp
        def reading(operations, fields, selected, params):
            cursor = real_rows(operations, fields, selected, params)
            class Cursor:
                def fetchall(self):
                    rows = cursor.fetchall()
                    rows_read.extend(row[0] for row in rows)
                    return rows
            return Cursor()
        with patch.object(codex_transcript, 'open_regular', new=opening), \
                patch.object(NativeOperations, 'thread_rows', new=reading):
            result, error = outcome(lambda: codex_transcript.index(str(self.root)))
        self.assertIsNone(result)
        self.assertIsInstance(error, codex_transcript.TemporaryUnavailable)
        self.assertEqual(str(error), 'Codex native index changed during lookup.')
        self.assertEqual(rows_read, replacement_names)
        self.assertEqual(opened, [str(path), str(path)])

    def test_messaging_summary_refuses_a_transcript_replaced_during_the_real_query(self):
        home, native, database = self.antigravity_files()
        replacement = native.with_name('replacement.jsonl')
        replacement.write_bytes(b'Fictional replacement source.\n')
        previous = native.stat()
        calls, query = [], NativeOperations.summary
        def reading(operations, selected, messaging):
            calls.append((selected, messaging))
            replacement.replace(native)
            return query(operations, selected, messaging)
        with patch.object(NativeOperations, 'summary', new=reading):
            result, error = outcome(lambda: antigravity.messaging_metadata(native, str(home)))
        self.assertIsNone(error)
        self.assertEqual(result, {})
        self.assertEqual(calls, [(identifier(17), True)])
        current = native.stat()
        self.assertNotEqual((previous.st_dev, previous.st_ino), (current.st_dev, current.st_ino))
        self.assertEqual(native.read_bytes(), b'Fictional replacement source.\n')

    def _assert_read_only_open(self, module, database, read, expected_name, table):
        def sidecars():
            return {suffix for suffix in ('-wal', '-shm') if Path(str(database) + suffix).exists()}
        # Compare sidecars with SQLite's own explicit read-only open on this runtime.
        with closing(sqlite3.connect(database.as_uri() + '?mode=ro', uri=True)) as control:
            self.assertEqual(control.execute('SELECT COUNT(*) FROM ' + table).fetchone(), (1,))
        expected = sidecars()
        # Keep the valid WAL companions: older SQLite needs them for this read-only reopen.
        before, calls = database.read_bytes(), []
        class SQLite:
            def __getattr__(self, name):
                return getattr(sqlite3, name)
            def connect(self, *args, **kwargs):
                calls.append((args, kwargs))
                return sqlite3.connect(*args, **kwargs)
        with patch.object(module, 'sqlite3', new=SQLite()):
            result, error = outcome(read)
        self.assertIsNone(error)
        self.assertEqual(expected_name(result), 'Fictional metadata')
        self.assertEqual(len(calls), 1)
        self.assertTrue(calls[0][0][0].endswith('?mode=ro'))
        self.assertIs(calls[0][1].get('uri'), True)
        self.assertEqual(sidecars(), expected)
        self.assertEqual(database.read_bytes(), before)

    @unittest.skipUnless(private_storage.folder_walk_available(),
                         'Native index validation requires the existing no-link folder walk.')
    def test_index_uses_read_only_mode_and_preserves_the_same_wal_sidecars(self):
        database = self.root / 'state_5.sqlite'
        self.codex_file(database, ['Fictional metadata'], wal=True)
        self._assert_read_only_open(codex_transcript, database,
            lambda: codex_transcript.index(str(self.root)), lambda result: next(iter(result)), 'threads')

    def test_summary_uses_read_only_mode_and_preserves_the_same_wal_sidecars(self):
        home, native, database = self.antigravity_files(wal=True)
        self._assert_read_only_open(antigravity, database,
            lambda: antigravity.metadata(native, str(home)), lambda result: result.get('name'),
            'conversation_summaries')


@unittest.skipUnless(peer_recovery.recovery_available(),
                     'Recovery checks proof files with POSIX owner and mode rules: macOS and Linux only.')
class RecoveryInventoryBoundaryTests(unittest.TestCase):
    def test_actual_dry_run_lists_one_hundred_but_refuses_one_hundred_and_one(self):
        with tempfile.TemporaryDirectory() as temporary:
            state = Path(temporary).resolve()
            database = state / 'officer-messages.sqlite3'
            fd = private_storage.open_private_rw(str(database), True)
            os.close(fd)
            target = 'x:' + identifier(999)
            snapshot = json.dumps(dict(agent_id=target, name='Fictional target', provider='codex',
                                       identity_revision='a' * 64, project_id='b' * 64))
            def append(number):
                with closing(sqlite3.connect(str(database))) as db:
                    if number == 1:
                        peer_bridge.shared_schema(db)
                    records = DeliveryRecords._borrowed(db)
                    records.shared_insert_admission(identifier(number), target, snapshot, 'c' * 64,
                        identifier(1000 + number), identifier(9999), 1., 'Fictional preview')
                    records.shared_set_launched(2., identifier(1000 + number))
                    db.commit()
            with closing(sqlite3.connect(str(database))) as db:
                peer_bridge.shared_schema(db)
                records = DeliveryRecords._borrowed(db)
                for number in range(1, 101):
                    records.shared_insert_admission(identifier(number), target, snapshot, 'c' * 64,
                        identifier(1000 + number), identifier(9999), 1., 'Fictional preview')
                    records.shared_set_launched(2., identifier(1000 + number))
                db.commit()
            before = database.read_bytes()
            result, error = outcome(lambda: peer_recovery.recover(str(state)))
            self.assertIsNone(error)
            self.assertIs(result['applied'], False)
            self.assertEqual([row['client_id'] for row in result['requests']],
                             [identifier(number) for number in range(1, 101)])
            self.assertEqual({row['status'] for row in result['requests']}, {'excluded'})
            self.assertEqual({row['reason'] for row in result['requests']},
                             {'Original ledger authentication key is unavailable.'})
            self.assertEqual(database.read_bytes(), before)
            append(101)
            before = database.read_bytes()
            result, error = outcome(lambda: peer_recovery.recover(str(state)))
            self.assertIsNone(result)
            self.assertIsInstance(error, peer_recovery.RecoveryError)
            self.assertEqual(str(error), 'Recovery inventory exceeds its bound; provide an explicit allowlist.')
            self.assertEqual(database.read_bytes(), before)


if __name__ == '__main__':
    unittest.main()
