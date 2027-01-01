"""Real archives retain old-format compatibility and the full managed cohort."""
from contextlib import redirect_stderr, redirect_stdout
import hashlib
import io
import json
import os
from pathlib import Path
import runpy
import socket
import unittest
from unittest.mock import patch

from duplum import __main__ as command
from duplum import backup, backup_files as files, backup_layout as layout
from duplum import private_storage as private
from duplum.cli import backup_wording as wording

_fixture = runpy.run_path(str(Path(__file__).with_name('test_backup_cohort.py')))


class BackupV2Tests(unittest.TestCase):
    setUp = _fixture['CohortTests'].setUp
    mkdir = _fixture['CohortTests'].mkdir
    write = _fixture['CohortTests'].write
    database = _fixture['CohortTests'].database

    def make(self, **options):
        return Path(backup.make_backup(self.root, **options))

    def invoke(self, *arguments):
        output, errors = io.StringIO(), io.StringIO()
        with redirect_stdout(output), redirect_stderr(errors):
            rc = command.main(['storage', 'backup', '--state-dir', str(self.root)] + list(arguments))
        return rc, output.getvalue(), errors.getvalue()

    def old_archive(self):
        path = self.make()
        value = backup.read_manifest(path)
        value['version'] = 1
        for field in ('directories', 'locks', 'skipped'):
            del value[field]
        for metadata in value['files'].values():
            del metadata['identity']
        self.write(path / 'manifest.json', backup.encode(value))
        return path, value

    def owned_partial(self, path, value):
        partial = path.with_name(path.name + '.partial')
        path.rename(partial)
        with private.open_folder(str(partial), private=True) as folder:
            identity = list(folder.identity()[:2])
        receipt = path.parent / (backup.OWNED + value['generation'] + '.json')
        record = dict(version=value['version'], generation=value['generation'],
                      name=path.name, identity=identity, ordinal=value['ordinal'],
                      files=sorted(value['files']), directories=backup._manifest_directories(value))
        self.write(receipt, backup.encode(record))
        return partial, receipt

    def test_real_version_one_archive_lists_verifies_and_explains_restore_limit(self):
        path, value = self.old_archive()
        self.assertEqual(backup.verify_backup(path)['version'], 1)
        listed = backup.list_backups(path.parent)
        self.assertEqual([(item['name'], item['version']) for item in listed], [(path.name, 1)])
        self.assertEqual(backup.read_manifest(path), value)
        rc, output, errors = self.invoke('--list')
        self.assertEqual(rc, 0, errors)
        self.assertIn(path.name, output)
        self.assertIn(wording.I35_SUFFIX, output)
        self.assertNotIn('damaged', output)

    def test_real_version_one_owned_partial_is_cleared_by_next_make(self):
        path, value = self.old_archive()
        partial, receipt = self.owned_partial(path, value)
        self.assertEqual(backup.list_backups(path.parent), [])
        events = []
        replacement = self.make(on_event=lambda kind, details: events.append((kind, details)))
        self.assertFalse(partial.exists())
        self.assertFalse(receipt.exists())
        self.assertIn(('cleared_partial', {'name': path.name}), events)
        self.assertEqual(backup.verify_backup(replacement)['version'], 2)

    def test_real_version_two_preserves_empty_managed_and_new_chat_folders(self):
        self.mkdir(self.root / layout.MANAGED)
        self.mkdir(self.root / layout.NEW_CHAT)
        path = self.make()
        value = backup.verify_backup(path)
        self.assertEqual(value['version'], 2)
        for name in (layout.MANAGED, layout.NEW_CHAT):
            self.assertIn(name, value['directories'])
            self.assertTrue((path / name).is_dir())
            self.assertEqual(list((path / name).iterdir()), [])
        self.assertFalse(any(name.startswith(layout.MANAGED + '/') for name in value['files']))
        self.assertFalse(any(name.startswith(layout.NEW_CHAT + '/') for name in value['files']))

    def test_interrupted_version_two_partial_cleans_empty_folders_next_time(self):
        self.mkdir(self.root / layout.MANAGED)
        self.mkdir(self.root / layout.NEW_CHAT)
        publish = private.publish_no_replace
        reached = []
        def interrupted(source, temporary, target, final):
            if temporary.endswith('.partial'):
                reached.append(temporary)
                raise KeyboardInterrupt()
            return publish(source, temporary, target, final)
        # Keep exactly the receipt and completed partial left before publication.
        # The next command runs its real cleanup, including the empty folders.
        with patch.object(private, 'publish_no_replace', interrupted), patch.object(backup, '_cleanup'):
            with self.assertRaises(backup.BackupError) as error:
                self.make()
        self.assertEqual(error.exception.kind, 'interrupted')
        self.assertEqual(len(reached), 1)
        partial = self.root / 'backups' / reached[0]
        self.assertTrue((partial / layout.MANAGED).is_dir())
        self.assertTrue((partial / layout.NEW_CHAT).is_dir())
        self.assertTrue((partial / 'manifest.json').is_file())
        self.assertEqual(backup.list_backups(partial.parent), [])
        events = []
        path = self.make(on_event=lambda kind, details: events.append((kind, details)))
        self.assertFalse(partial.exists())
        self.assertTrue(any(kind == 'cleared_partial' for kind, _ in events))
        self.assertEqual(backup.verify_backup(path)['version'], 2)

    def test_zero_byte_new_chat_journal_is_copied_without_format_or_created_lock(self):
        self.mkdir(self.root / layout.NEW_CHAT)
        relative = layout.NEW_CHAT + '/' + layout.NEW_CHAT_DATABASE
        self.write(self.root / relative, b'')
        path = self.make()
        value = backup.verify_backup(path)
        self.assertEqual((path / relative).read_bytes(), b'')
        self.assertEqual(value['files'][relative]['size'], 0)
        self.assertNotIn(relative, value['formats'])
        self.assertFalse((self.root / layout.NEW_CHAT / layout.NEW_CHAT_LOCK).exists())
        self.assertFalse((path / layout.NEW_CHAT / layout.NEW_CHAT_LOCK).exists())

    def witnesses(self):
        self.write(self.root / layout.MANAGED_LOCK, b'')
        self.write(self.root / layout.ANCHOR, b'fictional anchor')
        value = dict(v=1, state='never_created', owner='a' * 64)
        self.write(self.root / layout.AUTHORITY,
                   (json.dumps(value, sort_keys=True, separators=(',', ':')) + '\n').encode())

    def test_creating_registry_and_journal_are_plain_verified_bytes(self):
        self.witnesses()
        authority = (self.root / layout.AUTHORITY).read_bytes()
        authority += (json.dumps(dict(state='creating', nonce='b'*64), sort_keys=True,
                                separators=(',', ':'))+'\n').encode()
        self.write(self.root / layout.AUTHORITY, authority)
        self.mkdir(self.root / layout.MANAGED)
        for name in (layout.REGISTRY, layout.REGISTRY+'-journal'):
            self.write(self.root / layout.MANAGED / name, b'fictional interrupted setup')
        path = self.make()
        manifest = backup.verify_backup(path)
        for name in (layout.REGISTRY, layout.REGISTRY+'-journal'):
            relative = layout.MANAGED+'/'+name
            self.assertEqual((path / relative).read_bytes(), b'fictional interrupted setup')
            self.assertNotIn(relative, manifest['formats'])

    def test_witness_replaced_during_real_copy_refuses_changed_and_keeps_no_backup(self):
        self.witnesses()
        copy = files.copy
        reached = []
        def replace(fd, parent, name):
            copy(fd, parent, name)
            if not reached:
                reached.append(name)
                path = self.root / layout.ANCHOR
                self.write(path, path.read_bytes())
        with patch.object(files, 'copy', replace):
            with self.assertRaises(backup.BackupError) as error:
                self.make()
        self.assertTrue(reached)
        self.assertEqual(error.exception.kind, 'changed')
        self.assertEqual(backup.list_backups(self.root / 'backups'), [])

    def test_managed_stray_uses_real_cli_sentence_and_full_source_path(self):
        self.mkdir(self.root / layout.MANAGED)
        stray = self.root / layout.MANAGED / 'fictional-stray'
        self.write(stray, b'fictional extra file')
        before = {str(path.relative_to(self.root)) for path in self.root.rglob('*')}
        rc, output, errors = self.invoke()
        self.assertEqual(rc, 1)
        self.assertEqual(output, '')
        self.assertEqual(errors, wording.I17B + '\n' + str(stray) + '\n')
        after = {str(path.relative_to(self.root)) for path in self.root.rglob('*')}
        self.assertEqual(after - before, {backup.COMMAND_LOCK})
        self.assertFalse((self.root / 'backups').exists())

    def test_unknown_managed_entry_after_capture_is_changed_not_initial_stray(self):
        self.mkdir(self.root / layout.MANAGED)
        copy = files.copy
        reached = []
        def add_entry(fd, parent, name):
            copy(fd, parent, name)
            if not reached:
                reached.append(name)
                self.write(self.root / layout.MANAGED / 'fictional-new-entry', b'added during copy')
        with patch.object(files, 'copy', add_entry):
            with self.assertRaises(backup.BackupError) as error:
                self.make()
        self.assertTrue(reached)
        self.assertEqual(error.exception.kind, 'changed')
        self.assertEqual(backup.list_backups(self.root / 'backups'), [])

    def test_registry_journal_added_after_capture_is_changed(self):
        self.mkdir(self.root / layout.MANAGED)
        self.write(self.root / layout.MANAGED / layout.REGISTRY, b'opaque legacy registry')
        copy = files.copy
        reached = []
        def add_journal(fd, parent, name):
            copy(fd, parent, name)
            if not reached:
                reached.append(name)
                self.write(self.root / layout.MANAGED / (layout.REGISTRY + '-journal'), b'new journal')
        with patch.object(files, 'copy', add_journal):
            with self.assertRaises(backup.BackupError) as error:
                self.make()
        self.assertTrue(reached)
        self.assertEqual(error.exception.kind, 'changed')
        self.assertEqual(backup.list_backups(self.root / 'backups'), [])

    def test_real_managed_run_readiness_and_new_chat_are_captured_and_verified(self):
        self.mkdir(self.root / layout.MANAGED)
        self.database(self.root / layout.MANAGED / layout.REGISTRY)
        self.write(self.root / layout.MANAGED / layout.REGISTRY_LOCK, b'')
        self.write(self.root / layout.MANAGED / layout.REGISTRY_EXPECTED, b'fictional registry witness')
        self.write(self.root / layout.MANAGED_EXPECTED, b'fictional managed witness')
        self.write(self.root / layout.MANAGED_LOCK, b'')
        self.write(self.root / layout.READINESS, b'fictional machine readiness')
        run = layout.MANAGED + '/a1234567-1234-4234-8234-123456789abc'
        self.mkdir(self.root / run)
        self.write(self.root / run / 'manifest.json', b'{"runId":"fictional"}\n')
        self.write(self.root / run / 'token', b'fictional token')
        self.write(self.root / run / 'run.lock', b'')
        self.database(self.root / run / 'ledger.sqlite3')
        self.write(self.root / run / 'ledger.sqlite3-journal', b'fictional opaque journal')
        self.mkdir(self.root / layout.NEW_CHAT)
        self.write(self.root / layout.NEW_CHAT / layout.NEW_CHAT_LOCK, b'')
        self.database(self.root / layout.NEW_CHAT / layout.NEW_CHAT_DATABASE)
        skipped = []
        if private.WIN:
            self.write(self.root / run / 'control.json', b'{"fictional":true}\n')
        else:
            listener = socket.socket(socket.AF_UNIX)
            self.addCleanup(listener.close)
            previous = os.getcwd()
            try:
                os.chdir(self.root / run)
                listener.bind('control.sock')
            finally:
                os.chdir(previous)
            skipped = [run + '/control.sock']
        source = {path.relative_to(self.root).as_posix(): path.read_bytes()
                  for path in self.root.rglob('*') if path.is_file()}
        path = self.make()
        value = backup.verify_backup(path)
        # Locks for H/A/L are not copied. Every other captured plain file is.
        expected = set(source) - {backup.storage.HOST_LOCK, layout.WRITER_LOCK_PATH, layout.MANAGED_LOCK}
        self.assertEqual(set(value['files']), expected)
        self.assertEqual(value['skipped'], skipped)
        for relative in expected:
            with self.subTest(relative=relative):
                raw = (path / relative).read_bytes()
                self.assertEqual(raw, source[relative])
                self.assertEqual(value['files'][relative]['sha256'], hashlib.sha256(raw).hexdigest())
        for relative in skipped:
            self.assertFalse((path / relative).exists())
        self.assertNotIn(run + '/ledger.sqlite3', value['formats'])
        self.assertNotIn(layout.MANAGED + '/' + layout.REGISTRY, value['formats'])
        self.assertIn(layout.NEW_CHAT + '/' + layout.NEW_CHAT_DATABASE, value['formats'])


if __name__ == '__main__':
    unittest.main()
