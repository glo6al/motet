"""Agents' admission uses typed statements and keeps its original transaction owner."""
import ast
import importlib.util
from pathlib import Path
import sys
import unittest
from duplum import delivery_records, storage_access as access


def _checker():
    path = Path(__file__).with_name('test_delivery_storage_contract.py')
    spec = importlib.util.spec_from_file_location('_peer_storage_contract_checker', path)
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


checker = _checker()
PATH = 'duplum/src/duplum/delivery_records.py'
ADAPTER = 'duplum/src/duplum/peer_bridge.py'
STATE = (PATH, 'DeliveryRecords.peer_transaction_active')

NEW_READS = frozenset({
    ('duplum/src/duplum/delivery_records.py', 'DeliveryRecords.peer_active_session'),
    ('duplum/src/duplum/delivery_records.py', 'DeliveryRecords.peer_launch_endpoints'),
    ('duplum/src/duplum/delivery_records.py', 'DeliveryRecords.peer_ledger_count'),
    ('duplum/src/duplum/delivery_records.py', 'DeliveryRecords.peer_nonce_count'),
    ('duplum/src/duplum/delivery_records.py', 'DeliveryRecords.peer_principal'),
    ('duplum/src/duplum/delivery_records.py', 'DeliveryRecords.peer_principal_count'),
    ('duplum/src/duplum/delivery_records.py', 'DeliveryRecords.peer_recent_requests'),
    ('duplum/src/duplum/delivery_records.py', 'DeliveryRecords.peer_request_hash'),
    ('duplum/src/duplum/delivery_records.py', 'DeliveryRecords.peer_request_result'),
    ('duplum/src/duplum/delivery_records.py', 'DeliveryRecords.peer_sent_ids'),
    ('duplum/src/duplum/delivery_records.py', 'DeliveryRecords.peer_transaction_active'),
    ('duplum/src/duplum/delivery_records.py', 'DeliveryRecords.peer_visible_ids'),
    ('duplum/src/duplum/delivery_records.py', 'DeliveryRecords.shared_capacity_request'),
    ('duplum/src/duplum/delivery_records.py', 'DeliveryRecords.shared_credential'),
    ('duplum/src/duplum/delivery_records.py', 'DeliveryRecords.shared_launch_credential'),
    ('duplum/src/duplum/delivery_records.py', 'DeliveryRecords.shared_ledger_count'),
    ('duplum/src/duplum/delivery_records.py', 'DeliveryRecords.shared_mod_claim'),
    ('duplum/src/duplum/delivery_records.py', 'DeliveryRecords.shared_nonce_count'),
    ('duplum/src/duplum/delivery_records.py', 'DeliveryRecords.shared_request_created'),
    ('duplum/src/duplum/delivery_records.py', 'DeliveryRecords.shared_request_hash'),
    ('duplum/src/duplum/delivery_records.py', 'DeliveryRecords.shared_request_page'),
    ('duplum/src/duplum/delivery_records.py', 'DeliveryRecords.shared_request_result'),
    ('duplum/src/duplum/delivery_records.py', 'DeliveryRecords.shared_service_policy'),
    ('duplum/src/duplum/delivery_records.py', 'DeliveryRecords.shared_service_present'),
})

