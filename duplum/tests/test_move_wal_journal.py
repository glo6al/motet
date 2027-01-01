"""The offline move will not replay a journal that would switch H or D to WAL."""

from pathlib import Path
import runpy
import unittest
from unittest.mock import patch

from duplum import storage


_fixtures = runpy.run_path(str(Path(__file__).with_name('test_move_storage.py')))
write_hot_journal = _fixtures['write_hot_journal']
private_bytes = _fixtures['private_bytes']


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
