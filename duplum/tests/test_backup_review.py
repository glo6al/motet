"""Release-review regressions on private fictional backup cohorts."""
from contextlib import ExitStack
import datetime
import errno
import os
from pathlib import Path
import runpy
import stat
import unittest
from unittest.mock import patch
from duplum import backup, backup_files as files, private_storage as private, storage

Fixture = runpy.run_path(str(Path(__file__).with_name('test_backup_cohort.py')))


class ReviewTests(unittest.TestCase):
    setUp = Fixture['CohortTests'].setUp
    mkdir = Fixture['CohortTests'].mkdir
    write = Fixture['CohortTests'].write
    database = Fixture['CohortTests'].database
    split = Fixture['CohortTests'].split

    def make(self, **options):
        return Path(backup.make_backup(self.root, **options))

    def object(self, name='proof-object'):
        path = self.root / 'attachments' / 'objects' / name
        self.write(path, b'fictional object payload')
        return path

    def test_case_variant_destination_is_refused_before_any_creation(self):
        candidate = self.root / 'ATTACHMENTS'
        if not candidate.exists() or not os.path.samefile(candidate, self.root / 'attachments'):
            self.skipTest('This filesystem distinguishes letter case.')
        before = sorted(str(path.relative_to(self.root)) for path in self.root.rglob('*'))
        for destination in (candidate, candidate / 'objects' / 'new-backups'):
            with self.subTest(destination=destination), self.assertRaises(backup.BackupError) as caught:
                self.make(to=destination)
            self.assertEqual(caught.exception.kind, 'source_overlap')
            self.assertEqual(sorted(str(path.relative_to(self.root)) for path in self.root.rglob('*')), before)

    def test_symlink_parent_and_missing_parent_refuse_without_writing(self):
        alias = self.root.parent / 'fictional-alias'
        try:
            alias.symlink_to(self.root / 'attachments', target_is_directory=True)
        except OSError:
            self.skipTest('Folder links are unavailable.')
        for destination, kind in ((alias / 'new-backups', 'destination_link'),
                                  (self.root.parent / 'absent' / 'new-backups', 'destination_missing')):
            with self.subTest(kind=kind), self.assertRaises(backup.BackupError) as caught:
                self.make(to=destination)
            self.assertEqual(caught.exception.kind, kind)
            with self.assertRaises(backup.BackupError) as listed:
                backup.list_backups(destination)
            self.assertEqual(listed.exception.kind, kind)
            self.assertFalse((self.root / backup.COMMAND_LOCK).exists())
        self.assertFalse((self.root / 'attachments' / 'new-backups').exists())

    def test_missing_state_keeps_the_existing_missing_records_classification(self):
        absent = self.root / 'absent-state'
        with self.assertRaises(backup.BackupError) as caught:
            backup.make_backup(absent)
        self.assertEqual(caught.exception.kind, 'missing')
        self.assertFalse(absent.exists())

    def test_another_backup_is_identified_before_host_locks(self):
        self.write(self.root / backup.COMMAND_LOCK, b'')
        fd = private.open_private_rw(str(self.root / backup.COMMAND_LOCK))
        try:
            self.assertTrue(private.try_lock(fd))
            with patch.object(storage, 'check_pair_offline', side_effect=AssertionError('host lock reached')):
                with self.assertRaises(backup.BackupError) as caught:
                    self.make()
            self.assertEqual(caught.exception.kind, 'backup_busy')
        finally:
            private.close_lock(fd)
        self.assertFalse((self.root / 'backups').exists())

    def test_system_noise_is_ignored_but_other_strays_are_reported(self):
        self.object()
        for name in ('.DS_Store', '._proof-object'):
            self.write(self.root / 'attachments' / 'objects' / name, b'system noise')
        result = self.make()
        manifest = backup.verify_backup(result)
        self.assertFalse(any(Path(name).name in ('.DS_Store', '._proof-object') for name in manifest['files']))
        self.write(self.root / 'attachments' / 'objects' / '.unrecognized', b'owner file')
        with self.assertRaises(backup.BackupError) as caught:
            self.make()
        self.assertEqual(caught.exception.kind, 'stray')
        self.assertEqual(caught.exception.details['paths'], ('attachments/objects/.unrecognized',))

    def test_noise_named_directory_is_not_ignored(self):
        self.mkdir(self.root / 'attachments' / 'objects' / '.DS_Store')
        with self.assertRaises(backup.BackupError) as caught:
            self.make()
        self.assertEqual(caught.exception.kind, 'stray')
        self.assertFalse((self.root / 'backups').exists())

    def test_public_verification_detects_same_size_attachment_damage(self):
        source = self.object()
        result = self.make()
        self.assertEqual(backup.verify_backup(result.parent, result.name)['name'], result.name)
        copied = result / 'attachments' / 'objects' / source.name
        raw = copied.read_bytes()
        copied.write_bytes(bytes([raw[0] ^ 1]) + raw[1:])
        self.assertEqual(copied.stat().st_size, len(raw))
        self.assertEqual(backup.read_manifest(result)['files']['attachments/objects/' + source.name]['size'], len(raw))
        with self.assertRaises(backup.BackupError):
            backup.verify_backup(result)

    def test_same_size_attachment_copy_corruption_fails_before_publication(self):
        source = self.object()
        native = files.copy
        def corrupt(fd, parent, name):
            native(fd, parent, name)
            if name == source.name:
                path = Path(parent.path) / name
                raw = path.read_bytes()
                path.write_bytes(bytes([raw[0] ^ 1]) + raw[1:])
        with patch.object(files, 'copy', corrupt), self.assertRaises(backup.BackupError):
            self.make()
        self.assertEqual(backup.list_backups(self.root / 'backups'), [])

    def test_every_copy_is_flushed_before_copy_returns(self):
        self.object()
        native_copy, native_sync = files.copy, os.fsync
        flushed, copied = set(), []
        def sync(fd):
            flushed.add(private.file_identity(fd)[:2])
            return native_sync(fd)
        def copy(fd, parent, name):
            flushed.clear()
            native_copy(fd, parent, name)
            checked = parent.open(name, private=True, single_link=True)
            try:
                self.assertIn(private.file_identity(checked)[:2], flushed)
                copied.append(name)
            finally:
                os.close(checked)
        with patch.object(os, 'fsync', sync), patch.object(files, 'copy', copy):
            self.make()
        self.assertEqual(len(copied), 3)

    def test_files_are_private_at_create_and_before_first_write(self):
        self.object()
        create, write = private.NoLinkFolder.create, os.write
        identities, seen = {}, []
        def checked_create(parent, name):
            fd = create(parent, name)
            checked = parent.open(name, private=True, single_link=True)
            try:
                self.assertEqual(private.file_identity(fd), private.file_identity(checked))
                identities[private.file_identity(fd)[:2]] = name
                if not private.WIN:
                    self.assertEqual(stat.S_IMODE(os.fstat(fd).st_mode), 0o600)
            finally:
                os.close(checked)
            return fd
        def checked_write(fd, data):
            identity = private.file_identity(fd)[:2]
            if identity in identities:
                if not private.WIN:
                    self.assertEqual(stat.S_IMODE(os.fstat(fd).st_mode), 0o600)
                seen.append(identities[identity])
            return write(fd, data)
        with patch.object(private.NoLinkFolder, 'create', checked_create), patch.object(os, 'write', checked_write):
            self.make()
        self.assertIn('proof-object', seen)

    def test_both_premove_backups_survive_four_manual_backups(self):
        paths = []
        for day in range(1, 7):
            kind = 'pre-move' if day <= 2 else 'manual'
            paths.append(self.make(kind=kind, now=datetime.datetime(2026, 12, day, tzinfo=datetime.timezone.utc)))
        self.assertTrue(paths[0].exists() and paths[1].exists())
        verified = [backup.verify_backup(path) for path in paths if path.exists()]
        self.assertEqual(sum(item['kind'] == 'pre-move' for item in verified), 2)
        self.assertEqual(sum(item['kind'] == 'manual' for item in verified), 3)

    @unittest.skipIf(private.WIN, 'POSIX descriptor-limit proof.')
    def test_full_backup_and_public_verify_of_1000_files_under_256_descriptors(self):
        import resource
        for number in range(1000):
            self.object('object-%04d' % number)
        soft, hard = resource.getrlimit(resource.RLIMIT_NOFILE)
        resource.setrlimit(resource.RLIMIT_NOFILE, (min(soft, 256), hard))
        try:
            result = self.make()
            manifest = backup.verify_backup(result)
        finally:
            resource.setrlimit(resource.RLIMIT_NOFILE, (soft, hard))
        self.assertEqual(len(manifest['files']), 1002)

    def interrupted_removal(self, phase='rename', kind='manual'):
        first = self.make(kind=kind, now=datetime.datetime(2026, 12, 1, tzinfo=datetime.timezone.utc))
        self.make(kind=kind, now=datetime.datetime(2026, 12, 2, tzinfo=datetime.timezone.utc))
        if kind == 'pre-move':
            self.make(now=datetime.datetime(2026, 12, 3, tzinfo=datetime.timezone.utc))
        native, remove = private.publish_no_replace, private.NoLinkFolder.remove
        def interrupt(source, old, target, new):
            result = native(source, old, target, new)
            if phase == 'rename' and new.endswith('.removing'):
                raise KeyboardInterrupt()
            return result
        def remove_part(parent, name, expected):
            result = remove(parent, name, expected)
            if phase == 'payload' and name == 'ledger.sqlite3' and '.removing' in parent.path:
                raise KeyboardInterrupt()
            return result
        with patch.object(private, 'publish_no_replace', interrupt), patch.object(private.NoLinkFolder, 'remove', remove_part):
            with self.assertRaises(backup.BackupError) as caught:
                backup.remove_backup(first.parent, first.name, state_dir=self.root)
        self.assertEqual(caught.exception.kind, 'remove_interrupted')
        hidden = first.with_name(first.name + '.removing')
        self.assertTrue(hidden.exists())
        self.assertNotIn(first.name, [item['name'] for item in backup.list_backups(first.parent)])
        return hidden

    def test_interrupted_removal_is_hidden_and_next_backup_finishes_it(self):
        hidden = self.interrupted_removal()
        self.make(now=datetime.datetime(2026, 12, 3, tzinfo=datetime.timezone.utc))
        self.assertFalse(hidden.exists())
        self.assertFalse(list(hidden.parent.glob(backup.REMOVING + '*')))

    def test_partial_payload_removal_is_resumed_without_losing_the_other_backup(self):
        hidden = self.interrupted_removal('payload')
        self.assertFalse((hidden / 'manifest.json').exists())
        self.assertFalse((hidden / 'attachments' / 'ledger.sqlite3').exists())
        others = backup.list_backups(hidden.parent)
        self.assertEqual(len(others), 1)
        self.assertTrue(backup.verify_backup(hidden.parent, others[0]['name']))
        self.make(now=datetime.datetime(2026, 12, 3, tzinfo=datetime.timezone.utc))
        self.assertFalse(hidden.exists())

    def test_removal_recovery_keeps_an_unexpected_inserted_file(self):
        hidden = self.interrupted_removal()
        foreign = hidden / 'owner-note'
        self.write(foreign, b'keep this owner note')
        result = self.make(now=datetime.datetime(2026, 12, 3, tzinfo=datetime.timezone.utc))
        self.assertEqual(foreign.read_bytes(), b'keep this owner note')
        self.assertTrue(backup.verify_backup(result))
        self.assertTrue(list(hidden.parent.glob(backup.REMOVING + '*')))


    def test_torn_removal_receipt_is_unpublished_and_retry_succeeds(self):
        first = self.make()
        self.make()
        generation = backup.read_manifest(first)['generation']
        canonical = first.parent / (backup.REMOVING + generation + '.json')
        native = files.write
        def interrupted(parent, name, raw):
            if name.startswith(backup.REMOVING):
                native(parent, name, b'{"version":')
                raise OSError(errno.ENOSPC, 'fictional receipt write failure')
            return native(parent, name, raw)
        with patch.object(files, 'write', interrupted), self.assertRaises(backup.BackupError) as caught:
            backup.remove_backup(first.parent, first.name)
        self.assertEqual(caught.exception.kind, 'remove_interrupted')
        self.assertFalse(canonical.exists())
        self.assertTrue(backup.verify_backup(first))
        torn = list(first.parent.glob(backup.REMOVING + '*.preparing-*'))
        self.assertEqual(len(torn), 1)
        self.assertTrue(backup.remove_backup(first.parent, first.name))
        self.assertEqual(torn[0].read_bytes(), b'{"version":')

    def test_unknown_canonical_removal_receipt_is_never_replaced(self):
        first = self.make()
        self.make()
        generation = backup.read_manifest(first)['generation']
        receipt = first.parent / (backup.REMOVING + generation + '.json')
        self.write(receipt, b'foreign receipt contents')
        with self.assertRaises(backup.BackupError) as caught:
            backup.remove_backup(first.parent, first.name)
        self.assertEqual(caught.exception.kind, 'remove_interrupted')
        self.assertEqual(receipt.read_bytes(), b'foreign receipt contents')
        self.assertTrue(backup.verify_backup(first))

    def test_pending_premove_removal_rechecks_newest_verified_premove(self):
        source = self.object()
        hidden = self.interrupted_removal(kind='pre-move')
        newer = next(item for item in backup.list_backups(hidden.parent) if item['kind'] == 'pre-move')
        damaged = hidden.parent / newer['name'] / 'attachments' / 'objects' / source.name
        raw = damaged.read_bytes()
        damaged.write_bytes(bytes([raw[0] ^ 1]) + raw[1:])
        original_name = hidden.name[:-len('.removing')]
        with self.assertRaises(backup.BackupError) as caught:
            backup.remove_backup(hidden.parent, original_name, state_dir=self.root)
        self.assertEqual(caught.exception.kind, 'newest_pre_move')
        self.make(now=datetime.datetime(2026, 12, 4, tzinfo=datetime.timezone.utc))
        self.assertTrue(hidden.exists())
        self.assertTrue(list(hidden.parent.glob(backup.REMOVING + '*.json')))
        with private.open_folder(str(hidden), private=True, listing=True) as child:
            backup._validate_layout(child, backup.decode((hidden / 'manifest.json').read_bytes()))


if __name__ == '__main__':
    unittest.main()
