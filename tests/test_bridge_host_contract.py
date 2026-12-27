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
        for name in ('peer_bridge', 'peer_inbox', 'antigravity_messages', 'owner_api'):
            path = source_path(name, ROOT)
            failures.extend((name, line, reason) for line, reason in check_host_contract(
                path.read_text(encoding='utf-8'), forbid_host_sql=True, module_path=path.name))
        path = source_path('claude_mod', ROOT)
        failures.extend(('claude_mod', line, reason) for line, reason in check_host_contract(
            path.read_text(encoding='utf-8'), forbid_host_sql=True, module_path=path.name))
        self.assertEqual(failures, [])

    def test_owner_interface_rejects_undeclared_host_and_reservation_calls(self):
        path = source_path('owner_api', ROOT)
        source = path.read_text(encoding='utf-8')
        self.assertEqual(check_host_contract(source, module_path=path.name), [])
        for expression in ('store.undeclared_owner_operation()',
                           'store.reservation.undeclared_owner_operation()'):
            with self.subTest(expression=expression):
                changed = source + '\ndef injected(store):\n    return ' + expression + '\n'
                self.assertTrue(any('unlisted' in reason for _, reason in
                                    check_host_contract(changed, module_path=path.name)))


if __name__ == '__main__':
    unittest.main()
