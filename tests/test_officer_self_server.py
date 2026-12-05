"""Suspension is after dispatch and before engine preparation or answer holds."""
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
        self.dispatch = patch.object(server, 'officer_dispatch', return_value=None)
        self.dispatch.start(); self.addCleanup(self.dispatch.stop)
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

    def test_tell_dispatch_still_returns_before_suspension(self):
        with patch.object(server, 'officer_dispatch', return_value={'text': 'Fictional delivery result'}) as dispatch:
            out = server._officer_ask_live(self.turns, request_id='fictional-request')
        self.assertEqual(out['text'], 'Fictional delivery result'); dispatch.assert_called_once()
        self.manager.prepare.assert_not_called()

    def test_selected_api_unavailable_cannot_hold_while_suspended(self):
        self.manager.choice = {'source': 'api'}
        self.manager.prepare.side_effect = AssertionError('No API preparation before the suspension gate')
        with patch.object(server, 'ENGINE_CHOICE', {'source': 'api'}):
            self.assert_refused(server._officer_ask_live(self.turns, request_id='fictional-request'))
            self.assert_refused(server._officer_ask_live(self.turns, expected_engine_generation=1, resume_history={}))
        with patch.object(server, 'ENGINE_CHOICE', {'source': 'api'}), \
             patch.object(server, 'officer_dispatch', return_value={'text': 'Fictional API delivery'}):
            self.assertEqual(server._officer_ask_live(self.turns, request_id='fictional-request')['text'], 'Fictional API delivery')

    def test_api_gate_and_tell_routing(self):
        with patch.multiple(server, ENGINE_CHOICE=None, ENGINES=None), \
             patch.object(server, 'officer_routing_snapshot', return_value=SimpleNamespace(automatic=False)), \
             patch.object(server, 'officer_dispatch_request', return_value=None), \
             patch.object(server, 'officer_exchange', side_effect=AssertionError('No stage exchange')):
            self.assertTrue(server._officer_ask_live(self.turns, request_id='fictional-request')['self_suspended'])
        with patch.multiple(server, ENGINE_CHOICE=None, ENGINES=None), \
             patch.object(server, 'officer_routing_snapshot', return_value=SimpleNamespace(automatic=False)), \
             patch.object(server, 'officer_dispatch_request', return_value={'text': 'Fictional sent result'}):
            self.assertEqual(server._officer_ask_live(self.turns, request_id='fictional-request')['text'], 'Fictional sent result')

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
