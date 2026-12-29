"""Checked-file authority is separate from ordinary delivery-data permissions."""
import ast
import importlib.util
from pathlib import Path
import sys
import unittest
from unittest.mock import patch
from duplum import storage, storage_access as access


def _checker():
    path = Path(__file__).with_name('test_delivery_storage_contract.py')
    spec = importlib.util.spec_from_file_location('_storage_authority_contract_checker', path)
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


checker = _checker()
PATH = 'duplum/src/duplum/storage.py'
READ_NAMES = frozenset({'synchronous', 'journal_mode', 'host_application_id', 'host_user_version',
    'metadata', 'tables', 'application_id', 'host_schema_count', 'partner_schema_count', 'partner_application_id', 'integrity_check', 'application_id_schema', 'user_version_schema'})
CONTROL_NAMES = frozenset({'set_full_sync', 'secure_delete_on', 'set_proof_origin', 'attach_recovery_scope', 'attach_partner'})
GATES = frozenset({'_delete_mode', '_read_meta', 'read_host_marker'})
# Existing authority/lifetime boundaries: no new transaction or commit owner.
BOUNDARIES = frozenset({'_full_sync', 'open_checked', 'initialize_proof', 'recover'})
EXPRESSIONS = {
    'set_full_sync': "self.db.execute('PRAGMA ' + schema + '.synchronous=FULL')",
    'synchronous': "self.db.execute('PRAGMA ' + schema + '.synchronous')",
    'journal_mode': "self.db.execute('PRAGMA ' + schema + '.journal_mode')",
    'metadata': "self.db.execute('SELECT id,version,origin,min_reader,state FROM ' + schema + '.duplum_meta')",
    'tables': "self.db.execute(\"SELECT name FROM sqlite_master WHERE type='table'\")",
    'secure_delete_on': "self.db.execute('PRAGMA secure_delete = ON')",
    'set_proof_origin': "self.db.execute('PRAGMA application_id = %d' % origin)",
    'attach_recovery_scope': "self.db.execute(\"ATTACH DATABASE ':memory:' AS recovery_scope\")",
    'attach_partner': "self.db.execute('ATTACH DATABASE ? AS duplum', (uri,))",
    'host_application_id': "self.db.execute('PRAGMA main.application_id')",
    'host_user_version': "self.db.execute('PRAGMA main.user_version')",
    'application_id': "self.db.execute('PRAGMA application_id')",
    'host_schema_count': "self.db.execute('SELECT COUNT(*) FROM main.sqlite_schema')",
    'partner_schema_count': "self.db.execute('SELECT COUNT(*) FROM duplum.sqlite_schema')",
    'partner_application_id': "self.db.execute('PRAGMA duplum.application_id')",
}


def _class(source):
    return next(node for node in ast.parse(source).body if isinstance(node, ast.ClassDef) and node.name == 'StorageOperations')


def _body(node):
    result = list(node.body)
    if result and isinstance(result[0], ast.Expr) and isinstance(result[0].value, ast.Constant) and isinstance(result[0].value.value, str):
        result = result[1:]
    return result


