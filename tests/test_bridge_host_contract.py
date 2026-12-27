"""Apply Duplum's host-dependency check before the whole-module move."""
from pathlib import Path
import sys
import unittest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / 'duplum' / 'src'))
sys.path.insert(0, str(ROOT / 'duplum' / 'tests'))
from test_host_contract import check_host_contract
from route_inventory import source_path


class BridgeHostContractTests(unittest.TestCase):
    def test_bridge_reads_only_declared_host_members(self):
        failures = []
        for name in ('peer_bridge', 'peer_inbox', 'antigravity_messages'):
            path = source_path(name, ROOT)
            failures.extend((name, line, reason) for line, reason in check_host_contract(
                path.read_text(encoding='utf-8'), forbid_host_sql=True))
        # The in-place adapter's table ownership is narrowed when the whole module moves.
        path = source_path('claude_mod', ROOT)
        failures.extend(('claude_mod', line, reason) for line, reason in check_host_contract(
            path.read_text(encoding='utf-8'), forbid_host_sql=False))
        self.assertEqual(failures, [])


if __name__ == '__main__':
    unittest.main()
