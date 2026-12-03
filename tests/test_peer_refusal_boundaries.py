"""Plain refusal boundaries over fictional Claude files and the real peer store."""
import unittest
from unittest.mock import patch

import test_claude_peer_backend as fixtures
import chat_directory
import claude_mod
import peer_bridge


class PeerRefusalBoundaryTests(unittest.TestCase):
    def setUp(self):
        self.fixture = fixtures.ClaudePeerBackendTests()
        self.addCleanup(self.fixture.doCleanups)
        self.fixture.setUp()
        self.addCleanup(self.fixture.tearDown)
        self.fixture.setup_global()
        self.pin = self.fixture.target()

    def test_claude_preflight_preserves_earlier_owner_refusal_when_worker_failed(self):
        f = self.fixture
        target = f.directory.resolve(self.pin['agent_id'], self.pin['identity_revision'])
        with f.store.lock, f.store.db:
            f.store.mods.decide(f.aid, True)
            f.store.db.execute('UPDATE claude_mod_enrollments SET generation=NULL,last_seen=0')
        with patch.object(f.store, 'worker_failed', True):
            with self.assertRaises(peer_bridge.PeerError) as refusal:
                f.store.shared._preflight(target)
            self.assertEqual(refusal.exception.status, 409)
            self.assertEqual(str(refusal.exception), claude_mod.readiness_refusal('owner_disconnected'))
            # Codex still has its independent worker gate.
            with self.assertRaises(peer_bridge.PeerError) as codex:
                f.store.shared._preflight(dict(provider='codex'))
            self.assertEqual(codex.exception.status, 503)
        self.assertEqual(f.store.db.execute('SELECT COUNT(*) FROM shared_bridge_requests').fetchone()[0], 0)

    def test_peer_resolve_keeps_directory_status_and_cause_without_exposing_untyped_errors(self):
        f = self.fixture
        for status, message in ((409, chat_directory.DISCOVERY_PENDING),
                                (409, 'The selected chat identity is ambiguous, so nothing was sent.'),
                                (503, "Motet couldn't verify the selected chat's identity, so nothing was sent.")):
            with self.subTest(status=status, message=message):
                with patch.object(f.directory, 'resolve', side_effect=chat_directory.DirectoryError(status, message)):
                    with self.assertRaises(peer_bridge.PeerError) as refusal:
                        f.store.shared._resolve(self.pin['agent_id'], self.pin['identity_revision'])
                self.assertEqual((refusal.exception.status, str(refusal.exception)), (status, message))
        with patch.object(f.directory, 'resolve', side_effect=RuntimeError('fictional private implementation detail')):
            with self.assertRaises(peer_bridge.PeerError) as refusal:
                f.store.shared._resolve(self.pin['agent_id'], self.pin['identity_revision'])
        self.assertEqual(str(refusal.exception), 'The selected chat is unavailable or changed. List agents again.')

    def test_selected_claude_directory_refusal_is_the_complete_sentence_without_an_extra_prefix(self):
        f = self.fixture
        cold = chat_directory.ChatDirectory(f.directory.codex_root, f.directory.claude_root,
                                           policy={'providers': ['claude'], 'history_days': 'all'})
        # A cold exact pin fails in the initial metadata read, which used to
        # wrap the reason before it reached the caller.
        with self.assertRaises(chat_directory.DirectoryError) as refusal:
            cold.resolve(self.pin['agent_id'], self.pin['identity_revision'])
        self.assertEqual(refusal.exception.status, 409)
        self.assertEqual(str(refusal.exception), chat_directory.DISCOVERY_PENDING)
        self.assertEqual(f.store.db.execute('SELECT COUNT(*) FROM shared_bridge_requests').fetchone()[0], 0)


if __name__ == '__main__':
    unittest.main()
