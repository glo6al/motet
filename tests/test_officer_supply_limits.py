"""Supply limits bound model-visible results without invalidating checked answers."""
import unittest
from unittest.mock import patch

import test_officer_capabilities as fixtures
from test_officer_capabilities import message, tool
import server
from officer_evidence import EvidenceSession, FACT_FIELDS
from officer_request import BudgetPolicy, RequestBudget


class SupplyLimitTests(unittest.TestCase):
    def setUp(self):
        self.f = fixtures.OfficerCapabilityTests()
        self.f.setUp()
        self.addCleanup(self.f.tearDown)
        server.AGENTS['x:demo-tallis'] = dict(name='Tallis', runtime='Codex')
        for seq in range(230):
            server.LOG.append(dict(seq=seq, agent='x:demo-tallis', kind='say',
                                   text='Fictional report ' + str(seq), ts=self.f.now))

    def execute(self, calls, inspect=None, generous=True):
        f = self.f
        checks, tracked, prepared = [], [], []
        validate, track, prepare = EvidenceSession.validate_pending, EvidenceSession.track_refs, EvidenceSession.prepare_pending_refs
        def validate_spy(session, results):
            if results:
                checks.append((len(results), sum(len(result.get(key, [])) for result in results for key in ('evidence', 'facts', 'quantities'))))
            return validate(session, results)
        def track_spy(session, refs):
            tracked.append(len(refs))
            return track(session, refs)
        def prepare_spy(session, refs):
            prepared.append(len(refs))
            return prepare(session, refs)
        def model(body):
            if body['tools'] == server.DISPATCH_TOOLS:
                return message([], 'end_turn')
            if len(f.calls) == 2:
                return message(calls)
            results = f.supplied(body)
            if inspect:
                inspect(results)
            if any(call['name'] in server.READ_NAMES for call in calls):
                first = next(result for result in results if result.get('quantities'))
                quantity = first['quantities'][0]
                return message([tool('finish_answer', dict(
                    text='Observed {{quantity:' + quantity['ref'] + '}}.', references=[], assertions=[quantity]))])
            return message([tool('finish_answer', dict(text='Only the supplied reports were reviewed.',
                                                       references=[], assertions=[]))])
        budget = lambda: RequestBudget(BudgetPolicy(max_queries=100, max_query_rows=100000000,
            max_evidence_rows=100000, max_evidence_bytes=10000000, max_input_bytes=10000000))
        if not generous:
            budget = server.officer_budget
        with patch.object(server, 'officer_budget', side_effect=budget), \
             patch.object(EvidenceSession, 'validate_pending', validate_spy), \
             patch.object(EvidenceSession, 'track_refs', track_spy), \
             patch.object(EvidenceSession, 'prepare_pending_refs', prepare_spy):
            result = f.execute(model, ask=True)
        self.assertEqual(len(f.calls), 3)
        self.assertTrue(result['evidence_checked'], result)
        self.assertIn(result['verification'], ('supported', 'stale'))
        self.assertTrue(result['partial'], result)
        self.assertIn('receipt', result)
        self.assertTrue(any('partial review' in warning for warning in result['warnings']))
        self.assertTrue(all(count <= 64 and items <= 3200 for count, items in checks), checks)
        self.assertTrue(all(count <= 200 for count in tracked + prepared), (tracked, prepared))
        return checks

    def test_more_than_64_parallel_results_are_bounded_before_execution(self):
        def inspect(results):
            self.assertEqual(len(results), 65)
            self.assertIn('not executed', results[-1]['error'])
            self.assertEqual(sum(bool(r.get('quantities')) for r in results), 64)
        self.execute([tool('room_snapshot', {}, str(i)) for i in range(65)], inspect)

    def test_more_than_3200_parallel_items_keep_snapshot_quantities(self):
        def inspect(results):
            self.assertTrue(any(r.get('omitted_by_supply_limit') for r in results))
            for result in results:
                if result.get('quantities'):
                    self.assertEqual(next(q['value'] for q in result['quantities'] if q['metric'] == 'events'), 230)
                if result.get('omitted_by_supply_limit'):
                    self.assertNotIn('frontier', result['coverage'])
                    self.assertIsNone(result['continuation']['cursor'])
        checks = self.execute([tool('evidence_query', dict(scope=dict(sources=['live']), view='records', limit=50), str(i)) for i in range(64)], inspect)
        self.assertEqual(checks[-1][1], 3200)

    def test_legacy_over_200_refs_is_trimmed_before_prepare(self):
        original = server.officer_tool
        def large(name, inp, actions, **kwargs):
            result = original(name, inp, actions, **kwargs)
            if name == 'agent_timeline':
                result['steps'] = [server.officer_step(event) for event in server.LOG]
            return result
        def inspect(results):
            self.assertEqual(len(results[0]['steps']), 200)
            self.assertEqual(results[0]['omitted_by_supply_limit'], 30)
        with patch.object(server, 'officer_tool', side_effect=large):
            self.execute([tool('agent_timeline', dict(agent='Tallis'))], inspect)

    def test_shared_over_200_refs_is_trimmed_before_tracking(self):
        for index in range(50):
            server.AGENTS['x:agent-' + str(index)] = dict(name='Fictional agent', runtime='Codex')
        start = server.officer_evidence_session
        def large_session():
            session = start()
            session.service.max_bytes = 1000000
            return session
        def inspect(results):
            result = results[0]
            self.assertEqual(sum(len(result.get(k, [])) for k in ('facts', 'evidence', 'quantities')), 200)
            self.assertEqual(next(q['value'] for q in result['quantities'] if q['metric'] == 'live_chats'), 51)
            self.assertGreater(result['omitted_by_supply_limit'], 0)
        with patch.object(server, 'officer_evidence_session', side_effect=large_session):
            self.execute([tool('room_snapshot', dict(fields=list(FACT_FIELDS), limit=50))], inspect)

    def test_default_query_budget_exhaustion_still_finishes_checked_partial(self):
        # Default budget admits fewer than the round cap; those rejected tools
        # must likewise be explicit partial results, not invalid pending input.
        def inspect(results):
            self.assertTrue(any('allowance is exhausted' in result.get('error', '') for result in results[:64]))
        self.execute([tool('room_snapshot', {}, str(i)) for i in range(65)], inspect, generous=False)

    def test_erasure_after_oversized_batch_still_stops_before_supply(self):
        f = self.f
        secret = 'Fictional erased source body.'
        f.add(secret)
        f.settle_archive()
        validate = EvidenceSession.validate_pending
        def erase_before_supply(session, results):
            if results:
                f.history.delete(all=True)
            return validate(session, results)
        def model(body):
            if body['tools'] == server.DISPATCH_TOOLS:
                return message([], 'end_turn')
            self.assertEqual(len(f.calls), 2, 'Erased results must never reach another model call.')
            return message([tool('evidence_query', f.query(), str(i)) for i in range(65)])
        budget = lambda: RequestBudget(BudgetPolicy(max_queries=100, max_query_rows=100000000,
            max_evidence_rows=100000, max_evidence_bytes=10000000, max_input_bytes=10000000))
        with patch.object(server, 'officer_budget', side_effect=budget), \
             patch.object(EvidenceSession, 'validate_pending', erase_before_supply):
            result = f.execute(model, ask=True)
        self.assertEqual(len(f.calls), 2)
        self.assertEqual(result['verification'], 'filtered')
        self.assertNotIn(secret, str(result))
        self.assertEqual(result['cites'], [])
        self.assertEqual(f.history.db.execute('SELECT count(*) FROM officer_entries').fetchone()[0], 0)
