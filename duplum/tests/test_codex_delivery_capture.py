"""Isolated Codex capture needs only a declared host and supplied owner wording."""
from types import SimpleNamespace
import unittest

from duplum.codex_delivery import CodexDelivery


class CaptureTests(unittest.TestCase):
    def row(self):
        return dict(request_id='11111111-1111-4111-8111-111111111111', state='queued',
                    current_turn='bound', bound_turn='bound', final='', reply='', error='')

    def test_exact_owner_terminal_captures_only_its_marker(self):
        delivery = CodexDelivery(SimpleNamespace())
        row = self.row()
        delivery._consume(row, dict(type='event_msg', payload=dict(type='task_complete', turn_id='other',
            last_agent_message='WATCH_REPLY ' + row['request_id'] + '\nWrong turn.')), outgoing_message=lambda row: 'Fictional message.')
        self.assertEqual((row['state'], row['reply']), ('queued', ''))
        delivery._consume(row, dict(type='event_msg', payload=dict(type='task_complete', turn_id='bound',
            last_agent_message='WATCH_REPLY ' + row['request_id'] + '\nFictional answer.')), outgoing_message=lambda row: 'Fictional message.')
        self.assertEqual((row['state'], row['reply']), ('answered', 'Fictional answer.'))

    def test_malformed_peer_record_withholds_capture_without_host_imports(self):
        delivery = CodexDelivery(SimpleNamespace())
        row = dict(self.row(), origin='peer')
        delivery._consume(row, dict(type='response_item', payload=None), outgoing_message=lambda row: 'Fictional message.')
        self.assertTrue(row['codex_gap_seen'])
        self.assertTrue(row['codex_gap_needs_envelope'])
        self.assertEqual(row['capture_disposition'], 'withheld')
        self.assertEqual(row['reply'], '')


if __name__ == '__main__':
    unittest.main()
