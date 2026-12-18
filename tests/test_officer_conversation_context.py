"""Attribution and fail-closed storage handling without a model or provider."""
from pathlib import Path
import sqlite3
import sys
import unittest
from unittest.mock import Mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'src'))
from officer_conversation import model_messages, read_snapshot


class ConversationContextTests(unittest.TestCase):
    def test_only_server_records_form_the_attributed_context(self):
        snapshot = dict(entries=[dict(started_at='2026-11-01T10:00:00Z',
            question='What did Atlas report?', answer='Atlas reported twelve checks passing.',
            actions=[dict(kind='message', agent='x:fictional-atlas', text='Review the fixture.', outcome='queued')])],
            version=dict(store='fictional-store', erasure=0), digest='fictional-digest')
        history = Mock()
        history.officer_conversation.return_value = snapshot
        value = read_snapshot(history, {'scope': 'room'}, 'fictional-request')
        history.officer_conversation.assert_called_once_with({'scope': 'room'}, request_id='fictional-request')
        messages = model_messages(value, 'Tell him the result.')
        self.assertEqual(messages[-1], dict(role='user', content='Tell him the result.'))
        self.assertEqual(len(messages), 2)
        for phrase in ('historical information', 'you said', 'Motet said then', 'Motet did',
                       'twelve checks passing', 'Review the fixture.'):
            self.assertIn(phrase, messages[0]['content'])
        self.assertTrue(all(message['role'] == 'user' for message in messages))

    def test_missing_or_unreadable_history_has_no_earlier_context(self):
        for error in (None, OSError('Fictional unavailable history'), sqlite3.DatabaseError('Fictional unreadable history')):
            with self.subTest(error=type(error).__name__):
                history = Mock() if error else None
                if error:
                    history.officer_conversation.side_effect = error
                snapshot = read_snapshot(history, {'scope': 'room'})
                self.assertEqual(snapshot, dict(entries=[], version=None, digest=None))
                self.assertEqual(model_messages(snapshot, 'Current question.'), [dict(role='user', content='Current question.')])


if __name__ == '__main__':
    unittest.main()
