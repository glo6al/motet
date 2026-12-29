"""Pin the offline importer to the host's actual display declarations."""
import ast
from pathlib import Path
import sys
import unittest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / 'duplum' / 'src'))
from duplum.move_records import MoveHostOperations


class HostSchemaTests(unittest.TestCase):
    def test_importer_display_declarations_equal_host_source(self):
        tree = ast.parse((ROOT / 'src' / 'officer_owner_mirror.py').read_text(encoding='utf-8'))
        owner_ddl, = (node.value for node in tree.body if isinstance(node, ast.Assign)
                      and any(isinstance(target, ast.Name) and target.id == '_DDL' for target in node.targets))
        expected = ast.literal_eval(owner_ddl)
        self.assertEqual(MoveHostOperations.MIRROR_SCHEMA,
                         {name: expected[name] for name in ('owner_copies', 'owner_mirror_cursor')})
        maximum, = (node.value.elts[0] for node in tree.body if isinstance(node, ast.Assign)
                    and any(isinstance(target, ast.Tuple) and target.elts[0].id == 'MAX_RETAINED'
                            for target in node.targets))
        self.assertEqual(MoveHostOperations.MAX_DISPLAY_COPIES, ast.literal_eval(maximum))


if __name__ == '__main__':
    unittest.main()
