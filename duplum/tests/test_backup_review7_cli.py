"""Managed source destinations refuse before writes; refusals use approved words."""
from contextlib import redirect_stderr, redirect_stdout
import io
import os
from pathlib import Path
import runpy
import unittest
from unittest.mock import patch

from duplum import __main__ as command
from duplum import backup, backup_layout as layout, private_storage as private
from duplum.cli import backup_wording as wording

_fixture = runpy.run_path(str(Path(__file__).with_name('test_backup_cohort.py')))


class ReviewSevenCliTests(unittest.TestCase):
    setUp = _fixture['CohortTests'].setUp
    mkdir = _fixture['CohortTests'].mkdir
    write = _fixture['CohortTests'].write
    database = _fixture['CohortTests'].database

    def invoke(self, *arguments):
        output, errors = io.StringIO(), io.StringIO()
        with redirect_stdout(output), redirect_stderr(errors):
            code = command.main(['storage', 'backup', '--state-dir', str(self.root)] + list(arguments))
        return code, output.getvalue(), errors.getvalue()

    def snapshot(self):
        return {str(path.relative_to(self.root)): path.read_bytes() if path.is_file() else None
                for path in self.root.rglob('*')}

    def test_managed_refusal_sentences_are_verbatim(self):
        self.assertEqual(wording.I17B, "Something that does not belong is among Motet's records of the chats it runs, so no backup was made. Move it out, then run this again:")
        self.assertEqual(wording.I37, "Motet's records of the chats it runs hold more than a backup can carry, so no backup was made. Nothing was changed.")
        self.assertFalse(hasattr(wording, 'I38'))

    def test_managed_stray_names_only_the_first_normalized_path(self):
        paths = (layout.MANAGED + '/fictional-extra', layout.NEW_CHAT + '/fictional-later')
        with patch.object(backup, 'make_backup', side_effect=backup.BackupError('managed_stray', paths=paths)):
            code, output, errors = self.invoke()
        self.assertEqual((code, output), (1, ''))
        first = os.path.normpath(os.path.join(str(self.root), *paths[0].split('/')))
        self.assertEqual(errors, wording.I17B + '\n' + first + '\n')
        self.assertNotIn('fictional-later', errors)

    def test_managed_limit_names_no_path_and_tells_owner_to_move_nothing(self):
        # Even unexpected details must not turn a bound refusal into file advice.
        error = backup.BackupError('managed_limit', paths=(layout.MANAGED,))
        with patch.object(backup, 'make_backup', side_effect=error):
            code, output, errors = self.invoke()
        self.assertEqual((code, output, errors), (1, '', wording.I37 + '\n'))
        self.assertNotIn(str(self.root), errors)
        self.assertNotIn('Move', errors)

    def test_managed_limit_machine_result_keeps_the_new_reason(self):
        with patch.object(backup, 'make_backup', side_effect=backup.BackupError('managed_limit')):
            code, output, errors = self.invoke('--json')
        self.assertEqual((code, output), (1, ''))
        self.assertEqual(errors, '{"error": "managed_limit", "events": []}\n')

    def test_each_existing_managed_source_refuses_cli_destination_without_writes(self):
        for source in (layout.MANAGED, layout.NEW_CHAT):
            self.mkdir(self.root / source)
            self.write(self.root / source / 'fictional-source.txt', b'fictional source bytes')
        before = self.snapshot()
        for source in (layout.MANAGED, layout.NEW_CHAT):
            for relative in (source, source + '/new-backups'):
                with self.subTest(relative=relative), patch.object(backup, '_command_lock', side_effect=AssertionError('Preflight reached a lock')):
                    code, output, errors = self.invoke('--to', str(self.root / relative))
                self.assertEqual((code, output, errors), (1, '', wording.I16D + '\n'))
                self.assertEqual(self.snapshot(), before)
        self.assertFalse((self.root / backup.COMMAND_LOCK).exists())

    def test_missing_managed_source_spellings_refuse_before_any_creation(self):
        before = self.snapshot()
        for source in (layout.MANAGED, layout.NEW_CHAT):
            for name in (source, source.upper()):
                for destination in (self.root / name, self.root / name / 'new-backups'):
                    with self.subTest(destination=str(destination)), patch.object(backup, '_command_lock', side_effect=AssertionError('Preflight reached a lock')):
                        code, output, errors = self.invoke('--to', str(destination))
                    self.assertEqual((code, output, errors), (1, '', wording.I16D + '\n'))
                    self.assertEqual(self.snapshot(), before)

    def test_missing_reserved_parent_uses_identity_instead_of_spelling(self):
        native = private.open_folder
        alias = self.root.parent / 'fictional-state-spelling'
        def opened(path, *arguments, **options):
            path = os.fspath(path)
            if path == str(alias):
                path = str(self.root)
            return native(path, *arguments, **options)
        before = self.snapshot()
        with patch.object(private, 'open_folder', opened):
            for source in (layout.MANAGED.upper(), layout.NEW_CHAT.upper()):
                with self.subTest(source=source), self.assertRaises(backup.BackupError) as caught:
                    backup._destination_preflight(str(self.root), str(alias / source / 'new-backups'))
                self.assertEqual(caught.exception.kind, 'source_overlap')
        self.assertEqual(self.snapshot(), before)

    def test_existing_source_is_protected_by_identity_at_another_parent_spelling(self):
        native = private.open_folder
        for source in (layout.MANAGED, layout.NEW_CHAT):
            self.mkdir(self.root / source)
            self.write(self.root / source / 'fictional-source.txt', b'kept source bytes')
        before = self.snapshot()
        for source in (layout.MANAGED, layout.NEW_CHAT):
            alias = self.root.parent / ('fictional-location-' + source)
            def opened(path, *arguments, **options):
                path = os.fspath(path)
                if path == str(alias):
                    path = str(self.root / source)
                return native(path, *arguments, **options)
            with patch.object(private, 'open_folder', opened):
                with self.assertRaises(backup.BackupError) as caught:
                    backup._destination_preflight(str(self.root), str(alias / 'new-backups'))
            self.assertEqual(caught.exception.kind, 'source_overlap')
        self.assertEqual(self.snapshot(), before)

    def test_reserved_name_prefix_sibling_is_not_a_source(self):
        before = self.snapshot()
        for source in (layout.MANAGED, layout.NEW_CHAT):
            backup._destination_preflight(str(self.root), str(self.root / (source + '-copies')))
        self.assertEqual(self.snapshot(), before)

    def test_actual_managed_and_new_chat_strays_use_the_new_sentence(self):
        for source in (layout.MANAGED, layout.NEW_CHAT):
            folder = self.root / source
            self.mkdir(folder)
            extra = folder / 'fictional-extra'
            self.write(extra, b'fictional extra entry')
            try:
                code, output, errors = self.invoke()
                self.assertEqual((code, output), (1, ''))
                self.assertEqual(errors, wording.I17B + '\n' + str(extra) + '\n')
                self.assertFalse((self.root / 'backups').exists())
            finally:
                extra.unlink()
                folder.rmdir()


if __name__ == '__main__':
    unittest.main()
