"""Sync and inspection CLI behavior in fictional private homes only."""
from contextlib import nullcontext
import json
import os
from pathlib import Path
import sys
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'src'))
import motet_self as writer
import motet_self_history as history
import officer_self
import private_storage as storage
import test_motet_self as fixtures
import test_motet_self_cli as cli_fixtures


class Step1cCliTests(unittest.TestCase):
    setUp = fixtures.WriterTests.setUp
    write_release = fixtures.WriterTests.write_release
    plan = fixtures.WriterTests.plan
    confirm = fixtures.WriterTests.confirm
    install = fixtures.WriterTests.install
    edit = fixtures.WriterTests.edit
    tree = fixtures.WriterTests.tree
    manifest = fixtures.WriterTests.manifest
    activation = fixtures.WriterTests.activation
    invoke = cli_fixtures.SelfCliTests.invoke

    def sync_plan(self):
        return writer.sync_preview(home=str(self.home), release_root=str(self.release))

    def prepare_differences(self):
        self.install()
        self.edit('RULES.md', 'A fictional owner edit must remain here.\r\n')
        (self.root / 'SOUL.md').unlink()

    def protected(self):
        return {name: raw for name, raw in self.tree().items()
                if '/.history/sync/' not in name.replace('\\', '/')}

    def change(self, runtime=None, *, sentence='I am curious.', op='fictional-operation'):
        if runtime is None:
            snapshot = officer_self.load(home=str(self.home), release_root=str(self.release))
            self.assertEqual(snapshot.state, 'active', snapshot.reason)
            runtime = officer_self.Runtime(snapshot)
        old = runtime.snapshot.texts['SOUL.md']
        text = old + "\n## Motet's own notes\n- " + sentence + '\n'
        record = writer.self_change('change', {'SOUL.md': text}, base=runtime.snapshot, runtime=runtime,
                    request_id='fictional-question', op_id=op,
                    home=str(self.home), release_root=str(self.release))
        return runtime, record

    def test_sync_preview_is_read_only_and_prints_id_unused_folder_and_each_difference(self):
        self.prepare_differences()
        plan = self.sync_plan()
        before = self.tree()
        with patch.object(writer, '_writer', side_effect=AssertionError('Preview must not take writer locks')):
            code, output, error = self.invoke(['sync'])
        self.assertEqual((code, error), (0, ''))
        text = output.getvalue()
        self.assertIn('Preview: sync', text)
        self.assertIn('Plan ID: ' + plan.id, text)
        self.assertIn('Unused copy folder: ' + str(self.root / plan.folder), text)
        for item in plan.files:
            self.assertIn(item['name'], text)
            self.assertIn(item['sha256'], text)
            self.assertIn(item['working'], text)
        self.assertIn('--confirm ' + plan.id, text)
        self.assertIn('working files will be left untouched', text)
        self.assertNotIn('Restart', text)
        self.assertEqual(self.tree(), before)

    def test_sync_confirmation_exports_exact_active_bytes_and_explains_manual_copy_then_scan(self):
        self.prepare_differences()
        plan = self.sync_plan()
        before = self.protected()
        checkpoint = self.activation()
        code, output, error = self.invoke(['sync', '--confirm', plan.id])
        self.assertEqual((code, error), (0, ''))
        text = output.getvalue()
        self.assertIn('Copy folder: ' + plan.folder, text)
        self.assertIn('Files written:', text)
        self.assertIn('working files were left untouched', text)
        self.assertIn('copy over only what you choose. Then run scan', text)
        self.assertNotIn('Restart', text)
        for item in plan.files:
            self.assertIn(item['name'], text)
            self.assertEqual((self.root / plan.folder / item['name']).read_bytes(), fixtures.FILES[item['name']].encode())
        self.assertEqual(self.activation(), checkpoint)
        self.assertEqual(self.protected(), before)
        self.assertFalse((self.root / 'SOUL.md').exists())

    def test_new_preview_uses_new_folder_and_stale_consent_never_overwrites_copies(self):
        self.prepare_differences()
        first = self.sync_plan()
        self.assertEqual(self.invoke(['sync', '--confirm', first.id])[0], 0)
        old = self.root / first.folder / 'RULES.md'
        old.write_bytes(b'Fictional owner edit of an exported copy.\n')
        second = self.sync_plan()
        self.assertEqual(second.folder, '.history/sync/1-2')
        occupied = self.root / second.folder
        storage.make_private_folder(str(occupied))
        marker = occupied / 'fictional-owner-copy'
        descriptor = storage.create_private_file(str(marker))
        import os
        with os.fdopen(descriptor, 'wb') as stream:
            stream.write(b'Fictional occupied output.\n')
        before = self.tree()
        code, _, error = self.invoke(['sync', '--confirm', second.id])
        self.assertEqual(code, 1)
        self.assertIn('preview', error.lower())
        self.assertEqual(self.tree(), before)
        self.assertEqual(old.read_bytes(), b'Fictional owner edit of an exported copy.\n')

    def test_sync_parser_rejects_bad_confirmation_before_any_library_write(self):
        cli = cli_fixtures.load_cli()
        with patch.object(writer, 'sync_confirm', side_effect=AssertionError('No invalid write')):
            for args in (['sync', '--confirm', 'not-a-plan'], ['sync', 'SOUL.md'], ['sync', '--from', 'motet']):
                with self.subTest(args=args):
                    code, _, error = self.invoke(args, cli=cli)
                    self.assertEqual(code, 2)
                    self.assertIn('usage:', error)
        self.assertFalse(self.live.exists())

    def test_history_keeps_owner_versions_and_adds_committed_motet_changes_without_writes(self):
        self.install()
        self.change()
        before = self.tree()
        code, output, error = self.invoke(['history', 'SOUL.md'])
        self.assertEqual((code, error), (0, ''))
        text = output.getvalue()
        self.assertIn('SOUL.md', text)
        self.assertIn('v1', text)
        self.assertIn('Motet changes:', text)
        self.assertIn('Generation 2 (Motet): change  committed', text)
        self.assertEqual(self.tree(), before)

    def test_check_lists_missing_and_different_working_files_sync_folders_and_unfinished_save(self):
        self.install()
        runtime, _ = self.change()
        (self.root / 'RULES.md').unlink()
        plan = self.sync_plan()
        self.assertEqual(self.invoke(['sync', '--confirm', plan.id])[0], 0)
        publish = writer._publish
        def stop_after_manifest(parent, name, *args, **kwargs):
            result = publish(parent, name, *args, **kwargs)
            if name == 'm3.json':
                raise history.SelfError('Fictional interrupted save.')
            return result
        text = runtime.snapshot.texts['IDENTITY.md'] + "\n## Motet's own notes\n- I am calm.\n"
        with patch.object(writer, '_publish', side_effect=stop_after_manifest), self.assertRaises(history.SelfError):
            writer.self_change('change', {'IDENTITY.md': text}, base=runtime.snapshot, runtime=runtime,
                    request_id='fictional-held-question', op_id='fictional-held-operation',
                    home=str(self.home), release_root=str(self.release))
        before = self.tree()
        code, output, error = self.invoke(['check'])
        self.assertEqual((code, error), (0, ''))
        printed = output.getvalue()
        self.assertIn('SOUL.md  different', printed)
        self.assertIn('RULES.md  missing', printed)
        self.assertIn('.history/sync/2', printed)
        self.assertIn('Unfinished saves:', printed)
        self.assertIn('Generation 3:', printed)
        self.assertIn('Runtime state:', printed)
        self.assertEqual(self.tree(), before)

    def test_activate_labels_verified_server_generation_without_changing_version_arguments(self):
        self.install()
        self.change()
        plan = self.plan('activate', {'changes': {'RULES.md': 1}})
        before = self.tree()
        code, output, error = self.invoke(['activate', 'RULES.md=1'])
        self.assertEqual((code, error), (0, ''))
        self.assertIn('generation 2 (Motet)', output.getvalue())
        self.assertEqual(output.getvalue().count('generation 2 (Motet)'), 1)
        identity_line = next(line for line in output.getvalue().splitlines() if line.strip().startswith('IDENTITY.md  '))
        self.assertIn('manifest 2', identity_line)
        self.assertNotIn('(Motet)', identity_line)
        self.assertIn('Highest number: 2', output.getvalue())
        self.assertIn('version 1', output.getvalue())
        self.assertIn(plan.id, output.getvalue())
        self.assertEqual(self.tree(), before)
        code, _, error = self.invoke(['activate', 'RULES.md=1', '--confirm', plan.id])
        self.assertEqual((code, error), (0, ''))
        self.assertEqual(self.activation()['generation'], 3)

    def test_refresh_explicitly_refuses_active_motet_text_without_changing_it(self):
        self.install()
        self.change()
        before = self.tree()
        code, output, error = self.invoke(['install', '--from', str(self.source)])
        self.assertEqual(code, 1)
        self.assertNotIn('Active Motet changes block refresh', output.getvalue())
        self.assertEqual(error, 'SOUL.md holds a change Motet made; Undo it or activate a version before refreshing.\n')
        self.assertEqual(self.tree(), before)

    def test_empty_sync_never_offers_confirmation_or_routes_a_writer_and_stale_id_still_refuses(self):
        self.install()
        plan = self.sync_plan()
        self.assertEqual(plan.files, [])
        before = self.tree()
        with patch.object(writer, 'sync_confirm', side_effect=AssertionError('Empty sync must not confirm')), \
                patch.object(writer, '_writer', side_effect=AssertionError('Empty sync must not take writer locks')):
            for args in (['sync'], ['sync', '--confirm', plan.id]):
                with self.subTest(args=args):
                    code, output, error = self.invoke(args)
                    self.assertEqual((code, error), (0, ''))
                    self.assertIn('Nothing to copy.', output.getvalue())
                    self.assertNotIn('--confirm', output.getvalue())
                    self.assertNotIn('Plan ID:', output.getvalue())
            code, output, error = self.invoke(['sync', '--confirm', 'f' * 64])
        self.assertEqual(code, 1)
        self.assertIn('preview sync again', error)
        self.assertEqual(self.tree(), before)
        self.assertFalse((self.root / '.history/sync').exists())

    def test_one_b_only_home_keeps_highest_manifest_and_has_no_empty_motet_history_section(self):
        code, output, error = self.invoke(['install', '--from', str(self.source)])
        self.assertEqual((code, error), (0, ''))
        self.assertIn('Highest manifest: 0', output.getvalue())
        self.assertNotIn('Highest number:', output.getvalue())
        self.assertNotIn('Active Motet changes block refresh', output.getvalue())
        self.install()
        code, output, error = self.invoke(['history'])
        self.assertEqual((code, error), (0, ''))
        self.assertIn('v1', output.getvalue())
        self.assertNotIn('Motet changes:', output.getvalue())
        code, output, error = self.invoke(['check'])
        self.assertEqual((code, error), (0, ''))
        self.assertIn('Highest manifest: 1', output.getvalue())
        self.assertNotIn('Highest number:', output.getvalue())

    def test_reserved_only_high_water_uses_highest_number_without_inventing_motet_change(self):
        self.install()
        descriptor = storage.create_private_file(str(self.root / '.history/changes/o7.json'))
        with os.fdopen(descriptor, 'wb') as stream:
            stream.write(b'{}')
        before = self.tree()
        for args in (['activate', 'RULES.md=1'], ['check']):
            with self.subTest(args=args):
                code, output, error = self.invoke(args)
                self.assertEqual((code, error), (0, ''))
                self.assertIn('Highest number: 7', output.getvalue())
                self.assertNotIn('generation 7 (Motet)', output.getvalue())
        self.assertEqual(self.tree(), before)

    def test_owner_versions_remain_visible_when_change_metadata_cannot_be_listed(self):
        self.install()
        descriptor = storage.create_private_file(str(self.root / '.history/changes/fictional-unknown-entry'))
        with os.fdopen(descriptor, 'wb') as stream:
            stream.write(b'Fictional unknown change entry.\n')
        before = self.tree()
        code, output, error = self.invoke(['history', 'SOUL.md'])
        self.assertEqual((code, error), (0, ''))
        self.assertIn('SOUL.md', output.getvalue())
        self.assertIn('v1', output.getvalue())
        self.assertIn('Motet changes:', output.getvalue())
        self.assertIn('unavailable', output.getvalue().lower())
        self.assertEqual(self.tree(), before)

    def test_ignored_sync_entries_are_reported_without_failing_check_or_emitting_raw_controls(self):
        self.install()
        sync = self.root / '.history/sync'
        storage.make_private_folder(str(sync))
        storage.make_private_folder(str(sync / '2 copy'))
        names = ['.DS_Store'] + (['odd\nname'] if os.name != 'nt' else [])
        for name in names:
            descriptor = storage.create_private_file(str(sync / name))
            with os.fdopen(descriptor, 'wb') as stream:
                stream.write(b'Fictional unknown export entry.\n')
        before = self.tree()
        code, output, error = self.invoke(['check'])
        self.assertEqual((code, error), (0, ''))
        self.assertIn('Other sync entries left untouched:', output.getvalue())
        self.assertIn('.DS_Store', output.getvalue())
        self.assertIn('2 copy', output.getvalue())
        if os.name != 'nt':
            self.assertIn('odd\\nname', output.getvalue())
            self.assertNotIn('odd\nname', output.getvalue())
        self.assertEqual(self.tree(), before)

    def test_saved_unconfirmed_change_is_reported_for_next_start_without_recovery(self):
        self.install()
        self.change()
        (self.root / '.history/changes/c2.json').unlink()
        before = self.tree()
        for args in (['history'], ['check']):
            with self.subTest(args=args), patch.object(writer, '_writer', side_effect=AssertionError('Inspection recovered')):
                code, output, error = self.invoke(args)
                self.assertEqual((code, error), (0, ''))
                self.assertIn('Saved; it finishes at the next start.', output.getvalue())
                self.assertNotIn('left out', output.getvalue())
                self.assertNotIn('suspended', output.getvalue())
        self.assertEqual(self.tree(), before)

    def test_replaced_current_manifest_cannot_borrow_historical_committed_author_label(self):
        self.install()
        runtime = officer_self.Runtime(officer_self.load(home=str(self.home), release_root=str(self.release)))
        writer.self_change('apply', {'RULES.md': 'Fictional owner-approved rules.\n'},
                           base=runtime.snapshot, runtime=runtime, card_id='fictional-card',
                           authorize=lambda: nullcontext(True), request_id='fictional-approved-question',
                           op_id='fictional-approved-operation', home=str(self.home), release_root=str(self.release))
        manifest = json.loads(self.manifest(2).read_bytes())
        manifest['built_release'] = 'fictional-restored-release'
        raw = history.canonical(manifest) + b'\n'
        self.manifest(2).write_bytes(raw)
        (self.live / writer.CHECKPOINT).write_bytes(history.canonical({
            'generation': 2, 'manifest_sha256': history.digest(raw)}) + b'\n')
        cli = cli_fixtures.load_cli()
        # The historical outcome remains recorded even though current m2 no
        # longer has that outcome's digest; it is not current display proof.
        rows = cli.motet_self_inspect.list_history(home=str(self.home))['changes']
        self.assertEqual(rows[0]['status'], 'committed')
        plan = self.plan('activate', {'changes': {'SOUL.md': 1}})
        self.assertEqual(plan.refusals, [])
        before, identity = self.tree(), plan.to_dict()
        code, output, error = self.invoke(['activate', 'SOUL.md=1'], cli=cli)
        self.assertEqual((code, error), (0, ''))
        self.assertIn('manifest 2', output.getvalue())
        self.assertNotIn('generation 2 (Motet)', output.getvalue())
        self.assertIn(plan.id, output.getvalue())
        self.assertEqual(plan.to_dict(), identity)
        self.assertEqual(self.tree(), before)

    def test_checkpoint_raw_bytes_must_still_match_the_preview_for_a_motet_label(self):
        self.install()
        self.change()
        plan = self.plan('activate', {'changes': {'RULES.md': 1}})
        checkpoint = self.live / writer.CHECKPOINT
        checkpoint.write_bytes(b' ' + checkpoint.read_bytes())
        cli = cli_fixtures.load_cli()
        before, identity = self.tree(), plan.to_dict()
        with patch.object(cli.motet_self, 'preview', return_value=plan):
            code, output, error = self.invoke(['activate', 'RULES.md=1'], cli=cli)
        self.assertEqual((code, error), (0, ''))
        self.assertIn('manifest 2', output.getvalue())
        self.assertNotIn('generation 2 (Motet)', output.getvalue())
        self.assertIn(plan.id, output.getvalue())
        self.assertEqual(plan.to_dict(), identity)
        self.assertEqual(self.tree(), before)


if __name__ == '__main__':
    unittest.main()
