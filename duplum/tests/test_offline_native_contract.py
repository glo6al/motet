"""Native and offline authority stays scoped to its existing files and callers."""
import ast
import importlib.util
from pathlib import Path
import sys
import unittest
from unittest.mock import patch
from duplum import attachment_marker, move_coordinator, move_digest, native_records, move_records, move_storage, offline_records, storage_access as access


def _sibling(stem):
    path = Path(__file__).with_name(stem + '.py')
    spec = importlib.util.spec_from_file_location('_offline_contract_' + stem, path)
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


checker = _sibling('test_delivery_storage_contract')
host_checker = _sibling('test_host_contract')
EXPECTED_ROLES = {'INSPECTION_IMPLEMENTATION_BOUNDARIES': {('duplum/src/duplum/move_records.py',
                                           'MoveInspectionOperations.begin_snapshot'),
                                          ('duplum/src/duplum/move_records.py',
                                           'MoveInspectionOperations.rollback_snapshot')},
 'INSPECTION_IMPLEMENTATION_READERS': {('duplum/src/duplum/move_records.py',
                                        'MoveInspectionOperations.column_ids'),
                                       ('duplum/src/duplum/move_records.py',
                                        'MoveInspectionOperations.execution_ids'),
                                       ('duplum/src/duplum/move_records.py',
                                        'MoveInspectionOperations.inbox_open_counts'),
                                       ('duplum/src/duplum/move_records.py',
                                        'MoveInspectionOperations.admission_conflict_ids'),
                                       ('duplum/src/duplum/move_records.py',
                                        'MoveInspectionOperations.put_back_inbox_entries'),
                                       ('duplum/src/duplum/move_records.py',
                                        'MoveInspectionOperations.native_claim_results'),
                                       ('duplum/src/duplum/move_records.py',
                                        'MoveInspectionOperations.notice_payloads'),
                                       ('duplum/src/duplum/move_records.py',
                                        'MoveInspectionOperations.put_back_notices'),
                                       ('duplum/src/duplum/move_records.py',
                                        'MoveInspectionOperations.owner_admission_ids'),
                                       ('duplum/src/duplum/move_records.py',
                                        'MoveInspectionOperations.require_foreign_ids'),
                                       ('duplum/src/duplum/move_records.py',
                                        'MoveInspectionOperations.tables')},
 'NATIVE_IMPLEMENTATION_READERS': {('duplum/src/duplum/native_records.py', 'NativeOperations.summary'),
                                   ('duplum/src/duplum/native_records.py', 'NativeOperations.thread_columns'),
                                   ('duplum/src/duplum/native_records.py', 'NativeOperations.thread_rows')},
 'NATIVE_IMPLEMENTATION_WRITERS': {('duplum/src/duplum/native_records.py', 'NativeOperations.query_only')},
 'OFFLINE_IMPLEMENTATION_BOUNDARIES': {('duplum/src/duplum/offline_records.py',
                                        'OfflineOperations.begin_apply'),
                                       ('duplum/src/duplum/offline_records.py',
                                        'OfflineOperations.commit_apply'),
                                       ('duplum/src/duplum/offline_records.py',
                                        'OfflineOperations.preflight_snapshot'),
                                       ('duplum/src/duplum/offline_records.py',
                                        'OfflineOperations.recovery_snapshot'),
                                       ('duplum/src/duplum/offline_records.py',
                                        'OfflineOperations.rollback_cleanup')},
 'OFFLINE_IMPLEMENTATION_READERS': {('duplum/src/duplum/offline_records.py',
                                     'OfflineOperations.credential_list'),
                                    ('duplum/src/duplum/offline_records.py',
                                     'OfflineOperations.credential_present'),
                                    ('duplum/src/duplum/offline_records.py',
                                     'OfflineOperations.execution_counts'),
                                    ('duplum/src/duplum/offline_records.py',
                                     'OfflineOperations.principal_ids'),
                                    ('duplum/src/duplum/offline_records.py',
                                     'OfflineOperations.recovery_enrollment'),
                                    ('duplum/src/duplum/offline_records.py',
                                     'OfflineOperations.recovery_inventory'),
                                    ('duplum/src/duplum/offline_records.py',
                                     'OfflineOperations.recovery_ledger'),
                                    ('duplum/src/duplum/offline_records.py',
                                     'OfflineOperations.retained_payload'),
                                    ('duplum/src/duplum/offline_records.py',
                                     'OfflineOperations.transaction_active'),
                                    ('duplum/src/duplum/offline_records.py',
                                     'OfflineOperations.unresolved_agent_count')},
 'OFFLINE_IMPLEMENTATION_WRITERS': {('duplum/src/duplum/offline_records.py', 'OfflineOperations.query_only'),
                                    ('duplum/src/duplum/offline_records.py',
                                     'OfflineOperations.revoke_credential'),
                                    ('duplum/src/duplum/offline_records.py',
                                     'OfflineOperations.settle_execution')}}
