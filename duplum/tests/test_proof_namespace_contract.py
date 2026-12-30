"""Proof and mixed namespace authority stays outside ordinary delivery permissions."""
import ast
from copy import deepcopy
import importlib.util
from pathlib import Path
import sys
import unittest
from unittest.mock import patch
from duplum import namespace_records, proof_records, storage_access as access


def _checker():
    path = Path(__file__).with_name('test_delivery_storage_contract.py')
    spec = importlib.util.spec_from_file_location('_proof_namespace_contract_checker', path)
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


checker = _checker()
PROOF_PATH = 'duplum/src/duplum/proof_records.py'
NAMESPACE_PATH = 'duplum/src/duplum/namespace_records.py'
SCHEMA_PATH = 'duplum/src/duplum/namespace.py'
EXPECTED_OPERATIONS = {'NamespaceOperations': {'begin_reservation': ('self', "return self.db.execute('BEGIN IMMEDIATE')"),
                         'commit_reservation': ('self', 'return self.db.commit()'),
                         'conflict': ('self, ident, columns',
                                      "if type(columns) not in (tuple, list) or not columns:\n    raise ValueError('Unsupported namespace conflict columns.')\nqueries = []\nfor pair in columns:\n    if type(pair) is not tuple or any((type(name) is not str for name in pair)):\n        raise ValueError('Unsupported namespace conflict columns.')\n    try:\n        queries.append(_CONFLICT_QUERIES[pair])\n    except KeyError:\n        raise ValueError('Unsupported namespace conflict columns.') from None\nconflict = ' UNION ALL '.join(queries)\nreturn self.db.execute(conflict + ' LIMIT 1', (ident,) * len(columns))"),
                         'create_foreign_table': ('self',
                                                  'from duplum import namespace\n'
                                                  'return self.db.execute(namespace.FOREIGN_SQL)'),
                         'existing_class': ('self, ident',
                                            "return self.db.execute('SELECT class FROM main.foreign_ids WHERE "
                                            "id=?', (ident,))"),
                         'foreign_triggers': ('self, table',
                                              'return self.db.execute("SELECT 1 FROM main.sqlite_master WHERE '
                                              'type=\'trigger\' AND tbl_name=? LIMIT 1", (table,))'),
                         'insert_foreign': ('self, ident, category',
                                            "return self.db.execute('INSERT INTO main.foreign_ids VALUES (?,?)', "
                                            '(ident, category))'),
                         'install_trigger_change': ('self, statement', 'return self.db.execute(statement)'),
                         'rollback_reservation': ('self', 'return self.db.rollback()'),
                         'schema_object': ('self, name',
                                           "return self.db.execute('SELECT type,sql FROM main.sqlite_master WHERE "
                                           "name=?', (name,))"),
                         'schema_triggers': ('self, prefix',
                                             'return self.db.execute("SELECT name,sql FROM main.sqlite_master '
                                             'WHERE type=\'trigger\' AND substr(name,1,?)=?", (len(prefix), '
                                             'prefix))'),
                         'tables': ('self',
                                    'return self.db.execute("SELECT name FROM main.sqlite_master WHERE '
                                    'type=\'table\'")'),
                         'transaction_active': ('self', 'return self.db.in_transaction')},
 'ProofOperations': {'payload': ('self, request_id',
                                 "return self.db.execute('SELECT data FROM requests WHERE id=?', (request_id,))"),
                     'payload_exists': ('self, request_id',
                                        "return self.db.execute('SELECT 1 FROM requests WHERE id=?', "
                                        '(request_id,))'),
                     'driver_rollback': ('self', 'return self.db.rollback()'),
                     'rows': ('self', "return self.db.execute('SELECT id,data FROM requests')")}}
