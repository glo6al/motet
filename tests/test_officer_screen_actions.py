"""Screen authorization uses the current owner text, across backend results."""
import sys
from pathlib import Path
import unittest
from unittest.mock import patch
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'src'))
import server


class ScreenActionsTests(unittest.TestCase):
    def setUp(self):
        patches = patch.multiple(server, AGENTS={'c:carl': {'name': 'Carl'}}, HISTORY=None, ENGINES=None)
        patches.start()
        self.addCleanup(patches.stop)

    def answer(self, text, kind, **fields):
        actions = []
        server.officer_tool('room_' + kind, fields, actions)
        with patch.object(server, '_officer_ask_live', return_value={'text': 'Answer', 'actions': actions}):
            return server.officer_ask([{'role': 'user', 'content': text}], _screen_owner_text=text)['actions'][0]

    def test_summary_dismiss_is_suggestion(self):
        self.assertTrue(self.answer("summarise Carl's day", 'dismiss', agent='Carl')['suggestion'])

    def test_explicit_dismiss_is_authorized(self):
        self.assertTrue(self.answer('dismiss Carl', 'dismiss', agent='Carl')['asked_for'])

    def test_status_question_go_to_is_suggestion(self):
        self.assertFalse(self.answer('what is Carl doing', 'go_to', agent='Carl')['asked_for'])

    def test_show_all_projects(self):
        self.assertTrue(self.answer('show all projects', 'filter', project='')['asked_for'])

    def test_background_overwrites_proposed_mark(self):
        out = {'actions': [{'do': 'dismiss', 'agent': 'c:carl', 'asked_for': True}]}
        with patch.object(server, '_officer_ask_live', return_value=out), patch.object(server, 'engine_resume_available', return_value=True):
            result = server.officer_ask([{'role': 'user', 'content': 'dismiss Carl'}],
                _resume_history={'request_id': 'fictional', 'token': {'status': 'not_recorded'}})
        self.assertEqual(result['actions'][0]['asked_for'], False)
        self.assertEqual(result['actions'][0]['suggestion'], True)

    def test_background_without_history_token_is_still_suggestion(self):
        with patch.object(server, '_officer_ask_live', return_value={
                'actions': [{'do': 'dismiss', 'agent': 'c:carl', 'asked_for': True}]}):
            result = server.officer_ask([{'role': 'user', 'content': 'dismiss Carl'}])
        self.assertFalse(result['actions'][0]['asked_for'])

    def test_word_boundaries_and_targets(self):
        for text, kind, fields, expected in [
            ('dismiss Carlotta', 'dismiss', {'agent': 'Carl'}, False),
            ('dismiss c:carl', 'dismiss', {'agent': 'Carl'}, True),
            ('OPEN CARL', 'go_to', {'agent': 'Carl'}, True),
            ('filter Orchard', 'filter', {'project': 'Orchard'}, True),
            ('filter Orchardist', 'filter', {'project': 'Orchard'}, False),
            ('summarise Orchard', 'filter', {'project': 'Orchard'}, False),
        ]:
            with self.subTest(text=text):
                self.assertEqual(self.answer(text, kind, **fields)['asked_for'], expected)

    def test_untrusted_action_name_cannot_authorize(self):
        out = server.officer_screen_actions({'actions': [{'do': 'dismiss', 'agent': 'c:carl', 'name': 'Someone'}]}, 'dismiss Someone')
        self.assertFalse(out['actions'][0]['asked_for'])


if __name__ == '__main__':
    unittest.main()
