"""The last owner storage families close with exact finite authorities."""
import ast
import importlib.util
from pathlib import Path
import sys
import unittest
from duplum import owner_records, owner_admin_records, storage_access as access

path = Path(__file__).with_name('test_delivery_storage_contract.py')
spec = importlib.util.spec_from_file_location('_owner_storage_checker', path)
checker = importlib.util.module_from_spec(spec)
sys.modules[spec.name] = checker
spec.loader.exec_module(checker)

BACKENDS = ((owner_records, owner_records.OwnerOperations),
            (owner_admin_records, owner_admin_records.OwnerAdminOperations))


def shape(node):
    return ast.dump(node, include_attributes=False)

EXPECTED_CLOSED = {'CLOSED_BOUNDARIES': {('duplum/src/duplum/owner_api.py', 'enable_antigravity'),
                       ('duplum/src/duplum/owner_api.py', 'release_due'),
                       ('duplum/src/duplum/owner_protocol.py', 'BridgeAdmissions._transaction'),
                       ('duplum/src/duplum/owner_protocol.py', 'BridgeAdmissions.admit'),
                       ('duplum/src/duplum/owner_protocol.py', 'BridgeAdmissions.changes'),
                       ('duplum/src/duplum/owner_protocol.py', 'BridgeAdmissions.refuse_missing'),
                       ('duplum/src/duplum/owner_protocol.py', 'BridgeAdmissions.save'),
                       ('duplum/src/duplum/owner_protocol.py', 'BridgeAdmissions.trim_changes'),
                       ('duplum/src/duplum/owner_protocol.py', 'initialize'),
                    ('duplum/src/duplum/owner_protocol.py', 'BridgeAdmissions.prune')},
 'CLOSED_READERS': {('duplum/src/duplum/owner_protocol.py', 'BridgeAdmissions.unsent_absence'),
('duplum/src/duplum/owner_admission.py', 'admit'),
                    ('duplum/src/duplum/owner_api.py', '_held_candidates'),
                    ('duplum/src/duplum/owner_api.py', '_held_cursor'),
                    ('duplum/src/duplum/owner_api.py', '_release_candidates'),
                    ('duplum/src/duplum/owner_api.py', '_released_items'),
                    ('duplum/src/duplum/owner_api.py', '_selection'),
                    ('duplum/src/duplum/owner_api.py', '_shared_admission'),
                    ('duplum/src/duplum/owner_api.py', '_waiting'),
                    ('duplum/src/duplum/owner_protocol.py', 'BridgeAdmissions._binding'),
                    ('duplum/src/duplum/owner_protocol.py', 'BridgeAdmissions._head'),
                    ('duplum/src/duplum/owner_protocol.py', 'BridgeAdmissions._other_class'),
                    ('duplum/src/duplum/owner_protocol.py', 'BridgeAdmissions._outstanding'),
                    ('duplum/src/duplum/owner_protocol.py', 'BridgeAdmissions._proven_foreign'),
                    ('duplum/src/duplum/owner_protocol.py', 'BridgeAdmissions._receipt'),
                    ('duplum/src/duplum/owner_protocol.py', 'BridgeAdmissions._record'),
                    ('duplum/src/duplum/owner_protocol.py', 'BridgeAdmissions._rows'),
                    ('duplum/src/duplum/owner_protocol.py', 'BridgeAdmissions._tables'),
                    ('duplum/src/duplum/owner_protocol.py', 'BridgeAdmissions._validate_row'),
                    ('duplum/src/duplum/owner_protocol.py', '_record_in'),
                    ('duplum/src/duplum/owner_protocol.py', '_validate_row_in')},
 'CLOSED_WRITERS': {('duplum/src/duplum/owner_protocol.py', 'BridgeAdmissions._policy_refusal'),
                    ('duplum/src/duplum/owner_protocol.py', 'BridgeAdmissions._prune_record'),
                    ('duplum/src/duplum/owner_protocol.py', 'BridgeAdmissions._refuse'),
                    ('duplum/src/duplum/owner_protocol.py', '_prune_record_in'),
                    ('duplum/src/duplum/owner_protocol.py', 'prune_in'),
                    ('duplum/src/duplum/owner_protocol.py', 'save_in')}}

