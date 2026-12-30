"""Real SQLite companion permissions and fixed-entry kind refusals."""
from contextlib import ExitStack, closing
import json
import os
from pathlib import Path
import runpy
import sqlite3
import unittest
from unittest.mock import patch

from duplum import backup, backup_files as files, backup_layout as layout
from duplum import private_storage as private, storage

_fixture = runpy.run_path(str(Path(__file__).with_name('test_backup_cohort.py')))
RUN = 'a1234567-1234-4234-8234-123456789abc'
REGISTRY_JOURNAL = layout.MANAGED + '/' + layout.REGISTRY + '-journal'


class BackupFollowupTests(unittest.TestCase):
    setUp = _fixture['CohortTests'].setUp
    mkdir = _fixture['CohortTests'].mkdir
    write = _fixture['CohortTests'].write
    database = _fixture['CohortTests'].database

    def creating_registry(self):
        managed = self.root / layout.MANAGED
        self.mkdir(managed)
        self.database(managed / layout.REGISTRY)
        self.write(self.root / layout.MANAGED_LOCK, b'')
        self.write(self.root / layout.ANCHOR, b'fictional anchor')
        records = [dict(v=1, state='never_created', owner='a' * 64),
                   dict(state='creating', nonce='b' * 64)]
        raw = b''.join((json.dumps(record, sort_keys=True, separators=(',', ':')) + '\n').encode()
                       for record in records)
        self.write(self.root / layout.AUTHORITY, raw)
        # SQLite itself creates this companion. On Windows it inherits its
        # folder's access list rather than using the protected private creator.
        with closing(sqlite3.connect(managed / layout.REGISTRY)) as database:
            self.assertEqual(database.execute('PRAGMA journal_mode=PERSIST').fetchone(), ('persist',))
            with database:
                database.execute("UPDATE fictional SET value='fictional partial setup'")
        journal = self.root / REGISTRY_JOURNAL
        self.assertTrue(journal.is_file())
        self.assertGreater(journal.stat().st_size, 0)
        return journal

    def snapshot(self):
        return {str(path.relative_to(self.root)): path.read_bytes() if path.is_file() else None
                for path in self.root.rglob('*')}

    def test_sqlite_created_registry_journal_is_a_plain_verified_copy(self):
        journal = self.creating_registry()
        expected = journal.read_bytes()
        with private.open_folder(str(journal.parent), private=True) as folder:
            fd = files.open_source(folder, journal.name, 'sqlite_companion')
            os.close(fd)
            if private.WIN:
                with self.assertRaises(OSError):
                    fd = folder.open(journal.name, private=True, single_link=True)
                    os.close(fd)
        path = Path(backup.make_backup(self.root))
        manifest = backup.verify_backup(path)
        self.assertEqual((path / REGISTRY_JOURNAL).read_bytes(), expected)
        self.assertNotIn(REGISTRY_JOURNAL, manifest['formats'])
        self.assertNotIn(layout.MANAGED + '/' + layout.REGISTRY, manifest['formats'])

    def test_registry_journal_reopen_uses_companion_policy_after_initial_capture(self):
        journal = self.creating_registry()
        run = self.root / layout.MANAGED / RUN
        self.mkdir(run)
        self.write(run / 'ledger.sqlite3-journal', b'fictional run journal')
        original, observed = files.open_source, []
        def opened(folder, name, policy='private'):
            if (folder.path, name) in ((str(journal.parent), journal.name),
                                       (str(run), 'ledger.sqlite3-journal')):
                observed.append((folder.path, policy))
                if policy != 'sqlite_companion':
                    raise PermissionError('An inherited SQLite access list is not an ordinary private file')
            return original(folder, name, policy)
        # Initial capture has already accepted SQLite's own companion. The
        # model makes any later ordinary-rule reopen fail on every platform.
        with storage.check_pair_offline(self.root) as source:
            self.assertIsInstance(source['files'][REGISTRY_JOURNAL], int)
            self.assertIsInstance(source['files'][layout.MANAGED + '/' + RUN + '/ledger.sqlite3-journal'], files.FileRef)
            with patch.object(files, 'open_source', opened):
                path = Path(backup.make_backup(self.root, cohort=source))
        self.assertTrue(any(folder == str(journal.parent) for folder, _ in observed))
        self.assertTrue(any(folder == str(run) for folder, _ in observed))
        self.assertEqual({policy for _, policy in observed}, {'sqlite_companion'})
        backup.verify_backup(path)

    def test_fixed_descriptor_exception_is_exact_and_file_reference_policy_wins(self):
        self.mkdir(self.root / layout.MANAGED)
        self.mkdir(self.root / layout.NEW_CHAT)
        relatives = (REGISTRY_JOURNAL, layout.NEW_CHAT + '/' + layout.REGISTRY + '-journal',
                     layout.REGISTRY + '-journal')
        for relative in relatives:
            self.write(self.root / relative, b'fictional private file')
        original, observed = files.open_source, []
        def opened(folder, name, policy='private'):
            relative = (Path(folder.path) / name).relative_to(self.root).as_posix()
            observed.append((relative, policy))
            return original(folder, name, policy)
        with ExitStack() as held:
            root = held.enter_context(private.open_folder(str(self.root), private=True, listing=True))
            cohort = {}
            for relative in relatives:
                parent = files.subfolder(root, relative.split('/')[:-1], held)
                fd = parent.open(relative.split('/')[-1], private=True, single_link=True)
                held.callback(os.close, fd)
                cohort[relative] = fd
            with patch.object(files, 'open_source', opened), ExitStack() as checked:
                backup._source_pins({'folder': root}, cohort, checked)
            self.assertEqual(dict(observed), {REGISTRY_JOURNAL: 'sqlite_companion',
                                             relatives[1]: 'private', relatives[2]: 'private'})
            observed.clear()
            managed = held.enter_context(root.folder(layout.MANAGED, private=True, listing=True))
            reference = files.FileRef(root, tuple(REGISTRY_JOURNAL.split('/')),
                                      private.file_identity(cohort[REGISTRY_JOURNAL]),
                                      (root.identity()[:2], managed.identity()[:2]), 'private')
            with patch.object(files, 'open_source', opened), ExitStack() as checked:
                backup._source_pins({'folder': root}, {REGISTRY_JOURNAL: reference}, checked)
            self.assertTrue(observed)
            self.assertEqual(set(observed), {(REGISTRY_JOURNAL, 'private')})

    def test_each_fixed_managed_file_refuses_a_directory_before_file_open(self):
        self.mkdir(self.root / layout.MANAGED)
        self.mkdir(self.root / layout.NEW_CHAT)
        relatives = (layout.MANAGED + '/' + layout.REGISTRY,
                     layout.MANAGED + '/' + layout.REGISTRY_LOCK,
                     layout.MANAGED + '/' + layout.REGISTRY_EXPECTED,
                     layout.NEW_CHAT + '/' + layout.NEW_CHAT_DATABASE,
                     layout.NEW_CHAT + '/' + layout.NEW_CHAT_LOCK)
        native = private.NoLinkFolder.open
        for relative in relatives:
            wrong = self.root / relative
            self.mkdir(wrong)
            self.write(wrong / 'fictional-kept-file', b'keep this owner file')
            before = self.snapshot()
            def opened(folder, name, *arguments, **options):
                self.assertNotEqual(Path(folder.path) / name, wrong,
                                    'A fixed directory reached the file opener')
                return native(folder, name, *arguments, **options)
            try:
                with self.subTest(relative=relative):
                    with patch.object(private.NoLinkFolder, 'open', opened):
                        with self.assertRaises(storage.StorageError) as caught:
                            with storage.check_pair_offline(self.root):
                                self.fail('A folder was accepted as a fixed file')
                    self.assertEqual(caught.exception.kind, 'managed_stray')
                    self.assertEqual(caught.exception.paths, (relative,))
                    self.assertEqual(self.snapshot(), before)
            finally:
                (wrong / 'fictional-kept-file').unlink()
                wrong.rmdir()

    def test_root_lock_and_witness_kind_refusals_keep_their_existing_reasons(self):
        for name, reason in ((layout.MANAGED_LOCK, 'verification'),
                             (layout.ANCHOR, 'attachments_incomplete')):
            wrong = self.root / name
            self.mkdir(wrong)
            before = self.snapshot()
            try:
                with self.subTest(name=name):
                    with self.assertRaises(storage.StorageError) as caught:
                        with storage.check_pair_offline(self.root):
                            self.fail('A root folder was accepted as a fixed file')
                    self.assertEqual(caught.exception.kind, reason)
                    self.assertEqual(self.snapshot(), before)
            finally:
                wrong.rmdir()


if __name__ == '__main__':
    unittest.main()
