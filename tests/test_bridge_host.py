"""The bridge reads only the agreed live host members."""
import os
from pathlib import Path
import sys
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'src'))
import officer_messaging as messaging
from duplum.host import HOST_MEMBERS, HOST_CALLS


class BridgeHostTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        root = Path(os.path.realpath(temporary.name))
        sessions = root / 'sessions'
        sessions.mkdir()
        self.store = messaging.MessagingStore(str(root / 'state'), str(sessions))
        self.addCleanup(self.store.close)
        self.host = self.store.bridge_host

    def test_real_store_has_only_the_agreed_members_through_host(self):
        allowed = HOST_MEMBERS | HOST_CALLS
        for name in set(dir(self.store)) - allowed:
            if not name.startswith('__'):
                with self.subTest(name=name):
                    self.assertFalse(hasattr(self.host, name))
        self.assertIs(self.host.db, self.store.db)
        self.assertIs(self.host.lock, self.store.lock)
        self.assertIs(self.store.peers.store, self.host)
        self.assertIs(self.store.shared.store, self.host)
        self.assertIs(self.store.shared.inbox.store, self.host)

    def test_assignment_is_refused_even_for_an_allowed_name(self):
        for name in ('available', 'db', 'unlisted'):
            with self.subTest(name=name), self.assertRaises(AttributeError):
                setattr(self.host, name, None)

    def test_live_values_and_replaced_callbacks_are_not_cached(self):
        for name in ('available', 'worker_failed'):
            setattr(self.store, name, False)
            self.assertIs(getattr(self.host, name), False)
            setattr(self.store, name, True)
            self.assertIs(getattr(self.host, name), True)
        for name in ('codex_app_running', '_peer_progress_clock', '_peer_payload'):
            callback = lambda *args: 'fictional'
            with self.subTest(name=name), patch.object(self.store, name, callback, create=True):
                self.assertIs(getattr(self.host, name), callback)
                self.assertEqual(getattr(self.host, name)('ignored'), 'fictional')

    def test_optional_absence_and_late_services_stay_live(self):
        raw = SimpleNamespace()
        host = messaging.BridgeHost(raw)
        for name in ('codex_app_running', '_peer_progress_clock', 'state_dir', 'antigravity'):
            with self.subTest(name=name):
                self.assertFalse(hasattr(host, name))
                self.assertIsNone(getattr(host, name, None))
                value = object()
                setattr(raw, name, value)
                self.assertIs(getattr(host, name), value)
                delattr(raw, name)
                self.assertFalse(hasattr(host, name))


if __name__ == '__main__':
    unittest.main()