EXPECTED_ROLES = {'OWNER_ADMIN_IMPLEMENTATION_READERS': {('duplum/src/duplum/owner_admin_records.py',
                                         'OwnerAdminOperations.held_anchor'),
                                        ('duplum/src/duplum/owner_admin_records.py',
                                         'OwnerAdminOperations.held_candidates'),
                                        ('duplum/src/duplum/owner_admin_records.py',
                                         'OwnerAdminOperations.legacy_label'),
                                        ('duplum/src/duplum/owner_admin_records.py',
                                         'OwnerAdminOperations.release_candidates'),
                                        ('duplum/src/duplum/owner_admin_records.py',
                                         'OwnerAdminOperations.shared_admission'),
                                        ('duplum/src/duplum/owner_admin_records.py',
                                         'OwnerAdminOperations.target_snapshot'),
                                        ('duplum/src/duplum/owner_admin_records.py',
                                         'OwnerAdminOperations.transport_count'),
                                        ('duplum/src/duplum/owner_admin_records.py',
                                         'OwnerAdminOperations.waiting_candidates')},
 'OWNER_ADMIN_IMPLEMENTATION_WRITERS': {('duplum/src/duplum/owner_admin_records.py',
                                         'OwnerAdminOperations.update_release_evidence')},
 'OWNER_IMPLEMENTATION_BOUNDARIES': {('duplum/src/duplum/owner_records.py',
                                      'OwnerOperations.begin_initialization'),
                                     ('duplum/src/duplum/owner_records.py',
                                      'OwnerOperations.begin_transaction'),
                                     ('duplum/src/duplum/owner_records.py',
                                      'OwnerOperations.commit_transaction'),
                                     ('duplum/src/duplum/owner_records.py',
                                      'OwnerOperations.rollback_transaction')},
 'OWNER_IMPLEMENTATION_READERS': {('duplum/src/duplum/owner_records.py', 'OwnerOperations.binding'),
                                  ('duplum/src/duplum/owner_records.py', 'OwnerOperations.change_head'),
                                  ('duplum/src/duplum/owner_records.py', 'OwnerOperations.change_page'),
                                  ('duplum/src/duplum/owner_records.py', 'OwnerOperations.column_exists'),
                                  ('duplum/src/duplum/owner_records.py', 'OwnerOperations.first_change'),
                                  ('duplum/src/duplum/owner_records.py', 'OwnerOperations.foreign_exists'),
                                  ('duplum/src/duplum/owner_records.py', 'OwnerOperations.identity_blob'),
                                  ('duplum/src/duplum/owner_records.py', 'OwnerOperations.identity_exists'),
                                  ('duplum/src/duplum/owner_records.py', 'OwnerOperations.outstanding'),
                                  ('duplum/src/duplum/owner_records.py', 'OwnerOperations.payload_blob'),
                                  ('duplum/src/duplum/owner_records.py', 'OwnerOperations.refusal'),
                                  ('duplum/src/duplum/owner_records.py', 'OwnerOperations.request_exists'),
                                  ('duplum/src/duplum/owner_records.py', 'OwnerOperations.rows'),
                                  ('duplum/src/duplum/owner_records.py', 'OwnerOperations.tables'),
                                  ('duplum/src/duplum/owner_records.py',
                                   'OwnerOperations.transaction_active'),
                                  ('duplum/src/duplum/owner_records.py', 'OwnerOperations.encoding'),
                                  ('duplum/src/duplum/owner_records.py', 'OwnerOperations.historical_binding'),
                                  ('duplum/src/duplum/owner_records.py', 'OwnerOperations.request_ids'),
                                  ('duplum/src/duplum/owner_records.py', 'OwnerOperations.request_text')},
 'OWNER_IMPLEMENTATION_WRITERS': {('duplum/src/duplum/owner_records.py', 'OwnerOperations.delete_historical_binding'),
                                  ('duplum/src/duplum/owner_records.py', 'OwnerOperations.delete_identity'),
                                  ('duplum/src/duplum/owner_records.py', 'OwnerOperations.delete_request'),
                                  ('duplum/src/duplum/owner_records.py',
                                   'OwnerOperations.insert_accepted_admission'),
                                  ('duplum/src/duplum/owner_records.py',
                                   'OwnerOperations.insert_delete_change'),
                                  ('duplum/src/duplum/owner_records.py',
                                   'OwnerOperations.insert_first_change'),
                                  ('duplum/src/duplum/owner_records.py', 'OwnerOperations.insert_identity'),
                                  ('duplum/src/duplum/owner_records.py', 'OwnerOperations.insert_refusal'),
                                  ('duplum/src/duplum/owner_records.py',
                                   'OwnerOperations.insert_refused_admission'),
                                  ('duplum/src/duplum/owner_records.py', 'OwnerOperations.insert_request'),
                                  ('duplum/src/duplum/owner_records.py',
                                   'OwnerOperations.insert_update_change'),
                                  ('duplum/src/duplum/owner_records.py',
                                   'OwnerOperations.schema_statement'),
                                  ('duplum/src/duplum/owner_records.py', 'OwnerOperations.trim_changes'),
                                  ('duplum/src/duplum/owner_records.py', 'OwnerOperations.update_request'),
                                  ('duplum/src/duplum/owner_records.py',
                                   'OwnerOperations.update_revision')}}

