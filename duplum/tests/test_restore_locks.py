"""Existing fictional lifetime locks work even when record files cannot be read."""
import os
from pathlib import Path
import sqlite3
import tempfile
import unittest
from unittest.mock import patch
from duplum import private_storage as private, restore_locks as locks
from duplum.restore_state import RestoreError
class RestoreLockTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory(); self.addCleanup(temp.cleanup)
        self.root = Path(temp.name).resolve() / 'fictional-state'
        private.make_private_folder(str(self.root))
        private.make_private_folder(str(self.root / 'attachments'))
        self.paths = [self.root / 'officer-messages.lock', self.root / 'attachments/writer.lock']
        for path in self.paths: self.put(path)
    def put(self, path, data=b''):
        with os.fdopen(private.create_private_file(str(path)), 'wb') as stream: stream.write(data)
    def split(self):
        private.make_private_folder(str(self.root / 'duplum'))
        self.paths.insert(1, self.root / 'duplum/duplum.lock'); self.put(self.paths[1])
    def test_lock_order_and_no_database_open_for_absent_or_damaged_records(self):
        self.split(); calls = []; native = private.open_private_rw; native_child = private.NoLinkFolder.open
        def opened(path, *args, **kwargs):
            calls.append(Path(path).relative_to(self.root).as_posix()); return native(path, *args, **kwargs)
        def child(folder, name, *args, **kwargs):
            self.assertNotIn('.sqlite3', name); return native_child(folder, name, *args, **kwargs)
        with patch.object(private, 'open_private_rw', opened), patch.object(sqlite3, 'connect', side_effect=AssertionError('SQLite opened')), \
                patch.object(private.NoLinkFolder, 'open', child):
            for damaged in (False, True):
                if damaged:
                    for name in ('officer-messages.sqlite3', 'duplum/duplum.sqlite3', 'attachments/ledger.sqlite3'):
                        self.put(self.root / name, b'fictional damaged records')
                before = {str(p): p.read_bytes() for p in self.root.rglob('*') if p.is_file()}
                with locks.hold_restore_locks(str(self.root)) as held: held.verify()
                self.assertEqual(before, {str(p): p.read_bytes() for p in self.root.rglob('*') if p.is_file()})
        self.assertEqual(calls, [p.relative_to(self.root).as_posix() for p in self.paths] * 2)
    def test_busy_names_are_complete_and_locks_are_released_after_refusal(self):
        self.split(); descriptors = [private.open_private_rw(str(p)) for p in self.paths]
        try:
            for fd in descriptors: self.assertTrue(private.try_lock(fd))
            with self.assertRaises(RestoreError) as caught:
                with locks.hold_restore_locks(str(self.root)): self.fail('busy locks accepted')
            self.assertEqual((caught.exception.code, caught.exception.details['running']), ('running', ('Motet', 'Duplum')))
        finally:
            for fd in descriptors: private.close_lock(fd)
        with locks.hold_restore_locks(str(self.root)) as held: held.verify()

    def test_receipt_expires_on_normal_and_exception_exit(self):
        for fail in (False, True):
            try:
                with locks.hold_restore_locks(str(self.root)) as held:
                    if fail: raise ValueError('fictional caller failure')
            except ValueError: pass
            with self.assertRaises(RestoreError) as caught: held.verify()
            self.assertEqual(caught.exception.code, 'held')

    def test_missing_linked_and_nonprivate_required_locks_refuse(self):
        self.split()
        for path in self.paths:
            path.unlink()
            with self.assertRaises(RestoreError) as caught:
                with locks.hold_restore_locks(str(self.root)): self.fail('missing lock accepted')
            self.assertEqual(caught.exception.code, 'missing')
            self.put(path)
        other = self.root / 'second-lock-name'; os.link(self.paths[0], other)
        try:
            with self.assertRaises(RestoreError):
                with locks.hold_restore_locks(str(self.root)): self.fail('linked lock accepted')
        finally: other.unlink()
        if os.name != 'nt':
            self.root.chmod(0o755)
            with self.assertRaises(RestoreError):
                with locks.hold_restore_locks(str(self.root)): self.fail('public root accepted')
            self.root.chmod(0o700)
            self.paths[0].chmod(0o644)
            with self.assertRaises(RestoreError):
                with locks.hold_restore_locks(str(self.root)): self.fail('public lock accepted')
        self.paths[0].unlink()
        try: os.symlink(self.paths[1], self.paths[0])
        except OSError: self.skipTest('symbolic link unavailable')
        with self.assertRaises(RestoreError):
            with locks.hold_restore_locks(str(self.root)): self.fail('symbolic lock accepted')

    def test_root_or_lock_identity_change_and_new_partner_refuse(self):
        with self.assertRaises(RestoreError):
            with locks.hold_restore_locks(str(self.root)) as held:
                with patch.object(private.NoLinkFolder, 'identity', return_value=(0, 0)): held.verify()
        with self.assertRaises(RestoreError):
            with locks.hold_restore_locks(str(self.root)) as held:
                with self.paths[0].open('ab') as stream: stream.write(b'changed')
                held.verify()
        with self.assertRaises(RestoreError):
            with locks.hold_restore_locks(str(self.root)) as held:
                private.make_private_folder(str(self.root / 'duplum')); held.verify()

    @unittest.skipIf(os.name == 'nt', 'Windows held folders prevent native rename')
    def test_replaced_attachment_folder_is_not_a_held_scope(self):
        with self.assertRaises(RestoreError) as caught:
            with locks.hold_restore_locks(str(self.root)) as held:
                path = self.root / 'attachments'
                path.rename(self.root / 'kept-attachments'); private.make_private_folder(str(path)); held.verify()
        self.assertEqual(caught.exception.code, 'changed')
