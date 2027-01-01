"""The offline move will not replay a journal that would switch H or D to WAL."""

from contextlib import closing
from pathlib import Path
import runpy
import sqlite3
import sys
import unittest
from unittest.mock import patch

from duplum import storage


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
                with patch.object(sys, 'path', [str(source), *sys.path]):
                    store = MessagingStore(str(case.host), str(sessions))
                    try:
                        self.assertEqual(store.db.execute('SELECT COUNT(*) FROM requests').fetchone(), (0,))
                    finally:
                        store.close()
                self.assertEqual(case.h.read_bytes()[18:20], b'\x02\x02')
                reopened = tree_snapshot(case.host)
                companions = sorted(path.name for path in reopened
                                    if path.name.startswith(case.h.name + '-'))
                # If ordinary startup leaves WAL companions, the raw H state
                # is unknown. Either way, the promised later move cannot run.
                expected = ('unavailable', None) if companions else ('unrecognised', 'E35')
                again = case.run_move(with_result=True)
                self.assertEqual((again.outcome, again.row), expected)
                self.assertEqual(tree_snapshot(case.host), reopened)
                print(f'Ordinary WAL start ({form}): {companions!r} -> {again.outcome}.')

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
