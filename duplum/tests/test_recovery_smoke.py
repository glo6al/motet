"""Offline recovery runs without a host and refuses missing state."""
from pathlib import Path
import tempfile
import unittest

from duplum import peer_recovery as recovery


class RecoverySmokeTests(unittest.TestCase):
    @unittest.skipUnless(recovery.recovery_available(), recovery.UNAVAILABLE)
    def test_missing_state_is_refused_without_creating_it(self):
        with tempfile.TemporaryDirectory() as folder:
            missing = Path(folder).resolve() / 'fictional-missing-state'
            with self.assertRaises(recovery.RecoveryError) as raised:
                recovery.recover(str(missing))
            self.assertEqual(str(raised.exception), 'Bridge state directory is unavailable.')
            self.assertFalse(missing.exists())
