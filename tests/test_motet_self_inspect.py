"""Read-only inspection reports metadata from fictional private self homes."""
from contextlib import contextmanager
import ast
import json
import os
from pathlib import Path
import sys
import unittest
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / 'src'))
import motet_self as writer
import motet_self_history as history
import motet_self_inspect as inspect_self
import officer_self
import private_storage as storage
import test_motet_self_changes as change_fixtures
from test_motet_self_failures import fictional_home


@contextmanager
def no_writes():
    with patch.object(storage.NoLinkFolder, 'sync', side_effect=AssertionError('Inspection flushed storage')), \
            patch.object(storage.NoLinkFolder, 'open_or_create', side_effect=AssertionError('Inspection acquired a writer lock')), \
            patch.object(storage.NoLinkFolder, 'mkdir', side_effect=AssertionError('Inspection created a folder')), \
            patch.object(storage, 'create_temp', side_effect=AssertionError('Inspection created a temporary file')), \
            patch.object(writer, 'reconcile', side_effect=AssertionError('Inspection invoked recovery')):
        yield


class InspectTests(unittest.TestCase):
    def change(self, case):
        helper = change_fixtures.ChangeTests('runTest')
        runtime = helper.runtime(case)
        record = helper.change(case, runtime)
        return record, runtime

    def check(self, case):
        return inspect_self.check(home=str(case.home), release_root=str(case.release))

    def private(self, path, raw):
        descriptor = storage.create_private_file(str(path))
        try:
            os.write(descriptor, raw)
        finally:
            os.close(descriptor)

    def test_clean_check_is_read_only_and_reports_zero_reserved_generation(self):
        with fictional_home() as case:
            with no_writes():
                report = self.check(case)
            self.assertEqual(report['disk_state'], 'legacy')
            self.assertEqual(report['highest_number'], 0)
            self.assertEqual(report['working_differences'], [])
            self.assertEqual(report['sync_folders'], [])
            self.assertEqual(report['unfinished_changes'], [])
            self.assertFalse(case.live.exists())

    def test_history_combines_existing_versions_with_only_committed_metadata(self):
        with fictional_home() as case:
            case.install()
            record, _ = self.change(case)
            before = case.tree()
            with no_writes():
                result = inspect_self.list_history(home=str(case.home))
            self.assertEqual(result['versions'], history.list_history(home=str(case.home)))
            self.assertEqual(result['changes'], [{'generation': 2, 'kind': 'change', 'status': 'committed',
                                                'files': ['SOUL.md'], 'reason': ''}])
            self.assertNotIn('I am calm.', json.dumps(result))
            self.assertNotIn(record['op_id'], json.dumps(result))
            self.assertEqual(case.tree(), before)

    def test_history_name_filter_keeps_unknown_membership_visible_without_claiming_match(self):
        with fictional_home() as case:
            case.install()
            self.change(case)
            self.private(case.root / '.history/changes/g7.json', b'{fictional damaged change')
            result = inspect_self.list_history(home=str(case.home), name='RULES.md')
            self.assertEqual(set(result['versions']), {'RULES.md'})
            self.assertEqual(len(result['changes']), 1)
            row = result['changes'][0]
            self.assertEqual((row['generation'], row['kind'], row['status'], row['files']), (7, 'unknown', 'unavailable', []))
            self.assertEqual(row['reason'], 'File membership unavailable; this change may or may not include the selected file.')
            matching = inspect_self.list_history(home=str(case.home), name='SOUL.md')['changes']
            self.assertEqual(matching[0]['files'], ['SOUL.md'])

    def test_saved_change_without_marker_is_unfinished_and_never_mints_a_commit(self):
        with fictional_home() as case:
            case.install()
            self.change(case)
            marker = case.root / '.history/changes/c2.json'
            marker.unlink()
            before = case.tree()
            with no_writes():
                row = inspect_self.list_history(home=str(case.home))['changes'][0]
                report = self.check(case)
            self.assertEqual((row['generation'], row['status'], row['kind']), (2, 'unfinished', 'change'))
            self.assertEqual(report['unfinished_changes'][0]['generation'], 2)
            self.assertFalse(marker.exists())
            self.assertEqual(case.tree(), before)

    def test_g_saved_before_manifest_is_unfinished_metadata_not_an_invented_commit(self):
        with fictional_home() as case:
            case.install()
            self.change(case)
            (case.root / '.history/changes/c2.json').unlink()
            case.manifest(2).unlink()
            row = inspect_self.list_history(home=str(case.home))['changes'][0]
            self.assertEqual(row['status'], 'unfinished')
            self.assertEqual(row['files'], ['SOUL.md'])

    def test_damaged_marker_and_orphan_marker_never_produce_committed_metadata(self):
        with fictional_home() as case:
            case.install()
            self.change(case)
            (case.root / '.history/changes/c2.json').write_bytes(b'{damaged marker')
            self.private(case.root / '.history/changes/c8.json', b'null')
            with no_writes():
                rows = inspect_self.list_history(home=str(case.home))['changes']
            self.assertEqual([row['generation'] for row in rows], [2, 8])
            self.assertTrue(all(row['status'] == 'unavailable' and row['kind'] == 'unknown' and row['files'] == [] for row in rows))

    def test_working_comparison_is_exact_bytes_and_deleted_files_stay_missing(self):
        with fictional_home() as case:
            case.install()
            (case.root / 'RULES.md').write_bytes(case.files['RULES.md'].replace('\n', '\r\n').encode())
            (case.root / 'SOUL.md').unlink()
            before = case.tree()
            with no_writes():
                report = self.check(case)
            states = {row['name']: row['status'] for row in report['working_differences']}
            self.assertEqual(states, {'RULES.md': 'different', 'SOUL.md': 'missing'})
            self.assertEqual(report['disk_state'], 'active')
            self.assertEqual(case.tree(), before)
            self.assertFalse((case.root / 'SOUL.md').exists())

    def test_real_cli_checkpoint_change_between_diagnostic_views_requests_retry(self):
        with fictional_home() as case:
            case.install()
            original = officer_self.check
            calls = []
            def change_after_base(*args, **kwargs):
                report = original(*args, **kwargs)
                calls.append(report['checkpoint']['generation'])
                # An actual confirmed CLI transition races the second held view;
                # neither checkpoint reads nor writer locks are replaced.
                case.confirm(case.plan('activate', {'changes': {'RULES.md': 1}}))
                case.edit('RULES.md', 'Fictional owner draft after the transition.\n')
                return report
            with patch.object(officer_self, 'check', side_effect=change_after_base):
                report = self.check(case)
            self.assertEqual(calls, [1])
            self.assertEqual(case.activation()['generation'], 2)
            self.assertEqual(report['checkpoint']['generation'], 1)
            self.assertEqual(report['disk_state'], 'suspended')
            self.assertEqual(report['reason'], 'The active self changed during inspection; run check again.')
            self.assertEqual(report['working_differences'], [])

    @unittest.skipIf(os.name == 'nt', 'POSIX link creation fixture')
    def test_unsafe_working_link_is_reported_unavailable_without_reading_target(self):
        with fictional_home() as case:
            case.install()
            foreign = case.directory / 'fictional-owner-data.md'
            foreign.write_bytes(b'Fictional private text not for diagnostics.')
            working = case.root / 'RULES.md'
            working.unlink()
            working.symlink_to(foreign)
            with no_writes():
                report = self.check(case)
            [row] = report['working_differences']
            self.assertEqual((row['name'], row['status']), ('RULES.md', 'unavailable'))
            self.assertNotIn('Fictional private text', json.dumps(report))
            self.assertTrue(working.is_symlink())

    def test_oversized_working_copy_is_bounded_and_unavailable(self):
        with fictional_home() as case:
            case.install()
            (case.root / 'RULES.md').write_bytes(b'x' * (history.MAX_FILE_BYTES + 1))
            report = self.check(case)
            self.assertEqual(report['working_differences'][0]['status'], 'unavailable')

    def test_sync_listing_includes_partial_and_complete_folders_without_entering_content(self):
        with fictional_home() as case:
            case.install()
            sync = case.root / '.history/sync'
            storage.make_private_folder(str(sync))
            for name in ('1', '1-2', '1-10'):
                storage.make_private_folder(str(sync / name))
            self.private(sync / '1' / 'RULES.md', b'Fictional completed export')
            self.private(sync / '1-2' / '.motet-sync-abc', b'Fictional partial export')
            before = case.tree()
            with no_writes():
                report = self.check(case)
                self.assertEqual(inspect_self.list_history(home=str(case.home))['changes'], [])
            self.assertEqual(report['sync_folders'], ['.history/sync/1', '.history/sync/1-10', '.history/sync/1-2'])
            self.assertEqual(case.tree(), before)
            self.assertNotIn('Fictional completed export', json.dumps(report))

    def test_private_numbered_occupied_file_is_reserved_but_not_listed_or_read(self):
        with fictional_home() as case:
            case.install()
            case.edit('RULES.md', 'Fictional owner working edit.\n')
            sync = case.root / '.history/sync'
            storage.make_private_folder(str(sync))
            occupied = sync / '1'
            self.private(occupied, b'Fictional owner file reserving this export name.')
            original = (occupied.read_bytes(), occupied.stat().st_mtime_ns)
            plan = writer.sync_preview(home=str(case.home), release_root=str(case.release))
            self.assertEqual(plan.folder, '.history/sync/1-2')
            result = writer.sync_confirm(plan.id, home=str(case.home), release_root=str(case.release))
            self.assertEqual(result.folder, '.history/sync/1-2')
            identity = occupied.stat()
            read = os.read
            def without_occupied_bytes(descriptor, size):
                opened = os.fstat(descriptor)
                self.assertNotEqual((opened.st_dev, opened.st_ino), (identity.st_dev, identity.st_ino),
                                    'Inspection read the content of an occupied export filename')
                return read(descriptor, size)
            before = case.tree()
            with no_writes(), patch.object(os, 'read', side_effect=without_occupied_bytes):
                report = self.check(case)
            self.assertEqual(report['sync_folders'], ['.history/sync/1-2'])
            self.assertEqual((occupied.read_bytes(), occupied.stat().st_mtime_ns), original)
            self.assertEqual(case.tree(), before)

    @unittest.skipIf(os.name == 'nt', 'POSIX link creation fixture')
    def test_sync_folder_link_is_refused_without_following(self):
        with fictional_home() as case:
            case.install()
            sync = case.root / '.history/sync'
            storage.make_private_folder(str(sync))
            (sync / '1').symlink_to(case.directory, target_is_directory=True)
            with no_writes(), self.assertRaises(history.SelfError):
                self.check(case)

    def test_entry_bound_is_a_refusal_instead_of_an_unbounded_walk(self):
        with fictional_home() as case:
            case.install()
            sync = case.root / '.history/sync'
            storage.make_private_folder(str(sync))
            for name in ('1', '2'):
                storage.make_private_folder(str(sync / name))
            with patch.object(inspect_self, 'MAX_ENTRIES', 1), self.assertRaises(history.SelfError):
                self.check(case)

    def test_unreadable_allocator_reports_none_and_a_fixed_reason(self):
        with fictional_home() as case:
            case.install()
            with patch.object(inspect_self.changes, 'highest_number', side_effect=OSError('Fictional private error text')):
                report = self.check(case)
            self.assertIsNone(report['highest_number'])
            self.assertEqual(report['reason'], 'The highest reserved generation could not be inspected safely.')
            self.assertNotIn('Fictional private error text', json.dumps(report))

    def test_broken_current_server_proof_never_reports_active_unowned_rules(self):
        with fictional_home() as case:
            case.install()
            helper = change_fixtures.ChangeTests('runTest')
            runtime = helper.runtime(case)
            helper.change(case, runtime, {'RULES.md': 'Fictional owner-approved rules.\n'}, kind='apply',
                          card_id='fictional-card', authorize=change_fixtures.approved)
            (case.root / '.history/changes/g2.json').unlink()
            with no_writes():
                report = self.check(case)
            self.assertEqual(report['disk_state'], 'suspended')
            self.assertEqual(report['working_differences'], [])
            self.assertEqual(report['unfinished_changes'][0]['generation'], 2)

    def test_reserved_generation_and_ordinary_cli_manifest_are_not_motet_changes(self):
        with fictional_home() as case:
            case.install()
            self.private(case.root / '.history/changes/o7.json', b'{}')
            with no_writes():
                report = self.check(case)
                result = inspect_self.list_history(home=str(case.home))
            self.assertEqual(report['highest_manifest'], 1)
            self.assertEqual(report['highest_number'], 7)
            self.assertEqual(result['changes'], [])

    def test_module_has_no_writer_import_or_mutating_api(self):
        tree = ast.parse(Path(inspect_self.__file__).read_text())
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                self.assertNotIn('motet_self', [name.name for name in node.names])
            elif isinstance(node, ast.ImportFrom):
                self.assertNotEqual(node.module, 'motet_self')


if __name__ == '__main__':
    unittest.main()
