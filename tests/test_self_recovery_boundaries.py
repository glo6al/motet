"""Damaged historical outcomes never become activation proof or block repair."""
from pathlib import Path
import sys
import unittest
from unittest.mock import Mock, patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / 'src'))
import motet_self as writer
import motet_self_history as history
import officer_self
import test_motet_self_changes as fixtures
from test_motet_self_failures import fictional_home


class RecoveryBoundaryTests(unittest.TestCase):
    def test_unrelated_damaged_change_or_marker_is_report_only_through_start_scan_and_repair(self):
        for prefix in ('g', 'c'):
            with self.subTest(prefix=prefix), fictional_home() as case:
                helper = fixtures.ChangeTests('runTest')
                case.install()
                runtime = helper.runtime(case)
                helper.change(case, runtime)
                case.confirm(case.plan('repair', {'to': 1}))
                damaged = helper.record(case, prefix, 2)
                damaged.write_bytes(b'{damaged')
                checkpoint = (case.live / writer.CHECKPOINT).read_bytes()
                settled = []
                report = writer.reconcile(home=str(case.home), release_root=str(case.release),
                                          settle=lambda rows, snap: settled.append((rows, snap)))
                self.assertTrue(report['valid_active'])
                self.assertEqual(report['snapshot'].running_generation, 3)
                self.assertEqual(report['damaged_committed'], [2])
                self.assertEqual(settled, [([], None)])
                with history.ActivationView(str(case.home)) as view, self.assertRaises((history.SelfError, ValueError)):
                    writer._committed_records(view)  # Replay never treats damaged history as no prior outcome.
                self.assertEqual(helper.runtime(case).snapshot.running_generation, 3)
                case.edit('SOUL.md', 'An owner working edit.\n')
                self.assertTrue(case.scan())
                self.assertEqual((case.live / writer.CHECKPOINT).read_bytes(), checkpoint)
                self.assertFalse(helper.record(case, 'c', 3).exists())
                self.assertEqual(case.confirm(case.plan('repair', {'to': 1})).generation, 4)
                self.assertEqual(helper.runtime(case).snapshot.running_generation, 4)
                self.assertEqual(damaged.read_bytes(), b'{damaged')

    def test_damaged_current_change_or_marker_still_suspends_without_repinning(self):
        for prefix in ('g', 'c'):
            with self.subTest(prefix=prefix), fictional_home() as case:
                helper = fixtures.ChangeTests('runTest')
                case.install()
                runtime = helper.runtime(case)
                helper.change(case, runtime)
                helper.record(case, prefix, 2).write_bytes(b'{damaged')
                report = writer.reconcile(home=str(case.home), release_root=str(case.release), runtime=runtime)
                self.assertFalse(report['valid_active'])
                self.assertIsNone(report['snapshot'])
                self.assertEqual(runtime.snapshot.running_generation, 2)
                self.assertEqual(officer_self.load(home=str(case.home), release_root=str(case.release)).state, 'suspended')
                self.assertEqual(case.confirm(case.plan('repair', {'to': 1})).generation, 3)

    def test_old_change_needed_for_current_notes_ownership_is_not_excused(self):
        with fictional_home() as case:
            helper = fixtures.ChangeTests('runTest')
            case.install()
            runtime = helper.runtime(case)
            helper.change(case, runtime)
            case.confirm(case.plan('activate', {'changes': {'RULES.md': 1}}))
            helper.record(case, 'g', 2).write_bytes(b'{damaged')
            report = writer.reconcile(home=str(case.home), release_root=str(case.release))
            self.assertFalse(report['valid_active'])
            self.assertEqual(officer_self.load(home=str(case.home), release_root=str(case.release)).state, 'suspended')

    def test_current_commit_marker_without_its_change_record_cannot_become_an_ordinary_cli_generation(self):
        for marker in ('intact', 'null', 'null-change-without-marker'):
            with self.subTest(marker=marker), fictional_home() as case:
                helper = fixtures.ChangeTests('runTest')
                case.install()
                runtime = helper.runtime(case)
                helper.change(case, runtime, {'RULES.md': 'An owner-approved fictional rule.\n'},
                              kind='apply', card_id='fictional-rule', authorize=fixtures.approved)
                if marker == 'null-change-without-marker':
                    helper.record(case, 'g', 2).write_bytes(b'null')
                    helper.record(case, 'c', 2).unlink()
                else:
                    helper.record(case, 'g', 2).unlink()
                    if marker == 'null':
                        helper.record(case, 'c', 2).write_bytes(b'null')
                report = writer.reconcile(home=str(case.home), release_root=str(case.release))
                self.assertFalse(report['valid_active'])
                self.assertIsNone(report['snapshot'])
                self.assertEqual(officer_self.load(home=str(case.home), release_root=str(case.release)).state, 'suspended')
                self.assertEqual(case.confirm(case.plan('repair', {'to': 1})).generation, 3)

    def test_settlement_error_is_not_retried_or_followed_by_pin(self):
        with fictional_home() as case:
            helper = fixtures.ChangeTests('runTest')
            case.install()
            runtime = helper.runtime(case)
            helper.change(case, runtime)
            with patch.object(writer, '_committed_records', wraps=writer._committed_records) as records, \
                    patch.object(runtime, 'pin_verified', side_effect=AssertionError('No pin after failed settlement')):
                settle = Mock(side_effect=history.SelfError('Fictional settlement failure.'))
                with self.assertRaisesRegex(history.SelfError, 'Fictional settlement failure'):
                    writer.reconcile(home=str(case.home), release_root=str(case.release), runtime=runtime, settle=settle)
                self.assertEqual(records.call_count, 1)
                self.assertEqual(settle.call_count, 1)

    def test_busy_startup_retains_the_exact_owner_recovery_message(self):
        with fictional_home() as case:
            case.install()
            with patch.object(writer, 'reconcile', side_effect=history.SelfError('Another self-file command is running.')):
                snapshot = officer_self.load(home=str(case.home), release_root=str(case.release))
            self.assertEqual(snapshot.state, 'suspended')
            self.assertEqual(snapshot.reason, 'A self-file command was running at start-up; restart Motet when it finishes.')


if __name__ == '__main__':
    unittest.main()
