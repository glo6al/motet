"""The remaining adapter statements close without a generic SQL entry point."""
import ast
import importlib.util
from pathlib import Path
import sys
import unittest

from duplum import delivery_records, storage_access as access


def _checker():
    path = Path(__file__).with_name('test_delivery_storage_contract.py')
    spec = importlib.util.spec_from_file_location('_final_claude_storage_checker', path)
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


checker = _checker()
PATH = 'duplum/src/duplum/delivery_records.py'
ADAPTER = 'duplum/src/duplum/claude_delivery.py'
READS = frozenset({'claude_enrollment_columns', 'claude_decision_columns', 'claude_pair_columns',
    'claude_counter_present', 'claude_setup_columns', 'claude_launch_receipt',
    'claude_completion_receipt', 'claude_max_decision_seq', 'claude_max_pair_decision_seq'})
WRITES = frozenset({'claude_create_pairs', 'claude_create_enrollments', 'claude_create_agent_index',
    'claude_create_active_agent_index', 'claude_create_decisions', 'claude_create_counter',
    'claude_create_reservations', 'claude_create_reservation_index', 'claude_create_setup_codes',
    'claude_create_grants', 'claude_reset_connections', 'claude_heartbeat',
    'claude_add_issued_column', 'claude_add_pair_decision_column', 'claude_insert_counter',
    'claude_add_enrollment_column', 'claude_add_receive_column', 'claude_pending_evidence'})
CLOSED = frozenset({'__init__', 'poll', 'note_pending_receipts', 'event'})
ENROLLMENT_COLUMNS = (
    ('grant_id', 'TEXT'), ('client_id', 'TEXT'), ('connection_seq', 'INTEGER'),
    ('peer_protocol', 'INTEGER NOT NULL DEFAULT 0'),
    ('reply_notice_protocol', 'INTEGER NOT NULL DEFAULT 0'),
    ('lifecycle_protocol', 'INTEGER NOT NULL DEFAULT 0'),
    ('peer_envelope_limit', 'INTEGER NOT NULL DEFAULT 4000'),
    ('release_protocol', 'INTEGER NOT NULL DEFAULT 0'),
    ('receipt_only', 'INTEGER NOT NULL DEFAULT 0'),
    ('decision_seq', 'INTEGER NOT NULL DEFAULT 0'),
)
TABLES = ('claude_mod_setup_codes', 'claude_mod_grants')


def _class(source):
    return next(node for node in ast.parse(source).body
                if isinstance(node, ast.ClassDef) and node.name == 'DeliveryRecords')


def _methods(source):
    return {node.name: node for node in _class(source).body if isinstance(node, ast.FunctionDef)}


def _maps(source):
    return {node.targets[0].id: ast.literal_eval(node.value) for node in _class(source).body
            if isinstance(node, ast.Assign) and len(node.targets) == 1
            and isinstance(node.targets[0], ast.Name) and node.targets[0].id in {
                '_CLAUDE_ENROLLMENT_ADDITIONS', '_CLAUDE_SETUP_COLUMN_READS', '_CLAUDE_RECEIVE_ADDITIONS'}}


