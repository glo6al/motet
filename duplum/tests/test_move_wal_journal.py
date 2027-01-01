"""The offline move will not replay a journal that would switch H or D to WAL."""

from contextlib import closing
import ast
from pathlib import Path
import re
import runpy
import sqlite3
import sys
import unittest
from unittest.mock import patch

from duplum import move_storage, storage


_fixtures = runpy.run_path(str(Path(__file__).with_name('test_move_storage.py')))
write_hot_journal = _fixtures['write_hot_journal']
private_bytes = _fixtures['private_bytes']
_coordinator = runpy.run_path(str(Path(__file__).with_name('test_move_coordinator.py')))


def tree_snapshot(folder):
    snapshot = {}
    for path in folder.rglob('*'):
        state = path.stat()
        snapshot[path.relative_to(folder)] = (state.st_dev, state.st_ino, state.st_mode,
                                              path.read_bytes() if path.is_file() else None)
    return snapshot


class MoveWalJournalTests(unittest.TestCase):
    def new_pair(self):
        fixture = _fixtures['MoveStorageTests']()
        fixture.setUp()
        self.addCleanup(fixture.doCleanups)
        fixture.prepare()
        return fixture

    def make_wal_journal(self, database, location):
        image = bytearray(database.read_bytes())
        image[18:20] = b'\x02\x02'
        if location == 'following-header':
            journal = write_hot_journal(database, image, (2,))
            first = journal.read_bytes()
            journal.unlink()
            journal = write_hot_journal(database, image, (1,))
            second = journal.read_bytes()
            journal.write_bytes(first + bytes((-len(first)) % 512) + second)
        else:
            journal = write_hot_journal(database, image, (1,) if location == 'first' else (2, 1))
            if location == 'all-records':
                with journal.open('r+b') as output:
                    output.seek(8)
                    output.write(b'\xff\xff\xff\xff')
        return journal

    def test_hot_wal_page_refuses_before_sqlite_and_preserves_both_files(self):
        for side in ('h', 'd'):
            for location in ('first', 'second', 'following-header', 'all-records'):
                with self.subTest(side=side, location=location):
                    fixture = self.new_pair()
                    database = getattr(fixture, side)
                    journal = self.make_wal_journal(database, location)
                    before = tree_snapshot(fixture.host)
                    for _ in range(2):
                        with patch.object(storage, '_connect', side_effect=AssertionError('SQLite opened')):
                            with self.assertRaises(storage.StorageError) as caught:
                                fixture.recover()
                        self.assertEqual(caught.exception.kind, 'layout_unplaced')
                        self.assertEqual(tree_snapshot(fixture.host), before)
                        self.assertTrue(journal.is_file())

    def test_one_file_start_leaves_both_unmarked_wal_forms_unrecognised(self):
        source = Path(__file__).resolve().parents[2] / 'src'
        with patch.object(sys, 'path', [str(source), *sys.path]):
            from officer_messaging import MessagingStore
        for form in ('header', 'journal'):
            with self.subTest(form=form):
                case = _coordinator['PartnerBuildTests']()
                case.setUp()
                self.addCleanup(case.doCleanups)
                case.h.write_bytes(b'')
                sessions = case.host.parent / 'fictional-sessions'
                sessions.mkdir()
                with patch.object(sys, 'path', [str(source), *sys.path]):
                    MessagingStore(str(case.host), str(sessions)).close()
                if form == 'header':
                    with closing(sqlite3.connect(str(case.h))) as db:
                        self.assertEqual(db.execute('PRAGMA journal_mode=WAL').fetchone(), ('wal',))
                else:
                    self.make_wal_journal(case.h, 'first')
                before = tree_snapshot(case.host)
                first = case.run_move(with_result=True)
                self.assertEqual((first.outcome, first.row), ('unrecognised', 'E35'))
                self.assertEqual(tree_snapshot(case.host), before)
                for _ in range(3):
                    with patch.object(sys, 'path', [str(source), *sys.path]):
                        store = MessagingStore(str(case.host), str(sessions))
                        try:
                            self.assertEqual(store.db.execute('SELECT COUNT(*) FROM requests').fetchone(), (0,))
                        finally:
                            store.close()
                    self.assertEqual(case.h.read_bytes()[18:20], b'\x02\x02')
                    reopened = tree_snapshot(case.host)
                    again = case.run_move(with_result=True)
                    self.assertEqual((again.outcome, again.row), ('unrecognised', 'E35'))
                    self.assertEqual(tree_snapshot(case.host), reopened)

    def test_lone_wal_or_shm_does_not_hide_the_raw_host_state(self):
        for split in (False, True):
            for suffix in ('-wal', '-shm', 'both'):
                with self.subTest(split=split, suffix=suffix):
                    case = _coordinator['PartnerBuildTests']()
                    case.setUp()
                    self.addCleanup(case.doCleanups)
                    if split:
                        self.assertEqual(case.run_move(), 'moved')
                    for name in ('-wal', '-shm') if suffix == 'both' else (suffix,):
                        private_bytes(case.h.with_name(case.h.name + name), b'fixture companion')
                    before = tree_snapshot(case.host)
                    with patch.object(storage, '_connect', side_effect=AssertionError('SQLite opened')):
                        result = case.run_move(with_result=True)
                    expected = ('layout_unplaced', 'E38') if split else ('unrecognised', 'E35')
                    self.assertEqual((result.outcome, result.row), expected)
                    self.assertEqual(tree_snapshot(case.host), before)

    def test_live_host_journal_with_held_partner_lock_uses_raw_header(self):
        private = _coordinator['private_storage']
        for split, expected in ((False, ('waits', 'E12')), (True, ('unavailable', None))):
            with self.subTest(split=split):
                case = _coordinator['PartnerBuildTests']()
                case.setUp()
                self.addCleanup(case.doCleanups)
                if split:
                    self.assertEqual(case.run_move(), 'moved')
                else:
                    case.build()
                journal = write_hot_journal(case.h, case.h.read_bytes(), (1,))
                self.assertNotEqual(journal.read_bytes()[:1], b'\0')
                lock = private.open_private_rw(str(case.d.parent / storage.LOCK_FILE))
                try:
                    self.assertTrue(private.try_lock(lock))
                    before = tree_snapshot(case.host)
                    with patch.object(storage, '_connect', side_effect=AssertionError('SQLite opened')):
                        result = case.run_move(with_result=True)
                    self.assertEqual((result.outcome, result.row), expected)
                    self.assertEqual(tree_snapshot(case.host), before)
                finally:
                    private.close_lock(lock)

    def test_inert_journal_does_not_hide_a_stray_partner_file(self):
        case = _coordinator['PartnerBuildTests']()
        case.setUp()
        self.addCleanup(case.doCleanups)
        _coordinator['private_storage'].make_private_folder(str(case.d.parent))
        private_bytes(case.d.parent / 'fictional-stray', b'fixture stray')
        alone = case.run_move(with_result=True)
        self.assertEqual((alone.outcome, alone.row), ('waits', 'E12'))
        journal = case.h.with_name(case.h.name + '-journal')
        for data in (b'', b'\0fixture'):
            with self.subTest(size=len(data)):
                private_bytes(journal, data)
                before = tree_snapshot(case.host)
                self.assertEqual(case.run_move(with_result=True), alone)
                self.assertEqual(tree_snapshot(case.host), before)
                journal.unlink()

    def test_named_superjournal_and_prepared_host_both_give_e38(self):
        for side in (None, 'host', 'partner', 'trailer'):
            with self.subTest(side=side):
                case = _coordinator['PartnerBuildTests']()
                case.setUp()
                self.addCleanup(case.doCleanups)
                self.assertEqual(case.run_move(), 'moved')
                origin = move_storage.recover_move_records(str(case.host)).origin
                marker = storage.encode_host_marker(origin, storage.CURRENT_READER + 1, 'prepared')
                with _fixtures['edit'](case.h) as db:
                    for name, value in marker.items():
                        db.execute(f'PRAGMA {name}={value}')
                d = case.d.with_name(storage.DATABASE)
                if side in ('host', 'partner'):
                    database = case.h if side == 'host' else d
                    private_bytes(database.with_name(database.name + '-mjA1B2C39D4'), b'')
                elif side == 'trailer':
                    write_hot_journal(d, d.read_bytes(), (1,), super_journal=case.host / 'fixture-superjournal')
                before = tree_snapshot(case.host)
                with patch.object(storage, '_connect', side_effect=AssertionError('SQLite opened')):
                    result = case.run_move(with_result=True)
                self.assertEqual((result.outcome, result.row), ('superjournal' if side else 'host_prepared', 'E38'))
                self.assertEqual(tree_snapshot(case.host), before)

    def test_empty_host_starts_on_one_file_as_before(self):
        case = _coordinator['PartnerBuildTests']()
        case.setUp()
        self.addCleanup(case.doCleanups)
        case.h.unlink()
        (case.host / storage.HOST_LOCK).unlink()
        source = Path(__file__).resolve().parents[2] / 'src'
        sessions = case.host.parent / 'fictional-sessions'
        sessions.mkdir()
        result = case.run_move(with_result=True)
        self.assertEqual((result.outcome, result.row, result.settings_row), ('fresh', None, None))
        self.assertEqual(move_storage.recover_move_records(str(case.host)).action, 'fresh')
        self.assertFalse(list(case.host.iterdir()))
        directories = ('duplum', 'restore-set-aside', 'put-back-20270101T030000Z')
        files = (storage.DATABASE, storage.ORIGIN_FILE, storage.LOCK_FILE, storage.PREPARING_DATABASE,
                 storage.PREPARING_ORIGIN, storage.PREPARING_JOURNAL, 'duplum-move.json',
                 '.duplum-move.json-000000000000000000000000', '.duplum-flush-probe-000000000000000000000000',
                 'restore.json', storage.HOST_DATABASE + '-wal', storage.HOST_DATABASE + '-mjA1B2C39D4')
        self.assertTrue(move_storage.fresh_state(case.host))
        for name in (*directories, *files):
            with self.subTest(name=name):
                path = case.host / name
                if name in directories:
                    _coordinator['private_storage'].make_private_folder(str(path))
                else:
                    private_bytes(path, b'')
                try:
                    before = tree_snapshot(case.host)
                    with patch.object(storage, '_connect', side_effect=AssertionError('SQLite opened')):
                        self.assertFalse(move_storage.fresh_state(case.host))
                        self.assertEqual(case.run_move(with_result=True).outcome, 'unavailable')
                        with self.assertRaises(storage.StorageError) as refused:
                            move_storage.recover_move_records(str(case.host))
                        self.assertEqual(refused.exception.kind, 'host_missing')
                    self.assertEqual(tree_snapshot(case.host), before)
                finally:
                    path.rmdir() if name in directories else path.unlink()
        with patch.object(sys, 'path', [str(source), *sys.path]):
            from officer_messaging import MessagingStore
            store = MessagingStore(str(case.host), str(sessions))
            try:
                self.assertEqual(store.db.execute('PRAGMA journal_mode').fetchone(), ('delete',))
                self.assertEqual(store.db.execute('SELECT COUNT(*) FROM requests').fetchone(), (0,))
            finally:
                store.close()
        self.assertTrue(case.h.is_file())
        self.assertFalse(case.d.parent.exists())
        self.assertFalse(move_storage.fresh_state(case.host))

    def test_shipped_sqlite_code_sets_no_mode_other_than_delete(self):
        def sql(node):
            if isinstance(node, ast.Constant) and isinstance(node.value, str):
                return node.value
            if isinstance(node, ast.JoinedStr):
                return ''.join(sql(part) for part in node.values)
            if isinstance(node, ast.BinOp) and isinstance(node.op, (ast.Add, ast.Mod)):
                return sql(node.left) + sql(node.right)
            return '?'

        root = Path(__file__).resolve().parents[2]
        settings = []
        for folder in (root / 'src', root / 'duplum' / 'src'):
            for path in folder.rglob('*.py'):
                if 'journal_mode' not in (source := path.read_text(encoding='utf-8')).lower():
                    continue
                for node in ast.walk(ast.parse(source)):
                    if isinstance(node, ast.Call) and node.args and getattr(node.func, 'attr', '') == 'execute':
                        statement = sql(node.args[0]).lower()
                        match = re.search(r'\bpragma\s+(?:[^.\s]+\.)?journal_mode\s*[=(]\s*([a-z?]*)', statement)
                        if match is not None:
                            settings.append((path.relative_to(root), node.lineno, match[1]))
        self.assertTrue(settings)
        self.assertEqual([site for site in settings if site[2] != 'delete'], [])

    def test_split_host_wal_journal_refuses_with_e38_without_changing_files(self):
        case = _coordinator['PartnerBuildTests']()
        case.setUp()
        self.addCleanup(case.doCleanups)
        self.assertEqual(case.run_move(), 'moved')
        self.make_wal_journal(case.h, 'first')
        before = tree_snapshot(case.host)
        result = case.run_move(with_result=True)
        self.assertEqual((result.outcome, result.row), ('layout_unplaced', 'E38'))
        self.assertEqual(tree_snapshot(case.host), before)

    def test_hot_delete_page_is_still_recovered(self):
        fixture = self.new_pair()
        previous = fixture.h.read_bytes()
        with _fixtures['edit'](fixture.h) as db:
            db.execute("UPDATE notes SET message='Transient fixture text'")
        journal = write_hot_journal(fixture.h, previous, (2, 1))
        self.assertEqual(fixture.recover().action, 'reuse')
        self.assertEqual(fixture.h.read_bytes(), previous)
        self.assertFalse(journal.exists())

    def test_superjournal_refusal_takes_precedence_over_wal_page(self):
        fixture = self.new_pair()
        self.make_wal_journal(fixture.h, 'first')
        image = fixture.d.read_bytes()
        write_hot_journal(fixture.d, image, (1,), super_journal=fixture.host / 'fixture-superjournal')
        before = tree_snapshot(fixture.host)
        with patch.object(storage, '_connect', side_effect=AssertionError('SQLite opened')):
            with self.assertRaises(storage.StorageError) as caught:
                fixture.recover()
        self.assertEqual(caught.exception.kind, 'superjournal')
        self.assertEqual(tree_snapshot(fixture.host), before)


if __name__ == '__main__':
    unittest.main()
