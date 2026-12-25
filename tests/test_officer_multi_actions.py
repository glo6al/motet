"""One saved action, several exact fictional recipients, and no provider programs."""
import copy
from contextlib import contextmanager
import json
import sqlite3
from pathlib import Path
import sys
import threading
from types import SimpleNamespace
import unittest
import uuid
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'src'))
import officer_actions as actions
from officer_action_ids import message_plan, parent_for_row
import officer_conversation
from officer_messaging import MessagingError, MessageNotSubmitted
import test_attachments_owner_guards as fixture


def uid(): return str(uuid.uuid4())


class MultiActionTests(unittest.TestCase):
    def setUp(self):
        self.f = fixture.MessagingGuardTests(methodName='runTest'); self.f.setUp()
        self.addCleanup(self.f.doCleanups)
        self.store = self.f.store
        self.names = {'Atlas': 'x:' + uid(), 'Brook': 'c:' + uid(), 'Cedar': 'a:' + uid()}
        self.agents = {agent: dict(name=name, runtime=kind) for (name, agent), kind in zip(self.names.items(), ('Codex', 'Claude', 'Antigravity'))}
        self.calls, self.outcomes = [], []
        self.runtime = SimpleNamespace(MESSAGING=self.store, HISTORY=None, AGENTS=self.agents,
            MESSAGING_WHY='Fictional messaging unavailable.', OFFICER_CONTEXT_CHANGED='Fictional earlier conversation changed.',
            officer_context_fence=lambda: {}, officer_last_unsent=lambda **kwargs: None,
            history_private=lambda row: copy.deepcopy(row))
        def resolve(name, **kwargs):
            if name == 'Ambiguous': return None, None, 'Two fictional chats match.'
            agent = self.names.get(name, name if name in self.agents else None)
            return agent, None, None if agent else 'Please name one fictional chat.'
        self.runtime.officer_message_target = resolve
        self.store.owner_action = self.queue

    def queue(self, action, agent, question, identity, agents, *, author, admission, **kwargs):
        self.calls.append((agent, question, identity, kwargs))
        with admission(), self.store.lock, self.store.db:
            row = dict(request_id=identity, agent=agent, name=agents[agent]['name'], question=question,
                       author=author, state='sending', reply='', error='', created=1)
            self.store.db.execute('INSERT INTO requests VALUES (?,?)', (identity, json.dumps(row)))
        return row

    def session(self, identity=None):
        identity = identity or uid()
        scope = {'scope': 'room'}
        return actions.Session(self.runtime, identity, 'Send the fictional work.', scope,
            officer_conversation.read_snapshot(self.runtime.HISTORY, scope, identity), authorized=True)

    def request(self):
        return dict(agent='Atlas', question='Build the fictional orchard.', also=[
            dict(agent='Brook', question='Review the fictional orchard.'),
            dict(agent='Cedar', question='Test the fictional orchard.')])

    def test_three_provider_kinds_have_distinct_bound_ids_and_receipts(self):
        session = self.session(); result = session.call('relay_question', self.request())
        plan = message_plan(session.request_id, session.decision)
        self.assertEqual([row['request_id'] for row in result['messages']], [row['request_id'] for row in plan])
        self.assertEqual([call[0] for call in self.calls], list(self.names.values()))
        self.assertTrue(all(row['author'] == 'motet' for row in result['messages']))
        self.assertFalse(session.decision['ordinary_send'])
        self.assertEqual(plan[1]['request_id'], str(uuid.uuid5(uuid.UUID(session.request_id), 'motet-also:1')))
        self.assertEqual(plan[2]['request_id'], str(uuid.uuid5(uuid.UUID(session.request_id), 'motet-also:2')))
        for number, row in enumerate(result['messages']):
            self.assertEqual(parent_for_row(self.store.db, row), session.request_id)
            if number: self.assertEqual((row['parent_request_id'], row['chain_step']), (session.request_id, number))
        self.assertEqual(actions.receipts(self.runtime, session.request_id)['messages'], result['messages'])

    def test_whole_plan_is_validated_before_any_send(self):
        invalid = [dict(question=''), dict(question='x' * 2001), dict(also=[]), dict(also=[dict(agent='Missing', question='Text')]),
                   dict(also=[dict(agent='Ambiguous', question='Text')]),
                   dict(also=[dict(agent='Atlas', question='Text')]),
                   dict(also=[dict(agent=self.names['Atlas'], question='Text')]),
                   dict(also=[dict(agent='Brook', question='')]),
                   dict(also=[dict(agent='Brook', question='Text', extra='bad')]),
                   dict(also=[dict(agent='Brook', question='Text')] * 5), dict(loop=False), dict(then_to='')]
        for change in invalid:
            request = self.request(); request.update(change)
            with self.subTest(change=change):
                result = self.session().call('relay_question', request)
                self.assertFalse(result.get('messages'))
                self.assertEqual(self.calls, [])
        request = self.request(); request['question'] = '😀' * 1000
        request['also'] = [dict(agent='Brook', question='😀' * 1000), dict(agent='Cedar', question='😀' * 1000)]
        result = self.session().call('relay_question', request)
        self.assertEqual(result['text'], 'That is too much text for one request. Send it in two.')
        self.assertEqual(self.calls, [])

    def test_one_recipient_refusal_keeps_later_send_and_rejection_binding(self):
        original = self.queue
        def queue(action, agent, *args, **kwargs):
            if agent == self.names['Brook']:
                self.calls.append((agent,))
                raise MessageNotSubmitted(503, 'Fictional chat is busy.')
            return original(action, agent, *args, **kwargs)
        self.store.owner_action = queue
        session = self.session(); result = session.call('relay_question', self.request())
        self.assertEqual([row['agent'] for row in result['messages']], [self.names['Atlas'], self.names['Cedar']])
        self.assertEqual([(row['name'], row['error'], row['state']) for row in result['not_sent']], [('Brook', 'Fictional chat is busy.', 'rejected')])
        self.assertEqual(result['not_sent'][0]['request_id'], message_plan(session.request_id, session.decision)[1]['request_id'])

    def test_shared_limit_and_storage_failure_stop_the_remaining_recipients(self):
        for failure in (MessagingError(429, 'Too many messages were submitted in the last minute. No new message was sent.'),
                        MessageNotSubmitted(503, 'Motet could not check the message queue for Atlas, so nothing was sent.'),
                        OSError('Fictional storage unavailable.')):
            self.calls.clear()
            def queue(*args, **kwargs):
                self.calls.append(args)
                raise failure
            self.store.owner_action = queue
            result = self.session().call('relay_question', self.request())
            self.assertEqual(len(self.calls), 1)
            self.assertEqual(len(result['not_sent']), 3)
            self.assertTrue(all(row['error'] == str(failure) for row in result['not_sent'][1:]))
            self.assertEqual(result['not_sent'][0]['state'], 'unknown' if isinstance(failure, OSError) else 'rejected')

    def test_managed_status_failure_after_write_is_unknown_on_first_answer_and_replay(self):
        self.runtime.HISTORY = SimpleNamespace(lock=threading.RLock(),
            officer_outcome=lambda row, kind: self.outcomes.append(row),
            officer_conversation=lambda *args, **kwargs: dict(entries=[], version=None, digest=None))
        original_queue, original_snapshot = self.queue, self.store.snapshot
        def queue(action, agent, *args, **kwargs):
            result = original_queue(action, agent, *args, **kwargs)
            if agent == self.names['Brook']:
                raise MessagingError(503, 'Managed Claude state is unavailable; recovery is required.')
            return result
        def snapshot():
            result = original_snapshot()
            result['requests'] = [row for row in result['requests'] if row['agent'] != self.names['Brook']]
            result['managed_error'] = 'Managed Claude state is unavailable; recovery is required.'
            return result
        self.store.owner_action = queue
        with patch.object(self.store, 'snapshot', side_effect=snapshot):
            session = self.session(); result = session.call('relay_question', self.request())
            self.assertEqual([row['agent'] for row in result['messages']], [self.names['Atlas']])
            self.assertEqual([(row['agent'], row['state']) for row in result['not_sent']],
                [(self.names['Brook'], 'unknown'), (self.names['Cedar'], 'rejected')])
            self.assertEqual(len(self.calls), 2)
            plan = message_plan(session.request_id, session.decision)
            self.assertIsNotNone(self.store.db.execute('SELECT 1 FROM requests WHERE id=?', (plan[1]['request_id'],)).fetchone())
            self.calls.clear()
            replay = self.session(session.request_id).call('relay_question', self.request())
        self.assertEqual(self.calls, [])
        self.assertFalse(any(row['agent'] == self.names['Brook'] for row in self.outcomes))
        self.assertEqual([(row['agent'], row['state']) for row in replay['not_sent']],
            [(self.names['Brook'], 'unknown'), (self.names['Cedar'], 'rejected')])

    def test_untyped_sending_errors_report_current_unknown_and_remaining_not_sent(self):
        for error in (OSError('Fictional I/O error.'), sqlite3.OperationalError('Fictional SQL error.'),
                      ValueError('Fictional guard error.'), KeyError('fictional-field'), TypeError('Fictional type error.')):
            with self.subTest(error=type(error).__name__):
                self.calls.clear()
                def queue(*args, **kwargs):
                    self.calls.append(args)
                    raise error
                self.store.owner_action = queue
                result = self.session().call('relay_question', self.request())
                self.assertEqual(len(self.calls), 1)
                self.assertEqual([row['state'] for row in result['not_sent']], ['unknown', 'rejected', 'rejected'])
                self.assertEqual(result['not_sent'][0]['error'], 'Question status could not be confirmed. Check its status before asking again; nothing was automatically resent.')

    def test_stale_conversation_does_not_record_group_rejections(self):
        generation = [0]
        history = SimpleNamespace(lock=threading.RLock(), officer_outcome=lambda row, kind: self.outcomes.append(row),
            officer_conversation=lambda *args, **kwargs: dict(entries=[], version={'store': 'fictional-window', 'erasure': generation[0]}, digest=None))
        self.runtime.HISTORY = history
        def stale(*args, **kwargs):
            generation[0] += 1
            raise MessageNotSubmitted(409, self.runtime.OFFICER_CONTEXT_CHANGED)
        self.store.owner_action = stale
        result = self.session().call('relay_question', self.request())
        self.assertEqual(len(result['not_sent']), 3)
        self.assertEqual(self.outcomes, [])

    def test_saved_partial_plan_is_never_submitted_again_even_if_only_child_exists(self):
        session = self.session(); decision = session._decision('relay_question', self.request())
        session.decision = decision
        self.store.claim_ask(session.request_id, session.user_text); self.store.decide_ask(session.request_id, decision)
        child = message_plan(session.request_id, decision)[1]
        self.queue('queue', child['agent'], child['question'], child['request_id'], self.agents, author='motet', admission=session.admission)
        self.calls.clear()
        result = self.session(session.request_id).call('relay_question', self.request())
        self.assertEqual(self.calls, [])
        self.assertEqual([row['request_id'] for row in result['messages']], [child['request_id']])
        self.assertEqual(len(result['not_sent']), 2)

    def test_second_action_and_exact_retry_are_not_available_for_the_group(self):
        import server
        session = self.session(); session.call('relay_question', self.request())
        self.assertIn('Only one', session.call('relay_question', self.request())['error'])
        self.runtime.officer_last_unsent = server.officer_last_unsent
        with patch.object(server, 'MESSAGING', self.store):
            retry = self.session().call('retry_unsent', {})
        self.assertFalse(retry.get('messages'))
        self.assertEqual(retry['text'], 'That message is no longer available to retry. Nothing was sent.')
        self.assertEqual(len(self.calls), 3)

    def test_receipts_reject_wrong_child_text_and_report_managed_unavailability_by_id(self):
        session = self.session(); session.call('relay_question', self.request())
        plan = message_plan(session.request_id, session.decision)
        snapshot = self.store.snapshot()
        rows = snapshot['requests']; rows[1]['question'] = 'Wrong fictional text.'
        snapshot['managed_error'] = 'Fictional managed unavailable.'
        with patch.object(self.store, 'snapshot', return_value=snapshot):
            result = actions.receipts(self.runtime, session.request_id, report_status=True)
        self.assertEqual([row['request_id'] for row in result['messages']], [plan[0]['request_id'], plan[2]['request_id']])
        self.assertEqual(result['unavailable_request_ids'], [plan[1]['request_id']])
        self.assertIsNone(parent_for_row(self.store.db, dict(rows[1])))

    def test_record_and_attach_keep_every_recipient_and_rejection(self):
        history = SimpleNamespace(lock=threading.RLock(), officer_outcome=lambda row, kind: self.outcomes.append(row),
            officer_conversation=lambda *args, **kwargs: dict(entries=[], version=None, digest=None))
        self.runtime.HISTORY = history
        original = self.queue
        def queue(action, agent, *args, **kwargs):
            if agent == self.names['Brook']: raise MessagingError(409, 'Fictional per-chat refusal.')
            return original(action, agent, *args, **kwargs)
        self.store.owner_action = queue
        session = self.session(); result = session.call('relay_question', self.request())
        self.assertEqual({row['agent'] for row in self.outcomes}, set(self.names.values()))
        self.assertEqual(next(row['state'] for row in self.outcomes if row['agent'] == self.names['Brook']), 'rejected')
        attached = session.attach({'error': 'Fictional model failed after sending.'})
        self.assertEqual(len(attached['messages']), 2)
        self.assertEqual(attached['not_sent'] if 'not_sent' in attached else result['not_sent'], result['not_sent'])

    def test_replay_managed_unavailability_never_rejects_or_rewrites_that_history_action(self):
        session = self.session(); session.call('relay_question', self.request())
        history = SimpleNamespace(lock=threading.RLock(), officer_outcome=lambda row, kind: self.outcomes.append(row),
            officer_conversation=lambda *args, **kwargs: dict(entries=[], version=None, digest=None))
        self.runtime.HISTORY = history
        snapshot = self.store.snapshot()
        snapshot['requests'] = [row for row in snapshot['requests'] if row['agent'] != self.names['Brook']]
        snapshot['managed_error'] = 'Fictional managed unavailable.'
        self.calls.clear()
        with patch.object(self.store, 'snapshot', return_value=snapshot):
            replay = self.session(session.request_id).call('relay_question', self.request())
        self.assertEqual(self.calls, [])
        self.assertEqual([(row['agent'], row['state']) for row in replay['not_sent']], [(self.names['Brook'], 'unknown')])
        self.assertFalse(any(row['agent'] == self.names['Brook'] for row in self.outcomes))

    def test_damaged_saved_plan_returns_unavailable_even_without_a_store(self):
        decision = dict(kind='relay', agent=self.names['Atlas'], question='Fictional text.', also=[{}])
        identity = uid()
        for store in (self.store, None):
            with self.subTest(store_available=store is not None), patch.object(self.runtime, 'MESSAGING', store):
                result = actions.receipts(self.runtime, identity, decision, report_status=True)
                self.assertEqual(result, {'receipt_status': 'unavailable', 'unavailable_request_ids': []})


if __name__ == '__main__': unittest.main()
