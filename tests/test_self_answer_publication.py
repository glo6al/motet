"""Surviving-record replies never publish staged self effects."""
from pathlib import Path
import sys
import threading
from types import SimpleNamespace
import unittest
import uuid
from unittest.mock import Mock, patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'src'))
import engines
import server
import test_officer_self_http as http_fixtures
import test_officer_self_publication as publication_fixtures


class AnswerPublicationHttpTests(unittest.TestCase):
    # Reuse fixture setup only, without inheriting or duplicating its test suite.
    write_release = http_fixtures.SelfHttpTests.write_release
    plan = http_fixtures.SelfHttpTests.plan
    confirm = http_fixtures.SelfHttpTests.confirm
    install = http_fixtures.SelfHttpTests.install
    setUp = http_fixtures.SelfHttpTests.setUp
    stop_server = http_fixtures.SelfHttpTests.stop_server
    request = http_fixtures.SelfHttpTests.request
    publication_fixture = http_fixtures.SelfHttpTests.publication_fixture

    def boundary(self, boundary, fixture):
        if boundary == 'fresh':
            status, value = self.request('POST', '/ask', {
                'turns': [{'role': 'user', 'content': 'A fictional question.'}],
                'request_id': fixture.request_id})
            return status, value
        if boundary == 'manual':
            status, value = self.request('POST', '/officer/engines/retry', {'source': 'claude'})
        else:
            fixture.produce()
            status, value = self.request('GET', '/officer/engines')
        return status, value.get('answer', {})

    def test_both_surviving_record_fallback_paths_keep_answers_but_no_effects_at_all_boundaries(self):
        for boundary in ('fresh', 'manual', 'automatic'):
            for fallback in ('filtered', 'removed'):
                with self.subTest(boundary=boundary, fallback=fallback), self.publication_fixture(boundary) as fixture:
                    receipt = fixture.result['receipt']
                    if fallback == 'removed':
                        fixture.result['_self_fallback'] = True
                        fixture.result['verification'] = 'filtered'
                    fixture.verifier.side_effect = lambda received, text: {
                        'status': 'filtered' if fallback == 'filtered' else 'supported',
                        'warnings': [], 'answer': {'text': 'Fictional surviving records.',
                                                  'receipt': receipt, 'verification': 'filtered'}}
                    before = self.tree()
                    status, answer = self.boundary(boundary, fixture)
                    self.assertEqual(status, 200)
                    self.assertEqual(answer['text'], 'Fictional surviving records.')
                    self.assertIn('receipt', answer)
                    self.assertNotIn('self_change', answer)
                    self.assertNotIn('self_proposals', answer)
                    self.assertNotIn('_self_capture', answer)
                    self.assertNotIn('_self_fallback', answer)
                    self.assertEqual(fixture.publications, [])
                    self.assertEqual(self.service.snapshot.running_generation, 1)
                    self.assertEqual(self.store.active_cards(), [])
                    self.assertEqual(self.store.unseen(), [])
                    self.assertEqual(self.tree(), before)
                    self.assertFalse(self.gate.in_flight)

    tree = http_fixtures.fixtures.WriterTests.tree

    def test_routing_change_without_staged_items_preserves_each_published_answer(self):
        for boundary in ('fresh', 'manual', 'automatic'):
            with self.subTest(boundary=boundary), self.publication_fixture(boundary) as fixture:
                fixture.result['_self_capture'] = server.officer_answer_capture(fixture.request_id)
                server.OFFICER_ROUTING_REVISION += 1
                with patch.object(self.service, 'publish', side_effect=AssertionError('No staged items to publish')):
                    status, answer = self.boundary(boundary, fixture)
                self.assertEqual(status, 200)
                self.assertEqual(answer['text'], 'Fictional verified answer.')
                self.assertNotIn('error', answer)
                self.assertEqual(fixture.verifier.call_count, 2 if boundary == 'automatic' else 1)
                self.assertEqual(fixture.publications, [])
                self.assertFalse(self.gate.in_flight)

    def test_automatic_refusals_keep_the_exact_pre_self_change_short_shape(self):
        for refused in ('question_refused', 'instructions_refused'):
            with self.subTest(refused=refused), self.publication_fixture('automatic') as fixture:
                fixture.result.clear()
                fixture.result.update(error='A fictional refusal.', **{refused: True},
                                      request_id=fixture.request_id, context={'scope': 'room'},
                                      private_detail='Never return this extra detail.',
                                      text='An old unverified answer.', actions=[{'do': 'filter'}])
                status, answer = self.boundary('automatic', fixture)
                self.assertEqual(status, 200)
                self.assertEqual(answer, {'error': 'A fictional refusal.', refused: True,
                                         'actions': [], 'cites': [], 'request_id': fixture.request_id,
                                         'context': {'scope': 'room'}})
                fixture.verifier.assert_not_called()
                self.assertFalse(self.gate.in_flight)


class RemovedExchangeTests(unittest.TestCase):
    setUp = publication_fixtures.TransportTests.setUp

    def test_removed_exchange_does_not_attach_staged_capture_even_with_a_fresh_receipt(self):
        evidence = server.officer_evidence_session()
        validate = evidence.validate
        removed = [False]
        choice = {'source': 'claude', 'model': 'fictional-model', 'effort': 'steady',
                  'display_name': 'Fictional model', 'effort_label': 'Steady'}
        manager = SimpleNamespace(lock=threading.RLock(), generation=0,
                                  providers={'claude': Mock()})
        captured = []
        def runner(*args, **kwargs):
            capture = evidence._officer_self_capture
            base = capture.snapshot
            proposal = {'file': 'SOUL.md',
                        'text': base.texts['SOUL.md'] + "\n## Motet's own notes\n- I am curious.\n",
                        'reason': 'A fictional proposal.', 'conflicts': []}
            self.assertTrue(args[8]('propose_self_change', proposal)['staged'])
            captured.append(capture)
            removed[0] = True
            self.assertEqual(args[8]('room_snapshot', {}), {'status': 'stopped'})
            return {'result': 'Opaque text must not survive.'}
        def check():
            return {'valid': False, 'needs_fallback': True} if removed[0] else validate()
        # The separate private marker must work even if a fresh fallback receipt
        # is later classified supported, rather than relying on its text alone.
        surviving = {'text': 'Fictional surviving records.', 'receipt': {'fixture': 'survivors'}}
        with patch.object(server, 'officer_evidence_session', return_value=evidence), \
                patch.object(server, 'ENGINES', manager), \
                patch.object(evidence, 'validate', side_effect=check), \
                patch.object(server, 'officer_surviving_answer', return_value=surviving), \
                patch.object(engines, 'run_claude', side_effect=runner):
            result = server.officer_exchange(self.turns, None, engine=(choice, 0), history_request_id=str(uuid.uuid4()))
        self.assertEqual(len(captured), 1)
        self.assertTrue(captured[0].stage.items)
        self.assertTrue(result['_self_fallback'])
        self.assertNotIn('_self_capture', result)
        self.assertNotIn('_self_selection', result)
        with patch.object(server, 'officer_publication', return_value={'status': 'supported', 'warnings': [],
                'answer': {'text': result['text'], 'receipt': result['receipt']}}), \
                patch.object(self.service, 'publish', side_effect=AssertionError('No commit after erasure')):
            published = server.officer_publish_answer(result)
        self.assertEqual(published['text'], 'Fictional surviving records.')
        self.assertNotIn('_self_fallback', published)
        self.assertEqual(self.service.snapshot.running_generation, 1)
        self.assertEqual(self.store.active_cards(), [])


if __name__ == '__main__':
    unittest.main()
