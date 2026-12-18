"""Suspension fences the answering loop before preparation, tools or answer holds."""
import json
from pathlib import Path
import sys
import threading
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'src'))
import server


class SelfServerTests(unittest.TestCase):
    def setUp(self):
        self.snapshot = SimpleNamespace(state='suspended')
        self.manager = SimpleNamespace(choice={'source': 'claude'}, generation=1, lock=threading.RLock(),
                                       pending_question=None, stops={}, prepare=Mock(), set_question=Mock(), claim_question=Mock())
        self.settings = patch.multiple(server, SELF_SNAPSHOT=self.snapshot, ENGINE_CHOICE={'source': 'claude'},
                                       ENGINES=self.manager, OFFICER_KEY='', LEGACY_CATALOG=None)
        self.settings.start(); self.addCleanup(self.settings.stop)
        self.turns = [{'role': 'user', 'content': 'What happened?'}]

    def assert_refused(self, out):
        self.assertEqual(out, {'error': "Motet's self files can't be read. Run motet_self.py check.", 'self_suspended': True})
        self.manager.prepare.assert_not_called(); self.manager.set_question.assert_not_called()
        self.assertIsNone(self.manager.pending_question)

    def test_subscription_refuses_before_unavailable_prepare_and_hold(self):
        self.manager.prepare.side_effect = AssertionError('No engine preparation while suspended')
        self.assert_refused(server._officer_ask_live(self.turns, request_id='fictional-request'))

    def test_resumed_subscription_hits_same_gate(self):
        self.assert_refused(server._officer_ask_live(self.turns, expected_engine_generation=1, resume_history={}))

    def test_resuming_cannot_claim_or_clear_existing_hold(self):
        self.assert_refused(server.engine_resume_question(self.manager, {'turns': self.turns}, 1))
        self.manager.claim_question.assert_not_called()

    def test_owner_action_permission_cannot_bypass_suspension(self):
        session = Mock(authorized=True)
        turns = [{'role': 'user', 'content': 'Tell Atlas to inspect the fictional parser.'}]
        with patch.object(server, 'officer_exchange', side_effect=AssertionError('No suspended answering loop')):
            self.assert_refused(server._officer_ask_live(turns, request_id='fictional-request',
                _owner_actions={'authorized': True, 'session': session}))
        session.call.assert_not_called()

    def test_selected_api_unavailable_cannot_hold_while_suspended(self):
        self.manager.choice = {'source': 'api'}
        self.manager.prepare.side_effect = AssertionError('No API preparation before the suspension gate')
        with patch.object(server, 'ENGINE_CHOICE', {'source': 'api'}):
            self.assert_refused(server._officer_ask_live(self.turns, request_id='fictional-request'))
            self.assert_refused(server._officer_ask_live(self.turns, expected_engine_generation=1, resume_history={}))
            self.assert_refused(server._officer_ask_live(
                [{'role': 'user', 'content': 'Tell Atlas to inspect the fictional parser.'}], request_id='fictional-request'))

    def test_api_answer_and_message_requests_share_the_suspension_gate(self):
        with patch.multiple(server, ENGINE_CHOICE=None, ENGINES=None), \
             patch.object(server, 'officer_routing_snapshot', return_value=SimpleNamespace(automatic=False)), \
             patch.object(server, 'officer_exchange', side_effect=AssertionError('No stage exchange')):
            for text in ('What happened?', 'Tell Atlas to inspect the fictional parser.'):
                with self.subTest(text=text):
                    self.assertTrue(server._officer_ask_live(
                        [{'role': 'user', 'content': text}], request_id='fictional-request')['self_suspended'])

    def test_direct_exchange_cannot_bypass_gate(self):
        call = Mock(side_effect=AssertionError('No stage model'))
        self.assertTrue(server.officer_exchange(self.turns, call, model_snapshot=('fictional', False))['self_suspended'])
        call.assert_not_called()

    def test_active_request_uses_exact_pinned_bundle(self):
        bundle = object()
        with patch.object(server, 'SELF_SNAPSHOT', SimpleNamespace(state='active', bundle=bundle)), \
             patch.object(server, 'load_instructions', side_effect=AssertionError('No legacy fallback')):
            self.assertIs(server.request_instructions(), bundle)

    def test_status_exposes_snapshot_without_switching(self):
        status = dict(state='active', reason='', running_generation=1, waiting_generation=2)
        with patch.object(server, 'SELF_SNAPSHOT', SimpleNamespace(state='active', status=lambda:dict(status))), \
             patch.object(self.manager, 'view', return_value={'choice': {'source': 'claude'}}, create=True):
            self.assertEqual(server.engine_view()['self'], status)


if __name__ == '__main__': unittest.main()