EXPECTED_CLOSED = {'CLOSED_BOUNDARIES': {('duplum/src/duplum/antigravity.py', '_metadata'),
                       ('duplum/src/duplum/cli/watch_bridge_preflight.py', 'inspect'),
                       ('duplum/src/duplum/cli/watch_peer.py', 'main'),
                       ('duplum/src/duplum/codex_transcript.py', 'index'),
                       ('duplum/src/duplum/move_preflight.py', 'quiet_check'),
                       ('duplum/src/duplum/peer_recovery.py', 'recover')},
 'CLOSED_READERS': {('duplum/src/duplum/move_records.py', 'MoveInspectionOperations.classified_payloads'),
                    ('duplum/src/duplum/cli/watch_peer.py', 'status'),
                    ('duplum/src/duplum/move_preflight.py', '_rows'),
                    ('duplum/src/duplum/move_preflight.py', '_scan'),
                    ('duplum/src/duplum/move_preflight.py', '_tables'),
                    ('duplum/src/duplum/move_preflight.py', 'cross_column_ids'),
                    ('duplum/src/duplum/peer_recovery.py', 'claude_proof'),
                    ('duplum/src/duplum/peer_recovery.py', 'load_ledger'),
                    ('duplum/src/duplum/peer_recovery.py', 'prove')},
 'CLOSED_WRITERS': {('duplum/src/duplum/peer_recovery.py', 'settle')}}
