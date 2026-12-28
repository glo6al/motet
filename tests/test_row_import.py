"""Import plans over the real retained-row producers and lifecycle transitions."""
import copy
import json
from pathlib import Path
import sys
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parent))
import test_duplum_row_shapes as shapes
from duplum import owner_protocol, row_import


class RealImportPlanTests(unittest.TestCase):
    def walk(self, method, owner_kind, expected_states):
        states = set()
        with shapes.fixture(shapes.RowShapeTests) as helper:
            original = helper.check

            def check(store, ident, kind, reason=None):
                with store.lock:
                    row = original(store, ident, kind, reason)
                    if kind not in row_import.OWNER_KINDS:
                        return row
                    raw, verdict, admission = helper.facts(store, ident)
                    before = copy.deepcopy((raw, verdict, admission))
                    plan = row_import.plan_owner_import(ident, raw, payload_state=verdict, admission=admission)
                    self.assertEqual(plan['bridge']['stored_text'], raw)
                    self.assertEqual(plan['bridge']['row'], row)
                    self.assertEqual(plan['host']['retained_row'], row)
                    self.assertEqual(plan['repeat']['row'], row)
                    self.assertEqual(plan['kind'], kind)
                    self.assertFalse(plan['repeat']['fresh_admission'])
                    self.assertFalse(plan['host']['dispatchable'])
                    self.assertEqual(plan['bridge']['historical_binding'].dump()['stored_text'], raw)
                    self.assertEqual((raw, verdict, admission), before)
                    if kind == owner_kind:
                        states.add(row['state'])
                    return row

            with patch.object(helper, 'check', side_effect=check), \
                    patch.object(owner_protocol.BridgeAdmissions, 'admit',
                                 side_effect=AssertionError('The importer must never admit a finished row.')):
                getattr(helper, method)()
        self.assertEqual(states, expected_states)

    def test_real_claude_owner_rows_import_in_every_produced_state(self):
        self.walk('test_claude_plugin_lifecycle_states_and_terminal_outcomes_are_classified_per_shape',
                  'owner_claude', {'sending', 'queued', 'awaiting_reply', 'answered', 'unknown', 'failed', 'expired'})

    def test_real_antigravity_owner_rows_import_in_every_produced_state(self):
        self.walk('test_antigravity_lifecycle_states_and_terminal_outcomes_are_classified_per_shape',
                  'owner_antigravity', {'sending', 'queued', 'awaiting_reply', 'answered', 'unknown', 'failed', 'expired'})

    @unittest.skipUnless(shapes.messaging.codex_records_checkable(),
                         'The real Codex row builder needs native transcript identity checks.')
    def test_real_codex_owner_rows_import_in_every_produced_state(self):
        self.walk('test_actual_producers_and_worker_transitions_classify_every_persisted_state',
                  'owner_codex', {'sending', 'queued', 'awaiting_reply', 'answered', 'unknown', 'failed', 'expired'})

    @unittest.skipUnless(shapes.messaging.codex_records_checkable(),
                         'The real Codex row builder needs native transcript identity checks.')
    def test_real_codex_continuation_evidence_is_kept_without_inventing_the_original_pin(self):
        self.walk('test_native_continuation_and_tracking_fields_are_written_by_the_real_worker',
                  'owner_codex', {'queued', 'answered'})

    def test_repeat_plan_returns_the_same_kept_row_as_the_real_store_lookup(self):
        with shapes.fixture(shapes.RowShapeTests) as helper:
            ident, agent, *_ = helper.claude()
            with helper.store.lock:
                raw, verdict, admission = helper.facts(helper.store, ident)
                row = json.loads(raw)
                plan = row_import.plan_owner_import(ident, raw, payload_state=verdict, admission=admission)
                actual = helper.store._existing_submission(agent, row['question'], ident, 'owner')
                self.assertEqual(actual, helper.store._public_request(plan['repeat']['row']))
                self.assertEqual(plan['repeat']['policy'], 'retained-row')
                for other_agent, question, author in ((agent, 'A different question.', 'owner'),
                                                     ('c:' + shapes.uid(), row['question'], 'owner'),
                                                     (agent, row['question'], 'motet')):
                    with self.subTest(agent=other_agent, author=author), self.assertRaises(shapes.messaging.MessagingError):
                        helper.store._existing_submission(other_agent, question, ident, author)


if __name__ == '__main__':
    unittest.main()