class StorageAuthorityContractTests(unittest.TestCase):
    def test_complete_opener_family_closes_without_delivery_permissions(self):
        self.assertNotIn('opener_gates_and_recovery', access.REMAINING_FAMILIES)
        remaining = {key for values in access.REMAINING_FAMILIES.values() for key in values}
        self.assertEqual((len(access.REMAINING_FAMILIES), len(remaining)), (11, 88))
        reads = {(PATH, 'StorageOperations.' + name) for name in READ_NAMES}
        controls = {(PATH, 'StorageOperations.' + name) for name in CONTROL_NAMES}
        self.assertEqual(access.STORAGE_IMPLEMENTATION_READERS, reads)
        self.assertEqual(access.STORAGE_IMPLEMENTATION_WRITERS, controls)
        self.assertEqual((len(reads), len(controls), len(GATES), len(BOUNDARIES)), (13, 5, 3, 4))
        self.assertTrue({(PATH, name) for name in GATES} <= access.CLOSED_READERS)
        self.assertTrue({(PATH, name) for name in BOUNDARIES} <= access.CLOSED_BOUNDARIES)
        self.assertFalse({(PATH, name) for name in GATES | BOUNDARIES} & remaining)
        self.assertTrue({(PATH, name) for name in GATES | BOUNDARIES} <= set(access.CLOSED_CALLS))
        self.assertFalse((reads | controls) & (access.IMPLEMENTATION_READERS | access.IMPLEMENTATION_WRITERS | access.IMPLEMENTATION_BOUNDARIES))
        self.assertFalse(reads & controls)

    def test_backend_keeps_only_the_exact_db_without_opener_lock_or_class_work(self):
        source = Path(storage.__file__).read_text(encoding='utf-8')
        owner = _class(source)
        self.assertEqual((owner.bases, owner.keywords, owner.decorator_list), ([], [], []))
        nodes = _body(owner)
        self.assertTrue(all(isinstance(node, (ast.Assign, ast.FunctionDef)) for node in nodes))
        fields = [node for node in nodes if isinstance(node, ast.Assign)]
        self.assertEqual([ast.dump(node, include_attributes=False) for node in fields],
                         [ast.dump(ast.parse("__slots__ = ('db',)").body[0], include_attributes=False)])
        methods = {node.name: node for node in nodes if isinstance(node, ast.FunctionDef)}
        self.assertEqual(set(methods), {'__init__', 'integrity_check', 'application_id_schema', 'user_version_schema'} | set(EXPRESSIONS))
        self.assertEqual([ast.dump(node, include_attributes=False) for node in _body(methods['__init__'])],
                         [ast.dump(ast.parse('self.db = db').body[0], include_attributes=False)])
        self.assertEqual([argument.arg for argument in methods['__init__'].args.args], ['self', 'db'])
        marker = object()
        self.assertIs(storage.StorageOperations(marker).db, marker)

    def test_fifteen_cursor_operations_keep_exact_expressions_and_original_formatting(self):
        source = Path(storage.__file__).read_text(encoding='utf-8')
        methods = {node.name: node for node in _class(source).body if isinstance(node, ast.FunctionDef)}
        for name, expression in EXPRESSIONS.items():
            with self.subTest(operation=name):
                method = methods[name]
                self.assertEqual([ast.dump(node, include_attributes=False) for node in _body(method)],
                                 [ast.dump(ast.Return(value=ast.parse(expression, mode='eval').body), include_attributes=False)])
                self.assertFalse(method.decorator_list)
                self.assertFalse(method.args.defaults)
                self.assertFalse(method.args.kwonlyargs)

    def test_backup_verification_queries_have_exact_alias_guards_and_readonly_sql(self):
        source = Path(storage.__file__).read_text(encoding='utf-8')
        methods = {node.name: node for node in _class(source).body if isinstance(node, ast.FunctionDef)}
        for name, suffix in (('integrity_check', '.integrity_check'),
                             ('application_id_schema', '.application_id'),
                             ('user_version_schema', '.user_version')):
            expected = ast.parse("def checked(self, schema='main'):\n"
                                 "    if schema not in ('main', 'duplum', 'host'):\n"
                                 "        raise ValueError('schema')\n"
                                 "    return self.db.execute('PRAGMA ' + schema + " + repr(suffix) + ")\n").body[0]
            actual = methods[name]
            self.assertEqual(ast.dump(actual.args, include_attributes=False), ast.dump(expected.args, include_attributes=False))
            self.assertEqual([ast.dump(node, include_attributes=False) for node in _body(actual)],
                             [ast.dump(node, include_attributes=False) for node in _body(expected)])
            self.assertFalse(actual.decorator_list)

    def test_local_closed_wrappers_reject_raw_access_and_unknown_forwarding(self):
        source = Path(storage.__file__).read_text(encoding='utf-8')
        functions = {node.name: node for node in ast.parse(source).body if isinstance(node, ast.FunctionDef)}
        # The existing full census runs once; these checks scan only one function.
        for name in sorted(GATES | BOUNDARIES):
            key = (PATH, name)
            with self.subTest(wrapper=name):
                node = functions[name]
                clean = ast.get_source_segment(source, node)
                options = dict(remaining={}, implementation=set(), closed={key}, allowed_calls={key: access.CLOSED_CALLS[key]})
                self.assertEqual(checker.check_storage_access({PATH: clean}, **options), [])
                position = _body(node)[0].lineno - node.lineno
                lines = clean.splitlines(True)
                for statement, reason in [('connection.execute("SELECT 1")', 'closed_reader_raw_access'),
                                          ('unlisted_storage_operation()', 'unlisted_closed_call')]:
                    with self.subTest(statement=statement):
                        changed = ''.join(lines[:position]) + '    ' + statement + '\n' + ''.join(lines[position:])
                        compile(changed, PATH, 'exec')
                        self.assertIn(reason, {kind for kind, _ in checker.check_storage_access({PATH: changed}, **options)})

    def test_default_checker_uses_both_storage_roles_without_a_module_exemption(self):
        source = Path(storage.__file__).read_text(encoding='utf-8')
        snippet = ast.get_source_segment(source, _class(source))
        with patch.multiple(access, IMPLEMENTATION_READERS=frozenset(), IMPLEMENTATION_WRITERS=frozenset(), IMPLEMENTATION_BOUNDARIES=frozenset(),
                            PROOF_IMPLEMENTATION_READERS=frozenset(), PROOF_IMPLEMENTATION_BOUNDARIES=frozenset(),
                            NAMESPACE_IMPLEMENTATION_READERS=frozenset(), NAMESPACE_IMPLEMENTATION_WRITERS=frozenset(),
                            NAMESPACE_IMPLEMENTATION_BOUNDARIES=frozenset(),
                            NATIVE_IMPLEMENTATION_READERS=frozenset(), NATIVE_IMPLEMENTATION_WRITERS=frozenset(), INSPECTION_IMPLEMENTATION_READERS=frozenset(), INSPECTION_IMPLEMENTATION_BOUNDARIES=frozenset(), OFFLINE_IMPLEMENTATION_READERS=frozenset(), OFFLINE_IMPLEMENTATION_WRITERS=frozenset(), OFFLINE_IMPLEMENTATION_BOUNDARIES=frozenset(), OWNER_IMPLEMENTATION_READERS=frozenset(), OWNER_IMPLEMENTATION_WRITERS=frozenset(), OWNER_IMPLEMENTATION_BOUNDARIES=frozenset(), OWNER_ADMIN_IMPLEMENTATION_READERS=frozenset(), OWNER_ADMIN_IMPLEMENTATION_WRITERS=frozenset(), PROTECTION_IMPLEMENTATION_READERS=frozenset()):
            self.assertEqual(checker.check_storage_access({PATH: snippet}, remaining={}, closed=set(), allowed_calls={}), [])
            changed = snippet + '\ndef unrelated(db):\n    return db.execute("SELECT 1")\n'
            self.assertIn('unclassified_raw_access', {kind for kind, _ in checker.check_storage_access({PATH: changed}, remaining={}, closed=set(), allowed_calls={})})


if __name__ == '__main__':
    unittest.main()
