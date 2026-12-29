"""Attested deletion preserves replacements and newly added owner files."""
from contextlib import ExitStack
import datetime
import json
import os
from pathlib import Path
import runpy
import unittest
from unittest.mock import patch

from duplum import backup, backup_files as files, private_storage as private

fixture = runpy.run_path(str(Path(__file__).with_name('test_backup_cohort.py')))


class DeleteRaceTests(unittest.TestCase):
    setUp = fixture['CohortTests'].setUp
    mkdir = fixture['CohortTests'].mkdir
    write = fixture['CohortTests'].write
    database = fixture['CohortTests'].database

    def make(self, day):
        return Path(backup.make_backup(str(self.root), now=datetime.datetime(2026,12,day,tzinfo=datetime.timezone.utc)))

    def private_file(self, path):
        with os.fdopen(private.create_private_file(str(path)), 'wb') as stream:
            stream.write(b'Fictional owner file unrelated to this backup.')

    def preserved_file(self, path):
        self.assertEqual(path.read_bytes(), b'Fictional owner file unrelated to this backup.')

    def removal_race(self, swap):
        target = self.make(1)
        self.make(2)
        original = backup._validate_layout
        hits = []
        foreign = target / 'fictional-owner-file.txt'
        def validate(folder, item):
            snapshot = original(folder, item)
            if Path(folder.path) == target:
                hits.append(1)
                if len(hits) == 2:
                    if swap:
                        target.rename(target.with_name('fictional-original-held'))
                        private.make_private_folder(str(target))
                    self.private_file(foreign)
            return snapshot
        with patch.object(backup, '_validate_layout', validate):
            with self.assertRaises(backup.BackupError):
                backup.remove_backup(str(target.parent), target.name)
        self.assertEqual(len(hits),2)
        self.preserved_file(foreign)

    @unittest.skipIf(os.name == 'nt', 'Windows directory holds block this replacement')
    def test_remove_refuses_root_replaced_after_validation(self):
        self.removal_race(True)

    def test_remove_refuses_new_child_after_validation(self):
        self.removal_race(False)

    @unittest.skipIf(os.name == 'nt', 'Windows directory holds block this replacement')
    def test_cleanup_refuses_owned_partial_replaced_after_validation(self):
        target = self.make(1)
        manifest = backup.read_manifest(target)
        partial = target.with_name(target.name + '.partial')
        target.rename(partial)
        with private.open_folder(str(partial), private=True) as held:
            identity = list(held.identity()[:2])
        receipt = dict(version=1,generation=manifest['generation'],name=target.name,identity=identity,
                       ordinal=manifest['ordinal'],files=sorted(manifest['files']),
                       directories=backup._directories(manifest['files']))
        with private.open_folder(str(target.parent), private=True,writable=True) as parent:
            files.write(parent,backup.OWNED+manifest['generation']+'.json',json.dumps(receipt).encode())
        original = backup._validate_layout
        foreign = partial / 'fictional-owner-file.txt'
        hits = []
        def validate(folder,item):
            snapshot = original(folder,item)
            partial.rename(partial.with_name('fictional-original-partial-held'))
            private.make_private_folder(str(partial))
            self.private_file(foreign)
            hits.append(1)
            return snapshot
        with patch.object(backup,'_validate_layout',validate), backup._locked_destination(str(target.parent)) as parent:
            with self.assertRaises(backup.BackupError):
                backup._cleanup(parent,None)
        self.assertEqual(len(hits),1)
        self.preserved_file(foreign)

    def test_new_child_after_preflight_is_not_discovered_and_deleted(self):
        parent_path = self.root / 'fictional-delete-parent'
        self.mkdir(parent_path)
        self.mkdir(parent_path / 'owned')
        self.private_file(parent_path / 'owned' / 'known')
        with private.open_folder(str(parent_path),private=True,listing=True,writable=True) as parent:
            with parent.folder('owned',private=True,listing=True) as child, ExitStack() as stack:
                snapshot,_ = files.inventory(child,stack)
            original = private.NoLinkFolder.remove
            added = []
            foreign = parent_path / 'owned' / 'new-owner-file'
            def remove(folder,name,expect):
                if not added:
                    self.private_file(foreign)
                    added.append(1)
                return original(folder,name,expect)
            with patch.object(private.NoLinkFolder,'remove',remove):
                with self.assertRaises(OSError):
                    files.remove_tree(parent,'owned',expected_snapshot=snapshot)
            self.preserved_file(foreign)

    def test_changed_file_is_not_deleted_by_a_stale_attestation(self):
        parent_path = self.root / 'fictional-delete-parent'
        self.mkdir(parent_path)
        self.mkdir(parent_path / 'owned')
        path = parent_path / 'owned' / 'known'
        self.private_file(path)
        with private.open_folder(str(parent_path),private=True,listing=True,writable=True) as parent:
            with parent.folder('owned',private=True,listing=True) as child, ExitStack() as stack:
                snapshot,_ = files.inventory(child,stack)
            original = private.NoLinkFolder.remove
            def remove(folder,name,expect):
                path.write_bytes(b'Fictional new owner edit.')
                return original(folder,name,expect)
            with patch.object(private.NoLinkFolder,'remove',remove):
                with self.assertRaises(backup.BackupError):
                    files.remove_tree(parent,'owned',expected_snapshot=snapshot)
            self.assertEqual(path.read_bytes(),b'Fictional new owner edit.')


if __name__ == '__main__': unittest.main()