EXPECTED_OPERATIONS = {'MoveInspectionOperations': {'begin_snapshot': ('self', "return self.db.execute('BEGIN')"),
                              'classified_payloads': ('self, protection', "if not isinstance(protection, HostProtectionOperation):\n    raise TypeError('A typed host protection operation is required.')\nreturn protection.classified_rows(self.db)"),
                              'column_ids': ('self, table, column',
                                             'if type(table) is not str or type(column) is not str:\n'
                                             "    raise ValueError('Unsupported move inspection column.')\n"
                                             'try:\n'
                                             '    query = _COLUMN_ID_QUERIES[table, column]\n'
                                             'except KeyError:\n'
                                             "    raise ValueError('Unsupported move inspection column.') from None\n"
                                             'return self.db.execute(query)'),
                              'execution_ids': ('self',
                                                "return self.db.execute('SELECT request_id FROM "
                                                "peer_execution')"),
                              'inbox_open_counts': ('self',
                                  'return self.db.execute("SELECT COUNT(p.request_id), COUNT(*) - COUNT(p.request_id) FROM peer_inbox_requests r LEFT JOIN peer_inbox_payloads p ON p.request_id=r.request_id WHERE r.state IN (\'queued\',\'claimed\')")'),
                              'admission_conflict_ids': ('self',
                                  "return self.db.execute('SELECT transport_id FROM peer_requests INTERSECT SELECT transport_id FROM shared_bridge_requests')"),
                              'put_back_inbox_entries': ('self',
                                  'return self.db.execute("SELECT r.request_id,p.request_id IS NULL FROM peer_inbox_requests r LEFT JOIN peer_inbox_payloads p ON p.request_id=r.request_id WHERE r.state IN (\'queued\',\'claimed\')")'),
                              'native_claim_results': ('self',
                                                       "return self.db.execute('SELECT id,result FROM "
                                                       "antigravity_message_claims')"),
                              'notice_payloads': ('self',
                                                  "return self.db.execute('SELECT state,data FROM "
                                                  "peer_reply_deliveries')"),
                              'put_back_notices': ('self',
                                  "return self.db.execute('SELECT state,data,request_id,created,pruned "
                                  "FROM peer_reply_deliveries')"),
                              'owner_admission_ids': ('self',
                                                      "return self.db.execute('SELECT id FROM "
                                                      "owner_admissions')"),
                              'require_foreign_ids': ('self',
                                                      "return self.db.execute('SELECT id,class FROM "
                                                      "foreign_ids LIMIT 0')"),
                              'rollback_snapshot': ('self', 'return self.db.rollback()'),
                              'tables': ('self',
                                         'return self.db.execute("SELECT name FROM sqlite_master WHERE '
                                         'type=\'table\'")')},
 'NativeOperations': {'query_only': ('self', "return self.db.execute('PRAGMA query_only=ON')"),
                      'summary': ('self, ident, messaging',
                                  "extra = ', substr(project_id,1,201), nesting_depth, "
                                  "substr(last_modified_time,1,81)' if messaging else ''\n"
                                  "return self.db.execute('SELECT substr(title,1,201), "
                                  'substr(workspace_uris,1,8193), substr(status,1,129), '
                                  'substr(agent_name,1,121), substr(parent_conversation_id,1,65), '
                                  "not_fully_idle' + extra + ' FROM conversation_summaries WHERE "
                                  "conversation_id=? LIMIT 2', (ident,))"),
                      'thread_columns': ('self', "return self.db.execute('PRAGMA table_info(threads)')"),
                      'thread_rows': ('self, fields, selected, params',
                                      'if type(fields) not in (list, tuple) or not fields:\n'
                                      "    raise ValueError('Unsupported native thread fields.')\n"
                                      'selected_fields = []\n'
                                      'for field in fields:\n'
                                      '    if type(field) is not str:\n'
                                      "        raise ValueError('Unsupported native thread fields.')\n"
                                      '    try:\n'
                                      '        selected_fields.append(_THREAD_FIELD_SQL[field])\n'
                                      '    except KeyError:\n'
                                      "        raise ValueError('Unsupported native thread fields.') from None\n"
                                      "query = 'SELECT ' + ','.join(selected_fields) + ' FROM threads'\n"
                                      'if selected:\n'
                                      "    query += ' WHERE id=?'\n"
                                      "query += ' LIMIT ?'\n"
                                      'return self.db.execute(query, params)')},
 'OfflineOperations': {'begin_apply': ('self', "return self.db.execute('BEGIN IMMEDIATE')"),
                       'commit_apply': ('self', 'return self.db.commit()'),
                       'credential_list': ('self',
                                           "return self.db.execute('SELECT id,active,created FROM "
                                           "shared_bridge_credentials ORDER BY created')"),
                       'credential_present': ('self, ident',
                                              "return self.db.execute('SELECT 1 FROM "
                                              "shared_bridge_credentials WHERE id=?', (ident,))"),
                       'execution_counts': ('self',
                                            "return self.db.execute('SELECT execution,COUNT(*) FROM "
                                            "peer_execution GROUP BY execution')"),
                       'preflight_snapshot': ('self, target', 'return self.db.backup(target)'),
                       'principal_ids': ('self',
                                         "return self.db.execute('SELECT id FROM peer_principals ORDER BY "
                                         "created')"),
                       'query_only': ('self', "return self.db.execute('PRAGMA query_only=ON')"),
                       'recovery_enrollment': ('self, enrollment_id',
                                               "return self.db.execute('SELECT "
                                               'agent,project,token_hash,grant_id FROM '
                                               "claude_mod_enrollments WHERE id=?', (enrollment_id,))"),
                       'recovery_inventory': ('self, limit',
                                              "return self.db.execute('SELECT s.client_id FROM "
                                              'shared_bridge_requests s\\n            LEFT JOIN requests r '
                                              'ON r.id=s.transport_id WHERE r.id IS NULL AND s.launched IS '
                                              "NOT NULL ORDER BY s.client_id LIMIT ?', (limit,))"),
                       'recovery_ledger': ('self, client_id',
                                           "return self.db.execute('SELECT "
                                           'client_id,target,target_snapshot,payload_hash,transport_id,created,launched '
                                           "FROM shared_bridge_requests WHERE client_id=?', (client_id,))"),
                       'recovery_snapshot': ('self, target', 'return self.db.backup(target)'),
                       'retained_payload': ('self, transport_id',
                                            "return self.db.execute('SELECT 1 FROM requests WHERE id=?', "
                                            '(transport_id,))'),
                       'revoke_credential': ('self, ident',
                                             "return self.db.execute('UPDATE shared_bridge_credentials SET "
                                             "active=0 WHERE id=?', (ident,))"),
                       'rollback_cleanup': ('self', 'return self.db.rollback()'),
                       'settle_execution': ('self, tid, target, created, execution, capture, evidence',
                                            "return self.db.execute('INSERT OR REPLACE INTO peer_execution "
                                            "VALUES (?,?,?,?,?,?)', (tid, target, created, execution, "
                                            'capture, evidence))'),
                       'transaction_active': ('self', 'return self.db.in_transaction'),
                       'unresolved_agent_count': ('self',
                                                  'return self.db.execute("SELECT COUNT(DISTINCT agent) FROM '
                                                  'peer_execution WHERE execution NOT IN '
                                                  '(\'completed\',\'dropped\',\'retired\')")')}}
