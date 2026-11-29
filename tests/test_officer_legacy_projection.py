"""Legacy room references remain checkable for busy-room structural events."""
import json
import unittest

import test_officer_capabilities as fixtures
from test_officer_capabilities import message, tool
import officer_capabilities
import server


class LegacyProjectionTests(unittest.TestCase):
    def setUp(self):
        self.f = fixtures.OfficerCapabilityTests()
        self.f.setUp()
        self.addCleanup(self.f.tearDown)

    def test_every_rendered_live_kind_has_a_safe_canonical_reference(self):
        kinds = ('run', 'read', 'write', 'edit', 'patch', 'spawn', 'web',
                 'search', 'tool', 'see', 'say', 'ask', 'user', 'perm',
                 'perm_end', 'turn_end', 'turn_start', 'waiting', 'forget', 'result')
        server.AGENTS['x:demo-tallis'] = dict(name='Tallis', runtime='Codex')
        for seq, kind in enumerate(kinds):
            event = dict(seq=seq, agent='x:demo-tallis', kind=kind,
                         text='Fictional activity.', ts=self.f.now)
            self.assertIsNotNone(server.officer_step(event), kind)
            server.LOG.append(event)
        session = server.officer_evidence_session()
        refs = ['live:' + server.BOOT + ':' + str(seq) for seq in range(len(kinds))]
        self.assertTrue(session.prepare_pending_refs(refs)['valid'])
        self.assertEqual(set(session.pending), set(refs))

    def test_structural_projection_omits_permission_and_departed_chat_payloads(self):
        secret = 'FICTIONAL PRIVATE COMMAND OR DELETED MESSAGE'
        events = [dict(seq=seq, agent='x:departed', kind=kind, text=secret,
                       cmd=secret, path='/fictional/private/image.png', data=secret,
                       ts=self.f.now)
                  for seq, kind in enumerate(('perm', 'perm_end', 'waiting', 'forget', 'see'))]
        projected = officer_capabilities.live_view('fixture', {}, events, {}, now=self.f.now)
        self.assertEqual(len(projected['events']), len(events))
        self.assertEqual(projected['subjects'], [])
        self.assertNotIn(secret, json.dumps(projected))
        self.assertNotIn('/fictional/private/image.png', json.dumps(projected))
        self.assertEqual(projected['events'][3]['text'], 'This chat left the stage.')
        self.assertEqual(projected['events'][4]['operation'], 'see')

    def busy_case(self, name, inp, parallel=False):
        f = self.f
        server.AGENTS['x:demo-tallis'] = dict(name='Tallis', runtime='Codex')
        server.AGENTS['x:demo-virgil'] = dict(name='Virgil', runtime='Codex')
        server.LOG.append(dict(seq=0, agent='x:demo-tallis', kind='say',
                               text='Tallis to Virgil: the tests passed.', ts=f.now))
        def model(body):
            if body['tools'] == server.DISPATCH_TOOLS:
                return message([], 'end_turn')
            if len(f.calls) == 2:
                for kind in ('perm', 'perm_end', 'waiting', 'forget', 'see'):
                    server.LOG.append(dict(seq=len(server.LOG), agent='x:demo-tallis',
                                           kind=kind, text='Fictional room activity.', ts=f.now))
                server.AGENTS['x:new-agent'] = dict(name='New arrival', runtime='Codex')
                server.LOG.append(dict(seq=len(server.LOG), agent='x:new-agent',
                                       kind='say', text='A new arrival.', ts=f.now))
                calls = [tool(name, inp, 'read')]
                if parallel:
                    calls.insert(0, tool('list_agents', {}, 'agents'))
                return message(calls)
            supplied = f.supplied(body)[-1]
            self.assertTrue(supplied.get('steps') or supplied.get('hits'))
            server.LOG.append(dict(seq=len(server.LOG), agent='x:demo-tallis',
                                   kind='say', text='Later activity.', ts=f.now + 1))
            return message([dict(type='text', text='Tallis told Virgil that the tests passed.')], 'end_turn')
        result = f.execute(model, ask=True, turns=[dict(role='user', content='What was the last message Tallis sent Virgil?')])
        self.assertEqual(len(f.calls), 3)
        self.assertTrue(result['evidence_checked'], result)
        self.assertEqual(result['verification'], 'supported')
        self.assertEqual(result['text'], 'Tallis told Virgil that the tests passed.')
        self.assertEqual(f.history.evidence_state()['erasure'], 0)

    def test_timeline_accepts_busy_structural_events(self):
        self.busy_case('agent_timeline', dict(agent='Tallis'))

    def test_recent_events_accept_busy_structural_events(self):
        self.busy_case('events_since', dict(minutes=30, agent='Tallis'))

    def test_search_accepts_busy_structural_events(self):
        self.busy_case('search_events', dict(text='Fictional'))

    def test_parallel_agents_and_timeline_accept_busy_structural_events(self):
        self.busy_case('agent_timeline', dict(agent='Tallis'), parallel=True)