NEW_WRITES = frozenset({
    ('duplum/src/duplum/delivery_records.py', 'DeliveryRecords.insert_delivery_request'),
    ('duplum/src/duplum/delivery_records.py', 'DeliveryRecords.peer_create_created_index'),
    ('duplum/src/duplum/delivery_records.py', 'DeliveryRecords.peer_create_ledger'),
    ('duplum/src/duplum/delivery_records.py', 'DeliveryRecords.peer_create_nonces'),
    ('duplum/src/duplum/delivery_records.py', 'DeliveryRecords.peer_create_payloads'),
    ('duplum/src/duplum/delivery_records.py', 'DeliveryRecords.peer_create_principals'),
    ('duplum/src/duplum/delivery_records.py', 'DeliveryRecords.peer_create_reply_admissions'),
    ('duplum/src/duplum/delivery_records.py', 'DeliveryRecords.peer_create_session_index'),
    ('duplum/src/duplum/delivery_records.py', 'DeliveryRecords.peer_create_target_index'),
    ('duplum/src/duplum/delivery_records.py', 'DeliveryRecords.peer_expire_nonces'),
    ('duplum/src/duplum/delivery_records.py', 'DeliveryRecords.peer_insert_admission'),
    ('duplum/src/duplum/delivery_records.py', 'DeliveryRecords.peer_insert_nonce'),
    ('duplum/src/duplum/delivery_records.py', 'DeliveryRecords.peer_insert_principal'),
    ('duplum/src/duplum/delivery_records.py', 'DeliveryRecords.peer_revoke_endpoint'),
    ('duplum/src/duplum/delivery_records.py', 'DeliveryRecords.peer_set_launched'),
    ('duplum/src/duplum/delivery_records.py', 'DeliveryRecords.peer_set_receiving'),
    ('duplum/src/duplum/delivery_records.py', 'DeliveryRecords.shared_create_created_index'),
    ('duplum/src/duplum/delivery_records.py', 'DeliveryRecords.shared_create_credentials'),
    ('duplum/src/duplum/delivery_records.py', 'DeliveryRecords.shared_create_ledger'),
    ('duplum/src/duplum/delivery_records.py', 'DeliveryRecords.shared_create_nonces'),
    ('duplum/src/duplum/delivery_records.py', 'DeliveryRecords.shared_create_service'),
    ('duplum/src/duplum/delivery_records.py', 'DeliveryRecords.shared_create_target_index'),
    ('duplum/src/duplum/delivery_records.py', 'DeliveryRecords.shared_expire_nonces'),
    ('duplum/src/duplum/delivery_records.py', 'DeliveryRecords.shared_insert_admission'),
    ('duplum/src/duplum/delivery_records.py', 'DeliveryRecords.shared_insert_credential'),
    ('duplum/src/duplum/delivery_records.py', 'DeliveryRecords.shared_insert_nonce'),
    ('duplum/src/duplum/delivery_records.py', 'DeliveryRecords.shared_insert_service'),
    ('duplum/src/duplum/delivery_records.py', 'DeliveryRecords.shared_set_launched'),
    ('duplum/src/duplum/delivery_records.py', 'DeliveryRecords.shared_update_policy'),
    ('duplum/src/duplum/delivery_records.py', 'DeliveryRecords.update_delivery_request'),
})

NEW_BOUNDARIES = frozenset({
    ('duplum/src/duplum/delivery_records.py', 'DeliveryRecords.peer_begin'),
    ('duplum/src/duplum/delivery_records.py', 'DeliveryRecords.peer_commit'),
    ('duplum/src/duplum/delivery_records.py', 'DeliveryRecords.peer_rollback'),
})

CLOSED_READS = frozenset({
    ('duplum/src/duplum/peer_bridge.py', 'PeerBridge.list_peers'),
    ('duplum/src/duplum/peer_bridge.py', 'PeerBridge.result'),
    ('duplum/src/duplum/peer_bridge.py', 'SharedBridge._duplicate'),
    ('duplum/src/duplum/peer_bridge.py', 'SharedBridge._hash'),
    ('duplum/src/duplum/peer_bridge.py', 'SharedBridge._recipient_capacity'),
    ('duplum/src/duplum/peer_bridge.py', 'SharedBridge.list_requests'),
    ('duplum/src/duplum/peer_bridge.py', 'SharedBridge.policy'),
    ('duplum/src/duplum/peer_bridge.py', 'SharedBridge.result'),
    ('duplum/src/duplum/peer_bridge.py', 'principal'),
    ('duplum/src/duplum/peer_bridge.py', 'service_credential'),
    ('duplum/src/duplum/peer_bridge.py', 'shared_enabled'),
})

