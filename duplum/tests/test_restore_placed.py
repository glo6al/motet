"""The placed validator borrows a real restore scope without relocking."""
from contextlib import ExitStack
from pathlib import Path
import runpy
import unittest
from types import SimpleNamespace
from unittest.mock import patch
from duplum import private_storage as private, restore_journal as journal, storage
from duplum.restore_locks import Held, hold_restore_locks, validate_placed
from duplum.restore_state import RestoreError

fixture=runpy.run_path(str(Path(__file__).with_name('test_backup_cohort.py')))
INTENT=dict(restore_id='a'*32,created='2026-12-30T12:00:00Z',backup_name='20261229T120000Z-manual-11111111',backup_generation='1'*32,backup_manifest_sha256='2'*64)


class PlacedTests(unittest.TestCase):
    def source(self,split=False):
        value=fixture['CohortTests']();value.setUp();self.addCleanup(value.doCleanups)
        if split:
            SplitRestoreTests = runpy.run_path(str(Path(__file__).with_name('test_restore_split.py')))['SplitRestoreTests']
            case=SplitRestoreTests();case.setUp();self.addCleanup(case.doCleanups)
            return SimpleNamespace(root=case.source)
        return value

    def test_existing_locks_are_never_reacquired_or_closed(self):
        for split in (False,True):
            with self.subTest(split=split):
                source=self.source(split)
                with hold_restore_locks(source.root) as held:
                    journal.begin(held,INTENT)
                    before=[private.file_identity(item[2]) for item in held._locks]
                    with patch.object(private,'try_lock',side_effect=AssertionError('reacquired lifetime lock')),patch.object(private,'close_lock',side_effect=AssertionError('closed borrowed lock')):
                        report=validate_placed(held)
                    self.assertEqual(report['state'],'split' if split else 'unsplit')
                    self.assertEqual(before,[private.file_identity(item[2]) for item in held._locks])
                    held.verify()

    def test_ordinary_checker_still_refuses_pending_before_sqlite(self):
        source=self.source()
        with hold_restore_locks(source.root) as held:journal.begin(held,INTENT)
        with patch.object(storage,'_connect',side_effect=AssertionError('opened pending records')):
            with self.assertRaises(storage.StorageError) as caught:
                with storage.check_pair_offline(str(source.root)):self.fail('pending accepted')
        self.assertEqual(caught.exception.kind,'restore')

    def test_forged_and_expired_scopes_refuse_before_sqlite(self):
        source=self.source()
        with hold_restore_locks(source.root) as held:
            forged=Held(held.root);forged._active=True
            with patch.object(storage,'_connect',side_effect=AssertionError('opened records')):
                for value in (True,object(),forged):
                    with self.assertRaises(RestoreError):validate_placed(value)
            fake=SimpleNamespace(root=held.root,_locks=held._locks,verify=lambda:None)
            with self.assertRaises(OSError):
                with storage._check_pair_common(str(source.root),storage.CURRENT_READER,_restore=fake):self.fail('unregistered scope accepted')
        with self.assertRaises(RestoreError):validate_placed(held)

    def test_borrowed_validator_keeps_full_cohort_refusals(self):
        source=self.source()
        (source.root/'attachments/ledger.sqlite3-wal').write_bytes(b'fictional companion')
        with hold_restore_locks(source.root) as held:
            with self.assertRaises(storage.StorageError) as caught:validate_placed(held)
        self.assertEqual(caught.exception.kind,'journal')
