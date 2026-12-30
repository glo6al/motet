"""Optional split holds create only an empty private partner under held H."""
import os
from pathlib import Path
import sqlite3
import tempfile
import unittest
from unittest.mock import patch

from duplum import private_storage as private, restore_locks as locks, storage
from duplum.restore_state import RestoreError


class SplitLockTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name).resolve() / 'fictional-state'
        private.make_private_folder(str(self.root))
        private.make_private_folder(str(self.root / 'attachments'))
        self.put(self.root / storage.HOST_LOCK)
        self.put(self.root / 'attachments/writer.lock')

    def put(self, path, raw=b''):
        with os.fdopen(private.create_private_file(str(path)), 'wb') as stream:
            stream.write(raw)

    def empty_partner(self):
        private.make_private_folder(str(self.root / 'duplum'))
        return self.root / 'duplum'

    def snapshot(self, external=()):
        descriptors = {str(path): fd for path, fd in external}
        result = {}
        for path in self.root.rglob('*'):
            if path.is_dir():
                result[str(path.relative_to(self.root))] = None
            elif str(path) in descriptors:
                result[str(path.relative_to(self.root))] = private.file_identity(descriptors[str(path)])
            else:
                result[str(path.relative_to(self.root))] = path.read_bytes()
        return result

    def assert_available(self, path):
        fd = private.open_private_rw(str(path))
        try:
            self.assertTrue(private.try_lock(fd))
        finally:
            private.close_lock(fd)

    def test_missing_partner_default_creates_nothing(self):
        before = self.snapshot()
        with locks.hold_restore_locks(self.root) as held:
            held.verify()
            self.assertFalse((self.root / 'duplum').exists())
        self.assertEqual(self.snapshot(), before)

    def test_missing_partner_requested_is_private_registered_and_left_in_place(self):
        with patch.object(sqlite3, 'connect', side_effect=AssertionError('SQLite must not open')):
            with locks.hold_restore_locks(self.root, create_partner=True) as held:
                partner = self.root / 'duplum'
                self.assertEqual(set(partner.iterdir()), {partner / storage.LOCK_FILE})
                self.assertEqual([name for name, _ in held._folders], ['duplum', 'attachments'])
                self.assertEqual([name for _, name, _, _ in held._locks],
                                 [storage.HOST_LOCK, storage.LOCK_FILE, 'writer.lock'])
                held.verify()
                if os.name != 'nt':
                    self.assertEqual(partner.stat().st_mode & 0o777, 0o700)
                    self.assertEqual((partner / storage.LOCK_FILE).stat().st_mode & 0o777, 0o600)
        with private.open_folder(str(partner), private=True) as folder:
            fd = folder.open(storage.LOCK_FILE, private=True, single_link=True)
            os.close(fd)
        self.assert_available(partner / storage.LOCK_FILE)

    def test_empty_partner_default_retains_the_same_empty_folder(self):
        partner = self.empty_partner()
        identity = private.path_identity(str(partner))
        with locks.hold_restore_locks(self.root) as held:
            self.assertIsNotNone(held._empty_partner)
            self.assertEqual(list(partner.iterdir()), [])
            self.assertEqual(len(held._locks), 2)
            held.verify()
        self.assertEqual(private.path_identity(str(partner)), identity)
        self.assertEqual(list(partner.iterdir()), [])

    def test_empty_partner_requested_keeps_identity_and_gains_only_the_lock(self):
        partner = self.empty_partner()
        identity = private.path_identity(str(partner))
        with locks.hold_restore_locks(self.root, create_partner=True) as held:
            self.assertIsNone(held._empty_partner)
            self.assertEqual(private.path_identity(str(partner)), identity)
            self.assertEqual({path.name for path in partner.iterdir()}, {storage.LOCK_FILE})
            held.verify()
        self.assertEqual(private.path_identity(str(partner)), identity)

    def test_nonempty_partner_without_lock_refuses_both_modes(self):
        partner = self.empty_partner()
        self.put(partner / 'fictional-kept-file', b'kept bytes')
        before = self.snapshot()
        for create in (False, True):
            with self.subTest(create=create):
                with self.assertRaises(RestoreError) as caught:
                    with locks.hold_restore_locks(self.root, create_partner=create):
                        self.fail('Nonempty folder without its lock was accepted')
                self.assertEqual(caught.exception.code, 'missing')
                self.assertEqual(self.snapshot(), before)

    def test_existing_lock_and_unknown_files_are_never_recreated(self):
        partner = self.empty_partner()
        self.put(partner / storage.LOCK_FILE, b'fictional existing lock')
        self.put(partner / 'fictional-owner-file', b'owner bytes')
        before = self.snapshot()
        for create in (False, True):
            with locks.hold_restore_locks(self.root, create_partner=create) as held:
                self.assertEqual(len(held._locks), 3)
                held.verify()
            self.assertEqual(self.snapshot(), before)

    def test_host_busy_never_calls_policy_or_creates_missing_or_empty_partner(self):
        host = self.root / storage.HOST_LOCK
        fd = private.open_private_rw(str(host))
        self.assertTrue(private.try_lock(fd))
        try:
            for empty in (False, True):
                if empty:self.empty_partner()
                before = self.snapshot(((host, fd),))
                with self.assertRaises(RestoreError) as caught:
                    with locks.hold_restore_locks(self.root, create_partner=lambda: self.fail('Policy ran without H')):
                        self.fail('Busy host was accepted')
                self.assertEqual(caught.exception.code, 'running')
                self.assertEqual(caught.exception.details['running'], ('Motet',))
                self.assertEqual(self.snapshot(((host, fd),)), before)
                self.assertFalse((self.root / 'duplum' / storage.LOCK_FILE).exists())
        finally:
            private.close_lock(fd)

    def test_policy_is_called_once_with_h_held_and_before_a_or_d(self):
        calls = []
        def policy():
            calls.append('policy')
            host = private.open_private_rw(str(self.root / storage.HOST_LOCK))
            attachment = private.open_private_rw(str(self.root / 'attachments/writer.lock'))
            try:
                self.assertFalse(private.try_lock(host))
                self.assertTrue(private.try_lock(attachment))
            finally:
                private.close_lock(attachment)
                private.close_lock(host)
            self.assertFalse((self.root / 'duplum').exists())
            return True
        with locks.hold_restore_locks(self.root, create_partner=policy) as held:
            self.assertEqual(calls, ['policy'])
            held.verify()
        self.assertEqual(calls, ['policy'])

    def test_false_or_refused_policy_leaves_absent_partner_absent(self):
        before = self.snapshot()
        with locks.hold_restore_locks(self.root, create_partner=lambda: False):
            self.assertFalse((self.root / 'duplum').exists())
        def refused():raise RestoreError('backup')
        with self.assertRaises(RestoreError) as caught:
            with locks.hold_restore_locks(self.root, create_partner=refused):
                self.fail('Invalid backup policy was accepted')
        self.assertEqual(caught.exception.code, 'backup')
        self.assertEqual(self.snapshot(), before)
        self.assert_available(self.root / storage.HOST_LOCK)

    def test_busy_existing_partner_keeps_all_files_and_reports_duplum(self):
        partner = self.empty_partner()
        path = partner / storage.LOCK_FILE
        self.put(path)
        fd = private.open_private_rw(str(path))
        self.assertTrue(private.try_lock(fd))
        before = self.snapshot(((path, fd),))
        try:
            with self.assertRaises(RestoreError) as caught:
                with locks.hold_restore_locks(self.root, create_partner=True):
                    self.fail('Busy partner was accepted')
            self.assertEqual(caught.exception.code, 'running')
            self.assertEqual(caught.exception.details['running'], ('Duplum',))
            self.assertEqual(self.snapshot(((path, fd),)), before)
        finally:
            private.close_lock(fd)

    def test_empty_unsplit_partner_rejects_a_new_entry(self):
        partner = self.empty_partner()
        with self.assertRaises(RestoreError) as caught:
            with locks.hold_restore_locks(self.root) as held:
                self.put(partner / 'fictional-new-file', b'changed')
                held.verify()
        self.assertEqual(caught.exception.code, 'changed')

    def test_created_partner_uses_ownership_receipt_and_all_fds_close_on_caller_error(self):
        native = private.try_lock
        recorded = []
        descriptors = []
        def acquire(fd, *, record_ownership=False):
            if record_ownership:recorded.append(fd)
            return native(fd, record_ownership=record_ownership)
        with patch.object(private, 'try_lock', acquire):
            with self.assertRaisesRegex(ValueError, 'fictional caller'):
                with locks.hold_restore_locks(self.root, create_partner=True) as held:
                    descriptors = [item[2] for item in held._locks]
                    partner_fd = next(fd for _, name, fd, _ in held._locks if name == storage.LOCK_FILE)
                    self.assertEqual(recorded, [partner_fd])
                    self.assertTrue(private.lock_is_held(partner_fd))
                    raise ValueError('fictional caller')
        for fd in descriptors:
            with self.assertRaises(OSError):os.fstat(fd)
        self.assert_available(self.root / 'duplum' / storage.LOCK_FILE)

    def test_creation_and_existing_empty_retry_flush_both_folder_entries(self):
        native = private.NoLinkFolder.sync
        for empty in (False, True):
            if empty:
                (self.root / 'duplum' / storage.LOCK_FILE).unlink()
            observed = []
            def sync(folder):
                observed.append(folder.path)
                return native(folder)
            with patch.object(private.NoLinkFolder, 'sync', sync):
                with locks.hold_restore_locks(self.root, create_partner=True):
                    self.assertIn(str(self.root / 'duplum'), observed)
                    self.assertIn(str(self.root), observed)

    def test_new_lock_acquisition_error_closes_its_descriptor(self):
        native, created = private.try_lock, []
        def acquire(fd, *, record_ownership=False):
            if record_ownership:
                created.append(fd)
                raise OSError('fictional ownership proof failure')
            return native(fd)
        with patch.object(private, 'try_lock', acquire):
            with self.assertRaises(RestoreError) as caught:
                with locks.hold_restore_locks(self.root, create_partner=True):
                    self.fail('Failed acquisition was accepted')
        self.assertEqual(caught.exception.code, 'private')
        self.assertEqual(len(created), 1)
        with self.assertRaises(OSError):os.fstat(created[0])
        self.assert_available(self.root / 'duplum' / storage.LOCK_FILE)


if __name__ == '__main__':
    unittest.main()
