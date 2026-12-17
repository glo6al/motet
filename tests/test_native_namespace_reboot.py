#!/usr/bin/env python3
"""POSIX restart recovery against production witnesses in disposable private folders."""
from contextlib import closing, contextmanager
import json
import os
from pathlib import Path
import sqlite3
import stat
import sys
import tempfile
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'src'))
import attachments_native_namespace as namespace
import claude_managed
import officer_messaging


@unittest.skipIf(os.name == 'nt', 'The restart rebase changes POSIX device records only')
class NativeNamespaceRebootTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.home = Path(os.path.realpath(temporary.name))
        self.root = self.home / 'state'
        self.root.mkdir(mode=0o700)
        self.sessions = self.home / 'sessions'
        self.sessions.mkdir(mode=0o700)
        self.fence = namespace.NativeNamespaceFence(str(self.root))
        with closing(officer_messaging.MessagingStore(str(self.root), str(self.sessions))) as store:
            store.db.execute('PRAGMA synchronous=FULL')
            self.fence.initialize_owner(store.db, store.lock)
        old = self.root.stat().st_dev
        self.delta = 1 if len(str(old + 1)) == len(str(old)) else -1
        self.current_device = old + self.delta

    def managed(self):
        manager = claude_managed.ManagedClaude(str(self.root), enabled=True, home=str(self.home))
        self.addCleanup(manager.close)
        with manager._registry(create=True) as db:
            self.assertIsNotNone(db)
        return manager

    def records(self):
        return {name: (self.root / name).read_bytes() for name in (namespace.ANCHOR, namespace.AUTHORITY)}

    def shape(self):
        return {name: (info.st_ino, info.st_size, stat.S_IMODE(info.st_mode))
                for name in (namespace.ANCHOR, namespace.AUTHORITY)
                for info in [(self.root / name).stat()]}

    @contextmanager
    def reboot(self, *, other_device_inode=None):
        identity = namespace._id
        def changed(info):
            device, inode = identity(info)
            return [device + self.delta + (1 if inode == other_device_inode else 0), inode]
        with patch.object(namespace, '_id', side_effect=changed):
            yield

    def assert_current_records(self):
        anchor = json.loads((self.root / namespace.ANCHOR).read_bytes())
        self.assertEqual({anchor[key][0] for key in ('root', 'host', 'authority', 'db')}, {self.current_device})
        values = [json.loads(line) for line in (self.root / namespace.AUTHORITY).read_bytes().splitlines()]
        if values[-1]['state'] == 'initialized':
            self.assertEqual({value[0] for value in values[-1]['files'].values()}, {self.current_device})
        return anchor, values

    def assert_foreign_without_writing(self):
        before = self.records()
        with patch.object(namespace, '_write', wraps=namespace._write) as write:
            with self.assertRaises(namespace.NamespaceError) as refused:
                with self.fence.owner_open():
                    self.fail('A foreign namespace must not open')
            self.assertEqual(refused.exception.reason, 'foreign')
        write.assert_not_called()
        self.assertEqual(self.records(), before)

    def test_reboot_opens_the_real_store_with_same_record_inodes_sizes_modes_and_nonces(self):
        self.managed()
        before, shape = self.records(), self.shape()
        old_anchor = json.loads(before[namespace.ANCHOR])
        old_authority = [json.loads(line) for line in before[namespace.AUTHORITY].splitlines()]
        with self.reboot():
            with closing(officer_messaging.MessagingStore(str(self.root), str(self.sessions))) as store:
                self.assertIsNotNone(store.db)
            anchor, authority = self.assert_current_records()
        self.assertEqual(self.shape(), shape)
        self.assertEqual(anchor['owner'], old_anchor['owner'])
        self.assertEqual([row.get('nonce') for row in authority], [row.get('nonce') for row in old_authority])
        for key in ('root', 'host', 'authority', 'db'):
            self.assertEqual(anchor[key][1], old_anchor[key][1])
        self.assertEqual({key: value[1] for key, value in authority[-1]['files'].items()},
                         {key: value[1] for key, value in old_authority[-1]['files'].items()})

    def test_unchanged_records_are_never_rewritten(self):
        self.managed()
        before = self.records()
        times = {name: (self.root / name).stat().st_mtime_ns for name in before}
        with patch.object(namespace, '_write', wraps=namespace._write) as write:
            with self.fence.owner_open():
                pass
        write.assert_not_called()
        self.assertEqual(self.records(), before)
        self.assertEqual({name: (self.root / name).stat().st_mtime_ns for name in before}, times)

    @contextmanager
    def replaced(self, path):
        old = path.with_name('previous-' + path.name)
        path.rename(old)
        directory = old.is_dir()
        if directory:
            path.mkdir(mode=0o700)
            for child in old.iterdir():
                child.rename(path / child.name)
        else:
            path.write_bytes(old.read_bytes())
            path.chmod(stat.S_IMODE(old.stat().st_mode))
        try:
            yield
        finally:
            if directory:
                for child in path.iterdir():
                    child.rename(old / child.name)
                path.rmdir()
            else:
                path.unlink()
            old.rename(path)

    def test_each_changed_inode_refuses_without_rewriting_either_record(self):
        self.managed()
        managed = self.root / namespace.MANAGED
        paths = [self.root, self.fence.host, self.fence.authority, self.fence.owner, managed,
                 managed / namespace.REGISTRY, managed / namespace.REGISTRY_LOCK,
                 managed / namespace.REGISTRY_EXPECTED, self.root / namespace.MANAGED_EXPECTED]
        for path in paths:
            with self.subTest(entry=path.name), self.replaced(path), self.reboot():
                self.assert_foreign_without_writing()

    def test_one_entry_on_a_different_device_refuses_without_writing(self):
        self.managed()
        for path in (self.fence.host, self.fence.authority, self.fence.owner,
                     self.root / namespace.MANAGED / namespace.REGISTRY):
            with self.subTest(entry=path.name), self.reboot(other_device_inode=path.stat().st_ino):
                self.assert_foreign_without_writing()

    def test_conflicting_authority_owner_refuses_before_either_rebase_write(self):
        values = [json.loads(line) for line in self.fence.authority.read_bytes().splitlines()]
        values[0]['owner'] = 'f' * 64
        self.fence.authority.write_bytes(b''.join(namespace._line(value) for value in values))
        with self.reboot():
            self.assert_foreign_without_writing()

    def test_wrong_database_owner_nonce_refuses_before_rebase(self):
        with closing(sqlite3.connect(self.fence.owner)) as db, db:
            db.execute('UPDATE ' + namespace.OWNER_IDENTITY + ' SET nonce=?', ('e' * 64,))
        with self.reboot():
            self.assert_foreign_without_writing()

    def test_wrong_managed_database_nonce_refuses_before_rebase(self):
        self.managed()
        with closing(sqlite3.connect(self.fence.registry)) as db, db:
            db.execute('UPDATE ' + namespace.MANAGED_IDENTITY + ' SET nonce=?', ('d' * 64,))
        with self.reboot():
            self.assert_foreign_without_writing()

    def test_authority_first_interruption_completes_on_the_next_owner_open(self):
        self.managed()
        before, shape = self.records(), self.shape()
        sync = namespace._sync_directory
        def interrupted(path):
            sync(path)
            current = self.records()
            if current[namespace.AUTHORITY] != before[namespace.AUTHORITY] and current[namespace.ANCHOR] == before[namespace.ANCHOR]:
                raise OSError('Fictional interruption after authority durability.')
        with self.reboot():
            with patch.object(namespace, '_sync_directory', side_effect=interrupted):
                with self.assertRaises(namespace.NamespaceError):
                    with self.fence.owner_open():
                        pass
            partial = self.records()
            self.assertNotEqual(partial[namespace.AUTHORITY], before[namespace.AUTHORITY])
            self.assertEqual(partial[namespace.ANCHOR], before[namespace.ANCHOR])
            with self.fence.owner_open():
                pass
            self.assert_current_records()
        self.assertEqual(self.shape(), shape)

    def test_managed_creation_can_be_the_first_open_after_the_reboot(self):
        shape = self.shape()
        with self.reboot():
            manager = self.managed()
            with manager._registry(create=True) as db:
                self.assertEqual(db.execute('SELECT COUNT(*) FROM ' + namespace.MANAGED_IDENTITY).fetchone()[0], 1)
            self.assert_current_records()
        # Initializing managed state appends authority transitions; its inode and mode remain fixed.
        self.assertEqual(self.shape()[namespace.ANCHOR], shape[namespace.ANCHOR])
        self.assertEqual(self.shape()[namespace.AUTHORITY][::2], shape[namespace.AUTHORITY][::2])


if __name__ == '__main__':
    unittest.main()
