"""Ordinary questions avoid managed writers; pending outcomes settle first."""
import sys
from pathlib import Path
import unittest
import uuid
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'src'))
import motet_self
import motet_self_history as history
import officer_self_staging
from officer_self_store import StoreError
import server
import test_officer_self_publication as fixtures


class IdlePathTests(unittest.TestCase):
    def setUp(self):
        self.fixture = fixtures.PublicationTests('runTest')
        self.fixture.setUp()
        self.addCleanup(self.fixture.doCleanups)
        self.service = self.fixture.service

    def ask(self):
        return server.officer_ask([{'role': 'user', 'content': 'An ordinary fictional question.'}], request_id=str(uuid.uuid4()))

    def test_ordinary_questions_empty_stages_and_unknown_request_replays_do_not_read_history_or_take_writer_locks(self):
        stage = officer_self_staging.Stage(self.service.snapshot, str(uuid.uuid4()))
        with patch.object(motet_self, '_writer', side_effect=AssertionError('Idle writer lock')), \
                patch.object(motet_self, '_committed_records', side_effect=AssertionError('Idle history scan')), \
                patch.object(self.service, 'recover', side_effect=AssertionError('Idle recovery')), \
                patch.object(server, '_officer_ask_live', return_value={'text': 'The confirmed ordinary answer.'}):
            self.assertEqual(self.ask()['text'], 'The confirmed ordinary answer.')
            self.assertEqual(self.ask()['text'], 'The confirmed ordinary answer.')
            self.assertIsNone(self.service.replay_request(str(uuid.uuid4())))
            with patch.object(self.service, 'replay_request', side_effect=AssertionError('Empty stage replay')):
                self.assertEqual(self.service.publish(stage), {})

    def test_pending_recovery_runs_once_before_the_next_answer_then_returns_to_idle(self):
        self.service._recovery_pending = True
        def answer(*args, **kwargs):
            self.assertFalse(self.service._recovery_pending)
            return {'text': 'The confirmed answer after settlement.'}
        with patch.object(self.service, 'recover', wraps=self.service.recover) as recover, \
                patch.object(motet_self, '_writer', wraps=motet_self._writer) as writer, \
                patch.object(server, '_officer_ask_live', side_effect=answer):
            self.assertEqual(self.ask()['text'], 'The confirmed answer after settlement.')
            self.assertEqual(self.ask()['text'], 'The confirmed answer after settlement.')
        self.assertEqual(recover.call_count, 1)
        self.assertEqual(writer.call_count, 1)

    def test_known_request_replay_uses_verified_settlement_index_without_a_history_scan(self):
        capture = self.fixture.staged()
        result = self.fixture.publish(capture)
        self.assertEqual(result['self_change']['generation'], 2)
        with patch.object(self.service.store, 'replay', return_value=None), \
                patch.object(motet_self, '_committed_records', side_effect=AssertionError('Replay history scan')), \
                patch.object(motet_self, '_writer', side_effect=AssertionError('Replay writer')):
            replay = self.service.replay_request(capture.stage.request_id)
        self.assertEqual(replay['self_change']['generation'], 2)
        self.assertEqual(replay['self_change']['request_id'], capture.stage.request_id)

    def test_real_uncertain_apply_is_settled_before_the_next_ordinary_answer(self):
        card = self.fixture.card()
        with patch.object(motet_self, '_marker', side_effect=history.SelfError('Fictional post-checkpoint failure.')):
            with self.assertRaises(StoreError) as refusal:
                self.service.apply(card['id'], card['sha256'], str(uuid.uuid4()))
        self.assertEqual(refusal.exception.status, 503)
        self.assertTrue(self.service._recovery_pending)
        self.assertEqual(self.service.store.get(card['id'])['status'], 'applying')
        def answer(*args, **kwargs):
            self.assertEqual(self.service.snapshot.running_generation, 2)
            self.assertEqual(self.service.snapshot.texts['RULES.md'], card['text'])
            self.assertEqual(self.service.store.get(card['id'])['status'], 'applied')
            return {'text': 'The next ordinary answer uses settled instructions.'}
        with patch.object(server, '_officer_ask_live', side_effect=answer):
            self.assertEqual(self.ask()['text'], 'The next ordinary answer uses settled instructions.')
        self.assertFalse(self.service._recovery_pending)

    def test_pending_recovery_precedes_final_publication_even_without_staged_items(self):
        capture = server.officer_answer_capture(str(uuid.uuid4()))
        self.assertFalse(capture.stage.items)
        self.service._recovery_pending = True
        with patch.object(self.service, 'recover', wraps=self.service.recover) as recover, \
                patch.object(motet_self, '_writer', wraps=motet_self._writer) as writer, \
                patch.object(server, 'officer_publication', side_effect=self.fixture.verified):
            result = server.officer_publish_answer(self.fixture.result(capture))
        self.assertEqual(result['text'], 'A fictional source-checked answer.')
        self.assertFalse(self.service._recovery_pending)
        self.assertEqual(recover.call_count, 1)
        self.assertEqual(writer.call_count, 1)
        self.assertNotIn('self_change', result)


if __name__ == '__main__':
    unittest.main()
