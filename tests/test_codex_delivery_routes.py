"""Inner delivery patches reach the production Codex branch, not the host delegates."""
import os
from pathlib import Path
import sys
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'src'))
import officer_messaging as messaging
import test_codex_transcript as fixtures


@unittest.skipIf(os.name == 'nt', 'Existing Codex fixture uses POSIX transcript identity')
class DeliveryRouteTests(unittest.TestCase):
    def test_canonical_terminal_check_reaches_actual_host_poll_and_old_inner_patch_is_cut(self):
        f = fixtures.TranscriptTests(methodName='runTest')
        f.setUp()
        try:
            f.row['bound_turn'] = 'bound'
            with patch.object(f.store, '_check_previous_codex_terminal', side_effect=AssertionError('Old inner route is cut')) as old, \
                    patch.object(f.store.codex, '_check_previous_codex_terminal', return_value=False) as canonical, \
                    patch.object(fixtures.c, 'tracking_source', side_effect=AssertionError('A refused check cannot read the transcript')):
                f.store._poll(f.row)
            old.assert_not_called()
            canonical.assert_called_once_with(f.row, MAX_READ=messaging.MAX_READ, MAX_LINE=messaging.MAX_LINE)
        finally:
            f.tearDown()
            f.doCleanups()


if __name__ == '__main__':
    unittest.main()
