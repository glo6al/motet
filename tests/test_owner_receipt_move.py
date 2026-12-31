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


# Captured from eac3f72 before editing the source. These are the two raw
# ast.dump formats: one includes empty AST fields and the other omits them.
# No interpreter-version branch selects a different assertion.
BASE_FUNCTIONS = {
    '_finite': frozenset({
        'a6de332ec7a0a9a26367284ee9a4ff490e105416ca5375e167401b589bed311b',
        'b17551e433efb57dafd9809d4088e7723b9a6960c46f48efd1b8faa5201760ff',
    }),
    '_receipt_key': frozenset({
        '44922210c6fb0bbf8cd1ec25d4020ddd964b56d6ddcb118c254d47cc70dfe2ce',
        'd3206d575f786eef057fd8df8e0df2c1ef068fff7f0aa168639935d56f0bbc83',
    }),
    'validate_receipt': frozenset({
        '2462c2f9f3ff96fc953c0df8305a9006e11000db9d8f39e549cc3def686b85e2',
        '68479538d43ab43484b12b4bdd9b8609e33a413405f88124c8b0d1b2a0fb45c1',
    }),
}
SOURCE = ROOT / 'duplum' / 'src' / 'duplum' / 'owner_receipts.py'


def fingerprint(node):
    return hashlib.sha256(ast.dump(node, include_attributes=False).encode('utf-8')).hexdigest()


class ReceiptMoveTests(unittest.TestCase):
    def functions(self):
        tree = ast.parse(SOURCE.read_text(encoding='utf-8'))
        return {node.name: node for node in tree.body if isinstance(node, ast.FunctionDef)}

    def test_moved_functions_match_the_pre_edit_base_ast_captures(self):
        functions = self.functions()
        self.assertEqual(set(functions), set(BASE_FUNCTIONS))
        for name, expected in BASE_FUNCTIONS.items():
            with self.subTest(function=name):
                self.assertIn(fingerprint(functions[name]), expected)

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
                self.assertNotIn(fingerprint(changed), BASE_FUNCTIONS[name])
            with self.subTest(function=name, change='declaration'):
                changed = copy.deepcopy(node)
                changed.decorator_list.append(ast.Name(id='fictional_wrapper', ctx=ast.Load()))
                self.assertNotIn(fingerprint(changed), BASE_FUNCTIONS[name])


if __name__ == '__main__':
    unittest.main()
