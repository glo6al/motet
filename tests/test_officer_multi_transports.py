"""Additional recipients through existing real stores and fake provider fixtures."""
import os
from pathlib import Path
import sys
from types import SimpleNamespace
import unittest
import uuid

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'src'))
import officer_actions
import officer_conversation
import officer_messaging as messaging
import test_owner_admission_routes as routes


class MultiTransportTests(unittest.TestCase):
    def group(self, store, agent, metadata, revision=None):
        store.available = store.codex_available = True
        missing = 'x:' + str(uuid.uuid4())
        agents = {missing: dict(runtime='Codex', name='Absent'), agent: metadata}
        runtime = SimpleNamespace(MESSAGING=store, HISTORY=None, AGENTS=agents,
            MESSAGING_WHY='Fictional messaging unavailable.', OFFICER_CONTEXT_CHANGED='Fictional context changed.',
            officer_context_fence=lambda: {}, history_private=lambda row: row)
        runtime.officer_message_target = lambda name, **kwargs: (
            (missing, None, None) if name == 'Absent' else (agent, revision, None))
        parent = str(uuid.uuid4())
        session = officer_actions.Session(runtime, parent, 'Tell both fictional chats.', {'scope': 'room'},
            officer_conversation.read_snapshot(None, {'scope': 'room'}, parent), authorized=True)
        question = 'Review the fictional orchard together.'
        result = session.call('relay_question', dict(agent='Absent', question='A fictional unavailable request.',
            also=[dict(agent=metadata['name'], question=question)]))
        identity = str(uuid.uuid5(uuid.UUID(parent), 'motet-also:1'))
        self.assertEqual([(row['request_id'], row['agent'], row['question'], row['author']) for row in result['messages']],
                         [(identity, agent, question, 'motet')])
        self.assertEqual([(row['agent'], row['state']) for row in result['not_sent']], [(missing, 'rejected')])
        self.assertEqual(result['messages'][0]['parent_request_id'], parent)
        envelope = messaging.envelope(identity, question, version=3, author='motet')
        row = next(row for row in store._rows() if row['request_id'] == identity)
        self.assertEqual((row['agent'], row['question'], row['author'], row['envelope']),
                         (agent, question, 'motet', envelope))
        replay = officer_actions.Session(runtime, parent, session.user_text, session.scope, session.conversation, authorized=True)
        replayed = replay.call('relay_question', {})
        self.assertEqual([row['request_id'] for row in replayed['messages']], [identity])
        self.assertEqual(len(store._rows()), 1)
        return identity, envelope

    @unittest.skipIf(os.name == 'nt', 'Existing Codex fixture uses POSIX transcript identity')
    def test_additional_codex_recipient_uses_real_owner_queue_and_fake_cli_capture(self):
        with routes.fixture(routes.codex_fixture.MessagingTests) as f:
            f.store.cli = str(Path(f.temp.name) / 'fictional-codex')
            identity, envelope = self.group(f.store, f.agent, dict(runtime='Codex', name='Atlas'))
            launched = f.tick()
            self.assertEqual(launched.call_args.args[0],
                [f.store.cli, 'queue', '--thread', f.ident, '--message', envelope])
            f.user(text=envelope)
            f.answer(text='WATCH_REPLY ' + identity + '\nFictional complete answer.')
            f.tick()
            row = next(row for row in f.store.snapshot()['requests'] if row['request_id'] == identity)
            self.assertEqual((row['state'], row['reply']), ('answered', 'Fictional complete answer.'))

    def test_additional_claude_recipient_uses_real_owner_queue_and_plugin_claim(self):
        with routes.fixture(routes.claude_fixture.ClaudePeerBackendTests) as f:
            f.setup_global()
            identity, envelope = self.group(f.store, f.aid, dict(runtime='Claude', name='Brook', cwd=f.project))
            status, polled = f.global_poll(f.body['client_id'])
            self.assertEqual(status, 200)
            claim = polled['claim']
            self.assertEqual((claim['request_id'], claim['envelope']), (identity, envelope))
            self.assertEqual(f.event(claim, answer='WATCH_REPLY ' + identity + '\nFictional complete answer.')[0], 200)
            row = next(row for row in f.store.snapshot()['requests'] if row['request_id'] == identity)
            self.assertEqual((row['state'], row['reply']), ('answered', 'Fictional complete answer.'))

    def test_additional_antigravity_recipient_uses_real_owner_queue_and_helper_capture(self):
        with routes.fixture(routes.antigravity_fixture.AntigravityMessagesTests) as f:
            identity, envelope = self.group(f.store, f.target['agent_id'],
                dict(runtime='Antigravity', name='Cedar', cwd=str(f.f.project)), f.target['identity_revision'])
            claim = f.claim(identity)
            self.assertEqual(claim['envelope'], envelope)
            f.bound(claim)
            f.answer(identity, 'Fictional complete answer.')
            f.service.tick()
            self.assertEqual((f.row(identity)['state'], f.row(identity)['reply']),
                             ('answered', 'Fictional complete answer.'))


if __name__ == '__main__':
    unittest.main()
