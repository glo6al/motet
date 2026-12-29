"""Finite dormant split-request authorities; no module-wide SQL permission."""
import ast
from functools import lru_cache
import importlib.util
from pathlib import Path
import sys
import unittest

from duplum import storage_access as access

path = Path(__file__).with_name('test_delivery_storage_contract.py')
spec = importlib.util.spec_from_file_location('_split_request_storage_checker', path)
checker = importlib.util.module_from_spec(spec)
sys.modules[spec.name] = checker
spec.loader.exec_module(checker)

PACKAGE = Path(__file__).resolve().parents[1]
ROOT = PACKAGE.parent
UNIT = 'duplum/src/duplum/split_requests.py'

EXPECTED = {
    'CLOSED_READERS': frozenset({
        'SplitNotReady.__init__', 'SplitRequestStore.__init__',
        'SplitRequestStore._facts', 'SplitRequestStore._historical',
        'SplitRequestStore._payload', 'SplitRequestStore._provenance',
        'SplitRequestStore._read_rows', 'SplitRequestStore._reserved',
        'SplitRequestStore._snapshot', 'SplitRequestStore.owner', 'SplitRequestStore.rows',
        '_ProgressReservation.__init__', '_ProgressReservation.host_scope',
        '_ProgressReservation.reserved', '_ProgressStore.__init__',
    }),
    'CLOSED_WRITERS': frozenset({'SplitRequestStore.write_in'}),
    'CLOSED_BOUNDARIES': frozenset({'SplitRequestStore._held', 'SplitRequestStore.save'}),
}
EXPECTED_HOST = {
    (UNIT, 'SplitRequestStore._facts'): frozenset({'self.protection.classify_request_ids'}),
    (UNIT, 'SplitRequestStore._snapshot'): frozenset({'self.protection.classified_rows'}),
    (UNIT, 'SplitRequestStore._payload'): frozenset({'self.protection._captured'}),
}


@lru_cache(maxsize=None)
def _tree(source):
    # Pure read-only inspections share trees by exact source text. A planted
    # edit has different bytes and therefore receives its own parsed tree.
    return ast.parse(source)


@lru_cache(maxsize=None)
def _captured_owners(source):
    result = set()
    def walk(node, prefix=()):
        if isinstance(node, (ast.ClassDef, ast.FunctionDef, ast.AsyncFunctionDef)):
            prefix += (node.name,)
        if isinstance(node, ast.Attribute) and node.attr == '_captured':
            result.add('.'.join(prefix) if prefix else '<module>')
        for child in ast.iter_child_nodes(node):
            walk(child, prefix)
    walk(_tree(source))
    return frozenset(result)


def capture_sites(sources):
    """Literal captured-cell access, including a captured bound-method reference."""
    return {(path, owner) for path, source in sources.items()
            for owner in _captured_owners(source)}


@lru_cache(maxsize=None)
def _activation_reasons(source):
    failures = set()
    dormant = {'split_requests', 'split_fixture_support'}
    for node in ast.walk(_tree(source)):
        imports = []
        if isinstance(node, ast.Import):
            imports = [item.name for item in node.names]
        elif isinstance(node, ast.ImportFrom):
            imports = [node.module or ''] + [item.name for item in node.names]
        if any(name.rsplit('.', 1)[-1] in dormant for name in imports):
            failures.add('import')
        if isinstance(node, ast.Call):
            callee = checker._call_name(node.func) or ''
            if callee.rsplit('.', 1)[-1] == 'SplitRequestStore':
                failures.add('construct')
    return frozenset(failures)


def activation_sites(sources):
    """Direct literal imports/constructors, not runtime-created module names."""
    return {(path, reason) for path, source in sources.items()
            for reason in _activation_reasons(source)}


class SplitRequestContractTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.source = (ROOT / UNIT).read_text(encoding='utf-8')
        cls.facts = checker.source_facts(cls.source, UNIT)
        cls.keys = {(UNIT, name) for names in EXPECTED.values() for name in names}
        cls.options = dict(remaining={}, implementation=set(), closed=cls.keys,
            allowed_calls={key: access.CLOSED_CALLS[key] for key in cls.keys}, include_host=False)
        cls.product_sources = {path.relative_to(ROOT).as_posix(): path.read_text(encoding='utf-8')
            for folder in (PACKAGE / 'src' / 'duplum', ROOT / 'src') if folder.is_dir()
            for path in folder.rglob('*.py')}

    def test_all_unit_methods_have_exact_disjoint_closed_roles_and_finite_calls(self):
        scopes, raw, calls = self.facts
        methods = {name for name in scopes if '.' in name}
        self.assertEqual(methods, {name for _, name in self.keys})
        seen = set()
        for role, names in EXPECTED.items():
            expected = {(UNIT, name) for name in names}
            actual = {key for key in getattr(access, role) if key[0] == UNIT}
            self.assertEqual(actual, expected)
            self.assertFalse(seen & actual)
            seen |= actual
        self.assertEqual(seen, self.keys)
        self.assertFalse(raw)
        for key in sorted(self.keys):
            with self.subTest(owner=key):
                self.assertEqual(access.CLOSED_CALLS[key], {call for _, call in calls.get(key[1], ())})
        self.assertEqual(checker._raw_call_contract_failures(self.options['allowed_calls']), [])
        self.assertEqual(checker.check_storage_access_cached({UNIT: self.source}, **self.options), [])

    def test_every_unit_owner_refuses_direct_sql_and_an_unlisted_call(self):
        facts = {UNIT: self.facts}
        for statement, reason in (
                ('connection.execute("SELECT 1")', 'closed_reader_raw_access'),
                ('unlisted_split_helper()', 'unlisted_closed_call')):
            changed = checker.isolated_owner_sources(facts, self.keys, statement)
            failures = checker.check_storage_access_cached(changed, **self.options)
            for key in sorted(self.keys):
                with self.subTest(owner=key, statement=statement):
                    self.assertIn(key, checker.failure_owners(failures, reason))

    def test_host_policy_has_only_the_three_exact_consumers_and_one_captured_cell_consumer(self):
        self.assertEqual(access.SPLIT_HOST_PROTECTION_CALLS, EXPECTED_HOST)
        actual = {}
        for owner, calls in self.facts[2].items():
            members = {name for _, name in calls if name and name.startswith('self.protection.')}
            if members:
                actual[(UNIT, owner)] = frozenset(members)
        self.assertEqual(actual, EXPECTED_HOST)
        package_sources = {path: source for path, source in self.product_sources.items()
                           if path.startswith('duplum/src/duplum/')}
        expected = {(UNIT, 'SplitRequestStore._payload')}
        self.assertEqual(capture_sites(package_sources), expected)
        for body in ('return policy._captured((0, None))', 'return policy._captured'):
            planted = dict(package_sources)
            planted['duplum/src/duplum/fictional.py'] = 'def outside(policy):\n    ' + body + '\n'
            self.assertEqual(capture_sites(planted) - expected,
                             {('duplum/src/duplum/fictional.py', 'outside')})
        constructor = self.facts[0]['SplitRequestStore.__init__']
        reflected = [node.args[1].value for node in ast.walk(constructor)
                     if isinstance(node, ast.Call) and isinstance(node.func, ast.Name)
                     and node.func.id == 'getattr' and len(node.args) >= 2
                     and isinstance(node.args[1], ast.Constant)]
        self.assertEqual(sorted(reflected), ['classify_request_ids', 'views'])
        payload = self.facts[0]['SplitRequestStore._payload']
        captures = [node for node in ast.walk(payload) if isinstance(node, ast.Call)
                    and checker._call_name(node.func) == 'self.protection._captured']
        self.assertEqual(len(captures), 1)
        self.assertEqual([ast.unparse(arg) for arg in captures[0].args],
                         ['(1, payload.encode(_ENCODINGS[h_encoding]))'])
        self.assertEqual(captures[0].keywords, [])

    def test_progress_adapter_keeps_only_its_bridge_connection_and_finite_reservation(self):
        scopes = self.facts[0]
        fields = scopes['_ProgressStore.__init__'].body
        self.assertEqual([ast.unparse(statement) for statement in fields], [
            'self.db = requests.views.bridge.db',
            'self.lock = requests.views.bridge.lock',
            'self.reservation = _ProgressReservation(requests)',
        ])
        self.assertEqual(ast.unparse(scopes['_ProgressReservation.__init__'].body[0]),
                         'self.requests = requests')
        self.assertEqual([ast.unparse(statement) for statement in scopes['_ProgressReservation.host_scope'].body],
                         ['return nullcontext()'])
        self.assertEqual([ast.unparse(statement) for statement in scopes['_ProgressReservation.reserved'].body],
                         ['return self.requests._reserved(ident)'])

    def test_unit_imports_no_host_and_no_product_path_selects_it(self):
        imports = []
        for node in ast.parse(self.source).body:
            if isinstance(node, ast.Import):
                imports.extend(item.name for item in node.names)
            elif isinstance(node, ast.ImportFrom):
                imports.append(node.module or '')
        self.assertTrue(imports)
        self.assertTrue(all(name in {'contextlib', 'copy', 'json'} or name.startswith('duplum.')
                            or name == 'duplum' for name in imports), imports)
        self.assertEqual(activation_sites(self.product_sources), set())
        for body in ('import duplum.split_requests', 'from duplum import split_requests',
                     'from duplum.split_requests import SplitRequestStore as Entry',
                     'import split_fixture_support', 'SplitRequestStore(views, protection)',
                     'entry.SplitRequestStore(views, protection)'):
            planted = dict(self.product_sources)
            planted['src/fictional.py'] = body + '\n'
            self.assertTrue(activation_sites(planted), body)


if __name__ == '__main__':
    unittest.main()