class OwnerStorageContractTests(unittest.TestCase):
    def test_last_two_bridge_families_close_with_exact_roles(self):
        self.assertNotIn('dormant_owner_admission_and_revisions', access.REMAINING_FAMILIES)
        self.assertNotIn('owner_admin_mixed_reads_and_actions', access.REMAINING_FAMILIES)
        remaining = {key for values in access.REMAINING_FAMILIES.values() for key in values}
        self.assertEqual((len(access.REMAINING_FAMILIES), len(remaining)), (11, 94))
        self.assertTrue(all(name.startswith('host_remaining_') for name in access.REMAINING_FAMILIES))
        self.assertEqual([len(EXPECTED_CLOSED[k]) for k in ('CLOSED_READERS','CLOSED_WRITERS','CLOSED_BOUNDARIES')], [21,6,10])
        for role, keys in EXPECTED_CLOSED.items():
            self.assertTrue(keys <= getattr(access, role))
            self.assertFalse(keys & remaining)
            self.assertTrue(keys <= set(access.CLOSED_CALLS))
        seen = set()
        data = access.IMPLEMENTATION_READERS | access.IMPLEMENTATION_WRITERS | access.IMPLEMENTATION_BOUNDARIES
        for role, keys in EXPECTED_ROLES.items():
            with self.subTest(role=role):
                self.assertEqual(getattr(access, role), keys)
                self.assertFalse(keys & data)
                self.assertFalse(keys & seen)
                seen.update(keys)

    def test_backends_keep_only_the_supplied_connection_and_exact_methods(self):
        for module, kind in BACKENDS:
            with self.subTest(kind=kind.__name__):
                owner = next(n for n in ast.parse(Path(module.__file__).read_text()).body if isinstance(n, ast.ClassDef))
                self.assertEqual((owner.bases, owner.keywords, owner.decorator_list), ([], [], []))
                self.assertEqual(kind.__slots__, ('db',))
                methods = {n.name:n for n in owner.body if isinstance(n,(ast.FunctionDef,ast.AsyncFunctionDef))}
                wanted = {name.split('.')[-1] for keys in EXPECTED_ROLES.values() for _,name in keys if name.startswith(kind.__name__ + '.')}
                self.assertEqual(set(methods), wanted | {'__init__'})
                init = methods['__init__']
                self.assertEqual(shape(init.args), shape(ast.parse('def setup(self, db): pass').body[0].args))
                self.assertEqual([shape(n) for n in init.body], [shape(n) for n in ast.parse('self.db = db').body])
                self.assertFalse(init.decorator_list)
                marker = object()
                self.assertIs(kind(marker).db, marker)

    def test_every_closed_owner_keeps_exact_calls_and_rejects_raw_or_unknown_forwarding(self):
        sources, host = checker.current_sources()
        self.assertEqual(checker.check_storage_access_cached(sources, include_host=host), [])
        keys = set().union(*EXPECTED_CLOSED.values())
        facts = {path:checker.source_facts(sources[path], path) for path in {p for p,_ in keys}}
        options = dict(remaining={}, implementation=set(), closed=keys,
                       allowed_calls={key: access.CLOSED_CALLS[key] for key in keys}, include_host=host)
        clean = checker.isolated_owner_sources(facts, keys)
        self.assertEqual(checker.check_storage_access_cached(clean, **options), [])
        for key in sorted(keys):
            path, name = key
            with self.subTest(owner=key):
                scopes, _, calls = facts[path]
                self.assertEqual(access.CLOSED_CALLS[key], {call for _,call in calls.get(name,())})
        for statement, reason in [('connection.execute("SELECT 1")','closed_reader_raw_access'),
                                  ('unlisted_owner_helper()','unlisted_closed_call')]:
            changed = checker.isolated_owner_sources(facts, keys, statement)
            for path, source in changed.items():
                compile(source, path, 'exec')
            failures = checker.check_storage_access_cached(changed, **options)
            for key in sorted(keys):
                with self.subTest(owner=key, statement=statement):
                    self.assertIn(key, checker.failure_owners(failures, reason))

    def test_default_checker_names_exact_backends_without_a_module_wide_permission(self):
        from unittest.mock import patch
        suffixes = ('_IMPLEMENTATION_READERS','_IMPLEMENTATION_WRITERS','_IMPLEMENTATION_BOUNDARIES')
        old = {name:frozenset() for name in vars(access)
               if (name.endswith(suffixes) or name in {'IMPLEMENTATION_READERS','IMPLEMENTATION_WRITERS','IMPLEMENTATION_BOUNDARIES'})
               and name not in EXPECTED_ROLES}
        sources = {'duplum/src/duplum/' + Path(module.__file__).name:Path(module.__file__).read_text()
                   for module,_ in BACKENDS}
        with patch.multiple(access, **old):
            self.assertEqual(checker.check_storage_access_cached(sources, remaining={}, closed=set(), allowed_calls={}), [])
            path = 'duplum/src/duplum/owner_records.py'
            sources[path] += '\ndef unlisted(db):\n    return db.execute("SELECT 1")\n'
            reasons = {kind for kind,_ in checker.check_storage_access_cached(sources, remaining={}, closed=set(), allowed_calls={})}
            self.assertIn('unclassified_raw_access', reasons)

    def test_literal_provider_map_calls_have_only_their_two_original_scopes(self):
        literal = "{'x:': 'codex', 'c:': 'claude', 'a:': 'antigravity'}.get"
        path = 'duplum/src/duplum/owner_api.py'
        expected = {
            ('duplum/src/duplum/peer_recovery.py', 'claude_proof'): frozenset({'nodes[current].values'}),
            (path, '_shared_admission'): frozenset({literal}),
            (path, '_released_items'): frozenset({literal}),
        }
        self.assertEqual(access.STRUCTURAL_CLOSED_CALLS, expected)
        self.assertIsNone(checker._call_name(ast.parse(literal, mode='eval').body))
        for name in ('_shared_admission', '_released_items'):
            key = (path, name)
            source = 'def ' + name + '(prefix):\n    return ' + literal + '(prefix)\n'
            options = dict(remaining={}, implementation=set(), closed={key}, allowed_calls={key:{literal}})
            self.assertEqual(checker.check_storage_access_cached({path:source}, **options), [])
        for filename, name, expression in (
            (path, 'unlisted', literal),
            ('duplum/src/duplum/fictional.py', '_shared_admission', literal),
            (path, '_shared_admission', literal.replace("'codex'", "'other'")),
            (path, '_shared_admission', literal.replace('.get', '.pop')),
        ):
            with self.subTest(filename=filename, name=name, expression=expression):
                key = (filename, name)
                source = 'def ' + name + '(prefix):\n    return ' + expression + '(prefix)\n'
                failures = checker.check_storage_access_cached({filename:source}, remaining={}, implementation=set(),
                    closed={key}, allowed_calls={key:{literal}})
                self.assertIn('unlisted_closed_call', {kind for kind,_ in failures})


if __name__ == '__main__':
    unittest.main()
