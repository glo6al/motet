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
            ('OPEN CARL', 'go_to', {'agent': 'Carl'}, False),
            ('filter Orchard', 'filter', {'project': 'Orchard'}, False),
            ('filter Orchardist', 'filter', {'project': 'Orchard'}, False),
            ('summarise Orchard', 'filter', {'project': 'Orchard'}, False),
        ]:
            with self.subTest(text=text):
                self.assertEqual(self.answer(text, kind, **fields)['asked_for'], expected)

    def test_whole_message_commands_only(self):
        cases = [
            ('Do not dismiss Carl; summarize his day', 'dismiss', 'Carl'),
            ('Is Atlas close to done?', 'dismiss', 'Atlas'),
            ("What's open on Atlas?", 'go_to', 'Atlas'),
            ('Show me what Carl is doing', 'go_to', 'Carl'),
            ('What happened in all projects?', 'filter', ''),
            ('Dismiss Alice and summarize Carl', 'dismiss', 'Carl'),
            ('dismiss Carl!!', 'dismiss', 'Carl'),
            ('dismiss Carl?', 'dismiss', 'Carl'),
        ]
        server.AGENTS['c:atlas'] = {'name': 'Atlas'}
        for text, kind, target in cases:
            with self.subTest(text=text):
                fields = {'project': target} if kind == 'filter' else {'agent': target}
                self.assertTrue(self.answer(text, kind, **fields)['suggestion'])
        for kind, verbs, fields, target in [
            ('go_to', ('go to', 'take me to', 'jump to', 'step up to'), {'agent': 'Carl'}, 'Carl'),
            ('dismiss', ('dismiss', 'hide'), {'agent': 'Carl'}, 'Carl'),
            ('filter', ('show only', 'only show', 'filter to', 'just show'), {'project': 'Orchard'}, 'Orchard'),
        ]:
            for verb in verbs:
                for prefix, suffix in (('', ''), ('  PLEASE ', ' please!  '), ('', '.'), ('please ', '')):
                    for name in (target, target + "'s desk") if kind == 'go_to' else (target,):
                        text = prefix + verb + ' ' + name + suffix
                        with self.subTest(text=text):
                            self.assertTrue(self.answer(text, kind, **fields)['asked_for'])
        for text in ('show all projects', 'show every project', 'clear the filter'):
            self.assertTrue(self.answer(text, 'filter', project='')['asked_for'])

    def test_short_and_stop_word_targets_never_match(self):
        for name in ('x', 'it', 'me', 'all', 'this', 'that', 'them', 'here', 'there', 'everyone'):
            server.AGENTS['c:target'] = {'name': name}
            for kind, verb in (('dismiss', 'dismiss'), ('go_to', 'go to'), ('filter', 'show only')):
                action = dict(do=kind, agent='c:target', project=name)
                out = server.officer_screen_actions({'actions': [action]}, verb + ' ' + name)
                self.assertFalse(out['actions'][0]['asked_for'])

    def test_untrusted_action_name_cannot_authorize(self):
        out = server.officer_screen_actions({'actions': [{'do': 'dismiss', 'agent': 'c:carl', 'name': 'Someone'}]}, 'dismiss Someone')
        self.assertFalse(out['actions'][0]['asked_for'])

    def test_shared_name_authorizes_nothing_but_the_id_does(self):
        with patch.dict(server.AGENTS, {'c:carl-two': {'name': 'Carl'}}):
            for text, ok in (('dismiss Carl', False), ('dismiss c:carl', True)):
                out = server.officer_screen_actions({'actions': [{'do': 'dismiss', 'agent': 'c:carl'}]}, text)
                with self.subTest(text=text):
                    self.assertEqual(out['actions'][0]['asked_for'], ok)


    def test_name_that_equals_another_agents_id_authorizes_only_that_id(self):
        with patch.dict(server.AGENTS, {'c:other': {'name': 'c:carl'}}):
            out = server.officer_screen_actions({'actions': [{'do': 'dismiss', 'agent': 'c:carl'}, {'do': 'dismiss', 'agent': 'c:other'}]}, 'dismiss c:carl')
        self.assertEqual([a['asked_for'] for a in out['actions']], [True, False])

    def test_desk_alias_colliding_with_a_name_authorizes_nothing(self):
        with patch.dict(server.AGENTS, {'c:desk': {'name': "Carl's desk"}}):
            out = server.officer_screen_actions({'actions': [{'do': 'go_to', 'agent': 'c:carl'}, {'do': 'go_to', 'agent': 'c:desk'}]}, "go to Carl's desk")
        self.assertEqual([a['asked_for'] for a in out['actions']], [False, False])

    def test_one_command_authorizes_one_action(self):
        out = server.officer_screen_actions({'actions': [{'do': 'dismiss', 'agent': 'c:carl'}, {'do': 'dismiss', 'agent': 'c:carl'}]}, 'dismiss Carl')
        self.assertEqual([a['asked_for'] for a in out['actions']], [True, False])
        out = server.officer_screen_actions({'actions': [{'do': 'go_to', 'agent': 'c:carl'}]}, 'dismiss Carl')
        self.assertFalse(out['actions'][0]['asked_for'])

    def test_filter_command_matches_only_its_project(self):
        out = server.officer_screen_actions({'actions': [{'do': 'filter', 'project': 'Other'}, {'do': 'filter', 'project': 'Orchard'}]}, 'show only Orchard')
        self.assertEqual([a['asked_for'] for a in out['actions']], [False, True])

if __name__ == '__main__':
    unittest.main()
