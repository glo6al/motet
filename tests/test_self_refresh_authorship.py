"""Refresh refusal wording follows verified changed-file provenance."""
from pathlib import Path
import sys
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'src'))
import test_motet_self_changes as fixtures
from test_motet_self_failures import fictional_home


class RefreshAuthorshipTests(unittest.TestCase):
    def test_committed_motet_change_has_specific_refusal_and_undo_allows_refresh(self):
        with fictional_home() as case:
            helper = fixtures.ChangeTests('runTest')
            case.install()
            runtime = helper.runtime(case)
            helper.change(case, runtime)
            before = case.tree()
            plan = case.plan()
            self.assertEqual(plan.refusals, [
                'SOUL.md holds a change Motet made; Undo it or activate a version before refreshing.'])
            self.assertEqual(case.tree(), before)
            helper.change(case, runtime, {}, kind='undo', generation=2, op_id='undo-refresh', request_id='undo-refresh-question')
            self.assertEqual(case.plan().refusals, [])

    def test_owner_edit_is_not_attributed_to_an_unrelated_changed_file(self):
        with fictional_home() as case:
            helper = fixtures.ChangeTests('runTest')
            case.install()
            runtime = helper.runtime(case)
            helper.change(case, runtime, {'RULES.md': 'An owner-approved proposed rule.\n'},
                          kind='apply', card_id='fictional-rule', authorize=fixtures.approved)
            case.edit('SOUL.md', 'An independent owner soul edit.\n')
            case.scan()
            plan = case.plan()
            self.assertIn('RULES.md holds a change Motet made; Undo it or activate a version before refreshing.', plan.refusals)
            self.assertIn('SOUL.md holds an owner edit; the refresh stopped.', plan.refusals)
            self.assertFalse(any('SOUL.md holds a change Motet made' in row for row in plan.refusals))

    def test_unverified_historical_change_does_not_supply_a_motet_author_label(self):
        with fictional_home() as case:
            helper = fixtures.ChangeTests('runTest')
            case.install()
            runtime = helper.runtime(case)
            helper.change(case, runtime, {'RULES.md': 'An owner-approved proposed rule.\n'},
                          kind='apply', card_id='fictional-rule', authorize=fixtures.approved)
            helper.record(case, 'c', 2).write_bytes(b'{damaged marker')
            plan = case.plan()
            self.assertTrue(plan.refusals)
            self.assertFalse(any('holds a change Motet made' in row for row in plan.refusals))


if __name__ == '__main__':
    unittest.main()
