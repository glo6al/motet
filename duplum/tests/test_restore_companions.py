"""Restore uses the existing SQLite companion policy only for named sidecars."""
from contextlib import contextmanager, closing
import ctypes
import hashlib
import os
from pathlib import Path
import runpy
import sqlite3
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from duplum import backup, backup_files as files, private_storage as private
from duplum import restore_engine as engine, storage


_FIXTURE = runpy.run_path(str(Path(__file__).with_name('test_backup_cohort.py')))
SIDECARS = tuple(base+suffix for base in engine.DATABASES
                 for suffix in ('-journal', '-wal', '-shm')) + ('duplum/'+storage.PREPARING_JOURNAL,)


class RestoreCompanionTests(unittest.TestCase):
    def setUp(self):
        self.fixture = _FIXTURE['CohortTests']()
        self.fixture.setUp()
        self.addCleanup(self.fixture.doCleanups)
        self.root = self.fixture.root

    def test_named_sidecar_measurements_and_saved_copies_use_companion_policy(self):
        self.fixture.mkdir(self.root/'duplum')
        self.fixture.mkdir(self.root/'fictional-old')
        self.fixture.mkdir(self.root/'fictional-old/attachments')
        self.fixture.mkdir(self.root/'fictional-old/duplum')
        ordinary = (storage.HOST_DATABASE, 'duplum/'+storage.PREPARING_DATABASE,
                    'duplum/'+storage.PREPARING_ORIGIN, 'fictional-journal',
                    storage.HOST_DATABASE+'-journal-extra')
        paths = SIDECARS + tuple('fictional-old/'+name for name in SIDECARS) + ordinary
        opened, original = [], files.open_source

        def open_source(folder, name, policy='private'):
            opened.append((str(Path(folder.path)/name), policy))
            return original(folder, name, policy)

        for relative in paths:
            self.fixture.write(self.root/relative, b'fictional measurement bytes')
        with private.open_folder(str(self.root), private=True, listing=True) as held:
            with patch.object(files, 'open_source', side_effect=open_source):
                for relative in paths:
                    measured = engine._measure(held, relative)
                    self.assertEqual(measured['sha256'], hashlib.sha256(b'fictional measurement bytes').hexdigest())
                    self.assertEqual(opened[-1], (str(self.root/relative),
                                     'private' if relative in ordinary else 'sqlite_companion'))

    def test_real_sqlite_preparing_journal_is_measured_without_recovery(self):
        self.fixture.mkdir(self.root/'duplum')
        database = self.root/'duplum'/storage.PREPARING_DATABASE
        self.fixture.database(database)
        with closing(sqlite3.connect(database)) as db:
            db.execute('BEGIN IMMEDIATE')
            db.execute("UPDATE fictional SET value='fictional uncommitted change'")
            path = self.root/'duplum'/storage.PREPARING_JOURNAL
            self.assertTrue(path.is_file())
            before = path.read_bytes()
            with private.open_folder(str(self.root), private=True, listing=True) as held:
                measured = engine._measure(held, 'duplum/'+storage.PREPARING_JOURNAL)
            self.assertEqual(measured['sha256'], hashlib.sha256(before).hexdigest())
            self.assertEqual(path.read_bytes(), before)
            db.rollback()

    def test_set_aside_and_undo_forward_companion_policy_only_for_sidecars(self):
        image = Path(backup.make_backup(self.root))
        self.fixture.split()
        for relative in SIDECARS:
            self.fixture.write(self.root/relative, b'fictional unapplied sidecar')
        original, renamed = private.publish_no_replace, []

        def publish(source, old, target, new, **options):
            renamed.append((old, options.copy()))
            return original(source, old, target, new, **options)

        mechanic = engine.Engine(self.root, fixture=True)
        with patch.object(private, 'publish_no_replace', side_effect=publish):
            mechanic.restore(image)
            mechanic.undo()
        for relative in SIDECARS:
            name = relative.rsplit('/', 1)[-1]
            matching = [options for old, options in renamed if old == name]
            self.assertEqual(matching, [{'sqlite_companion': True}, {'sqlite_companion': True}])
            self.assertEqual((self.root/relative).read_bytes(), b'fictional unapplied sidecar')
        ordinary_moves = [options for old, options in renamed if old == storage.HOST_DATABASE]
        self.assertTrue(ordinary_moves)
        self.assertTrue(all(options == {} for options in ordinary_moves))


class WindowsCompanionRenameTests(unittest.TestCase):
    @contextmanager
    def native(self, attributes=0x20, links=1):
        source = private.NoLinkFolder('fictional source, never reopened', True, handles=[41], writable=True)
        target = private.NoLinkFolder('fictional target, never reopened', True, handles=[73], writable=True)
        calls, closed = [], []

        def rename(handle, iosb, buffer, length, information):
            info = private._WinRenameInfoEx.from_buffer(buffer)
            raw = ctypes.string_at(ctypes.addressof(buffer)+private._WinRenameInfoEx.FileName.offset,
                                   info.FileNameLength)
            calls.append((handle, information, info.Flags, info.RootDirectory, raw.decode('utf-16-le')))
            return 0

        nt = SimpleNamespace(NtSetInformationFile=rename, structures=private._nt_structures())
        with patch.object(private, '_win_api', return_value=(None, None, None, None, None, nt)), \
                patch.object(private, '_win_child', return_value=97) as child, \
                patch.object(private, '_win_facts', return_value=(attributes, links, 1)), \
                patch.object(private, '_win_private') as strict, \
                patch.object(private, '_win_companion_check') as companion, \
                patch.object(private, '_win_close', side_effect=closed.append):
            yield SimpleNamespace(source=source, target=target, calls=calls, closed=closed,
                                  child=child, strict=strict, companion=companion)

    def test_public_no_replace_selects_companion_policy_on_held_windows_handles(self):
        with self.native() as held:
            private.publish_no_replace(held.source, storage.PREPARING_JOURNAL,
                                       held.target, 'saved-journal', sqlite_companion=True)
            held.companion.assert_called_once_with(97)
            held.strict.assert_not_called()
            self.assertEqual(held.calls, [(97, 65, 0, 73, 'saved-journal')])
            self.assertEqual(held.child.call_args.args[0:2], (41, storage.PREPARING_JOURNAL))
            self.assertEqual(held.closed, [97])

    def test_existing_four_argument_api_keeps_strict_file_policy(self):
        with self.native() as held:
            private.publish_no_replace(held.source, 'ordinary', held.target, 'saved')
            held.strict.assert_called_once_with(97, False, 'file')
            held.companion.assert_not_called()
            self.assertEqual(held.calls, [(97, 65, 0, 73, 'saved')])
            self.assertEqual(held.closed, [97])

    def test_companion_flag_does_not_relax_type_link_or_access_checks(self):
        for attributes, links in ((private.DIRECTORY, 1), (private.REPARSE_POINT, 1), (0x20, 2)):
            with self.subTest(attributes=attributes, links=links), self.native(attributes, links) as held:
                with self.assertRaises(OSError):
                    private.publish_no_replace(held.source, 'journal', held.target, 'saved', sqlite_companion=True)
                self.assertEqual(held.calls, [])
                self.assertEqual(held.closed, [97])
        with self.native() as held:
            held.companion.side_effect = PermissionError('fictional companion access refusal')
            with self.assertRaises(PermissionError):
                private.publish_no_replace(held.source, 'journal', held.target, 'saved', sqlite_companion=True)
            self.assertEqual(held.calls, [])
            self.assertEqual(held.closed, [97])


if __name__ == '__main__':
    unittest.main()
