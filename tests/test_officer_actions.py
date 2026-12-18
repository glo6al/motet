"""Shared conversation actions with disposable SQLite and scripted native-free tools."""
from contextlib import contextmanager
import copy
import json
from pathlib import Path
import sys
import threading
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch
import uuid

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'src'))
import officer_actions
import officer_messaging as messaging
import test_messaging_admission as fixtures


class ActionTests(unittest.TestCase):
    def setUp(self):
        self.f = fixtures.AdmissionTests()
        self.addCleanup(self.f.doCleanups); self.f.setUp()
        self.store = self.f.store
        self.store._unreserved = lambda column: '1'
        self.f.db.execute('CREATE TABLE asks(id TEXT PRIMARY KEY,user_text TEXT,created REAL,decision TEXT)')
        self.snapshot = dict(entries=[{'id': 'fictional-entry', 'request_id': str(uuid.uuid4()),
                                      'question': 'Fictional earlier question.', 'answer': 'The parser passed.',
                                      'actions': []}],
                             version={'erasure': 0}, digest='a' * 64)
        self.history = SimpleNamespace(lock=threading.RLock(), officer_outcome=Mock(),
            officer_conversation=Mock(side_effect=lambda *a, **k: copy.deepcopy(self.snapshot)))
        self.other = 'x:' + str(uuid.uuid4())
        self.targets = {'Atlas': self.f.agent, 'Bram': self.other, self.f.agent: self.f.agent, self.other: self.other}
        def resolve(name, **kwargs):
            return self.targets.get(name), 'b' * 64, None
        self.runtime = SimpleNamespace(MESSAGING=self.store, HISTORY=self.history, AGENTS=self.f.agents,
            MESSAGING_WHY='Messaging unavailable.', OFFICER_CONTEXT_CHANGED='Conversation changed.',
            history_private=lambda value: value,
            officer_context_fence=lambda: dict(identity='fictional-boot', erasure=0),
            officer_message_target=Mock(side_effect=resolve), officer_last_unsent=Mock(return_value=None),
            officer_record_unsent=Mock())
        self.store._prepare_directory_owner = lambda *a, **k: (self.f.agents, {})
        self.store._check_directory_owner = lambda *a: None
        self.store.snapshot = lambda: dict(requests=self.store._rows(), controls=[])
        self.scope = dict(scope='room')

    def session(self, **kwargs):
        return officer_actions.Session(self.runtime, kwargs.pop('request_id', str(uuid.uuid4())),
            'Tell him that.', self.scope, self.snapshot, authorized=kwargs.pop('authorized', True), **kwargs)

    def test_default_session_has_no_authority_and_fresh_session_persists_before_sending(self):
        self.assertIn('error', self.session(authorized=False).call('relay_question', {'agent': 'Atlas', 'question': 'The parser passed.'}))
        self.assertEqual(self.f.count('asks'), 0)
        session = self.session()
        write = self.store._write_request
        def inspected(row, *args, **kwargs):
            raw = self.f.db.execute('SELECT decision FROM asks WHERE id=?', (session.request_id,)).fetchone()[0]
            self.assertEqual(json.loads(raw)['question'], 'The parser passed.')
            return write(row, *args, **kwargs)
        self.store._write_request = inspected
        out = session.call('relay_question', {'agent': 'Atlas', 'question': 'The parser passed.'})
        self.assertEqual(out['messages'][0]['question'], 'The parser passed.')
        decision = json.loads(self.f.db.execute('SELECT decision FROM asks').fetchone()[0])
        self.assertEqual(decision['context_fence'], dict(identity='fictional-boot', erasure=0))
        recorded = self.history.officer_outcome.call_args.args[0]
        self.assertEqual((recorded['name'], recorded['question']), ('Sample', 'The parser passed.'))

    def test_attachment_refreshes_delivery_without_recording_an_old_queued_status(self):
        session = self.session()
        first = session.call('relay_question', {'agent': 'Atlas', 'question': 'The parser passed.'})
        row = dict(first['messages'][0], state='answered', reply='Confirmed.')
        self.store.snapshot = lambda: dict(requests=[row], controls=[])
        self.history.officer_outcome.reset_mock()
        attached = session.attach({'error': 'Model answer unavailable.'})
        self.assertEqual(attached['messages'][0]['state'], 'answered')
        self.history.officer_outcome.assert_called_once_with(row, 'message')

    def test_receipt_lookup_failure_is_unknown_and_never_runs_an_action(self):
        session = self.session()
        accepted = session.call('relay_question', {'agent': 'Atlas', 'question': 'The parser passed.'})
        self.assertEqual(officer_actions.receipts(self.runtime, session.request_id, report_status=True)['receipt_status'], 'available')
        self.store.owner_action = Mock(side_effect=AssertionError('Receipt lookup cannot act'))
        snapshot = self.store.snapshot
        self.store.snapshot = Mock(side_effect=OSError('Fictional unavailable ledger'))
        try:
            failed = officer_actions.receipts(self.runtime, session.request_id, report_status=True)
            self.assertEqual(failed, {'receipt_status': 'unavailable'})
        finally:
            self.store.snapshot = snapshot
        self.store.owner_action.assert_not_called()
        self.assertEqual(len(accepted['messages']), 1)

    def test_parallel_tool_calls_use_one_server_permission(self):
        session = self.session(); results = []
        workers = [threading.Thread(target=lambda: results.append(session.call('relay_question',
            {'agent': 'Atlas', 'question': 'The parser passed.'}))) for _ in range(2)]
        for worker in workers: worker.start()
        for worker in workers: worker.join(5); self.assertFalse(worker.is_alive())
        self.assertEqual(sum('messages' in result for result in results), 1)
        self.assertEqual(sum('error' in result for result in results), 1)
        self.assertEqual(self.f.count('requests'), 1)

    def test_managed_receipt_snapshot_failure_does_not_prove_no_action(self):
        decision = dict(kind='relay', agent='c:11111111-1111-4111-8111-111111111111', question='Check the fictional parser.')
        with patch.object(self.store, 'snapshot', return_value=dict(requests=[], controls=[], managed_error='Fictional unavailable store.')):
            result = officer_actions.receipts(self.runtime, 'fictional-request', decision, report_status=True)
        self.assertEqual(result, {'receipt_status': 'unavailable'})
        self.assertEqual(self.f.count('requests'), 0)

    def test_retained_receipt_replay_keeps_the_original_decision_and_bypasses_new_admission(self):
        first = self.session()
        out = first.call('relay_question', {'agent': 'Atlas', 'question': 'The parser passed.'})
        self.snapshot['digest'] = 'c' * 64
        replay = self.session(request_id=first.request_id)
        self.runtime.officer_message_target.side_effect = AssertionError('Replay resolved another target')
        replay.admission = lambda: self.fail('Retained receipt entered new admission')
        result = replay.call('relay_question', {'agent': 'Bram', 'question': 'Different words.'})
        self.assertEqual(result['messages'], out['messages'])
        self.assertEqual(self.f.count('requests'), 1)

    def test_claude_steer_stays_a_message_with_the_model_written_words(self):
        agent = 'c:' + str(uuid.uuid4())
        self.targets['Atlas'] = agent
        self.f.agents[agent] = dict(runtime='Claude', name='Atlas')
        out = self.session().call('steer_agent', {'agent': 'Atlas', 'instruction': 'Inspect the fictional parser.'})
        self.assertEqual((out['messages'][0]['agent'], out['messages'][0]['question']),
                         (agent, 'Inspect the fictional parser.'))

    def test_erased_conversation_refuses_at_real_queue_commit_and_receipt_survives_model_failure(self):
        session = self.session(); self.snapshot['version']['erasure'] += 1
        out = session.call('relay_question', {'agent': 'Atlas', 'question': 'The parser passed.'})
        self.assertEqual(out['delivery'], 'not_submitted')
        self.assertEqual(self.f.count('requests'), 0)
        self.assertEqual(session.attach({'error': 'Model timed out.'})['delivery'], 'not_submitted')
        self.runtime.officer_record_unsent.assert_not_called()
        self.history.officer_outcome.assert_not_called()

    def test_delivery_update_and_second_window_finish_do_not_refuse_real_queue_commit(self):
        action = dict(kind='message', request_id=str(uuid.uuid4()), agent=self.other,
                      name='Bram', text='The parser passed.', outcome='queued', observed_at='earlier')
        self.snapshot['entries'][0]['actions'] = [action]
        session = self.session()
        self.snapshot['entries'][0]['updated_at'] = 'later'
        action.update(outcome='answered', observed_at='later', observation_status='recorded')
        self.snapshot['entries'].append(dict(id='second-window', request_id=str(uuid.uuid4()),
            question='Another question.', answer='Another answer.', actions=[]))
        self.snapshot['digest'] = 'd' * 64
        out = session.call('relay_question', {'agent': 'Atlas', 'question': 'The parser passed.'})
        self.assertIn('messages', out)
        self.assertEqual(self.f.count('requests'), 1)

    def test_success_receipt_and_post_commit_lost_response_survive_host_error(self):
        session = self.session()
        out = session.call('relay_question', {'agent': 'Atlas', 'question': 'The parser passed.'})
        self.assertEqual(session.attach({'error': 'Model failed.'})['messages'], out['messages'])
        other = self.session(); owner_action = self.store.owner_action
        def lost(*args, **kwargs):
            owner_action(*args, **kwargs)
            raise OSError('Fictional lost response')
        self.store.owner_action = lost
        other.call('relay_question', {'agent': 'Atlas', 'question': 'Another fictional result.'})
        recovered = other.attach({'error': 'Model failed.'})
        self.assertEqual(recovered['messages'][0]['request_id'], other.request_id)

    def test_erasure_before_session_construction_cannot_make_old_text_retryable(self):
        original = copy.deepcopy(self.snapshot)
        self.snapshot['digest'] = 'c' * 64
        self.snapshot['version']['erasure'] = 1
        self.runtime.officer_context_fence = lambda: dict(identity='fictional-boot', erasure=1)
        session = officer_actions.Session(self.runtime, str(uuid.uuid4()), 'Send that.', self.scope,
                                           original, authorized=True)
        self.assertEqual(session.fence['erasure'], 1)
        self.assertEqual(session.conversation['version']['erasure'], 0)
        self.store.owner_action = Mock(side_effect=messaging.MessageNotSubmitted(409, 'Fictional offline target.'))
        out = session.call('relay_question', {'agent': 'Atlas', 'question': 'The old fictional result.'})
        self.assertEqual(out['delivery'], 'not_submitted')
        self.runtime.officer_record_unsent.assert_not_called()
        self.assertEqual(self.f.count('requests'), 0)
        self.history.officer_outcome.assert_not_called()

    def test_current_snapshot_still_records_a_proven_refusal_with_its_exact_words(self):
        session = self.session()
        self.store.owner_action = Mock(side_effect=messaging.MessageNotSubmitted(409, 'Fictional offline target.'))
        session.call('relay_question', {'agent': 'Atlas', 'question': 'The fictional result.'})
        recorded = self.history.officer_outcome.call_args.args[0]
        self.assertEqual((recorded['name'], recorded['question'], recorded['state']),
                         ('Sample', 'The fictional result.', 'rejected'))

    def test_loop_and_pass_on_freeze_both_pins_without_current_name_or_phrase_gate(self):
        session = self.session()
        out = session.call('relay_question', {'agent': 'Atlas', 'question': 'Review the parser.',
                                             'then_to': 'Bram', 'loop': True, 'rounds': 3})
        self.assertIn('messages', out)
        decision = json.loads(self.f.db.execute('SELECT decision FROM asks').fetchone()[0])
        self.assertEqual((decision['loop'], decision['rounds']), (True, 3))
        self.assertEqual(decision['then_to']['agent'], self.other)
        self.assertEqual(decision['directory_revision'], 'b' * 64)
        self.assertEqual(decision['then_to']['directory_revision'], 'b' * 64)

    def test_pending_native_result_still_returns_committed_control_receipt(self):
        session = self.session()
        session.used = True
        session.decision = dict(kind='control', action='steer', agent=self.f.agent,
                                instruction='Inspect the fictional parser.')
        row = dict(request_id=session.request_id, agent=self.f.agent, name='Sample',
                   action='steer', instruction='Inspect the fictional parser.', state='sending')
        self.f.db.execute('INSERT INTO controls VALUES (?,?)', (session.request_id, json.dumps(row)))
        self.f.db.commit()
        self.store.snapshot = lambda: dict(requests=[], controls=[json.loads(raw)
            for raw, in self.f.db.execute('SELECT data FROM controls')])
        self.store.owner_action = Mock(side_effect=AssertionError('Receipt lookup must not execute'))
        out = session.attach({'error': 'Model timed out.'})
        self.assertEqual(out['controls'], [row])
        self.history.officer_outcome.assert_called_once_with(row, 'control')
        self.store.owner_action.assert_not_called()

    def test_retry_uses_recorded_target_text_and_existing_commit_callback(self):
        self.runtime.officer_last_unsent.return_value = dict(agent=self.f.agent, name='Atlas',
            question='Recorded fictional message.', request_id=str(uuid.uuid4()))
        calls = []
        @contextmanager
        def retry(ident, decision):
            calls.append((ident, decision['question']))
            yield
        self.runtime.officer_retry_admission = retry
        session = self.session()
        out = session.call('retry_unsent', {})
        self.assertEqual(out['messages'][0]['question'], 'Recorded fictional message.')
        self.assertEqual(calls, [(session.request_id, 'Recorded fictional message.')])

    def test_receipt_recovery_rejects_collisions_and_foreign_origins(self):
        for control in (False, True):
            session = self.session(); session.used = True
            session.decision = (dict(kind='control', action='steer', agent=self.f.agent, instruction='Check the parser.')
                                if control else dict(kind='relay', agent=self.f.agent, question='Check the parser.'))
            row = dict(request_id=session.request_id, agent=self.f.agent, name='Sample', state='sending', author='motet')
            row.update(action='steer', instruction='Check the parser.') if control else row.update(question='Check the parser.')
            changes = [dict(agent=self.other), dict(origin='peer'), dict(author='owner'),
                       {'instruction' if control else 'question': 'Different text.'}]
            if control:
                changes.append(dict(action='interrupt'))
            for change in changes:
                with self.subTest(control=control, change=change):
                    self.history.officer_outcome.reset_mock()
                    other = dict(row, **change)
                    self.store.snapshot = lambda: dict(requests=[] if control else [other], controls=[other] if control else [])
                    out = session.attach({'error': 'Fictional identifier collision.'})
                    self.assertNotIn('messages', out); self.assertNotIn('controls', out)
                    self.history.officer_outcome.assert_not_called()
            self.store.snapshot = lambda: dict(requests=[row] if control else [], controls=[] if control else [row])
            out = session.attach({'error': 'Fictional identifier collision.'})
            self.assertNotIn('messages', out); self.assertNotIn('controls', out)

    def test_invalid_tool_shapes_never_queue_and_do_not_allow_a_second_action(self):
        for name, inp in (('relay_question', {'agent': 'Atlas', 'question': 'Check.', 'loop': 'yes'}),
                          ('relay_question', {'agent': 'Atlas', 'question': 'Check.', 'needs_context': True}),
                          ('retry_unsent', {'agent': 'Atlas'}), ('interrupt_agent', {'agent': None})):
            with self.subTest(name=name):
                session = self.session(); self.assertIn('text', session.call(name, inp))
                self.assertIn('error', session.call('relay_question', {'agent': 'Atlas', 'question': 'Check.'}))
        self.assertEqual(self.f.count('requests'), 0)


if __name__ == '__main__':
    unittest.main()
