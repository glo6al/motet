"""Removal retries preserve the last good backup and replaced entries."""
from pathlib import Path
import runpy
import shutil
import unittest
from duplum import backup

Review = runpy.run_path(str(Path(__file__).with_name('test_backup_review.py')))['ReviewTests']


class ResumptionTests(unittest.TestCase):
    setUp = Review.setUp
    mkdir = Review.mkdir
    write = Review.write
    database = Review.database
    make = Review.make
    interrupted_removal = Review.interrupted_removal

    def retry(self, hidden):
        return backup.remove_backup(hidden.parent, hidden.name[:-len('.removing')], state_dir=self.root)

    def test_retry_cannot_remove_the_only_remaining_backup(self):
        hidden = self.interrupted_removal()
        other = backup.list_backups(hidden.parent)[0]
        shutil.rmtree(hidden.parent / other['name'])
        before = {str(p.relative_to(hidden)): p.read_bytes() for p in hidden.rglob('*') if p.is_file()}
        with self.assertRaises(backup.BackupError) as caught:
            self.retry(hidden)
        self.assertEqual(caught.exception.kind, 'only_backup')
        self.assertEqual({str(p.relative_to(hidden)): p.read_bytes() for p in hidden.rglob('*') if p.is_file()}, before)

    def test_retry_preserves_a_replaced_file_with_identical_bytes(self):
        hidden = self.interrupted_removal()
        target = hidden / 'attachments' / 'ledger.sqlite3'
        data = target.read_bytes()
        parked = self.root / 'fictional-held-file'
        target.rename(parked)
        self.write(target, data)
        with self.assertRaises(backup.BackupError) as caught:
            self.retry(hidden)
        self.assertEqual(caught.exception.kind, 'remove_interrupted')
        self.assertEqual(target.read_bytes(), data)
        self.assertEqual(parked.read_bytes(), data)
        self.assertTrue(backup.verify_backup(hidden.parent, backup.list_backups(hidden.parent)[0]['name']))

    def test_retry_preserves_a_replaced_folder_with_identical_contents(self):
        hidden = self.interrupted_removal()
        target = hidden / 'attachments' / 'objects'
        parked = self.root / 'fictional-held-folder'
        target.rename(parked)
        self.mkdir(target)
        with self.assertRaises(backup.BackupError) as caught:
            self.retry(hidden)
        self.assertEqual(caught.exception.kind, 'remove_interrupted')
        self.assertTrue(target.is_dir())
        self.assertTrue(parked.is_dir())
        self.assertTrue(backup.verify_backup(hidden.parent, backup.list_backups(hidden.parent)[0]['name']))

    def test_remove_checks_source_overlap_before_creating_a_lock(self):
        name = '20261201T000000Z-manual-' + 'a' * 8
        destination = self.root / 'attachments'
        before = sorted(str(p.relative_to(self.root)) for p in self.root.rglob('*'))
        with self.assertRaises(backup.BackupError) as caught:
            backup.remove_backup(destination, name, state_dir=self.root)
        self.assertEqual(caught.exception.kind, 'source_overlap')
        self.assertEqual(sorted(str(p.relative_to(self.root)) for p in self.root.rglob('*')), before)


del Review

if __name__ == '__main__':
    unittest.main()
