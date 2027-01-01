"""The receipt validator moves unchanged and keeps its existing host API."""
import ast
import copy
import hashlib
from pathlib import Path
import sys
import unittest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / 'src'))
import _duplum_path
import officer_owner_admission
from duplum import owner_receipts


# Exact function source captured before the move from eac3f72.
BASE_FUNCTIONS = frozenset({'_finite', '_receipt_key', 'validate_receipt'})
FIXTURE = ROOT / 'tests/fixtures/owner_receipt_functions_eac3.py.txt'
FIXTURE_SHA256 = 'b4ea2c3ca3089d656b5dae0d2fb396792d845cee111435494c21751752510554'
SOURCE = ROOT / 'duplum' / 'src' / 'duplum' / 'owner_receipts.py'


class ReceiptMoveTests(unittest.TestCase):
    def functions(self):
        tree = ast.parse(SOURCE.read_text(encoding='utf-8'))
        return {node.name: node for node in tree.body if isinstance(node, ast.FunctionDef)}

    def baseline_functions(self):
        raw = FIXTURE.read_bytes()
        self.assertEqual(hashlib.sha256(raw).hexdigest(), FIXTURE_SHA256)
        tree = ast.parse(raw.decode('utf-8'))
        functions = {node.name: node for node in tree.body if isinstance(node, ast.FunctionDef)}
        self.assertEqual(set(functions), BASE_FUNCTIONS)
        return functions

    def test_moved_functions_match_the_pinned_pre_edit_source(self):
        functions, baseline = self.functions(), self.baseline_functions()
        self.assertEqual(set(functions), BASE_FUNCTIONS)
        for name in BASE_FUNCTIONS:
            with self.subTest(function=name):
                self.assertEqual(ast.dump(functions[name], include_attributes=False),
                                 ast.dump(baseline[name], include_attributes=False))

    def test_host_reexports_the_same_three_function_objects(self):
        for name in BASE_FUNCTIONS:
            with self.subTest(function=name):
                self.assertIs(getattr(officer_owner_admission, name), getattr(owner_receipts, name))

    def test_imports_stay_in_the_standard_library_and_owner_protocol(self):
        tree = ast.parse(SOURCE.read_text(encoding='utf-8'))
        found = []
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                found.extend(('import', alias.name, alias.asname) for alias in node.names)
            elif isinstance(node, ast.ImportFrom):
                found.extend(('from', node.module, node.level, alias.name, alias.asname)
                             for alias in node.names)
        self.assertEqual(sorted(found), sorted([
            ('import', 'copy', None),
            ('import', 'math', None),
            ('import', 're', None),
            ('import', 'uuid', None),
            ('from', 'duplum.owner_protocol', 0, 'ProtocolError', None),
            ('from', 'duplum.owner_protocol', 0, 'Refusal', None),
        ]))

    def test_nonempty_body_and_declaration_changes_cannot_match_the_base_pin(self):
        for name, node in self.functions().items():
            with self.subTest(function=name, change='body'):
                changed = copy.deepcopy(node)
                changed.body.append(ast.Expr(value=ast.Constant(value='Fictional changed body.')))
                self.assertNotEqual(ast.dump(changed, include_attributes=False),
                                    ast.dump(self.baseline_functions()[name], include_attributes=False))
            with self.subTest(function=name, change='declaration'):
                changed = copy.deepcopy(node)
                changed.decorator_list.append(ast.Name(id='fictional_wrapper', ctx=ast.Load()))
                self.assertNotEqual(ast.dump(changed, include_attributes=False),
                                    ast.dump(self.baseline_functions()[name], include_attributes=False))


if __name__ == '__main__':
    unittest.main()
