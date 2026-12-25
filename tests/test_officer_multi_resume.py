"""Held answers retain each independently bound delivery receipt."""
from pathlib import Path
import sys
import unittest
from unittest.mock import patch
import uuid

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'src'))
import server
from officer_action_ids import message_plan
import test_officer_actions as actions_fixture


class MultiResumeTests(unittest.TestCase):
    setUp = actions_fixture.ActionTests.setUp

    def plan(self):
        parent = str(uuid.uuid4())
        decision = dict(kind='relay', agent=self.f.agent, question='First fictional message.', name='Atlas',
            ordinary_send=False, also=[dict(agent='c:' + str(uuid.uuid4()), name='Brook', question='Second fictional message.')])
        self.store.claim_ask(parent, 'Tell both chats.')
        self.store.decide_ask(parent, decision)
        rows = [dict(item, author='motet', state='queued', reply='') for item in message_plan(parent, decision)]
        return parent, rows

    def test_live_partial_list_keeps_only_the_bound_unavailable_managed_cache(self):
        parent, rows = self.plan()
        self.store.snapshot = lambda: dict(requests=rows[:1], controls=[], managed_error='Fictional unavailable connection.')
        with patch.object(server, 'MESSAGING', self.store):
            result = server.officer_prior_receipts(parent, dict(messages=rows))
            self.assertEqual(result['messages'], rows)
            wrong = dict(rows[1], question='Different text.')
            result = server.officer_prior_receipts(parent, dict(messages=[rows[0], wrong]))
            self.assertEqual(result['messages'], rows[:1])

    def test_resumed_answer_reports_secondary_only_without_restoring_missing_primary(self):
        parent, rows = self.plan()
        self.store.snapshot = lambda: dict(requests=rows[1:], controls=[])
        with patch.object(server, 'MESSAGING', self.store):
            result = server.officer_attach_action_receipts({'text': 'Held answer.'},
                dict(resumed=True, request_id=parent, prior_receipts=dict(messages=rows)))
        self.assertEqual(result['messages'], rows[1:])


if __name__ == '__main__':
    unittest.main()