CLOSED_WRITES = frozenset({
    ('duplum/src/duplum/peer_bridge.py', 'PeerBridge.rpc'),
    ('duplum/src/duplum/peer_bridge.py', 'SharedBridge.authorize_mod_claim_in_transaction'),
    ('duplum/src/duplum/peer_bridge.py', 'issue_service_credential'),
    ('duplum/src/duplum/peer_bridge.py', 'schema'),
    ('duplum/src/duplum/peer_bridge.py', 'shared_schema'),
})

CLOSED_BOUNDARIES = frozenset({
    ('duplum/src/duplum/peer_bridge.py', 'PeerBridge.authenticate'),
    ('duplum/src/duplum/peer_bridge.py', 'PeerBridge.authorize'),
    ('duplum/src/duplum/peer_bridge.py', 'PeerBridge.send'),
    ('duplum/src/duplum/peer_bridge.py', 'SharedBridge.authenticate'),
    ('duplum/src/duplum/peer_bridge.py', 'SharedBridge.authorize'),
    ('duplum/src/duplum/peer_bridge.py', 'SharedBridge.send'),
    ('duplum/src/duplum/peer_bridge.py', 'enroll'),
    ('duplum/src/duplum/peer_bridge.py', 'initialize_service'),
    ('duplum/src/duplum/peer_bridge.py', 'transaction'),
    ('duplum/src/duplum/peer_bridge.py', 'update_endpoint'),
    ('duplum/src/duplum/peer_bridge.py', 'update_service_policy'),
})


def _methods(source):
    owner = next(node for node in ast.parse(source).body
                 if isinstance(node, ast.ClassDef) and node.name == 'DeliveryRecords')
    return {node.name: node for node in owner.body if isinstance(node, ast.FunctionDef)}


