"""Restore mechanics on fictional records; no provider process is reachable."""
from contextlib import ExitStack, closing
import hashlib
import json
import os
from pathlib import Path
import runpy
import shutil
import sqlite3
from types import SimpleNamespace
import unittest
from unittest.mock import patch
from duplum import backup, private_storage as private, restore_engine as engine
from duplum import restore_journal as journal, restore_state as state, storage
from duplum.restore_locks import hold_restore_locks

Fixture = runpy.run_path(str(Path(__file__).with_name('test_backup_cohort.py')))


class MechanicsTests(unittest.TestCase):
    mkdir = Fixture['CohortTests'].mkdir
    write = Fixture['CohortTests'].write
    database = Fixture['CohortTests'].database
    split = Fixture['CohortTests'].split

    def setUp(self):
        Fixture['CohortTests'].setUp(self)
        self.write(self.root / 'attachments/objects/aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa', b'backed-up object')
        self.image = Path(backup.make_backup(self.root))
        self.write(self.root / 'attachments/objects/aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa', b'newer local object')
        self.write(self.root / 'attachments/objects/bbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbb', b'current-only object')
        for name in (backup.HOST, backup.LEDGER):
            with closing(sqlite3.connect(self.root / name)) as db, db:
                db.execute('UPDATE fictional SET value=?', ('newer fictional message',))
        self.mechanic = engine.Engine(self.root, fixture=True)
        self.original = self.snapshot()

    def snapshot(self, base=None):
        base = self.root if base is None else Path(base)
        result = {}
        for path in base.rglob('*'):
            relative = path.relative_to(base).as_posix()
            if engine._allowed(relative) or relative.startswith(engine.OBJECTS + '/'):
                result[relative + ('/' if path.is_dir() else '')] = None if path.is_dir() else path.read_bytes()
        return result

    def test_fixture_activation_and_confirmation_are_closed(self):
        with self.assertRaises(state.RestoreError) as caught:
            engine.Engine(self.root)
        self.assertEqual(caught.exception.code, 'activation')
        with self.assertRaises(state.RestoreError) as caught:
            self.mechanic.confirm()
        self.assertEqual(caught.exception.code, 'fence_required')
        self.assertIsNone(state.read_pending(self.root))
        self.assertEqual(self.snapshot(), self.original)

    def test_restore_resume_and_undo_return_original_bytes(self):
        locks = {name: private.path_identity(str(self.root / name)) for name in (storage.HOST_LOCK, 'attachments/writer.lock')}
        report = self.mechanic.restore(self.image)
        self.assertEqual(report['stage'], 'placed')
        self.assertEqual(state.read_pending(self.root).stage, 'placed')
        for relative in backup.read_manifest(self.image)['files']:
            self.assertEqual((self.root / relative).read_bytes(), (self.image / relative).read_bytes())
        self.assertEqual(self.snapshot(report['set_aside']), self.original)
        self.assertEqual(self.mechanic.restore(self.image)['stage'], 'placed')
        self.assertEqual(self.mechanic.undo()['stage'], 'undone')
        self.assertEqual(self.snapshot(), self.original)
        self.assertIsNone(state.read_pending(self.root))
        self.assertEqual({name: private.path_identity(str(self.root / name)) for name in locks}, locks)

    def test_staged_copy_folder_is_flushed_before_its_prepare_receipt(self):
        copied, pending, prepared = [], set(), []
        copy, sync, append = engine.files.copy, private.NoLinkFolder.sync, journal.append_receipt

        def copying(fd, folder, name):
            result = copy(fd, folder, name)
            copied.append((folder.identity()[:2], name))
            pending.add(folder.identity()[:2])
            return result

        def synced(folder):
            result = sync(folder)
            pending.discard(folder.identity()[:2])
            return result

        def before_prepare(held, session, operation, relative, metadata):
            if operation == 'place.prepare':
                self.assertFalse(pending, 'A staged copy has no completed parent-folder flush.')
                prepared.append(relative)
            return append(held, session, operation, relative, metadata)

        with patch.object(engine.files, 'copy', copying), patch.object(private.NoLinkFolder, 'sync', synced), \
                patch.object(journal, 'append_receipt', before_prepare):
            self.mechanic.restore(self.image)
        self.assertEqual(len(copied), 3)
        self.assertEqual(set(prepared), {backup.HOST, backup.LEDGER, engine.OBJECTS})

    def test_undo_rechecks_a_copy_changed_after_its_initial_roster(self):
        report = self.mechanic.restore(self.image)
        target = self.root / backup.LEDGER
        edited = b'fictional owner edit after the initial undo check'
        original = (Path(report['set_aside']) / backup.LEDGER).read_bytes()
        append = journal.append_receipt

        def after_undo_begin(held, session, operation, relative, metadata):
            result = append(held, session, operation, relative, metadata)
            if operation == 'undo.begin':
                target.write_bytes(edited)
            return result

        with patch.object(journal, 'append_receipt', after_undo_begin), self.assertRaises(state.RestoreError) as caught:
            self.mechanic.undo()
        self.assertEqual(caught.exception.code, 'changed')
        self.assertEqual(target.read_bytes(), edited)
        self.assertEqual((Path(report['set_aside']) / backup.LEDGER).read_bytes(), original)
        with hold_restore_locks(self.root) as held:
            session = journal.load(held)
            entries = {(entry['operation'], entry['relative']) for entry in journal.receipts(held, session)}
        self.assertNotIn(('park.prepare', backup.LEDGER), entries)

    def test_move_checks_the_target_again_before_recording_done(self):
        manifest = backup.read_manifest(self.image)
        with hold_restore_locks(self.root) as held:
            expected = engine._measure(held.root, backup.HOST)
            session = journal.begin(held, dict(restore_id='e' * 32, created='2026-12-30T12:00:00Z',
                backup_name=self.image.name, backup_generation=manifest['generation'],
                backup_manifest_sha256=hashlib.sha256((self.image / 'manifest.json').read_bytes()).hexdigest(),
                original={backup.HOST: expected}, planned={}))
            target = session.progress + '/old/' + backup.HOST
            metadata = engine._record(backup.HOST, target, expected)
            rename, edited = private.publish_no_replace, []

            def changed_after_rename(source, old, destination, new):
                result = rename(source, old, destination, new)
                if Path(source.path) == self.root and old == backup.HOST:
                    (Path(destination.path) / new).write_bytes(b'fictional edit after rename')
                    edited.append(True)
                return result

            with patch.object(private, 'publish_no_replace', changed_after_rename), self.assertRaises(state.RestoreError) as caught:
                engine._move(held, session, 'aside', backup.HOST, metadata)
            self.assertEqual(caught.exception.code, 'changed')
            self.assertEqual(edited, [True])
            self.assertEqual((self.root / target).read_bytes(), b'fictional edit after rename')
            entries = {(entry['operation'], entry['relative']) for entry in journal.receipts(held, session)}
            self.assertNotIn(('aside.done', backup.HOST), entries)


    def test_missing_originals_are_restored_then_undo_restores_absence(self):
        (self.root / backup.HOST).unlink()
        (self.root / backup.LEDGER).unlink()
        shutil.rmtree(self.root / engine.OBJECTS)
        before = self.snapshot()
        self.mechanic.restore(self.image)
        self.mechanic.undo()
        self.assertEqual(self.snapshot(), before)
        self.assertIsNone(state.read_pending(self.root))

    def test_companions_are_set_aside_and_undone_without_recovery(self):
        for relative in (backup.HOST + '-journal', backup.LEDGER + '-wal', backup.LEDGER + '-shm'):
            self.write(self.root / relative, b'fictional unapplied companion bytes')
        before = self.snapshot()
        self.mechanic.restore(self.image)
        for relative in before:
            if relative.endswith(('-journal', '-wal', '-shm')):
                self.assertFalse((self.root / relative).exists())
        self.mechanic.undo()
        self.assertEqual(self.snapshot(), before)

    def test_unsplit_backup_preserves_current_split_records_for_undo(self):
        self.split()
        before = self.snapshot()
        lock = private.path_identity(str(self.root / 'duplum/duplum.lock'))
        self.mechanic.restore(self.image)
        self.assertEqual(sorted(path.name for path in (self.root / 'duplum').iterdir()), ['duplum.lock'])
        self.assertEqual(private.path_identity(str(self.root / 'duplum/duplum.lock')), lock)
        self.mechanic.undo()
        self.assertEqual(self.snapshot(), before)

    def test_malformed_split_schema_is_refused_and_can_be_undone(self):
        self.split()
        image = backup.make_backup(self.root)
        before = self.snapshot()
        with self.assertRaises(state.RestoreError) as caught:
            self.mechanic.restore(image)
        self.assertEqual(caught.exception.code, 'changed')
        self.assertIsNotNone(state.read_pending(self.root))
        self.assertEqual(self.mechanic.undo()['stage'], 'undone')
        self.assertIsNone(state.read_pending(self.root))
        self.assertEqual(self.snapshot(), before)

    def test_space_refusal_happens_before_intent_or_workspace(self):
        with patch.object(engine.shutil, 'disk_usage', return_value=SimpleNamespace(free=0)):
            with self.assertRaises(state.RestoreError) as caught:
                self.mechanic.restore(self.image)
        self.assertEqual(caught.exception.code, 'space')
        self.assertFalse((self.root / 'restore-set-aside').exists())
        self.assertEqual(self.snapshot(), self.original)

    def test_backup_changes_between_verify_and_measure_cannot_become_authority(self):
        native = backup.verify_backup
        for action in ('edit', 'missing', 'manifest'):
            with self.subTest(action=action):
                name = backup.HOST if action == 'missing' else 'attachments/objects/aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa' if action == 'edit' else 'manifest.json'
                path = self.image / name
                raw = path.read_bytes()
                def changed(*args, **kwargs):
                    result = native(*args, **kwargs)
                    if action == 'missing':
                        path.unlink()
                    elif action == 'edit':
                        path.write_bytes(bytes([raw[0] ^ 1]) + raw[1:])
                    else:
                        value = json.loads(raw)
                        value['ordinal'] += 1
                        path.write_bytes(backup.encode(value))
                    return result
                try:
                    with patch.object(backup, 'verify_backup', changed), self.assertRaises(state.RestoreError) as caught:
                        self.mechanic.restore(self.image)
                    self.assertEqual(caught.exception.code, 'changed')
                    self.assertIsNone(state.read_pending(self.root))
                    self.assertEqual(self.snapshot(), self.original)
                finally:
                    self.write(path, raw)

    def test_edited_live_or_original_data_is_refused_without_parking_either(self):
        report = self.mechanic.restore(self.image)
        for path in (self.root / backup.HOST, Path(report['set_aside']) / backup.HOST):
            with self.subTest(path=path):
                raw = path.read_bytes()
                edited = bytes([raw[0] ^ 1]) + raw[1:]
                path.write_bytes(edited)
                current = self.snapshot()
                try:
                    with self.assertRaises(state.RestoreError) as caught:
                        self.mechanic.undo()
                    self.assertEqual(caught.exception.code, 'changed')
                    self.assertEqual(path.read_bytes(), edited)
                    self.assertEqual(self.snapshot(), current)
                    self.assertIsNotNone(state.read_pending(self.root))
                finally:
                    path.write_bytes(raw)
        self.mechanic.undo()
        self.assertEqual(self.snapshot(), self.original)

    def test_unrecognized_new_companion_is_not_moved_or_deleted(self):
        self.mechanic.restore(self.image)
        path = self.root / (backup.HOST + '-owner-extra')
        self.write(path, b'owner bytes added after placement')
        before = self.snapshot()
        with self.assertRaises(state.RestoreError):
            self.mechanic.undo()
        self.assertEqual(self.snapshot(), before)
        self.assertEqual(path.read_bytes(), b'owner bytes added after placement')
        self.assertIsNotNone(state.read_pending(self.root))

    def test_failed_placed_validation_cannot_publish_placed_stage(self):
        from duplum import restore_locks
        checks = []
        def refuse(held):
            held.verify()
            fd = private.open_private_rw(str(self.root / storage.HOST_LOCK))
            try:
                self.assertFalse(private.try_lock(fd))
            finally:
                private.close_lock(fd)
            checks.append(True)
            raise state.RestoreError('changed')
        with patch.object(restore_locks, 'validate_placed', refuse), self.assertRaises(state.RestoreError):
            self.mechanic.restore(self.image)
        self.assertEqual(checks, [True])
        self.assertNotEqual(state.read_pending(self.root).stage, 'placed')
        self.assertEqual(self.mechanic.restore(self.image)['stage'], 'placed')
        self.mechanic.undo()
        self.assertEqual(self.snapshot(), self.original)

    def test_corrupt_staging_copy_never_moves_originals(self):
        native = engine.files.copy
        def corrupt(fd, folder, name):
            native(fd, folder, name)
            if name == 'a' * 32:
                path = Path(folder.path) / name
                raw = path.read_bytes()
                path.write_bytes(bytes([raw[0] ^ 1]) + raw[1:])
        with patch.object(engine.files, 'copy', corrupt), self.assertRaises(state.RestoreError) as caught:
            self.mechanic.restore(self.image)
        self.assertEqual(caught.exception.code, 'changed')
        self.assertEqual(self.snapshot(), self.original)
        self.mechanic.undo()
        self.assertEqual(self.snapshot(), self.original)
        self.assertIsNone(state.read_pending(self.root))

    def test_unrelated_files_are_untouched_and_original_sql_is_never_opened(self):
        unrelated = self.root / 'owner-settings.json'
        self.write(unrelated, b'fictional settings outside the record set')
        native, seen = storage._connect, []
        source_paths = {str(self.root / name) for name in engine.DATABASES}
        def connect(path, **options):
            if str(path) in source_paths:
                relative = Path(path).relative_to(self.root)
                self.assertEqual(Path(path).read_bytes(), (self.image / relative).read_bytes())
            self.assertTrue(options.get('readonly'))
            self.assertTrue(options.get('immutable'))
            seen.append(str(path))
            return native(path, **options)
        with patch.object(storage, '_connect', connect):
            self.mechanic.restore(self.image)
            self.mechanic.undo()
        self.assertTrue(seen)
        self.assertEqual(unrelated.read_bytes(), b'fictional settings outside the record set')

    def test_original_newer_format_is_refused_before_intent(self):
        marker = storage.encode_host_marker(173117, storage.CURRENT_READER + 1, 'split')
        path = self.root / backup.HOST
        raw = bytearray(path.read_bytes())
        raw[68:72] = marker['application_id'].to_bytes(4, 'big')
        raw[60:64] = marker['user_version'].to_bytes(4, 'big')
        self.write(path, bytes(raw))
        before = self.snapshot()
        with self.assertRaises(state.RestoreError) as caught:
            self.mechanic.restore(self.image)
        self.assertEqual(caught.exception.code, 'reader')
        self.assertIsNone(state.read_pending(self.root))
        self.assertEqual(self.snapshot(), before)

    def test_newer_backup_format_keeps_reader_refusal_and_damage_stays_damage(self):
        self.split()
        image = Path(backup.make_backup(self.root))
        manifest = backup.read_manifest(image)
        with closing(sqlite3.connect(image / backup.PARTNER)) as db, db:
            db.execute('UPDATE duplum_meta SET min_reader=2')
        for name in (backup.HOST, backup.PARTNER):
            raw = (image / name).read_bytes()
            manifest['files'][name] = dict(manifest['files'][name], size=len(raw), sha256=hashlib.sha256(raw).hexdigest())
        self.write(image / 'manifest.json', backup.encode(manifest))
        before = self.snapshot()
        with self.assertRaises(state.RestoreError) as caught:
            self.mechanic.restore(image)
        self.assertEqual(caught.exception.code, 'reader')
        self.assertIsNone(state.read_pending(self.root))
        self.assertEqual(self.snapshot(), before)
        body = image / 'attachments/objects/aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa'
        body.write_bytes(b'wrong size and digest')
        with self.assertRaises(state.RestoreError) as caught:
            self.mechanic.restore(image)
        self.assertEqual(caught.exception.code, 'backup')
        self.assertEqual(self.snapshot(), before)

    def test_inventory_accepts_exact_limit_and_refuses_one_more_before_intent(self):
        objects = self.root / engine.OBJECTS
        for path in objects.iterdir():
            path.unlink()
        for number in range(state.MAX_INVENTORY - 1):
            self.write(objects / ('%032x' % number), b'x')
        with private.open_folder(str(self.root), private=True, listing=True) as folder:
            measured = engine._roster(folder)[engine.OBJECTS]
        self.assertEqual(measured['size'], state.MAX_INVENTORY - 1)
        self.write(objects / ('c' * 32), b'y')
        before = self.snapshot()
        with self.assertRaises(state.RestoreError) as caught:
            self.mechanic.restore(self.image)
        self.assertEqual(caught.exception.code, 'limit')
        self.assertIsNone(state.read_pending(self.root))
        self.assertEqual(self.snapshot(), before)

    @unittest.skipIf(os.name == 'nt', 'POSIX access-mode and link forms')
    def test_unsafe_originals_are_refused_and_owner_bytes_are_preserved(self):
        path = self.root / engine.OBJECTS / ('a' * 32)
        raw = path.read_bytes()
        for kind in ('public', 'link', 'hardlink'):
            with self.subTest(kind=kind):
                other = self.root / ('owner-' + kind)
                if kind == 'public':
                    path.chmod(0o644)
                else:
                    other.write_bytes(raw)
                    other.chmod(0o600)
                    path.unlink()
                    if kind == 'link':
                        path.symlink_to(other)
                    else:
                        os.link(other, path)
                try:
                    with self.assertRaises(state.RestoreError):
                        self.mechanic.restore(self.image)
                    self.assertEqual(path.read_bytes(), raw)
                    self.assertIsNone(state.read_pending(self.root))
                    if kind != 'public':
                        self.assertEqual(other.read_bytes(), raw)
                finally:
                    path.unlink()
                    self.write(path, raw)

    @unittest.skipIf(os.name == 'nt', 'POSIX creation mask')
    def test_writer_mask_is_private_and_restored_on_copy_failure(self):
        masks = []
        def fail_copy(*args, **kwargs):
            current = os.umask(0o077)
            os.umask(current)
            masks.append(current)
            raise OSError('fictional copy failure')
        previous = os.umask(0o022)
        try:
            with patch.object(engine.files, 'copy', fail_copy), self.assertRaises(state.RestoreError):
                self.mechanic.restore(self.image)
            current = os.umask(0o022)
            self.assertEqual(current, 0o022)
            self.assertEqual(masks, [0o077])
            self.assertEqual(self.snapshot(), self.original)
            self.mechanic.undo()
            self.assertIsNone(state.read_pending(self.root))
        finally:
            os.umask(previous)


class FixtureConnectionTests(unittest.TestCase):
    def test_fixture_edit_connections_close_before_restore_and_cleanup(self):
        connect, opened = sqlite3.connect, []
        def tracked(*args, **options):
            database = connect(*args, **options)
            opened.append(database)
            return database
        case = MechanicsTests('test_newer_backup_format_keeps_reader_refusal_and_damage_stays_damage')
        try:
            with patch.object(sqlite3, 'connect', tracked):
                case.setUp()
                case.test_newer_backup_format_keeps_reader_refusal_and_damage_stays_damage()
            self.assertTrue(opened)
            for database in opened:
                with self.assertRaises(sqlite3.ProgrammingError):
                    database.execute('SELECT 1')
        finally:
            # Even a damaging edit must leave no retained SQLite handle behind.
            for database in opened:
                database.close()
            case.doCleanups()


if __name__ == '__main__':
    unittest.main()
