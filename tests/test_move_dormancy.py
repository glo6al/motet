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
        split = {'apply_import_d', 'apply_import_h', 'verify_import_d', 'verify_import_h', 'digest_d'}
        for folder in ('src', 'scripts', 'duplum/src'):
            for path in (ROOT / folder).rglob('*.py'):
                if path.name == 'officer_move_preflight.py':
                    continue  # This dormant adapter imports the bridge's facts type only.
                tree = ast.parse(path.read_text(encoding='utf-8'))
                relative = path.relative_to(ROOT).as_posix()
                for node in ast.walk(tree):
                    if (relative not in {'duplum/src/duplum/move_import.py', 'duplum/src/duplum/move_coordinator.py'}
                            and isinstance(node, ast.Attribute)
                            and node.attr in split):
                        found.append(relative)
                    if isinstance(node, ast.Import):
                        names = [alias.name for alias in node.names]
                    elif isinstance(node, ast.ImportFrom):
                        names = [node.module or ''] + [alias.name for alias in node.names]
                    else:
                        continue
                    imports = {name.rsplit('.', 1)[-1] for name in names}
                    if relative == 'duplum/src/duplum/move_import.py':
                        imports -= {'move_preflight', 'row_import'}
                    if relative in ('duplum/src/duplum/fold_back_tables.py', 'duplum/src/duplum/put_back_wording.py'):
                        imports -= {'fold_back'}
                    if relative == 'duplum/src/duplum/move_coordinator.py':
                        imports -= {'move_digest', 'move_import', 'move_preflight', 'move_result', 'move_stop'}
                    if relative == 'duplum/src/duplum/move_storage.py':
                        imports -= {'move_stop'}
                    if imports & ({'move_coordinator', 'move_result', 'move_stop', 'move_preflight',
                                   'officer_move_preflight', 'row_import', 'move_import',
                                   'fold_back', 'downgrade_archive', 'fold_back_tables', 'put_back_wording',
                                   'move_digest'} | split):
                        found.append(relative)
        self.assertEqual(found, [])

    def test_move_flush_and_one_file_openers_are_dormant(self):
        allowed = {'duplum/src/duplum/move_storage.py', 'duplum/src/duplum/private_storage.py',
                   'duplum/src/duplum/move_coordinator.py'}
        helpers = {'full_flush', 'folder_barrier', 'open_partner_builder', 'open_host_switch',
                   'open_partner_finisher', 'publish_partner', 'qualify_move_storage'}
        callers = []
        for folder in ('src', 'scripts', 'duplum/src'):
            for path in (ROOT / folder).rglob('*.py'):
                relative = path.relative_to(ROOT).as_posix()
                if relative in allowed:
                    continue
                for node in ast.walk(ast.parse(path.read_text(encoding='utf-8'))):
                    if ((isinstance(node, ast.Attribute) and node.attr in helpers)
                            or (isinstance(node, ast.alias) and node.name in helpers)):
                        callers.append(relative)
        self.assertEqual(callers, [])


if __name__ == '__main__':
    unittest.main()