BACKUP_CALLS = {
    ('duplum/src/duplum/cli/watch_bridge_preflight.py', 'inspect'): 'OfflineOperations(source).preflight_snapshot(snapshot)',
    ('duplum/src/duplum/peer_recovery.py', 'recover'): 'OfflineOperations(connection).recovery_snapshot(memory)',
}


def _body(node):
    body = list(node.body)
    if body and isinstance(body[0], ast.Expr) and isinstance(body[0].value, ast.Constant) and isinstance(body[0].value.value, str):
        body = body[1:]
    return body


def _shape(nodes):
    return [ast.dump(node, include_attributes=False) for node in nodes]


class OfflineNativeContractTests(unittest.TestCase):
    def test_both_complete_families_close_without_changing_delivery_permissions(self):
        self.assertNotIn('preflight_tools_and_offline_recovery', access.REMAINING_FAMILIES)
        self.assertNotIn('provider_record_discovery', access.REMAINING_FAMILIES)
        remaining = {key for values in access.REMAINING_FAMILIES.values() for key in values}
        self.assertEqual((len(access.REMAINING_FAMILIES), len(remaining)), (11, 91))
        self.assertEqual([len(EXPECTED_CLOSED[role]) for role in ('CLOSED_READERS', 'CLOSED_WRITERS', 'CLOSED_BOUNDARIES')], [9, 1, 6])
        for role, keys in EXPECTED_CLOSED.items():
            self.assertTrue(keys <= getattr(access, role))
            self.assertFalse(keys & remaining)
            self.assertTrue(keys <= set(access.CLOSED_CALLS))
        data = access.IMPLEMENTATION_READERS | access.IMPLEMENTATION_WRITERS | access.IMPLEMENTATION_BOUNDARIES
        seen = set()
        for role, keys in EXPECTED_ROLES.items():
            with self.subTest(role=role):
                self.assertEqual(getattr(access, role), keys)
                self.assertFalse(keys & data)
                self.assertFalse(keys & seen)
                seen.update(keys)
        self.assertEqual(access.OFFLINE_BACKUP_CALLS, BACKUP_CALLS)
        self.assertEqual(checker._BACKUP_OWNERS, {
            ('duplum/src/duplum/offline_records.py', 'OfflineOperations.preflight_snapshot'),
            ('duplum/src/duplum/offline_records.py', 'OfflineOperations.recovery_snapshot')})
        self.assertEqual(access.STRUCTURAL_CLOSED_CALLS, {
            ('duplum/src/duplum/peer_recovery.py', 'claude_proof'): frozenset({'nodes[current].values'}),
            ('duplum/src/duplum/owner_api.py', '_shared_admission'): frozenset({"{'x:': 'codex', 'c:': 'claude', 'a:': 'antigravity'}.get"}),
            ('duplum/src/duplum/owner_api.py', '_released_items'): frozenset({"{'x:': 'codex', 'c:': 'claude', 'a:': 'antigravity'}.get"}),
        })

    def test_three_passive_backends_keep_only_the_exact_supplied_connection(self):
        for module, kind in ((native_records, native_records.NativeOperations),
                             (move_records, move_records.MoveInspectionOperations),
                             (offline_records, offline_records.OfflineOperations)):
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

    def test_named_queries_controls_and_boundaries_keep_the_exact_expressions(self):
        for module, kind in ((native_records, native_records.NativeOperations),
                             (move_records, move_records.MoveInspectionOperations),
                             (offline_records, offline_records.OfflineOperations)):
            owner = next(node for node in ast.parse(Path(module.__file__).read_text(encoding='utf-8')).body if isinstance(node, ast.ClassDef))
            methods = {node.name: node for node in owner.body if isinstance(node, ast.FunctionDef)}
            for name, (arguments, body) in EXPECTED_OPERATIONS[kind.__name__].items():
                with self.subTest(operation=name):
                    self.assertEqual(_shape(_body(methods[name])), _shape(ast.parse(body).body))
                    self.assertEqual(ast.dump(methods[name].args, include_attributes=False),
                                     ast.dump(ast.parse('def operation(' + arguments + '): pass').body[0].args, include_attributes=False))
                    self.assertFalse(methods[name].decorator_list)

    def test_every_closed_owner_refuses_restored_sql_and_unknown_forwarding_locally(self):
        sources, host = checker.current_sources()
        self.assertEqual(checker.check_storage_access_cached(sources, include_host=host), [])
        closed = set().union(*EXPECTED_CLOSED.values())
        facts = {path: checker.source_facts(sources[path], module_path=path) for path in {path for path, _ in closed}}
        options = dict(remaining={}, implementation=set(), closed=closed,
                       allowed_calls={key: access.CLOSED_CALLS[key] for key in closed}, include_host=host)
        clean = checker.isolated_owner_sources(facts, closed)
        self.assertEqual(checker.check_storage_access_cached(clean, **options), [])
        for key in sorted(closed):
            path, name = key
            with self.subTest(owner=name):
                self.assertEqual(access.CLOSED_CALLS[key], {call for _, call in facts[path][2].get(name, ())})
        for statement, reason in [('connection.execute("SELECT 1")', 'closed_reader_raw_access'),
                                  ('unknown_offline_helper()', 'unlisted_closed_call')]:
            changed = checker.isolated_owner_sources(facts, closed, statement)
            for path, source in changed.items():
                compile(source, path, 'exec')
            failures = checker.check_storage_access_cached(changed, **options)
            for key in sorted(closed):
                with self.subTest(owner=key, statement=statement):
                    self.assertIn(key, checker.failure_owners(failures, reason))

    def test_structural_graph_call_is_exactly_scoped_without_dynamic_subscript_permission(self):
        path = 'duplum/src/duplum/peer_recovery.py'
        key = (path, 'claude_proof')
        options = dict(remaining={}, implementation=set(), closed={key}, allowed_calls={key: access.CLOSED_CALLS[key]})
        source = 'def claude_proof(nodes, current):\n    return nodes[current].values()\n'
        self.assertIsNone(checker._call_name(ast.parse('nodes[current].values', mode='eval').body))
        self.assertEqual(checker.check_storage_access_cached({path: source}, **options), [])
        for file, name, expression in [(path, 'other', 'nodes[current].values()'),
                                       ('duplum/src/duplum/other.py', 'claude_proof', 'nodes[current].values()'),
                                       (path, 'claude_proof', 'nodes[other].values()'),
                                       (path, 'claude_proof', 'nodes[current].items()')]:
            with self.subTest(file=file, name=name, expression=expression):
                chosen = (file, name)
                changed = 'def ' + name + '(nodes, current, other):\n    return ' + expression + '\n'
                self.assertIn('unlisted_closed_call', {kind for kind, _ in checker.check_storage_access_cached({file: changed},
                    remaining={}, implementation=set(), closed={chosen}, allowed_calls={chosen: access.CLOSED_CALLS[key]})})

    def test_default_checker_names_authority_methods_without_whole_module_permissions(self):
        sources = {'duplum/src/duplum/' + Path(module.__file__).name: Path(module.__file__).read_text(encoding='utf-8')
                   for module in (attachment_marker, native_records, move_coordinator, move_records, move_storage, offline_records,
                                  move_digest)}
        scope = dict(remaining={}, closed=set(), allowed_calls={}, include_host=False)
        with patch.multiple(access, IMPLEMENTATION_READERS=frozenset(), IMPLEMENTATION_WRITERS=frozenset(),
                            IMPLEMENTATION_BOUNDARIES=frozenset(), STORAGE_IMPLEMENTATION_READERS=frozenset(),
                            STORAGE_IMPLEMENTATION_WRITERS=frozenset(), PROOF_IMPLEMENTATION_READERS=frozenset(),
                            PROOF_IMPLEMENTATION_BOUNDARIES=frozenset(), NAMESPACE_IMPLEMENTATION_READERS=frozenset(),
                            NAMESPACE_IMPLEMENTATION_WRITERS=frozenset(), NAMESPACE_IMPLEMENTATION_BOUNDARIES=frozenset(), OWNER_IMPLEMENTATION_READERS=frozenset(), OWNER_IMPLEMENTATION_WRITERS=frozenset(), OWNER_IMPLEMENTATION_BOUNDARIES=frozenset(), OWNER_ADMIN_IMPLEMENTATION_READERS=frozenset(), OWNER_ADMIN_IMPLEMENTATION_WRITERS=frozenset(), PROTECTION_IMPLEMENTATION_READERS=frozenset(),
                            RELAY_IMPLEMENTATION_READERS=frozenset(), RELAY_IMPLEMENTATION_WRITERS=frozenset()):
            self.assertEqual(checker.check_storage_access_cached(sources, **scope), [])
            changed = dict(sources)
            path = 'duplum/src/duplum/offline_records.py'
            changed[path] += '\ndef unlisted(db):\n    return db.execute("SELECT 1")\n'
            self.assertIn('unclassified_raw_access',
                          {kind for kind, _ in checker.check_storage_access_cached(changed, **scope)})

    def test_only_the_two_original_backup_calls_may_use_snapshot_operations(self):
        for key, expression in BACKUP_CALLS.items():
            path, name = key
            options = dict(remaining={}, implementation=set(), closed={key}, allowed_calls={key: access.CLOSED_CALLS[key]})
            clean = 'def ' + name + '(source, snapshot, connection, memory):\n    ' + expression + '\n'
            with self.subTest(owner=key):
                self.assertEqual(checker.check_storage_access_cached({path: clean}, **options), [])
                method = ast.parse(expression, mode='eval').body.func.attr
                rebound = expression.replace('(snapshot)', '(memory)') if method == 'preflight_snapshot' else expression.replace('(memory)', '(snapshot)')
                changes = [
                    (path, clean + '\ndef unrelated(ops, target):\n    ops.' + method + '(target)\n'),
                    (path, clean + '\ndef unrelated(ops):\n    return ops.' + method + '\n'),
                    (path, clean + '\ndef unrelated(ops, target):\n    getattr(ops, ' + repr(method) + ')(target)\n'),
                    (path, clean + '\ndef unrelated(ops):\n    return hasattr(ops, ' + repr(method) + ')\n'),
                    (path, clean.replace(expression, 'deferred = lambda: ' + expression)),
                    (path, clean.replace(expression, expression + '\n    ' + expression)),
                    (path, clean.replace(expression, rebound)),
                    ('duplum/src/duplum/unrelated.py', clean),
                    (path, 'def ' + name + '(ops):\n    return ops.' + method + '\n'),
                ]
                for file, changed in changes:
                    with self.subTest(file=file, source=changed):
                        compile(changed, file, 'exec')
                        chosen = options if file == path else dict(remaining={}, implementation=set(), closed=set(), allowed_calls={})
                        reasons = {kind for kind, _ in checker.check_storage_access_cached({file: changed}, **chosen)}
                        self.assertTrue(reasons & {'backup_call_authority', 'backup_call_cardinality'})

    def test_enrollment_backend_permission_is_only_the_exact_original_method(self):
        source = Path(offline_records.__file__).read_text(encoding='utf-8')
        self.assertEqual(host_checker.check_host_contract(source, module_path='offline_records.py'), [])
        for file, changed in [
            ('unrelated.py', source),
            ('offline_records.py', source.replace('class OfflineOperations:', 'class OtherOperations:')),
            ('offline_records.py', source.replace('def recovery_enrollment(self, enrollment_id):', 'def another(self, enrollment_id):')),
            ('offline_records.py', source.replace('(enrollment_id,))', '(other_id,))')),
            ('offline_records.py', source + '\nclass OfflineOperations:\n    pass\n'),
            ('offline_records.py', source.replace('    def recovery_enrollment', '    @decorate\n    def recovery_enrollment')),
            ('offline_records.py', source.replace('def recovery_enrollment(self, enrollment_id):', 'def recovery_enrollment(self, other_id):')),
            ('offline_records.py', source.replace('    def settle_execution', '    def recovery_enrollment(self, enrollment_id):\n        return None\n\n    def settle_execution')),
            ('offline_records.py', source + '\ndef other(db):\n    return db.execute(' + repr(host_checker._RECOVERY_SQL) + ')\n'),
        ]:
            with self.subTest(file=file, source=changed[-100:]):
                compile(changed, file, 'exec')
                self.assertIn('host-owned SQL table', {reason for _, reason in host_checker.check_host_contract(changed, module_path=file)})
        caller = (checker.ROOT / 'duplum/src/duplum/peer_recovery.py').read_text(encoding='utf-8')
        self.assertEqual(host_checker.check_host_contract(caller, module_path='peer_recovery.py'), [])
        call = "OfflineOperations(db).recovery_enrollment(shard['enrollment_id']).fetchone()"
        self.assertEqual(caller.count(call), 1)
        nested = caller.replace(call, 'None') + '\ndef claude_proof_extra(db, shard):\n    def inner():\n        return ' + call + '\n    return inner()\n'
        failures = host_checker.check_host_contract(nested, module_path='peer_recovery.py')
        self.assertTrue(any('single pinned' in reason for _, reason in failures))
        self.assertIn('host-owned SQL table', {reason for _, reason in failures})
        assignment = next(node for node in ast.walk(ast.parse(caller)) if isinstance(node, ast.Assign)
                          and ast.dump(node.value, include_attributes=False)
                          == ast.dump(host_checker._RECOVERY_CALL, include_attributes=False))
        statement = ast.get_source_segment(caller, assignment)
        indent = caller[:caller.index(statement)].rsplit('\n', 1)[-1]
        deferred = [caller.replace(call, '(lambda: ' + call + ')()')]
        for header, body in [('async def deferred():', 'return ' + call),
                             ('class Deferred:', 'value = ' + call)]:
            replacement = header + '\n' + indent + '    ' + body + '\n' + indent + 'enrollment = None'
            deferred.append(caller.replace(statement, replacement))
        for changed in deferred:
            with self.subTest(deferred=changed[changed.index('enrollment ='):][-80:]):
                compile(changed, 'peer_recovery.py', 'exec')
                self.assertIn('host-owned SQL table', {reason for _, reason in
                    host_checker.check_host_contract(changed, module_path='peer_recovery.py')})
        for lookup in ('getattr', 'hasattr'):
            with self.subTest(lookup=lookup):
                dynamic = caller + '\ndef other(ops):\n    return ' + lookup + '(ops, "recovery_enrollment")\n'
                self.assertIn('host-owned SQL table', {reason for _, reason in
                    host_checker.check_host_contract(dynamic, module_path='peer_recovery.py')})


if __name__ == '__main__':
    unittest.main()
