"""Side-by-side copies use fictional homes; working and version bytes stay intact."""
import os
from pathlib import Path
import sys
import unittest
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / 'src'))
import motet_self as writer
import motet_self_history as history
import motet_self_sync as sync
import private_storage as storage
import test_motet_self as fixtures


class SelfSyncTests(unittest.TestCase):
    setUp = fixtures.WriterTests.setUp
    write_release = fixtures.WriterTests.write_release
    plan = fixtures.WriterTests.plan
    install = fixtures.WriterTests.install
    confirm = fixtures.WriterTests.confirm
    edit = fixtures.WriterTests.edit
    tree = fixtures.WriterTests.tree
    activation = fixtures.WriterTests.activation
    manifest = fixtures.WriterTests.manifest

    def prepare(self):
        self.install()
        self.edit('RULES.md', 'Fictional working rules remain here.\r\n')
        (self.root / 'SOUL.md').unlink()

    def preview(self):
        return sync.preview(home=str(self.home), release_root=str(self.release))

    def export(self, plan):
        return sync.confirm(plan.id, home=str(self.home), release_root=str(self.release))

    def protected(self):
        return {name: raw for name, raw in self.tree().items() if '/.history/sync/' not in name.replace('\\', '/')}

    def output(self, plan):
        return self.root.joinpath(*plan.folder.split('/'))

    def test_preview_is_read_only_and_binds_active_base_differences_and_unused_folder(self):
        self.prepare()
        before = self.tree()
        with patch.object(writer, '_writer', side_effect=AssertionError('Preview took writer locks')), \
                patch.object(storage.NoLinkFolder, 'sync', side_effect=AssertionError('Preview flushed')), \
                patch.object(storage.NoLinkFolder, 'open_or_create', side_effect=AssertionError('Preview wrote')):
            plan = self.preview()
        self.assertEqual(self.tree(), before)
        self.assertEqual(plan.generation, self.activation()['generation'])
        self.assertEqual(plan.manifest_sha256, self.activation()['manifest_sha256'])
        self.assertEqual(plan.folder, '.history/sync/1')
        self.assertEqual({item['name'] for item in plan.files}, {'RULES.md', 'SOUL.md'})
        self.assertEqual(next(item['working'] for item in plan.files if item['name'] == 'SOUL.md'), 'absent')
        data = plan.to_dict(); identifier = data.pop('id')
        self.assertEqual(identifier, history.digest(history.canonical(data)))
        self.assertFalse(self.output(plan).exists())
        changed = plan.to_dict(); changed['files'].clear()
        self.assertEqual(len(plan.files), 2)

    def test_copies_active_bytes_only_and_never_recreates_missing_working_or_changes_history(self):
        self.prepare()
        skill = self.root / 'skills' / 'shift-report.md'
        skill.write_bytes(b'Fictional different working card.\n')
        before = self.protected()
        working = self.root / 'RULES.md'
        stamp = working.stat().st_mtime_ns
        plan = self.preview(); result = self.export(plan)
        self.assertTrue(result.durable)
        self.assertEqual(result.folder, plan.folder)
        self.assertEqual(result.files, [item['name'] for item in plan.files])
        for item in plan.files:
            self.assertEqual(self.output(plan).joinpath(*item['name'].split('/')).read_bytes(),
                             fixtures.FILES[item['name']].encode('utf-8'))
        self.assertFalse((self.root / 'SOUL.md').exists())
        self.assertEqual(working.stat().st_mtime_ns, stamp)
        self.assertEqual(self.protected(), before)

    def test_repeated_sync_uses_new_suffix_and_never_overwrites_earlier_file_or_folder(self):
        self.prepare()
        first = self.preview(); self.export(first)
        old_copy = self.output(first) / 'RULES.md'
        old_copy.write_bytes(b'Fictional owner edit of an earlier exported copy.\n')
        second = self.preview()
        self.assertEqual(second.folder, '.history/sync/1-2')
        self.export(second)
        self.assertEqual(old_copy.read_bytes(), b'Fictional owner edit of an earlier exported copy.\n')
        occupied = self.root / '.history' / 'sync' / '1-3'
        occupied.write_bytes(b'Fictional occupied output name.\n')
        third = self.preview()
        self.assertEqual(third.folder, '.history/sync/1-4')
        self.export(third)
        self.assertEqual(occupied.read_bytes(), b'Fictional occupied output name.\n')

    def test_changed_working_copy_or_active_checkpoint_requires_new_consent(self):
        self.prepare()
        plan = self.preview()
        self.edit('RULES.md', 'A later fictional owner edit.\n')
        with self.assertRaisesRegex(history.SelfError, 'preview'):
            self.export(plan)
        self.assertFalse(self.output(plan).exists())
        plan = self.preview()
        self.confirm(self.plan('repair', {'to': 1}))
        with self.assertRaisesRegex(history.SelfError, 'preview'):
            self.export(plan)
        self.assertFalse(self.output(plan).exists())

    def test_occupied_folder_after_preview_refuses_without_overwriting(self):
        self.prepare()
        plan = self.preview()
        output = self.output(plan)
        output.parent.mkdir(mode=0o700)
        output.mkdir(mode=0o700)
        marker = output / 'owner-copy'; marker.write_bytes(b'Fictional existing copy.\n')
        before = self.tree()
        with self.assertRaisesRegex(history.SelfError, 'preview'):
            self.export(plan)
        self.assertEqual(marker.read_bytes(), b'Fictional existing copy.\n')
        self.assertEqual(self.tree(), before)

    def test_occupied_output_and_generic_storage_refusal_both_require_a_new_preview(self):
        self.prepare()
        plan = self.preview()
        output = self.output(plan)
        output.parent.mkdir(mode=0o700)
        output.mkdir(mode=0o700)
        marker = output / 'owner-copy'; marker.write_bytes(b'Fictional existing copy.\n')
        before = self.tree()
        with patch.object(writer, '_reconcile_held', side_effect=OSError('Fictional storage refusal')) as failure:
            with self.assertRaisesRegex(history.SelfError, 'Please preview sync again'):
                self.export(plan)
        failure.assert_called_once()
        self.assertEqual(marker.read_bytes(), b'Fictional existing copy.\n')
        self.assertEqual(self.tree(), before)

    def test_interrupted_copy_keeps_prior_flushed_file_and_retry_cleans_only_temporary(self):
        self.prepare()
        plan = self.preview()
        original_create, original_sync = storage.create_temp, storage.sync_file
        target, created, flushed = [], [], []
        def create(parent, prefix):
            descriptor, name = original_create(parent, prefix)
            if prefix == '.motet-sync-':
                created.append(name)
                if len(created) == 2:
                    self.assertTrue(flushed, 'The first copy must be flushed before creating the next')
                    target.append(os.fstat(descriptor).st_ino)
            return descriptor, name
        def flush(descriptor):
            if target and os.fstat(descriptor).st_ino == target[0]:
                raise OSError('Fictional interrupted copy flush')
            result = original_sync(descriptor)
            flushed.append(True)
            return result
        before = self.protected()
        with patch.object(storage, 'create_temp', create), patch.object(storage, 'sync_file', flush):
            with self.assertRaises(history.SelfError): self.export(plan)
        output = self.output(plan)
        self.assertEqual((output / 'RULES.md').read_bytes(), fixtures.FILES['RULES.md'].encode())
        temporary = list(output.glob('.motet-sync-*'))
        self.assertEqual(len(temporary), 1)
        report = writer.reconcile(home=str(self.home), release_root=str(self.release))
        self.assertTrue(report['valid_active'])
        self.assertFalse(temporary[0].exists(), 'Reconciliation must clean recognised export temps')
        self.assertTrue(output.is_dir(), 'A partial export folder is retained')
        self.assertEqual((output / 'RULES.md').read_bytes(), fixtures.FILES['RULES.md'].encode())
        self.assertEqual(self.protected(), before)
        retry = self.preview()
        self.assertEqual(retry.folder, '.history/sync/1-2')
        self.export(retry)
        self.assertFalse(temporary[0].exists())
        self.assertEqual((output / 'RULES.md').read_bytes(), fixtures.FILES['RULES.md'].encode())
        self.assertEqual(self.protected(), before)

    def test_output_directory_flush_failure_never_reports_success_or_changes_working(self):
        self.prepare()
        plan = self.preview(); before = self.protected()
        original, fired = storage.NoLinkFolder.sync, []
        def flush(folder):
            if (Path(folder.path) == self.output(plan) and (self.output(plan) / 'RULES.md').exists()
                    and not fired):
                fired.append(True)
                raise OSError('Fictional output folder flush failure')
            return original(folder)
        with patch.object(storage.NoLinkFolder, 'sync', flush):
            with self.assertRaises(history.SelfError): self.export(plan)
        self.assertTrue(fired)
        self.assertEqual(self.protected(), before)
        self.assertEqual(self.preview().folder, '.history/sync/1-2')

    @unittest.skipIf(os.name == 'nt', 'Windows directory holds may deny this rename')
    def test_moved_sync_parent_cannot_redirect_a_copy_into_its_replacement(self):
        self.prepare()
        plan = self.preview(); before = self.protected()
        sync_root = self.root / '.history' / 'sync'
        displaced = self.root / '.history' / 'displaced-sync'
        original, moved = storage.publish_no_replace, []
        def publish(parent, temporary, target, name):
            if temporary.startswith('.motet-sync-') and not moved:
                sync_root.rename(displaced)
                sync_root.mkdir(mode=0o700)
                moved.append(True)
            return original(parent, temporary, target, name)
        with patch.object(storage, 'publish_no_replace', publish):
            with self.assertRaises(history.SelfError): self.export(plan)
        self.assertTrue(moved)
        self.assertEqual(list(sync_root.iterdir()), [])
        # Displaced copies are not working files or per-file versions either.
        after = {key: raw for key, raw in self.protected().items() if '/displaced-sync/' not in key.replace('\\', '/')}
        self.assertEqual(after, before)

    def test_ordinary_orphan_manifest_and_no_active_generation_are_refused(self):
        with self.assertRaises(history.SelfError): self.preview()
        self.prepare()
        plan = self.plan('repair', {'to': 1})
        original = storage.replace_child
        def interrupt(parent, temporary, target, name):
            if name == writer.CHECKPOINT: raise OSError('Fictional interrupted activation')
            return original(parent, temporary, target, name)
        with patch.object(storage, 'replace_child', interrupt):
            with self.assertRaises(history.SelfError): self.confirm(plan)
        with self.assertRaisesRegex(history.SelfError, 'unactivated'): self.preview()


if __name__ == '__main__':
    unittest.main()