EXPECTED_ROLES = {'NAMESPACE_IMPLEMENTATION_BOUNDARIES': {('duplum/src/duplum/namespace_records.py',
                                          'NamespaceOperations.begin_reservation'),
                                         ('duplum/src/duplum/namespace_records.py',
                                          'NamespaceOperations.commit_reservation'),
                                         ('duplum/src/duplum/namespace_records.py',
                                          'NamespaceOperations.rollback_reservation')},
 'NAMESPACE_IMPLEMENTATION_READERS': {('duplum/src/duplum/namespace_records.py', 'NamespaceOperations.conflict'),
                                      ('duplum/src/duplum/namespace_records.py',
                                       'NamespaceOperations.existing_class'),
                                      ('duplum/src/duplum/namespace_records.py',
                                       'NamespaceOperations.foreign_triggers'),
                                      ('duplum/src/duplum/namespace_records.py',
                                       'NamespaceOperations.schema_object'),
                                      ('duplum/src/duplum/namespace_records.py',
                                       'NamespaceOperations.schema_triggers'),
                                      ('duplum/src/duplum/namespace_records.py', 'NamespaceOperations.tables'),
                                      ('duplum/src/duplum/namespace_records.py',
                                       'NamespaceOperations.transaction_active')},
 'NAMESPACE_IMPLEMENTATION_WRITERS': {('duplum/src/duplum/namespace_records.py',
                                       'NamespaceOperations.create_foreign_table'),
                                      ('duplum/src/duplum/namespace_records.py',
                                       'NamespaceOperations.insert_foreign'),
                                      ('duplum/src/duplum/namespace_records.py',
                                       'NamespaceOperations.install_trigger_change')},
 'PROOF_IMPLEMENTATION_BOUNDARIES': {('duplum/src/duplum/proof_records.py', 'ProofOperations.driver_rollback')},
 'PROOF_IMPLEMENTATION_READERS': {('duplum/src/duplum/proof_records.py', 'ProofOperations.payload'),
                                  ('duplum/src/duplum/proof_records.py', 'ProofOperations.payload_exists'),
                                  ('duplum/src/duplum/proof_records.py', 'ProofOperations.rows')}}
EXPECTED_CLOSED = {'CLOSED_BOUNDARIES': {('duplum/src/duplum/alone.py', 'AloneStore.__init__'),
                       ('duplum/src/duplum/alone_driver.py', 'Driver.run'),
                       ('duplum/src/duplum/alone_driver.py', 'Driver.tick'),
                       ('duplum/src/duplum/namespace.py', 'Namespace.reserve')},
 'CLOSED_READERS': {('duplum/src/duplum/alone.py', 'AloneStore._rows'),
                    ('duplum/src/duplum/alone.py', '_Reservation.payload'),
                    ('duplum/src/duplum/alone_driver.py', 'Driver._current'),
                    ('duplum/src/duplum/namespace.py', '_tables')},
 'CLOSED_WRITERS': {('duplum/src/duplum/alone.py', 'AloneStore._write_request'),
                    ('duplum/src/duplum/namespace.py', 'Namespace._reserve'),
                    ('duplum/src/duplum/namespace.py', 'Namespace.backfill'),
                    ('duplum/src/duplum/namespace.py', 'schema')}}


def _body(node):
    nodes = list(node.body)
    if nodes and isinstance(nodes[0], ast.Expr) and isinstance(nodes[0].value, ast.Constant) and isinstance(nodes[0].value.value, str):
        nodes = nodes[1:]
    return nodes


def _shape(nodes):
    return [ast.dump(node, include_attributes=False) for node in nodes]


def _isolated(node, name):
    if '.' in name:
        node = ast.ClassDef(name=name.split('.')[0], bases=[], keywords=[], body=[node], decorator_list=[])
    return ast.unparse(ast.fix_missing_locations(node))


