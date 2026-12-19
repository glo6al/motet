"""Apply Duplum's host-dependency check before the whole-module move."""
from pathlib import Path
import sys
import unittest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / 'duplum' / 'src'))
sys.path.insert(0, str(ROOT / 'duplum' / 'tests'))
from test_host_contract import check_host_contract


class BridgeHostContractTests(unittest.TestCase):
    def test_bridge_reads_only_declared_host_members(self):
        failures = []
        for name in ('peer_bridge', 'peer_inbox'):
            moved = ROOT / 'duplum' / 'src' / 'duplum' / (name + '.py')
            path = moved if moved.is_file() else ROOT / 'src' / (name + '.py')
            # Wave 1 leaves the two existing SQL reads in place. Wave 2 removes
            # them and turns this SQL prohibition on.
            failures.extend((name, line, reason) for line, reason in check_host_contract(
                path.read_text(encoding='utf-8'), forbid_host_sql=False))
        self.assertEqual(failures, [])


if __name__ == '__main__':
    unittest.main()
