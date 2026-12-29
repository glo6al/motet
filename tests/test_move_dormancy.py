"""The preparation has no startup, send, worker, page or command caller."""
import ast
from pathlib import Path
import sys
import unittest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / 'src'))
import _duplum_path
from duplum.host import HOST_CALLS, HOST_MEMBERS


class DormancyTests(unittest.TestCase):
    def test_host_contract_stays_at_fourteen_and_preflight_has_no_daily_importer(self):
        self.assertEqual(len(HOST_CALLS | HOST_MEMBERS), 14)
        found = []
        for folder in ('src', 'scripts', 'duplum/src'):
            for path in (ROOT / folder).rglob('*.py'):
                if path.name == 'officer_move_preflight.py':
                    continue  # This dormant adapter imports the bridge's facts type only.
                if path.relative_to(ROOT).as_posix() == 'duplum/src/duplum/split_requests.py':
                    continue  # Dormant ownership entry uses the canonical historical binding.
                tree = ast.parse(path.read_text(encoding='utf-8'))
                for node in ast.walk(tree):
                    if isinstance(node, ast.Import):
                        names = [alias.name for alias in node.names]
                    elif isinstance(node, ast.ImportFrom):
                        names = [node.module or ''] + [alias.name for alias in node.names]
                    else:
                        continue
                    if any(name.rsplit('.', 1)[-1] in ('move_preflight', 'officer_move_preflight', 'row_import')
                           for name in names):
                        found.append(path.relative_to(ROOT).as_posix())
        self.assertEqual(found, [])


if __name__ == '__main__':
    unittest.main()
