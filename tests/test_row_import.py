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


def historical_reuse_certificate(helper, historical_sql, historical_builder):
    """The same real-store exercise can be run against either product tree."""
    ident, agent, agents, client, registration = helper.claude()
    native, token = agent[2:], registration['token']
    poll = dict(generation=registration['generation'], native_id=native, client_id=client,
                project=str(helper.project), accept=True)
    claim = helper.store.mods.call('poll', poll, token, agents=agents, port=19001)['claim']
    helper.assertIsNotNone(claim)
    event = dict(generation=registration['generation'], native_id=native, client_id=client,
                 request_id=ident, attempt_id=claim['attempt_id'])
    turn = shapes.uid()
    helper.store.mods.call('event', dict(event, kind='started', turn_id=turn), token, agents=agents, port=19001)
    helper.store.mods.call('event', dict(event, kind='completed', turn_id=turn, outcome='answered',
        answer='WATCH_REPLY ' + ident + '\nA fictional retained answer.', event_id=shapes.uid(),
        occurred_at=int(shapes.time.time() * 1000)), token, agents=agents, port=19001)
    with helper.store.lock:
        raw, verdict, admission = helper.facts(helper.store, ident)
        row = json.loads(raw)
        helper.store.db.execute(historical_sql)
        helper.store.db.execute('INSERT INTO owner_historical_bindings VALUES (?,?)',
                                (ident, json.dumps(historical_builder(ident, raw, verdict, admission))))
        helper.store.db.commit()
        retained = helper.store._existing_submission(agent, row['question'], ident, 'owner')
        helper.store._prune(helper.store._rows(), row['created'] + shapes.messaging.RETENTION + 1)
        removed = helper.store.db.execute('SELECT 1 FROM requests WHERE id=?', (ident,)).fetchone() is None
        missing = helper.store._existing_submission(agent, row['question'], ident, 'owner') is None
    question = 'A distinct fictional send after retention.'
    fresh = helper.store.submit(agent, question, ident, agents, author='owner')
    with helper.store.lock:
        saved = next(row for row in helper.store._rows() if row['request_id'] == ident)
        count = helper.store.db.execute('SELECT COUNT(*) FROM requests WHERE id=?', (ident,)).fetchone()[0]
        historical = helper.store.db.execute('SELECT COUNT(*) FROM owner_historical_bindings WHERE id=?', (ident,)).fetchone()[0]
    return dict(retained_state=retained['state'], removed_by_retention=removed,
                lookup_after_retention_is_absent=missing, fresh_state=fresh['state'],
                fresh_question=saved['question'], fresh_author=saved['author'],
                fresh_launched=saved['launched'], kept_rows=count, kept_historical_bindings=historical)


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

    def test_historical_id_after_real_retention_can_be_a_new_send_without_binding_authority(self):
        def historical(ident, raw, verdict, admission):
            plan = row_import.plan_owner_import(ident, raw, payload_state=verdict, admission=admission)
            self.assertEqual(plan['repeat']['after_retention'], dict(
                policy='ordinary-new-send-under-current-checks', historical_binding_authorizes=False))
            return plan['bridge']['historical_binding'].dump()
        with shapes.fixture(shapes.RowShapeTests) as helper:
            certificate = historical_reuse_certificate(helper, row_import.HISTORICAL_SQL, historical)
        self.assertEqual(certificate, dict(retained_state='answered', removed_by_retention=True,
            lookup_after_retention_is_absent=True, fresh_state='sending',
            fresh_question='A distinct fictional send after retention.', fresh_author='owner',
            fresh_launched=False, kept_rows=1, kept_historical_bindings=1))


if __name__ == '__main__':
    unittest.main()