class ClaudeFinalStorageContractTests(unittest.TestCase):
    def test_both_remaining_adapter_families_close_exactly_four_owners(self):
        self.assertNotIn('claude_startup', access.REMAINING_FAMILIES)
        self.assertNotIn('claude_claims_and_receipts', access.REMAINING_FAMILIES)
        remaining = {key for values in access.REMAINING_FAMILIES.values() for key in values}
        self.assertEqual((len(access.REMAINING_FAMILIES), len(remaining)), (11, 94))
        self.assertFalse({(ADAPTER, 'ClaudeMod.' + name) for name in CLOSED} & remaining)
        self.assertIn((ADAPTER, 'ClaudeMod.__init__'), access.CLOSED_BOUNDARIES)
        for name in CLOSED - {'__init__'}:
            self.assertIn((ADAPTER, 'ClaudeMod.' + name), access.CLOSED_WRITERS)

    def test_exact_new_query_write_and_shared_commit_roles(self):
        keys = lambda names: {(PATH, 'DeliveryRecords.' + name) for name in names}
        self.assertEqual((len(READS), len(WRITES)), (9, 18))
        self.assertTrue(keys(READS) <= access.PRIVILEGED_IMPLEMENTATION_READERS)
        self.assertTrue(keys(WRITES) <= access.IMPLEMENTATION_WRITERS)
        commit = (PATH, 'DeliveryRecords.claude_startup_commit')
        self.assertIn(commit, access.IMPLEMENTATION_BOUNDARIES)
        self.assertNotIn(commit, access.CONNECTION_CONTEXT_IMPLEMENTATIONS)
        self.assertFalse(keys(READS | WRITES) & access.DELIVERY_IMPLEMENTATION_READERS)
        self.assertFalse(keys(READS) & access.IMPLEMENTATION_WRITERS)
        self.assertFalse(keys(WRITES) & access.IMPLEMENTATION_READERS)
        self.assertFalse({commit} & (access.IMPLEMENTATION_READERS | access.IMPLEMENTATION_WRITERS))

    def test_every_closed_owner_rejects_restored_direct_sql(self):
        sources, include_host = checker.current_sources()
        self.assertEqual(checker.check_storage_access_cached(sources, include_host=include_host), [])
        facts = {ADAPTER: checker.source_facts(sources[ADAPTER])}
        scopes = facts[ADAPTER][0]
        keys = {(ADAPTER, 'ClaudeMod.' + name) for name in CLOSED}
        options = dict(remaining={}, implementation=set(), closed=keys,
                       allowed_calls={key: access.CLOSED_CALLS[key] for key in keys}, include_host=include_host)
        clean = checker.isolated_owner_sources(facts, keys)
        clean_scopes, _, _ = checker.source_facts(clean[ADAPTER])
        self.assertEqual(checker.check_storage_access_cached(clean, **options), [])
        changed = checker.isolated_owner_sources(facts, keys, 'self.db.execute("SELECT 1")')
        compile(changed[ADAPTER], ADAPTER, 'exec')
        failures = checker.check_storage_access_cached(changed, **options)
        for name in sorted(CLOSED):
            with self.subTest(owner=name):
                qualified = 'ClaudeMod.' + name
                self.assertEqual(ast.dump(clean_scopes[qualified], include_attributes=False),
                                 ast.dump(scopes[qualified], include_attributes=False))
                self.assertIn(('closed_reader_raw_access', (ADAPTER, 'ClaudeMod.' + name)), failures)

    def test_three_schema_maps_are_exact_finite_class_owned_statements(self):
        source = Path(delivery_records.__file__).read_text(encoding='utf-8')
        self.assertEqual(_maps(source), {
            '_CLAUDE_ENROLLMENT_ADDITIONS': {(name, kind): 'ALTER TABLE claude_mod_enrollments ADD COLUMN ' + name + ' ' + kind
                                           for name, kind in ENROLLMENT_COLUMNS},
            '_CLAUDE_SETUP_COLUMN_READS': {name: 'PRAGMA table_info(' + name + ')' for name in TABLES},
            '_CLAUDE_RECEIVE_ADDITIONS': {name: 'ALTER TABLE ' + name + ' ADD COLUMN peer_receive INTEGER NOT NULL DEFAULT 0'
                                        for name in TABLES},
        })
        self.assertFalse(any(isinstance(node, ast.Assign) and any(isinstance(target, ast.Name)
            and target.id in _maps(source) for target in node.targets) for node in ast.parse(source).body))

    def test_dynamic_constructor_inputs_only_select_from_the_finite_maps(self):
        source = Path(delivery_records.__file__).read_text(encoding='utf-8')
        methods = _methods(source)
        for name, expression in {
            'claude_add_enrollment_column': 'self.db.execute(self._CLAUDE_ENROLLMENT_ADDITIONS[(name, kind)])',
            'claude_setup_columns': 'self.db.execute(self._CLAUDE_SETUP_COLUMN_READS[table])',
            'claude_add_receive_column': 'self.db.execute(self._CLAUDE_RECEIVE_ADDITIONS[table])',
        }.items():
            with self.subTest(method=name):
                self.assertEqual([ast.dump(node, include_attributes=False) for node in methods[name].body],
                                 [ast.dump(ast.Return(value=ast.parse(expression, mode='eval').body), include_attributes=False)])

    def test_startup_commit_is_only_the_original_connection_commit(self):
        source = Path(delivery_records.__file__).read_text(encoding='utf-8')
        body = _methods(source)['claude_startup_commit'].body
        self.assertEqual([ast.dump(node, include_attributes=False) for node in body],
                         [ast.dump(ast.parse('return self.db.commit()').body[0], include_attributes=False)])


if __name__ == '__main__':
    unittest.main()
