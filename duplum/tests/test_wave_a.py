"""Progress, provider metadata and shared channel checks without a host."""
from contextlib import nullcontext
import sqlite3
import stat
import threading
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from duplum import antigravity, channel_checks, peer_progress


class WaveATests(unittest.TestCase):
    def test_provider_prose_and_native_metadata_boundary(self):
        self.assertEqual(antigravity.user_text('Keep <literal/> text.'), 'Keep <literal/> text.')
        wrapped = '<USER_REQUEST>Keep <literal/> text.</USER_REQUEST><ADDITIONAL_METADATA>private metadata</ADDITIONAL_METADATA>'
        self.assertEqual(antigravity.user_text(wrapped), 'Keep <literal/> text.')
        self.assertIsNone(antigravity.user_text(wrapped + '<ADDITIONAL_METADATA>ambiguous</ADDITIONAL_METADATA>'))

    def test_progress_preserves_observed_phase_and_clock_direction(self):
        observed = {'phase': 'accepted', 'accepted_at': '2025-01-01T00:00:00+00:00'}
        self.assertEqual(peer_progress.busy_detail(observed, 1735689661), 'Accepted 1 minute ago, start not observed.')
        self.assertEqual(peer_progress.busy_detail(observed, 1735689599), '')

    def test_reserved_host_delivery_does_not_write_optional_progress(self):
        with sqlite3.connect(':memory:') as db:
            checks = []
            def reserved(request):
                checks.append(request)
                return True
            store = SimpleNamespace(db=db, lock=threading.RLock(), reservation=SimpleNamespace(reserved=reserved, host_scope=nullcontext))
            row = {'request_id': 'fictional-reserved', 'origin': 'peer', 'bridge_version': 2}
            self.assertFalse(peer_progress.ensure(store, row))
            self.assertEqual(checks, ['fictional-reserved'])
            self.assertEqual(db.total_changes, 0)

    def test_channel_private_file_and_directory_rules_remain_exact(self):
        file = SimpleNamespace(st_mode=stat.S_IFREG | 0o600, st_uid=17, st_nlink=1)
        directory = SimpleNamespace(st_mode=stat.S_IFDIR | 0o700, st_uid=17, st_nlink=2)
        with patch.object(channel_checks.os, 'getuid', return_value=17, create=True):
            channel_checks._private(file)
            channel_checks._private(directory, True)
            for changed in (dict(st_mode=stat.S_IFREG | 0o644), dict(st_uid=18), dict(st_nlink=2)):
                bad = SimpleNamespace(**dict(vars(file), **changed))
                with self.assertRaises(channel_checks.ChannelError) as raised:
                    channel_checks._private(bad)
                self.assertTrue(str(raised.exception).endswith(channel_checks.START_HINT))