class ProofNamespaceContractTests(unittest.TestCase):
    def test_two_complete_families_and_one_state_only_guard_close_separately_from_delivery(self):
        self.assertNotIn('proof_store_and_driver', access.REMAINING_FAMILIES)
        self.assertNotIn('namespace_mutation_and_mixed_lookup', access.REMAINING_FAMILIES)
        remaining = {key for values in access.REMAINING_FAMILIES.values() for key in values}
        self.assertEqual((len(access.REMAINING_FAMILIES), len(remaining)), (11, 91))
        closed = set()
        for role, keys in EXPECTED_CLOSED.items():
            self.assertTrue(keys <= getattr(access, role))
            self.assertFalse(keys & remaining)
            self.assertTrue(keys <= set(access.CLOSED_CALLS))
            closed.update(keys)
        self.assertEqual(len(closed), 12)  # Eleven raw owners plus backfill's existing state-only guard.
        data_roles = access.IMPLEMENTATION_READERS | access.IMPLEMENTATION_WRITERS | access.IMPLEMENTATION_BOUNDARIES
        registered = set()
        for role, keys in EXPECTED_ROLES.items():
            with self.subTest(role=role):
                self.assertEqual(getattr(access, role), keys)
                self.assertFalse(keys & data_roles)
                self.assertFalse(keys & registered)
                registered.update(keys)
        self.assertEqual(access.NAMESPACE_INSTALL_CALLERS, {(SCHEMA_PATH, 'schema')})

    def test_passive_backends_keep_only_the_exact_connection_and_fixed_public_operations(self):
        for module, kind in ((proof_records, proof_records.ProofOperations), (namespace_records, namespace_records.NamespaceOperations)):
            with self.subTest(kind=kind.__name__):
                owner = next(node for node in ast.parse(Path(module.__file__).read_text(encoding='utf-8')).body if isinstance(node, ast.ClassDef))
                self.assertEqual((owner.bases, owner.keywords, owner.decorator_list), ([], [], []))
                fields = [node for node in _body(owner) if not isinstance(node, ast.FunctionDef)]
                self.assertEqual(_shape(fields), _shape(ast.parse("__slots__ = ('db',)").body))
                methods = {node.name: node for node in owner.body if isinstance(node, ast.FunctionDef)}
                self.assertEqual(set(methods), {'__init__'} | set(EXPECTED_OPERATIONS[kind.__name__]))
                self.assertEqual(_shape(_body(methods['__init__'])), _shape(ast.parse('self.db = db').body))
                self.assertEqual(ast.dump(methods['__init__'].args, include_attributes=False),
                                 ast.dump(ast.parse('def setup(self, db): pass').body[0].args, include_attributes=False))
                marker = object()
                self.assertIs(kind(marker).db, marker)

    def test_operations_keep_exact_statement_objects_mixed_queries_and_raw_boundaries(self):
        for module, kind in ((proof_records, proof_records.ProofOperations), (namespace_records, namespace_records.NamespaceOperations)):
            owner = next(node for node in ast.parse(Path(module.__file__).read_text(encoding='utf-8')).body if isinstance(node, ast.ClassDef))
            methods = {node.name: node for node in owner.body if isinstance(node, ast.FunctionDef)}
            for name, (arguments, body) in EXPECTED_OPERATIONS[kind.__name__].items():
                with self.subTest(operation=name):
                    self.assertEqual(_shape(_body(methods[name])), _shape(ast.parse(body).body))
                    self.assertEqual(ast.dump(methods[name].args, include_attributes=False),
                                     ast.dump(ast.parse('def operation(' + arguments + '): pass').body[0].args, include_attributes=False))
                    self.assertFalse(methods[name].decorator_list)

    def test_local_closed_owners_refuse_restored_raw_access_and_unknown_forwarding(self):
        closed = set().union(*EXPECTED_CLOSED.values())
        paths = {path for path, _ in closed}
        facts = {path: checker.source_facts((checker.ROOT / path).read_text(encoding='utf-8'))[0] for path in paths}
        # Parse each module once, then scan just one owner for every injection.
        for key in sorted(closed):
            path, name = key
            with self.subTest(owner=name):
                original = facts[path][name]
                options = dict(remaining={}, implementation=set(), closed={key}, allowed_calls={key: access.CLOSED_CALLS[key]})
                self.assertEqual(checker.check_storage_access({path: _isolated(deepcopy(original), name)}, **options), [])
                for statement, reason in [('connection.execute("SELECT 1")', 'closed_reader_raw_access'),
                                          ('unknown_storage_helper()', 'unlisted_closed_call')]:
                    changed = deepcopy(original)
                    changed.body.insert(len(changed.body) - len(_body(changed)), ast.parse(statement).body[0])
                    source = _isolated(changed, name)
                    compile(source, path, 'exec')
                    self.assertIn(reason, {kind for kind, _ in checker.check_storage_access({path: source}, **options)})

    def test_default_checker_includes_authority_roles_without_a_module_exemption(self):
        sources = {PROOF_PATH: Path(proof_records.__file__).read_text(encoding='utf-8'),
                   NAMESPACE_PATH: Path(namespace_records.__file__).read_text(encoding='utf-8')}
        with patch.multiple(access, IMPLEMENTATION_READERS=frozenset(), IMPLEMENTATION_WRITERS=frozenset(),
                            IMPLEMENTATION_BOUNDARIES=frozenset(), STORAGE_IMPLEMENTATION_READERS=frozenset(),
                            STORAGE_IMPLEMENTATION_WRITERS=frozenset(),
                            MOVE_IMPLEMENTATION_READERS=frozenset(), MOVE_IMPLEMENTATION_WRITERS=frozenset(),
                            MOVE_IMPLEMENTATION_BOUNDARIES=frozenset(),
                            NATIVE_IMPLEMENTATION_READERS=frozenset(), NATIVE_IMPLEMENTATION_WRITERS=frozenset(), INSPECTION_IMPLEMENTATION_READERS=frozenset(), INSPECTION_IMPLEMENTATION_BOUNDARIES=frozenset(), OFFLINE_IMPLEMENTATION_READERS=frozenset(), OFFLINE_IMPLEMENTATION_WRITERS=frozenset(), OFFLINE_IMPLEMENTATION_BOUNDARIES=frozenset(), OWNER_IMPLEMENTATION_READERS=frozenset(), OWNER_IMPLEMENTATION_WRITERS=frozenset(), OWNER_IMPLEMENTATION_BOUNDARIES=frozenset(), OWNER_ADMIN_IMPLEMENTATION_READERS=frozenset(), OWNER_ADMIN_IMPLEMENTATION_WRITERS=frozenset(), PROTECTION_IMPLEMENTATION_READERS=frozenset(),
                            RELAY_IMPLEMENTATION_READERS=frozenset(), RELAY_IMPLEMENTATION_WRITERS=frozenset()):
            self.assertEqual(checker.check_storage_access(sources, remaining={}, closed=set(), allowed_calls={}), [])
            changed = dict(sources)
            changed[NAMESPACE_PATH] += '\ndef unrelated(db):\n    return db.execute("SELECT 1")\n'
            self.assertIn('unclassified_raw_access', {kind for kind, _ in checker.check_storage_access(changed, remaining={}, closed=set(), allowed_calls={})})

    def test_trigger_installation_cannot_escape_the_original_schema_caller(self):
        key = (SCHEMA_PATH, 'schema')
        options = dict(remaining={}, implementation=set(), closed={key}, allowed_calls={key: access.CLOSED_CALLS[key]})
        clean = 'def schema(db, statement):\n    NamespaceOperations(db).install_trigger_change(statement)\n'
        self.assertEqual(checker.check_storage_access({SCHEMA_PATH: clean}, **options), [])
        for path, source in [
            (SCHEMA_PATH, clean + '\ndef unrelated(db, statement):\n    NamespaceOperations(db).install_trigger_change(statement)\n'),
            (SCHEMA_PATH, clean + '\ndef unrelated(ops, statement):\n    alias = ops\n    alias.install_trigger_change(statement)\n'),
            (SCHEMA_PATH, clean + '\ndef unrelated(ops):\n    return ops.install_trigger_change\n'),
            (SCHEMA_PATH, clean + '\ndef unrelated(ops, statement):\n    getattr(ops, "install_trigger_change")(statement)\n'),
            (SCHEMA_PATH, clean + '\ndef unrelated(ops):\n    return hasattr(ops, "install_trigger_change")\n'),
            (SCHEMA_PATH, 'def schema(ops):\n    return ops.install_trigger_change\n'),
            ('duplum/src/duplum/fictional.py', clean),
        ]:
            with self.subTest(path=path, source=source):
                compile(source, path, 'exec')
                chosen = options if path == SCHEMA_PATH else dict(remaining={}, implementation=set(), closed=set(), allowed_calls={})
                self.assertIn('namespace_install_authority', {kind for kind, _ in checker.check_storage_access({path: source}, **chosen)})

    def test_all_three_namespace_guards_refuse_a_restored_direct_state_read(self):
        state = (NAMESPACE_PATH, 'NamespaceOperations.transaction_active')
        self.assertIn(state, access.TRANSACTION_STATE_IMPLEMENTATIONS)
        guards = {(SCHEMA_PATH, name) for name in ('schema', 'Namespace.reserve', 'Namespace.backfill')}
        self.assertTrue(guards <= access.TRANSACTION_STATE_CLOSED_OWNERS)
        scopes = checker.source_facts((checker.ROOT / SCHEMA_PATH).read_text(encoding='utf-8'))[0]
        for key in sorted(guards):
            with self.subTest(guard=key[1]):
                changed = deepcopy(scopes[key[1]])
                changed.body.insert(len(changed.body) - len(_body(changed)), ast.parse('connection.in_transaction').body[0])
                snippet = _isolated(changed, key[1])
                options = dict(remaining={}, implementation=set(), closed={key}, allowed_calls={key: access.CLOSED_CALLS[key]})
                self.assertIn('closed_transaction_state', {kind for kind, _ in checker.check_storage_access({SCHEMA_PATH: snippet}, **options)})


if __name__ == '__main__':
    unittest.main()
