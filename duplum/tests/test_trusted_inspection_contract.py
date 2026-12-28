"""The host safeguard expression belongs to one declared joint read and caller."""
import ast
import importlib.util
from pathlib import Path
import sys
import unittest
from duplum import storage_access as access

path = Path(__file__).with_name('test_delivery_storage_contract.py')
spec = importlib.util.spec_from_file_location('_trusted_inspection_checker', path)
checker = importlib.util.module_from_spec(spec)
sys.modules[spec.name] = checker
spec.loader.exec_module(checker)

CALLER = ('duplum/src/duplum/move_preflight.py', '_rows')
TERMINAL = ('duplum/src/duplum/move_records.py', 'MoveInspectionOperations.classified_payloads')
CALL = 'MoveInspectionOperations(db).classified_payloads(payload_sql)'


def source(name='_rows', expression=CALL):
    return 'def ' + name + '(db, payload_sql, other):\n    return ' + expression + '\n'


class TrustedInspectionContractTests(unittest.TestCase):
    def test_joint_read_and_sole_original_caller_are_explicit(self):
        self.assertEqual(access.INSPECTION_JOINT_READERS, {TERMINAL})
        self.assertEqual(access.INSPECTION_JOINT_CALLS, {CALLER: CALL})
        self.assertTrue(access.INSPECTION_JOINT_READERS <= access.INSPECTION_IMPLEMENTATION_READERS)
        self.assertFalse(access.INSPECTION_JOINT_READERS & access.DELIVERY_IMPLEMENTATION_READERS)
        self.assertIn(CALLER, access.CLOSED_READERS)

    def test_current_source_keeps_the_original_complete_host_expression_call(self):
        sources, host = checker.current_sources()
        self.assertEqual(checker.check_storage_access(sources, include_host=host), [])
        node = next(n for n in ast.parse(sources[CALLER[0]]).body
                    if isinstance(n, ast.FunctionDef) and n.name == CALLER[1])
        self.assertEqual(checker._inspection_joint_authority_failures(ast.unparse(node), CALLER[0]), [])
        self.assertEqual(checker._inspection_joint_authority_failures(source(), CALLER[0]), [])

    def test_a_new_caller_is_refused_even_if_its_call_list_would_allow_it(self):
        for filename, name in ((CALLER[0], 'other'), ('duplum/src/duplum/fictional.py', '_rows')):
            key = (filename, name)
            with self.subTest(key=key):
                failures = checker.check_storage_access({filename:source(name)}, remaining={}, implementation=set(),
                    closed={key}, allowed_calls={key:{'MoveInspectionOperations',
                        'MoveInspectionOperations().classified_payloads'}})
                self.assertIn('inspection_joint_authority', {kind for kind,_ in failures})
                self.assertNotIn('unlisted_closed_call', {kind for kind,_ in failures})

    def test_original_call_keeps_its_binding_and_exactly_one_use(self):
        for expression in (CALL.replace('(db)', '(other)'),
                           CALL.replace('(payload_sql)', "('0')"),
                           CALL.replace('(payload_sql)', '(payload_sql=payload_sql)'),
                           '(lambda: ' + CALL + ')()',
                           'MoveInspectionOperations(db).classified_payloads'):
            with self.subTest(expression=expression):
                failures = checker._inspection_joint_authority_failures(source(expression=expression), CALLER[0])
                self.assertIn('inspection_joint_authority', {kind for kind,_ in failures})
        for body in ('    return None\n', '    ' + CALL + '\n    return ' + CALL + '\n'):
            with self.subTest(body=body):
                changed = 'def _rows(db, payload_sql):\n' + body
                failures = checker._inspection_joint_authority_failures(changed, CALLER[0])
                self.assertIn(('inspection_joint_cardinality', CALLER), failures)

    def test_capture_literal_lookup_bare_alias_and_nested_scopes_are_refused(self):
        expressions = ('records.classified_payloads', "getattr(records, 'classified_payloads')",
                       "hasattr(records, 'classified_payloads')", 'classified_payloads')
        for expression in expressions:
            with self.subTest(expression=expression):
                failures = checker._inspection_joint_authority_failures(source('other', expression), CALLER[0])
                self.assertIn('inspection_joint_authority', {kind for kind,_ in failures})
        for expression in ('[' + CALL + ' for item in ()]', '{' + CALL + ' for item in ()}',
                           '{item: ' + CALL + ' for item in ()}', '(' + CALL + ' for item in ())'):
            with self.subTest(expression=expression):
                failures = checker._inspection_joint_authority_failures(source(expression=expression), CALLER[0])
                self.assertIn('inspection_joint_authority', {kind for kind,_ in failures})
                self.assertIn(('inspection_joint_cardinality', CALLER), failures)
        nested = ('def _rows(db, payload_sql):\n    def inner():\n        return ' + CALL + '\n    return inner\n')
        failures = checker._inspection_joint_authority_failures(nested, CALLER[0])
        self.assertIn('inspection_joint_authority', {kind for kind,_ in failures})
        self.assertIn(('inspection_joint_cardinality', CALLER), failures)


if __name__ == '__main__':
    unittest.main()
