"""Every offered room tool under concurrent fictional room activity.

The fake provider runs through officer_ask, including dispatch, history and
publication. All native/provider services are absent or replaced locally.
"""
import time
import unittest
from unittest.mock import patch

import test_officer_capabilities as fixtures
from test_officer_capabilities import message, tool
import server


TALLIS = 'x:demo-tallis'
VIRGIL = 'x:demo-virgil'
ANSWER = 'The bounded room read is complete.'
LEGACY_READS = ('search_history', 'session_day_summary', 'list_agents',
                'agent_timeline', 'search_events', 'events_since', 'open_session_link')
OTHER_TOOLS = ('draft_watch_rule', 'room_filter', 'room_go_to', 'room_dismiss',
               'draft_to_clipboard', 'officer_spend', 'anthropic_spend', 'load_skill')
SHARED_READS = ('room_snapshot', 'evidence_query', 'evidence_expand')


class RoomToolMatrixTests(unittest.TestCase):
    def setUp(self):
        self.f = fixtures.OfficerCapabilityTests()
        self.f.setUp()
        self.addCleanup(self.f.tearDown)
        reporting = patch.object(server, 'anthropic_report', return_value={
            'available': False, 'qualification': 'Fictional reporting is unavailable.'})
        reporting.start()
        self.addCleanup(reporting.stop)
        server.AGENTS[TALLIS] = dict(name='Tallis', runtime='Codex')
        server.AGENTS[VIRGIL] = dict(name='Virgil', runtime='Codex')
        self.append('Tallis to Virgil: the original update.')
        self.f.settle_archive()
        self.initial_erasure = self.f.history.evidence_state()['erasure']
        self.rounds = 0

    def append(self, text, agent=TALLIS, name='Tallis', kind='say'):
        server.LOG.append(dict(seq=len(server.LOG), agent=agent, kind=kind,
                               text=text, q=text, ts=self.f.now + len(server.LOG) / 1000))
        self.f.add(text, chat=agent, name=name, stamp=self.f.now)

    def busy(self, kinds=('say',)):
        self.rounds += 1
        for kind in kinds:
            self.append('Tallis to Virgil: busy update ' + str(self.rounds), kind=kind)
        newcomer = 'x:demo-new-' + str(self.rounds)
        server.AGENTS[newcomer] = dict(name='New arrival ' + str(self.rounds), runtime='Codex')
        self.append('A new chat appeared.', newcomer, 'New arrival ' + str(self.rounds))
        self.f.settle_archive()

    def inputs(self, name):
        return {
            'search_history': dict(query='Virgil', chat=TALLIS),
            'session_day_summary': dict(day=time.strftime('%Y-%m-%d', time.localtime(self.f.now)), chat=TALLIS),
            'list_agents': {}, 'agent_timeline': dict(agent=TALLIS, limit=40),
            'search_events': dict(text='Virgil', limit=30),
            'events_since': dict(minutes=30, agent=TALLIS, limit=60),
            'open_session_link': dict(agent=TALLIS),
            'room_snapshot': dict(fields=['last_activity', 'model', 'context', 'branch', 'parent', 'owner_request']),
            'evidence_query': dict(view='records'),
            # A canonical live handle is available from the retained prior ring.
            'evidence_expand': dict(refs=['live:' + server.BOOT + ':0']),
            'finish_answer': dict(text=ANSWER, references=[], assertions=[]),
            'draft_watch_rule': dict(words='fictional check', show_as='check'),
            'room_filter': dict(project=''), 'room_go_to': dict(agent=TALLIS),
            'room_dismiss': dict(agent=TALLIS), 'draft_to_clipboard': dict(text='Fictional draft'),
            'officer_spend': {}, 'anthropic_spend': {}, 'load_skill': dict(skill='handover'),
        }[name]

    def run_reads(self, batches, kinds=('say',)):
        results = []
        shared = any(name in (*SHARED_READS, *server.LEGACY_EVIDENCE_READS) for batch in batches for name in batch)
        def model(body):
            if body['tools'] == server.DISPATCH_TOOLS:
                return message([], 'end_turn')
            offered = {item['name'] for item in body['tools']}
            self.assertEqual(offered, set(LEGACY_READS + OTHER_TOOLS + SHARED_READS + ('finish_answer',)))
            if self.rounds:
                supplied = self.f.supplied(body)
                results.extend(supplied)
                for result in supplied:
                    self.assertNotIn('error', result, result)
                    if 'population' in result and 'subjects' in result:
                        self.assertNotIn('x:demo-new-1', [row['chat_id'] for row in result['subjects']])
                        self.assertEqual(next(q['value'] for q in result['quantities'] if q['metric'] == 'live_chats'), 2)
                    if 'population' in result and 'counts' in result['population'] and 'live' in result['population']['counts']:
                        self.assertEqual(result['population']['counts']['live']['events'], 1)
                        self.assertEqual(result['population']['counts']['retained']['events'], 1)
            batch_index = self.rounds
            self.busy(kinds)
            if batch_index < len(batches):
                return message([tool(name, self.inputs(name), 'call-' + str(batch_index) + '-' + str(i))
                                for i, name in enumerate(batches[batch_index])])
            if shared:
                refs = list(dict.fromkeys(row['ref'] for result in results
                            for row in result.get('evidence', []) + result.get('facts', [])))
                return message([tool('finish_answer', dict(text=ANSWER, references=refs[:100], assertions=[]))])
            return message([dict(type='text', text=ANSWER)], 'end_turn')
        result = self.f.execute(model, ask=True, turns=[dict(role='user', content='What was the last message Tallis sent Virgil?')])
        self.assertEqual(result.get('text'), ANSWER, result)
        self.assertTrue(result.get('evidence_checked'), result)
        self.assertIn(result['verification'], ('supported', 'stale'))
        self.assertIn('receipt', result)
        self.assertEqual(self.f.history.evidence_state()['erasure'], self.initial_erasure)
        self.assertEqual(len(self.f.calls), len(batches) + 2)
        return results

    def test_first_round_finish_answer_without_sources(self):
        def model(body):
            if body['tools'] == server.DISPATCH_TOOLS:
                return message([], 'end_turn')
            self.busy()
            return message([tool('finish_answer', self.inputs('finish_answer'))])
        result = self.f.execute(model, ask=True)
        self.assertTrue(result.get('evidence_checked'), result)
        self.assertEqual(result.get('text'), ANSWER)
        self.assertEqual(len(self.f.calls), 2)

    def test_parallel_legacy_last_message_reads(self):
        self.run_reads([('list_agents', 'agent_timeline', 'search_events', 'events_since')])

    def test_parallel_live_retained_and_snapshot_reads(self):
        self.run_reads([('list_agents', 'search_history', 'session_day_summary', 'room_snapshot', 'evidence_query')])

    def test_sequential_discovery_then_timeline(self):
        self.run_reads([('list_agents',), ('agent_timeline',)])

    def test_sequential_discovery_then_search(self):
        # search_events has no agent parameter; events_since supplies the supported agent filter.
        self.run_reads([('list_agents',), ('search_events', 'events_since')])

    def test_snapshot_discovery_then_filtered_query(self):
        original = self.inputs
        self.inputs = lambda name: dict(view='records', scope=dict(chat_ids=[TALLIS])) if name == 'evidence_query' else original(name)
        self.run_reads([('room_snapshot',), ('evidence_query',)])

    def test_all_legacy_reads_in_parallel_with_busy_nonmessage_events(self):
        self.run_reads([LEGACY_READS], kinds=('say', 'see', 'perm', 'perm_end', 'waiting', 'forget'))


# Separate unittest cases keep tool coverage and failures visible in focused counts.
def single_tool(name):
    def test(self):
        self.run_reads([(name,)], kinds=('say', 'waiting', 'see'))
    return test


for _name in LEGACY_READS + OTHER_TOOLS + SHARED_READS:
    setattr(RoomToolMatrixTests, 'test_first_round_' + _name, single_tool(_name))


if __name__ == '__main__':
    unittest.main()
