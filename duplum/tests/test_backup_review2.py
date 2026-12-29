"""Second-review guards on small fictional backup folders."""
import datetime
import json
from pathlib import Path
import runpy
import unittest
from unittest.mock import patch
from duplum import backup, backup_files as files, private_storage as private

fixture = runpy.run_path(str(Path(__file__).with_name('test_backup_cohort.py')))


class ReviewTwoTests(unittest.TestCase):
    setUp = fixture['CohortTests'].setUp
    mkdir = fixture['CohortTests'].mkdir
    write = fixture['CohortTests'].write
    database = fixture['CohortTests'].database

    def make(self, day):
        return Path(backup.make_backup(self.root, now=datetime.datetime(2026, 12, day, tzinfo=datetime.timezone.utc)))

    def completed(self, operation):
        try:
            return operation()
        except (OSError, ValueError) as error:
            self.fail('The checked operation refused: ' + type(error).__name__)

    def pending(self, target):
        with backup._locked_destination(str(target.parent)) as folder:
            item = backup.verify_backup(target)
            with patch.object(files, 'remove_tree', side_effect=OSError('fictional disk refusal')):
                with self.assertRaises(OSError):
                    backup._remove_checked(folder, item)
        hidden = target.with_name(target.name + '.removing')
        self.assertTrue(hidden.is_dir())
        return hidden, target.parent / (backup.REMOVING + item['generation'] + '.json')

    def test_absent_duplum_both_spellings_refuse_before_any_lock(self):
        for name in ('duplum', 'DUPLUM'):
            with self.subTest(name=name), patch.object(backup, '_command_lock', side_effect=AssertionError('lock reached')):
                with self.assertRaises(backup.BackupError) as caught:
                    backup.make_backup(self.root, to=self.root / name)
                self.assertEqual(caught.exception.kind, 'source_overlap')
                self.assertFalse((self.root / name).exists())

    def test_missing_reserved_ancestor_uses_parent_identity(self):
        empty = self.root / 'fictional-empty-state'
        self.mkdir(empty)
        for name in ('attachments', 'ATTACHMENTS', 'duplum', 'DUPLUM'):
            with self.subTest(name=name), self.assertRaises(backup.BackupError) as caught:
                backup._destination_preflight(str(empty), str(empty / name / 'new-backups'))
            self.assertEqual(caught.exception.kind, 'source_overlap')
            self.assertFalse((empty / name).exists())

    def test_existing_backup_and_child_destinations_refuse_before_any_write(self):
        target = self.make(1)
        before = {str(p.relative_to(target)): p.read_bytes() for p in target.rglob('*') if p.is_file()}
        for destination in (target, target / 'nested-backups'):
            with self.subTest(destination=destination), patch.object(backup, '_command_lock', side_effect=AssertionError('lock reached')):
                with self.assertRaises(backup.BackupError) as caught:
                    backup.make_backup(self.root, to=destination)
                self.assertEqual(caught.exception.kind, 'destination_backup' if destination == target else 'destination_inside_backup')
        self.assertEqual({str(p.relative_to(target)): p.read_bytes() for p in target.rglob('*') if p.is_file()}, before)
        self.assertFalse((target / backup.LOCK).exists())
        self.assertFalse((target / 'nested-backups').exists())

    def test_owned_partial_receipt_survives_changed_device_number(self):
        target = self.make(1)
        manifest = backup.read_manifest(target)
        partial = target.with_name(target.name + '.partial')
        target.rename(partial)
        with private.open_folder(str(partial), private=True) as held:
            identity = list(held.identity()[:2])
        identity[0] += 123
        record = dict(version=1, generation=manifest['generation'], name=target.name,
                      identity=identity, ordinal=manifest['ordinal'], files=sorted(manifest['files']),
                      directories=backup._directories(manifest['files']))
        with backup._locked_destination(str(target.parent)) as folder:
            files.write(folder, backup.OWNED + manifest['generation'] + '.json', json.dumps(record).encode())
            self.completed(lambda: backup._cleanup(folder, None))
        self.assertFalse(partial.exists())

    def test_removal_receipt_survives_changed_device_numbers(self):
        target = self.make(1)
        self.make(2)
        hidden, receipt = self.pending(target)
        record = json.loads(receipt.read_bytes())
        for value in record['snapshot'].values():
            identity = value[0] if isinstance(value[0], list) else value
            identity[0] += 123
        self.write(receipt, json.dumps(record).encode())
        with backup._locked_destination(str(target.parent)) as folder:
            self.completed(lambda: backup._finish_removal(folder, receipt.name))
        self.assertFalse(hidden.exists())
        self.assertFalse(receipt.exists())

    def test_resumed_removal_deletes_only_regular_system_clutter(self):
        target = self.make(1)
        self.make(2)
        hidden, receipt = self.pending(target)
        for path in (hidden / '.DS_Store', hidden / 'attachments' / '._fictional'):
            path.write_bytes(b'fictional system clutter')
            path.chmod(0o644)
        with backup._locked_destination(str(target.parent)) as folder:
            self.completed(lambda: backup._finish_removal(folder, receipt.name))
        self.assertFalse(hidden.exists())
        self.assertFalse(receipt.exists())

    def test_blocked_old_removal_warns_and_other_pruning_continues(self):
        target = self.make(1)
        self.make(2)
        hidden, receipt = self.pending(target)
        with patch.object(backup, '_prune'), patch.object(backup, '_cleanup_removals'):
            for day in (3, 4, 5, 6):
                self.make(day)
        remove = files.remove_tree

        def blocked(parent, name, **options):
            if name == hidden.name:
                raise OSError('fictional old removal refusal')
            return remove(parent, name, **options)

        events = []
        with patch.object(files, 'remove_tree', blocked):
            newest = Path(backup.make_backup(self.root, now=datetime.datetime(2026, 12, 7, tzinfo=datetime.timezone.utc),
                                             on_event=lambda kind, details: events.append((kind, details))))
        self.assertTrue(newest.is_dir())
        self.assertTrue(hidden.is_dir())
        self.assertTrue(receipt.is_file())
        self.assertEqual(len(backup.list_backups(newest.parent)), 3)
        self.assertTrue(any(kind == 'remove_interrupted' for kind, _ in events))
        self.assertEqual(sum(kind == 'removed_backup' for kind, _ in events), 3)

    def test_prune_failure_does_not_stop_other_candidates(self):
        with patch.object(backup, '_prune'):
            targets = [self.make(day) for day in (1, 2, 3, 4, 5, 6)]
        remove = backup._remove_checked
        visited = []

        def blocked(folder, item, **options):
            visited.append(item['name'])
            if item['name'] == targets[0].name:
                raise OSError('fictional first removal refusal')
            return remove(folder, item, **options)

        events = []
        with patch.object(backup, '_remove_checked', blocked), backup._locked_destination(str(targets[0].parent)) as folder:
            backup._prune(folder, lambda kind, details: events.append(kind))
        self.assertEqual(visited, [path.name for path in targets[:3]])
        self.assertEqual(events, ['remove_interrupted', 'removed_backup', 'removed_backup'])


    def test_verification_ignores_regular_system_clutter(self):
        target = self.make(1)
        for path in (target / '.DS_Store', target / 'attachments' / '._fictional'):
            path.write_bytes(b'fictional system clutter')
            path.chmod(0o644)
        self.assertEqual(self.completed(lambda: backup.verify_backup(target))['name'], target.name)

    def test_source_rejects_ordinary_non_object_name(self):
        path = self.root / 'attachments' / 'objects' / 'fictional-stray.txt'
        self.write(path, b'keep this fictional stray file')
        with self.assertRaises(backup.BackupError) as caught:
            self.make(1)
        self.assertEqual(caught.exception.kind, 'stray')
        self.assertEqual(caught.exception.details['paths'], ('attachments/objects/fictional-stray.txt',))
        self.assertEqual(path.read_bytes(), b'keep this fictional stray file')

    def test_removal_preserves_unknown_added_between_snapshots(self):
        target = self.make(1)
        self.make(2)
        hidden, receipt = self.pending(target)
        inventory = files.inventory
        foreign = hidden / 'fictional-owner-file'

        def inserted(folder, stack, **options):
            result = inventory(folder, stack, **options)
            if Path(folder.path) == hidden and options.get('ignore_noise'):
                self.write(foreign, b'keep this fictional owner file')
            return result

        with patch.object(files, 'inventory', inserted), backup._locked_destination(str(target.parent)) as folder:
            with self.assertRaises(backup.BackupError):
                backup._finish_removal(folder, receipt.name)
        self.assertEqual(foreign.read_bytes(), b'keep this fictional owner file')


if __name__ == '__main__':
    unittest.main()
