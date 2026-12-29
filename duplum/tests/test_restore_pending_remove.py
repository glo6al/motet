"""Backup removal checks restore state on both sides of command exclusion."""
from contextlib import contextmanager
import hashlib
from pathlib import Path
import runpy
import unittest
from unittest.mock import patch

from duplum import backup, restore_journal as journal, restore_state
from duplum.restore_locks import hold_restore_locks

fixture = runpy.run_path(str(Path(__file__).with_name('test_backup_cohort.py')))


class PendingRemovalTests(unittest.TestCase):
    def setUp(self):
        source = fixture['CohortTests']()
        source.setUp()
        self.addCleanup(source.doCleanups)
        self.root = source.root
        self.image = Path(backup.make_backup(self.root))
        backup.make_backup(self.root)
        self.archive = self.image.parent
        manifest = backup.read_manifest(self.image)
        self.intent = dict(restore_id='c' * 32, created=manifest['created'],
            backup_name=self.image.name, backup_generation=manifest['generation'],
            backup_manifest_sha256=hashlib.sha256((self.image / 'manifest.json').read_bytes()).hexdigest())

    def pending(self):
        with hold_restore_locks(self.root) as held:
            journal.begin(held, self.intent)

    def snapshot(self):
        return {path.relative_to(self.archive).as_posix():
            None if path.is_dir() else path.read_bytes() for path in self.archive.rglob('*')}

    def test_pending_refuses_before_command_lock(self):
        self.pending()
        before = self.snapshot()
        with patch.object(backup, '_command_lock', side_effect=AssertionError('entered command lock')):
            with self.assertRaises(backup.BackupError) as caught:
                backup.remove_backup(self.archive, self.image.name, state_dir=self.root)
        self.assertEqual(caught.exception.kind, 'restore_pending')
        self.assertEqual(self.snapshot(), before)
        self.assertIsNotNone(restore_state.read_pending(self.root))

    def test_pending_created_across_command_lock_refuses_before_removal(self):
        before = self.snapshot()
        native, entered = backup._command_lock, []
        @contextmanager
        def pending_on_acquire(state):
            with native(state):
                entered.append(True)
                self.pending()
                yield
        with patch.object(backup, '_command_lock', pending_on_acquire), patch.object(
                backup, '_verified', side_effect=AssertionError('inspected backups after pending restore')):
            with self.assertRaises(backup.BackupError) as caught:
                backup.remove_backup(self.archive, self.image.name, state_dir=self.root)
        self.assertEqual(entered, [True])
        self.assertEqual(caught.exception.kind, 'restore_pending')
        self.assertEqual(self.snapshot(), before)
        self.assertIsNotNone(restore_state.read_pending(self.root))


if __name__ == '__main__':
    unittest.main()
