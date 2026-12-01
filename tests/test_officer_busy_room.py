"""Busy-room answer regressions; fictional recording archive and scripted models."""
import copy
import json
import unittest
from unittest.mock import patch

import test_officer_capabilities as fixtures
from test_officer_capabilities import message, tool
import server
from officer_evidence import EvidenceSession


class BusyRoomTests(unittest.TestCase):
    def setUp(self):
        self.f = fixtures.OfficerCapabilityTests(); self.f.setUp(); self.addCleanup(self.f.tearDown)

    def test_room_question_accepts_live_events_appended_during_model_call(self):
        f = self.f
        server.AGENTS['x:demo-tallis'] = dict(name='Tallis', runtime='Codex')
        server.AGENTS['x:demo-virgil'] = dict(name='Virgil', runtime='Codex')
        def append(text):
            server.LOG.append(dict(seq=len(server.LOG), agent='x:demo-tallis',
                                   kind='say', text=text, ts=f.now))
            f.add(text, chat='x:demo-tallis', name='Tallis', stamp=f.now)
            f.settle_archive()
        for index in range(25):
            append('Earlier room update ' + str(index))
        before = f.history.evidence_state()
        checks = []
        prepare = EvidenceSession.prepare_pending_refs
        def observe(evidence, refs):
            result = prepare(evidence, refs)
            checks.append((evidence.live_cutoff, refs, result))
            return result
        def model(body):
            if body['tools'] == server.DISPATCH_TOOLS:
                return message([], 'end_turn')
            if len(f.calls) == 2:
                # The session cutoff was captured before this paid call began.
                append('Tallis to Virgil: the tests passed.')
                return message([tool('list_agents', {}, 'agents'),
                                tool('events_since', dict(minutes=30, limit=40), 'recent')])
            supplied = f.supplied(body)
            self.assertIn('Tallis to Virgil: the tests passed.', str(supplied))
            append('Unrelated newer room update.')
            self.assertEqual(body['output_config']['format']['schema'], server.ANSWER_SCHEMA)
            return message([dict(type='text', text=json.dumps(dict(text='Tallis last told Virgil that the tests passed.', references=supplied[-1]['references'], assertions=[])))], 'end_turn')
        with patch.object(EvidenceSession, 'prepare_pending_refs', observe):
            result = f.execute(model, ask=True, turns=[dict(role='user', content='What was the last message Tallis sent Virgil?')])
        self.assertEqual(f.history.evidence_state()['erasure'], before['erasure'])
        self.assertTrue(f.history.evidence_state()['available'])
        self.assertGreater(f.history.evidence_state()['fence'], before['fence'])
        self.assertEqual(checks[0][0], 24)
        self.assertIn('live:' + server.BOOT + ':25', checks[0][1])
        self.assertTrue(checks[0][2]['valid'], checks)
        self.assertEqual(result['text'], 'Tallis last told Virgil that the tests passed.')
        self.assertEqual(result['verification'], 'supported')
        self.assertEqual(len(f.calls), 3)
        self.assertIn('live:' + server.BOOT + ':25', [cite['ref'] for cite in result['cites']])

    def assert_unchecked(self, result):
        self.assertEqual(result['text'], 'I could not check this answer; please ask again.')
        self.assertEqual(result['cites'], [])
        self.assertNotIn('receipt', result)
        self.assertTrue(result['partial'])
        self.assertEqual(result['verification'], 'unavailable')

    def test_non_deletion_pending_failures_do_not_dump_records(self):
        f = self.f; f.seed()
        original = EvidenceSession.validate_pending
        mutations = {
            'invalid_pending_results': lambda results: results * 65,
            'invalid_pending_references': lambda results: [dict(results[0], evidence=[{}])],
            'pending_quantity_changed': lambda results: [dict(results[0], quantities=[dict(results[0]['quantities'][0], value=999)])],
        }
        for reason, mutate in mutations.items():
            with self.subTest(reason=reason):
                f.calls.clear(); states = []
                def validate(evidence, results):
                    state = original(evidence, mutate(copy.deepcopy(results)) if results else results)
                    states.append(state)
                    return state
                def model(body):
                    self.assertEqual(len(f.calls), 1)
                    return message([tool('evidence_query', f.query())])
                with patch.object(EvidenceSession, 'validate_pending', validate):
                    result = f.execute(model)
                self.assertEqual(states[-1]['reason'], reason)
                self.assertEqual(f.history.evidence_state()['erasure'], 0)
                self.assertEqual(len(f.calls), 1)
                self.assert_unchecked(result)

    def test_unavailable_legacy_reference_does_not_claim_deletion(self):
        f = self.f
        server.AGENTS['x:demo-tallis'] = dict(name='Tallis', runtime='Codex')
        server.LOG.append(dict(seq=0, agent='x:demo-tallis', kind='say', text='Private live observation.', ts=f.now))
        original = server.officer_tool
        def read_then_trim(*args, **kwargs):
            result = original(*args, **kwargs)
            server.LOG.clear()
            return result
        with patch.object(server, 'officer_tool', side_effect=read_then_trim):
            result = f.execute(lambda body: message([tool('events_since', {})]))
        self.assertEqual(len(f.calls), 1)
        self.assert_unchecked(result)

    def test_source_proof_limit_does_not_dump_records(self):
        f = self.f; f.seed()
        def model(body):
            if len(f.calls) == 1:
                return message([tool('evidence_query', f.query())])
            return message([f.finish(f.supplied(body)[0])])
        with patch.object(server, 'sign_receipt', side_effect=ValueError('synthetic proof bound')):
            result = f.execute(model)
        self.assertEqual(len(f.calls), 2)
        self.assert_unchecked(result)

    def test_answer_validation_failure_does_not_publish_unchecked_prose(self):
        session = server.officer_evidence_session()
        with patch.object(session, 'validate', return_value=dict(valid=False, reason='invalid_references')):
            result = server.officer_evidence_answer(dict(text='Unchecked prose.', references=[], assertions=[]), session, None, [], 1000)
        self.assert_unchecked(result)

    def test_regressed_receipt_generation_is_unavailable_not_deletion(self):
        result = self.f.answered()
        state = self.f.history.evidence_state()
        with patch.object(self.f.history, 'evidence_state', return_value=dict(state, erasure=-1)):
            assessed = server.officer_publication(result['receipt'], result['text'])
        self.assertEqual(assessed['status'], 'unavailable')
        self.assertFalse(assessed['valid'])
        self.assertFalse(assessed['removed'])
        self.assertNotIn('answer', assessed)
        self.assertNotIn('Saved history changed', str(assessed))

    def test_room_snapshot_and_query_keep_original_population_during_appends(self):
        f = self.f; f.seed()
        server.AGENTS['x:demo-tallis'] = dict(name='Tallis', runtime='Codex')
        server.LOG.append(dict(seq=0, agent='x:demo-tallis', kind='say', text='Original report.', ts=f.now))
        def model(body):
            if body['tools'] == server.DISPATCH_TOOLS:
                return message([], 'end_turn')
            server.LOG.append(dict(seq=len(server.LOG), agent='x:demo-tallis', kind='say', text='Newer report.', ts=f.now))
            f.add('New saved activity.'); f.settle_archive()
            if len(f.calls) == 2:
                return message([tool('room_snapshot', {}, 'room'),
                                tool('evidence_query', dict(view='records'), 'records')])
            result = f.supplied(body)[1]
            self.assertEqual(result['population']['counts']['live']['events'], 1)
            self.assertEqual(result['population']['counts']['retained']['events'], 1)
            return message([f.finish(result, text='Tallis reported the original update.', include_quantity=False)])
        result = f.execute(model, ask=True)
        self.assertEqual(result['text'], 'Tallis reported the original update.')
        self.assertEqual(len(f.calls), 3)
        self.assertEqual(result['verification'], 'supported')

