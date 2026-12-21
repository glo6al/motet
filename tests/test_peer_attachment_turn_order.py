"""Record today's capture boundary for protected attachment input in a peer turn."""
import hashlib
import os
from pathlib import Path
import sys
import time
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'src'))
from attachments_requests import TransportProfile, serialize_envelope
import codex_transcript
import test_attachments_owner_guards as attachments
import test_peer_bridge as fixtures


@unittest.skipIf(os.name == 'nt', 'Existing Codex transcript fixture uses POSIX identity checks')
class PeerAttachmentTurnOrderTests(unittest.TestCase):
    def setUp(self):
        self.f = fixtures.PeerTests(methodName='runTest')
        self.f.setUp()
        self.addCleanup(self.f.doCleanups)
        self.addCleanup(self.f.tearDown)
        self.request_id = fixtures.uid()
        self.f.send(rid=self.request_id, text='Review the fictional orchard.')
        self.assertEqual(self.f.tick().call_count, 1)
        self.row = self.f.row()
        self.turn = 'fictional-peer-turn'
        store = self.f.store
        attachments.owner.OwnerAttachmentLedger(store.db, store.lock)
        attachments.install(store.db)
        store._attachment_guard = attachments.guards.OwnerAttachmentGuard.probe(store.db, lock=store.lock)
        self.ledger = attachments.owner.OwnerAttachmentLedger(store.db, store.lock, guard=store._attachment_guard)
        self.attachment_id = fixtures.uid()
        profile = TransportProfile('fictional-profile', 'v1', 'codex', 'fictional-revision',
                                   'a' * 64, 'b' * 64, 'fictional-proof', ('text/plain',))
        references = [dict(id='c' * 32, path='.watch-attachments/' + 'd' * 32 + '/' + 'e' * 32 + '.txt',
                           mediaType='text/plain', bytes=1, sha256='f' * 64)]
        self.attachment_text = serialize_envelope(self.attachment_id,
            'Read the fictional attached orchard note.', references, profile)
        attempt = attachments.admission(self.row['agent'], owner_request_id=self.attachment_id,
            envelope=self.attachment_text, envelope_sha256=hashlib.sha256(self.attachment_text.encode('utf-8')).hexdigest())
        self.assertEqual(self.ledger.admit(attempt, now_ms=int(time.time() * 1000))['state'], 'owner_recorded')
        self.assertTrue(store.reservation.reserved(self.attachment_id))
        # The actual protected attachment row exists but is not an ordinary
        # owner cursor: today's reconciliation gets the peer row alone.
        self.assertIsNotNone(store.db.execute('SELECT 1 FROM requests WHERE id=?', (self.attachment_id,)).fetchone())
        self.assertEqual([row['request_id'] for row in store._rows()], [self.row['request_id']])
        self.f.append(self.row['path'], 'event_msg', {'type': 'task_started', 'turn_id': self.turn})
        self.f.append(self.row['path'], 'response_item', dict(type='message', role='user',
            turn_id=self.turn, content=[{'type': 'input_text', 'text': self.row['envelope']}]))

    def attachment(self):
        self.f.append(self.row['path'], 'response_item', dict(type='message', role='user',
            turn_id=self.turn, content=[{'type': 'input_text', 'text': self.attachment_text}]))

    def completion(self):
        self.f.append(self.row['path'], 'event_msg', dict(type='task_complete', turn_id=self.turn,
            last_agent_message='WATCH_REPLY ' + self.row['request_id'] + '\nThe fictional orchard passed.'))

    def test_attachment_in_the_bound_turn_before_completion_withholds_the_reply(self):
        self.attachment()
        self.completion()
        self.assertEqual(self.f.tick().call_count, 0)
        stored = self.f.row()
        self.assertEqual(stored['bound_turn'], self.turn)
        self.assertIs(stored['peer_mixed_input'], True)
        self.assertEqual((stored['state'], stored['reply'], stored['candidate_reply']), ('unknown', '', ''))
        self.assertIs(stored['tracking_stopped'], True)
        self.assertEqual(stored['error'], 'The identified turn ended, but its reply could not be safely captured and is withheld.')
        result = self.f.bridge.result(self.f.a['id'], self.request_id)
        self.assertEqual((result['state'], result['reply']), ('unknown', ''))
        self.assertEqual(result['error'], 'The identified turn ended, but its reply could not be safely captured and is withheld.')

    def test_attachment_after_completion_is_not_read_and_the_reply_is_published(self):
        self.completion()
        completion_end = os.path.getsize(self.row['path'])
        # Both records exist before capture. It stops at completion; the later
        # attachment is outside the checked prefix even in this same read.
        self.attachment()
        self.assertGreater(os.path.getsize(self.row['path']), completion_end)
        self.assertEqual(self.f.tick().call_count, 0)
        stored = self.f.row()
        self.assertEqual(stored['bound_turn'], self.turn)
        self.assertEqual(stored['complete_offset'], completion_end)
        self.assertEqual(codex_transcript.segment(stored)['cursor'], completion_end)
        self.assertFalse(stored.get('peer_mixed_input', False))
        result = self.f.bridge.result(self.f.a['id'], self.request_id)
        self.assertEqual((result['state'], result['reply'], result['error']),
                         ('answered', 'The fictional orchard passed.', ''))
        self.assertEqual(self.f.tick().call_count, 0)
        self.assertEqual(self.f.bridge.result(self.f.a['id'], self.request_id), result)
        self.assertEqual(self.ledger.status(self.attachment_id)['state'], 'owner_recorded')


if __name__ == '__main__':
    unittest.main()
