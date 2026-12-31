"""Qualification probes and refusals use only held fictional storage."""
from contextlib import closing
import os
from pathlib import Path
import sqlite3
import tempfile
import unittest
from unittest.mock import patch

from duplum import move_storage as move, private_storage as private, storage


_LEFTOVER = '.duplum-flush-probe-' + '0' * 24


def _private_bytes(path, content):
    with os.fdopen(private.create_private_file(str(path)), 'wb') as stream:
        stream.write(content)


class MoveQualificationTests(unittest.TestCase):
    def setUp(self):
        scratch = tempfile.TemporaryDirectory()
        self.addCleanup(scratch.cleanup)
        self.root = Path(scratch.name).resolve()
        self.host = self.root / 'host'
        self.backups = self.root / 'backups'
        for folder in (self.host, self.backups):
            private.make_private_folder(str(folder))
        self.h = self.host / storage.HOST_DATABASE
        self.partner = self.host / 'duplum'
        _private_bytes(self.host / storage.HOST_LOCK, b'')
        _private_bytes(self.h, b'')
        with closing(sqlite3.connect(str(self.h))) as db:
            db.execute('CREATE TABLE fixture(id INTEGER)')
        self.original_h = self.h.read_bytes()

    def _backup_folder(self):
        return private.open_folder(str(self.backups), private=True, listing=True, writable=True)

    def _snapshot(self):
        return {path.relative_to(self.root): path.read_bytes() for path in self.root.rglob('*') if path.is_file()}

    def test_every_existing_folder_has_a_probe_flushed_barriered_and_removed(self):
        private.make_private_folder(str(self.partner))
        _private_bytes(self.partner / _LEFTOVER, b'')
        events = []
        paths = {}
        original_create = private.NoLinkFolder.create
        original_remove = private.NoLinkFolder.remove

        def create(folder, name):
            self.assertRegex(name, r'^\.duplum-flush-probe-[0-9a-f]{24}$')
            fd = original_create(folder, name)
            paths[fd] = Path(folder.path)
            events.append((paths[fd], 'create'))
            return fd

        def flush(fd):
            self.assertEqual(os.fstat(fd).st_size, 0)
            events.append((paths[fd], 'flush'))

        def barrier(folder, fd):
            self.assertEqual(paths[fd], Path(folder.path))
            events.append((paths[fd], 'barrier'))

        def remove(folder, name, expect):
            events.append((Path(folder.path), 'old' if name == _LEFTOVER else 'remove'))
            return original_remove(folder, name, expect)

        with (move.hold_move_locks(str(self.host)) as scope, self._backup_folder() as backups,
              patch.object(private.NoLinkFolder, 'create', create),
              patch.object(private, 'full_flush', flush), patch.object(private, 'folder_barrier', barrier),
              patch.object(private.NoLinkFolder, 'remove', remove), patch.object(storage, '_connect') as connect):
            move.qualify_move_storage(scope, backups)
        connect.assert_not_called()
        for folder in (self.host, self.partner, self.backups):
            steps = [event for seen, event in events if seen == folder]
            if folder == self.partner:
                self.assertEqual(steps.pop(0), 'old')
            self.assertEqual(steps, ['create', 'flush', 'barrier', 'remove'])
        self.assertEqual(self.h.read_bytes(), self.original_h)
        self.assertEqual(list(self.partner.iterdir()), [])
        self.assertEqual(list(self.backups.iterdir()), [])

    def test_invalid_raw_host_headers_are_refused_without_any_probe_or_open(self):
        for kind, body in (
            ('empty', b''),
            ('WAL', self.original_h[:18] + b'\x02\x02' + self.original_h[20:]),
            ('UTF-16', self.original_h[:56] + b'\x00\x00\x00\x02' + self.original_h[60:]),
        ):
            with self.subTest(kind=kind):
                self.h.write_bytes(body)
                before = self._snapshot()
                with (move.hold_move_locks(str(self.host)) as scope, self._backup_folder() as backups,
                      patch.object(storage, '_connect') as connect, patch.object(private.NoLinkFolder, 'create') as probe,
                      self.assertRaises(storage.StorageError) as refused):
                    move.qualify_move_storage(scope, backups)
                self.assertEqual(refused.exception.kind, 'storage_unsupported')
                connect.assert_not_called()
                probe.assert_not_called()
                self.assertEqual(self._snapshot(), before)
                self.assertFalse(self.partner.exists())

    def test_device_mismatch_is_refused_before_any_probe(self):
        before = self._snapshot()
        with move.hold_move_locks(str(self.host)) as scope, self._backup_folder() as backups:
            original_identity = backups.identity()
            foreign_identity = (original_identity[0] + 1, *original_identity[1:])
            with (patch.object(backups, 'identity', return_value=foreign_identity),
                  patch.object(private.NoLinkFolder, 'create') as probe, self.assertRaises(storage.StorageError) as refused):
                move.qualify_move_storage(scope, backups)
        self.assertEqual(refused.exception.kind, 'storage_unsupported')
        probe.assert_not_called()
        self.assertEqual(self._snapshot(), before)
        self.assertFalse(self.partner.exists())

    def test_failed_flush_or_barrier_removes_its_probe(self):
        before = self._snapshot()
        for operation in ('full_flush', 'folder_barrier'):
            with self.subTest(operation=operation):
                with (move.hold_move_locks(str(self.host)) as scope, self._backup_folder() as backups,
                      patch.object(private, 'full_flush'), patch.object(private, 'folder_barrier'),
                      patch.object(private, operation, side_effect=OSError('Fictional failed flush.')),
                      self.assertRaises(storage.StorageError) as refused):
                    move.qualify_move_storage(scope, backups)
                self.assertEqual(refused.exception.kind, 'storage_unsupported')
                self.assertEqual(self._snapshot(), before)
                self.assertFalse(self.partner.exists())

    def test_nonzero_probe_in_partner_inventory_is_not_discarded(self):
        private.make_private_folder(str(self.partner))
        _private_bytes(self.partner / _LEFTOVER, b'Fictional unrelated content.')
        before = self._snapshot()
        with self.assertRaises(storage.StorageError) as refused:
            with move.hold_move_locks(str(self.host)):
                self.fail('An invalid flush probe was accepted.')
        self.assertEqual(refused.exception.kind, 'preparation_entries')
        self.assertEqual(self._snapshot(), before)


if __name__ == '__main__':
    unittest.main()