class PeerStorageContractTests(unittest.TestCase):
    def test_whole_agents_admission_family_closes_with_exact_roles(self):
        self.assertNotIn('peer_admission_and_rpc', access.REMAINING_FAMILIES)
        remaining = {key for values in access.REMAINING_FAMILIES.values() for key in values}
        self.assertEqual((len(access.REMAINING_FAMILIES), len(remaining)), (11, 91))
        closed = CLOSED_READS | CLOSED_WRITES | CLOSED_BOUNDARIES
        self.assertEqual((len(CLOSED_READS), len(CLOSED_WRITES), len(CLOSED_BOUNDARIES)), (11, 5, 11))
        self.assertEqual(len(closed), 27)
        self.assertEqual(access.TRANSACTION_STATE_CLOSED_OWNERS, closed | {
            ('duplum/src/duplum/namespace.py', 'schema'),
            ('duplum/src/duplum/namespace.py', 'Namespace.reserve'),
            ('duplum/src/duplum/namespace.py', 'Namespace.backfill'),
            ('duplum/src/duplum/peer_recovery.py', 'recover'),
            ('duplum/src/duplum/owner_protocol.py', 'initialize'),
            ('duplum/src/duplum/owner_protocol.py', 'BridgeAdmissions._transaction'),
        })
        self.assertFalse(closed & remaining)
        self.assertTrue(CLOSED_READS <= access.CLOSED_READERS)
        self.assertTrue(CLOSED_WRITES <= access.CLOSED_WRITERS)
        self.assertTrue(CLOSED_BOUNDARIES <= access.CLOSED_BOUNDARIES)
        self.assertTrue(closed <= set(access.CLOSED_CALLS))
        # Result projection only changes the response object; RPC dispatch can send.
        self.assertIn((ADAPTER, 'PeerBridge.result'), access.CLOSED_READERS)
        self.assertIn((ADAPTER, 'SharedBridge.result'), access.CLOSED_READERS)
        self.assertIn((ADAPTER, 'PeerBridge.rpc'), access.CLOSED_WRITERS)

    def test_new_operations_keep_privileged_reads_writes_and_boundaries_separate(self):
        self.assertEqual((len(NEW_READS), len(NEW_WRITES), len(NEW_BOUNDARIES)), (24, 30, 3))
        self.assertTrue(NEW_READS <= access.PRIVILEGED_IMPLEMENTATION_READERS)
        self.assertTrue(NEW_WRITES <= access.IMPLEMENTATION_WRITERS)
        self.assertTrue(NEW_BOUNDARIES <= access.IMPLEMENTATION_BOUNDARIES)
        self.assertFalse((NEW_READS | NEW_WRITES | NEW_BOUNDARIES) & access.DELIVERY_IMPLEMENTATION_READERS)
        self.assertFalse(NEW_READS & access.IMPLEMENTATION_WRITERS)
        self.assertFalse(NEW_WRITES & access.IMPLEMENTATION_READERS)
        self.assertFalse(NEW_BOUNDARIES & (access.IMPLEMENTATION_READERS | access.IMPLEMENTATION_WRITERS))

    def test_every_closed_family_owner_rejects_new_direct_sql(self):
        sources, host = checker.current_sources()
        self.assertEqual(checker.check_storage_access_cached(sources, include_host=host), [])
        keys = CLOSED_READS | CLOSED_WRITES | CLOSED_BOUNDARIES
        facts = {ADAPTER: checker.source_facts(sources[ADAPTER])}
        scopes = facts[ADAPTER][0]
        options = dict(remaining={}, implementation=set(), closed=keys,
                       allowed_calls={key: access.CLOSED_CALLS[key] for key in keys}, include_host=host)
        clean = checker.isolated_owner_sources(facts, keys)
        clean_scopes, _, _ = checker.source_facts(clean[ADAPTER])
        self.assertEqual(checker.check_storage_access_cached(clean, **options), [])
        changed = checker.isolated_owner_sources(facts, keys, 'connection.execute("SELECT 1")')
        compile(changed[ADAPTER], ADAPTER, 'exec')
        failures = checker.check_storage_access_cached(changed, **options)
        for _, name in sorted(keys):
            with self.subTest(owner=name):
                self.assertEqual(ast.dump(clean_scopes[name], include_attributes=False),
                                 ast.dump(scopes[name], include_attributes=False))
                self.assertIn(('closed_reader_raw_access', (ADAPTER, name)),
                              failures)

    def test_transaction_state_is_only_one_exact_named_property_return(self):
        self.assertEqual(access.TRANSACTION_STATE_IMPLEMENTATIONS, {STATE,
            ('duplum/src/duplum/move_records.py', 'MoveBridgeOperations.transaction_active'),
            ('duplum/src/duplum/namespace_records.py', 'NamespaceOperations.transaction_active'),
            ('duplum/src/duplum/offline_records.py', 'OfflineOperations.transaction_active'),
            ('duplum/src/duplum/owner_records.py', 'OwnerOperations.transaction_active'),
        })
        readers = (access.PRIVILEGED_IMPLEMENTATION_READERS | access.NAMESPACE_IMPLEMENTATION_READERS
                   | access.OFFLINE_IMPLEMENTATION_READERS | access.OWNER_IMPLEMENTATION_READERS
                   | access.MOVE_IMPLEMENTATION_READERS)
        self.assertTrue(access.TRANSACTION_STATE_IMPLEMENTATIONS <= readers)
        options = dict(remaining={}, implementation={STATE}, closed=set(), allowed_calls={})
        clean = 'class DeliveryRecords:\n    def peer_transaction_active(self):\n        return self.db.in_transaction\n'
        self.assertEqual(checker.check_storage_access_cached({PATH: clean}, **options), [])
        for body in ('return False', 'return self.db', 'return self.other.in_transaction',
                     'return', 'return bool(self.db.in_transaction)',
                     'self.db.commit()\\n        return self.db.in_transaction'):
            with self.subTest(body=body):
                changed = clean.replace('return self.db.in_transaction', body.replace('\\n', '\n'))
                self.assertIn('transaction_state_shape',
                              {kind for kind, _ in checker.check_storage_access_cached({PATH: changed}, **options)})
        for changed in (clean.replace('(self)', '(self, other=None)'),
                        clean.replace('    def', '    @decorator\n    def')):
            self.assertIn('transaction_state_shape',
                          {kind for kind, _ in checker.check_storage_access_cached({PATH: changed}, **options)})

    def test_closed_owners_cannot_bypass_the_named_transaction_state_probe(self):
        for path, name in sorted(CLOSED_READS | CLOSED_WRITES | CLOSED_BOUNDARIES):
            options = dict(remaining={}, implementation=set(), closed={(path, name)},
                           allowed_calls={(path, name): {'getattr', 'hasattr'}})
            if '.' in name:
                kind, function = name.split('.')
                prefix, indent = 'class ' + kind + ':\n', '    '
            else:
                function, prefix, indent = name, '', ''
            for expression in ('db.in_transaction', 'other.in_transaction',
                               'getattr(db, "in_transaction")', 'hasattr(db, "in_transaction")'):
                with self.subTest(owner=name, expression=expression):
                    source = prefix + indent + 'def ' + function + '(db):\n' + indent + '    return ' + expression + '\n'
                    self.assertIn('closed_transaction_state',
                                  {kind for kind, _ in checker.check_storage_access_cached({path: source}, **options)})
        path = 'duplum/src/duplum/fictional.py'
        source = 'def unfinished(db):\n    db.execute("SELECT 1")\n    return db.in_transaction\n'
        self.assertEqual(checker.check_storage_access_cached({path: source},
            remaining={'unfinished': ((path, 'unfinished'),)}, implementation=set(), closed=set(), allowed_calls={}), [])

    def test_existing_progress_savepoint_state_reads_stay_allowed(self):
        path = 'duplum/src/duplum/peer_progress.py'
        key = (path, '_store_observation')
        sources, _ = checker.current_sources()
        node = next(node for node in ast.parse(sources[path]).body
                    if isinstance(node, ast.FunctionDef) and node.name == key[1])
        self.assertTrue(checker._bare_transaction_state(node))
        self.assertNotIn(key, access.TRANSACTION_STATE_CLOSED_OWNERS)
        self.assertEqual(checker.check_storage_access_cached({path: ast.get_source_segment(sources[path], node)},
            remaining={}, implementation=set(), closed={key}, allowed_calls={key: access.CLOSED_CALLS[key]}), [])

    def test_shared_page_has_only_the_two_original_statement_choices(self):
        source = Path(delivery_records.__file__).read_text(encoding='utf-8')
        owner = next(node for node in ast.parse(source).body
                     if isinstance(node, ast.ClassDef) and node.name == 'DeliveryRecords')
        value = next(node.value for node in owner.body if isinstance(node, ast.Assign)
                     and len(node.targets) == 1 and isinstance(node.targets[0], ast.Name)
                     and node.targets[0].id == '_PEER_SHARED_PAGES')
        self.assertEqual(ast.literal_eval(value), (
            'SELECT client_id FROM shared_bridge_requests  ORDER BY created DESC,client_id DESC LIMIT 51',
            'SELECT client_id FROM shared_bridge_requests WHERE (created < ? OR (created = ? AND client_id < ?)) ORDER BY created DESC,client_id DESC LIMIT 51'))
        expected = ast.parse('return self.db.execute(self._PEER_SHARED_PAGES[bool(params)], params)').body[0]
        method = _methods(source)['shared_request_page']
        self.assertEqual([ast.dump(node, include_attributes=False) for node in method.body],
                         [ast.dump(expected, include_attributes=False)])
        self.assertEqual([argument.arg for argument in method.args.args], ['self', 'params'])

    def test_new_shared_transaction_boundaries_are_exact_original_primitives(self):
        source = Path(delivery_records.__file__).read_text(encoding='utf-8')
        methods = _methods(source)
        for name, expression in {'peer_begin': "return self.db.execute('BEGIN IMMEDIATE')",
                                 'peer_commit': 'return self.db.commit()',
                                 'peer_rollback': 'return self.db.rollback()'}.items():
            with self.subTest(boundary=name):
                self.assertEqual([ast.dump(node, include_attributes=False) for node in methods[name].body],
                                 [ast.dump(ast.parse(expression).body[0], include_attributes=False)])


if __name__ == '__main__':
    unittest.main()
