"""Control reads, statement writes and original connection contexts stay distinct."""
import ast
import importlib.util
from pathlib import Path
import sys
import unittest
from duplum import storage_access as access


def _sibling(stem):
    path = Path(__file__).with_name(stem + '.py')
    spec = importlib.util.spec_from_file_location('_control_contract_' + stem, path)
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


checker = _sibling('test_delivery_storage_contract')
host = _sibling('test_host_contract')
PATH = 'duplum/src/duplum/delivery_records.py'
CONTEXT = (PATH, 'DeliveryRecords.claude_connection_context')

READS = frozenset({
    ('duplum/src/duplum/delivery_records.py', 'DeliveryRecords.claude_readiness_enrollment_ids'),
    ('duplum/src/duplum/delivery_records.py', 'DeliveryRecords.claude_active_agent_enrollments'),
    ('duplum/src/duplum/delivery_records.py', 'DeliveryRecords.claude_active_derived_ids'),
    ('duplum/src/duplum/delivery_records.py', 'DeliveryRecords.claude_active_enrollment_count'),
    ('duplum/src/duplum/delivery_records.py', 'DeliveryRecords.claude_active_grant_receive'),
    ('duplum/src/duplum/delivery_records.py', 'DeliveryRecords.claude_agent_by_token'),
    ('duplum/src/duplum/delivery_records.py', 'DeliveryRecords.claude_any_active_grant'),
    ('duplum/src/duplum/delivery_records.py', 'DeliveryRecords.claude_command_reservation'),
    ('duplum/src/duplum/delivery_records.py', 'DeliveryRecords.claude_completion_receipt'),
    ('duplum/src/duplum/delivery_records.py', 'DeliveryRecords.claude_connected_derived_ids'),
    ('duplum/src/duplum/delivery_records.py', 'DeliveryRecords.claude_counter_present'),
    ('duplum/src/duplum/delivery_records.py', 'DeliveryRecords.claude_decision'),
    ('duplum/src/duplum/delivery_records.py', 'DeliveryRecords.claude_decision_columns'),
    ('duplum/src/duplum/delivery_records.py', 'DeliveryRecords.claude_derived_project'),
    ('duplum/src/duplum/delivery_records.py', 'DeliveryRecords.claude_enrollment'),
    ('duplum/src/duplum/delivery_records.py', 'DeliveryRecords.claude_enrollment_by_token'),
    ('duplum/src/duplum/delivery_records.py', 'DeliveryRecords.claude_enrollment_columns'),
    ('duplum/src/duplum/delivery_records.py', 'DeliveryRecords.claude_expired_connections'),
    ('duplum/src/duplum/delivery_records.py', 'DeliveryRecords.claude_grant_active'),
    ('duplum/src/duplum/delivery_records.py', 'DeliveryRecords.claude_grant_by_token'),
    ('duplum/src/duplum/delivery_records.py', 'DeliveryRecords.claude_grant_peer_receive'),
    ('duplum/src/duplum/delivery_records.py', 'DeliveryRecords.claude_issued'),
    ('duplum/src/duplum/delivery_records.py', 'DeliveryRecords.claude_launch_receipt'),
    ('duplum/src/duplum/delivery_records.py', 'DeliveryRecords.claude_main_enrollment_id'),
    ('duplum/src/duplum/delivery_records.py', 'DeliveryRecords.claude_main_grant_active'),
    ('duplum/src/duplum/delivery_records.py', 'DeliveryRecords.claude_max_decision_seq'),
    ('duplum/src/duplum/delivery_records.py', 'DeliveryRecords.claude_max_pair_decision_seq'),
    ('duplum/src/duplum/delivery_records.py', 'DeliveryRecords.claude_pair'),
    ('duplum/src/duplum/delivery_records.py', 'DeliveryRecords.claude_pair_columns'),
    ('duplum/src/duplum/delivery_records.py', 'DeliveryRecords.claude_pair_count'),
    ('duplum/src/duplum/delivery_records.py', 'DeliveryRecords.claude_peer_target'),
    ('duplum/src/duplum/delivery_records.py', 'DeliveryRecords.claude_recent_connected'),
    ('duplum/src/duplum/delivery_records.py', 'DeliveryRecords.claude_registration_grant'),
    ('duplum/src/duplum/delivery_records.py', 'DeliveryRecords.claude_setup_code'),
    ('duplum/src/duplum/delivery_records.py', 'DeliveryRecords.claude_setup_code_count'),
    ('duplum/src/duplum/delivery_records.py', 'DeliveryRecords.claude_setup_columns'),
    ('duplum/src/duplum/delivery_records.py', 'DeliveryRecords.claude_setup_presence'),
})

WRITES = frozenset({
    ('duplum/src/duplum/delivery_records.py', 'DeliveryRecords.claude_add_enrollment_column'),
    ('duplum/src/duplum/delivery_records.py', 'DeliveryRecords.claude_add_issued_column'),
    ('duplum/src/duplum/delivery_records.py', 'DeliveryRecords.claude_add_pair_decision_column'),
    ('duplum/src/duplum/delivery_records.py', 'DeliveryRecords.claude_add_receive_column'),
    ('duplum/src/duplum/delivery_records.py', 'DeliveryRecords.claude_clear_connection'),
    ('duplum/src/duplum/delivery_records.py', 'DeliveryRecords.claude_create_active_agent_index'),
    ('duplum/src/duplum/delivery_records.py', 'DeliveryRecords.claude_create_agent_index'),
    ('duplum/src/duplum/delivery_records.py', 'DeliveryRecords.claude_create_counter'),
    ('duplum/src/duplum/delivery_records.py', 'DeliveryRecords.claude_create_decisions'),
    ('duplum/src/duplum/delivery_records.py', 'DeliveryRecords.claude_create_enrollments'),
    ('duplum/src/duplum/delivery_records.py', 'DeliveryRecords.claude_create_grants'),
    ('duplum/src/duplum/delivery_records.py', 'DeliveryRecords.claude_create_pairs'),
    ('duplum/src/duplum/delivery_records.py', 'DeliveryRecords.claude_create_reservation_index'),
    ('duplum/src/duplum/delivery_records.py', 'DeliveryRecords.claude_create_reservations'),
    ('duplum/src/duplum/delivery_records.py', 'DeliveryRecords.claude_create_setup_codes'),
    ('duplum/src/duplum/delivery_records.py', 'DeliveryRecords.claude_deactivate_agent'),
    ('duplum/src/duplum/delivery_records.py', 'DeliveryRecords.claude_deactivate_enrollment'),
    ('duplum/src/duplum/delivery_records.py', 'DeliveryRecords.claude_delete_agent_pairs'),
    ('duplum/src/duplum/delivery_records.py', 'DeliveryRecords.claude_delete_expired_pairs'),
    ('duplum/src/duplum/delivery_records.py', 'DeliveryRecords.claude_delete_expired_reservations'),
    ('duplum/src/duplum/delivery_records.py', 'DeliveryRecords.claude_delete_expired_setup_codes'),
    ('duplum/src/duplum/delivery_records.py', 'DeliveryRecords.claude_delete_pair'),
    ('duplum/src/duplum/delivery_records.py', 'DeliveryRecords.claude_delete_setup_codes'),
    ('duplum/src/duplum/delivery_records.py', 'DeliveryRecords.claude_expire_generation'),
    ('duplum/src/duplum/delivery_records.py', 'DeliveryRecords.claude_heartbeat'),
    ('duplum/src/duplum/delivery_records.py', 'DeliveryRecords.claude_insert_counter'),
    ('duplum/src/duplum/delivery_records.py', 'DeliveryRecords.claude_insert_derived_enrollment'),
    ('duplum/src/duplum/delivery_records.py', 'DeliveryRecords.claude_insert_grant'),
    ('duplum/src/duplum/delivery_records.py', 'DeliveryRecords.claude_insert_manual_enrollment'),
    ('duplum/src/duplum/delivery_records.py', 'DeliveryRecords.claude_insert_pair'),
    ('duplum/src/duplum/delivery_records.py', 'DeliveryRecords.claude_insert_reservation'),
    ('duplum/src/duplum/delivery_records.py', 'DeliveryRecords.claude_insert_setup_code'),
    ('duplum/src/duplum/delivery_records.py', 'DeliveryRecords.claude_pending_evidence'),
    ('duplum/src/duplum/delivery_records.py', 'DeliveryRecords.claude_reconnect'),
    ('duplum/src/duplum/delivery_records.py', 'DeliveryRecords.claude_reset_connections'),
    ('duplum/src/duplum/delivery_records.py', 'DeliveryRecords.claude_revoke_derived_enrollments'),
    ('duplum/src/duplum/delivery_records.py', 'DeliveryRecords.claude_revoke_grants'),
    ('duplum/src/duplum/delivery_records.py', 'DeliveryRecords.claude_set_decision_seq'),
    ('duplum/src/duplum/delivery_records.py', 'DeliveryRecords.claude_set_issued'),
    ('duplum/src/duplum/delivery_records.py', 'DeliveryRecords.claude_set_project'),
    ('duplum/src/duplum/delivery_records.py', 'DeliveryRecords.claude_set_receipt_only'),
    ('duplum/src/duplum/delivery_records.py', 'DeliveryRecords.claude_store_decision'),
    ('duplum/src/duplum/delivery_records.py', 'DeliveryRecords.claude_trim_reservations'),
    ('duplum/src/duplum/delivery_records.py', 'DeliveryRecords.claude_update_registration'),
})

CLOSED = frozenset({
    ('duplum/src/duplum/claude_delivery.py', 'ClaudeMod.active_ids'),
    ('duplum/src/duplum/claude_delivery.py', 'ClaudeMod.put'),
    ('duplum/src/duplum/claude_delivery.py', 'ClaudeMod.__init__'),
    ('duplum/src/duplum/claude_delivery.py', 'ClaudeMod._decision'),
    ('duplum/src/duplum/claude_delivery.py', 'ClaudeMod._end_connections'),
    ('duplum/src/duplum/claude_delivery.py', 'ClaudeMod._issued'),
    ('duplum/src/duplum/claude_delivery.py', 'ClaudeMod._pair'),
    ('duplum/src/duplum/claude_delivery.py', 'ClaudeMod._receipt_only'),
    ('duplum/src/duplum/claude_delivery.py', 'ClaudeMod._revoke'),
    ('duplum/src/duplum/claude_delivery.py', 'ClaudeMod._store_decision'),
    ('duplum/src/duplum/claude_delivery.py', 'ClaudeMod.active_entry'),
    ('duplum/src/duplum/claude_delivery.py', 'ClaudeMod.any_ready'),
    ('duplum/src/duplum/claude_delivery.py', 'ClaudeMod.attachment_entry'),
    ('duplum/src/duplum/claude_delivery.py', 'ClaudeMod.authenticate'),
    ('duplum/src/duplum/claude_delivery.py', 'ClaudeMod.call'),
    ('duplum/src/duplum/claude_delivery.py', 'ClaudeMod.capability'),
    ('duplum/src/duplum/claude_delivery.py', 'ClaudeMod.decision_access'),
    ('duplum/src/duplum/claude_delivery.py', 'ClaudeMod.decision_call'),
    ('duplum/src/duplum/claude_delivery.py', 'ClaudeMod.enroll'),
    ('duplum/src/duplum/claude_delivery.py', 'ClaudeMod.event'),
    ('duplum/src/duplum/claude_delivery.py', 'ClaudeMod.get'),
    ('duplum/src/duplum/claude_delivery.py', 'ClaudeMod.maintain'),
    ('duplum/src/duplum/claude_delivery.py', 'ClaudeMod.note_pending_receipts'),
    ('duplum/src/duplum/claude_delivery.py', 'ClaudeMod.pair'),
    ('duplum/src/duplum/claude_delivery.py', 'ClaudeMod.peer_capability'),
    ('duplum/src/duplum/claude_delivery.py', 'ClaudeMod.peer_row'),
    ('duplum/src/duplum/claude_delivery.py', 'ClaudeMod.poll'),
    ('duplum/src/duplum/claude_delivery.py', 'ClaudeMod.poll_call'),
    ('duplum/src/duplum/claude_delivery.py', 'ClaudeMod.readiness_cause'),
    ('duplum/src/duplum/claude_delivery.py', 'ClaudeMod.register'),
    ('duplum/src/duplum/claude_delivery.py', 'ClaudeMod.registration_access'),
    ('duplum/src/duplum/claude_delivery.py', 'ClaudeMod.reserve'),
    ('duplum/src/duplum/claude_delivery.py', 'ClaudeMod.revoke'),
    ('duplum/src/duplum/claude_delivery.py', 'ClaudeMod.setup'),
    ('duplum/src/duplum/claude_delivery.py', 'ClaudeMod.setup_code'),
    ('duplum/src/duplum/claude_delivery.py', 'ClaudeMod.setup_present'),
    ('duplum/src/duplum/claude_delivery.py', 'ClaudeMod.setup_status'),
})


class ControlStorageContractTests(unittest.TestCase):
    def test_control_family_leaves_only_startup_and_claim_receipt_owners(self):
        self.assertNotIn('claude_adapter', access.REMAINING_FAMILIES)
        path = 'duplum/src/duplum/claude_delivery.py'
        self.assertNotIn('claude_startup', access.REMAINING_FAMILIES)
        self.assertNotIn('claude_claims_and_receipts', access.REMAINING_FAMILIES)
        remaining = {key for entries in access.REMAINING_FAMILIES.values() for key in entries}
        self.assertEqual((len(access.REMAINING_FAMILIES), len(remaining)), (11, 91))
        self.assertEqual(len(CLOSED), 37)
        self.assertFalse(CLOSED & remaining)
        self.assertEqual(CLOSED, {key for key in access.CLOSED_READERS | access.CLOSED_WRITERS | access.CLOSED_BOUNDARIES if key[0] == path})
        self.assertTrue(CLOSED <= set(access.CLOSED_CALLS))

    def test_control_operations_keep_exact_privileged_write_and_context_roles(self):
        self.assertEqual(len(READS), 37)
        self.assertEqual(len(WRITES), 44)
        self.assertEqual({key for key in access.PRIVILEGED_IMPLEMENTATION_READERS if key[1].startswith('DeliveryRecords.claude_')}, READS)
        self.assertEqual({key for key in access.IMPLEMENTATION_WRITERS if key[1].startswith('DeliveryRecords.claude_')}, WRITES)
        self.assertEqual(access.CONNECTION_CONTEXT_IMPLEMENTATIONS, {CONTEXT,
            (PATH, 'DeliveryRecords.reply_tick_context')})
        self.assertTrue(access.CONNECTION_CONTEXT_IMPLEMENTATIONS <= access.IMPLEMENTATION_BOUNDARIES)
        self.assertFalse((READS | WRITES | {CONTEXT}) & access.DELIVERY_IMPLEMENTATION_READERS)
        self.assertFalse(READS & WRITES)
        # These getters maintain state under the original connection's context.
        for name in ('any_ready', 'capability', 'peer_capability', 'setup_status'):
            self.assertIn(('duplum/src/duplum/claude_delivery.py', 'ClaudeMod.' + name), access.CLOSED_BOUNDARIES)

    def test_connection_boundary_is_only_the_exact_original_connection(self):
        options = dict(remaining={}, implementation={CONTEXT}, closed=set(), allowed_calls={})
        clean = 'class DeliveryRecords:\n    def claude_connection_context(self):\n        return self.db\n'
        self.assertEqual(checker.check_storage_access({PATH: clean}, **options), [])
        documented = clean.replace('        return', '        "Original connection."\n        return')
        self.assertEqual(checker.check_storage_access({PATH: documented}, **options), [])
        for body in ('return other.db', 'return self.other', 'return', 'pass',
                     'return wrapper(self.db)', 'self.db.commit()\\n        return self.db',
                     'self.other = 1\\n        return self.db', 'yield self.db'):
            with self.subTest(body=body):
                changed = clean.replace('return self.db', body.replace('\\n', '\n'))
                self.assertIn('connection_context_shape', {kind for kind, _ in checker.check_storage_access({PATH: changed}, **options)})
        for changed in (clean.replace('(self)', '(self, extra=None)'),
                        clean.replace('    def', '    @decorator\n    def')):
            self.assertIn('connection_context_shape', {kind for kind, _ in checker.check_storage_access({PATH: changed}, **options)})

    def test_all_fifteen_claude_contexts_select_only_the_declared_mode_argument(self):
        source = (Path(__file__).resolve().parents[1] / 'src' / 'duplum' / 'claude_delivery.py').read_text(encoding='utf-8')
        calls = [node for node in ast.walk(ast.parse(source)) if isinstance(node, ast.Call)
                 and isinstance(node.func, ast.Attribute) and node.func.attr == 'claude_connection_context']
        self.assertEqual(len(calls), 15)
        for call in calls:
            self.assertEqual([ast.unparse(arg) for arg in call.args], ['self.store.requests.mode'])
            self.assertEqual(call.keywords, [])

    def test_closed_callers_cannot_use_bare_connection_contexts(self):
        path = 'duplum/src/duplum/fictional.py'
        key = (path, 'routed')
        options = dict(remaining={}, implementation=set(), closed={key}, allowed_calls={key: set()})
        for context in ('db', 'self.db', 'other.db'):
            with self.subTest(context=context):
                source = 'def routed(self, db):\n    with ' + context + ':\n        pass\n'
                self.assertIn('closed_connection_context', {kind for kind, _ in checker.check_storage_access({path: source}, **options)})
        # Other families still own their original contexts; this cut does not close them.
        source = 'def unfinished(self):\n    with self.db:\n        self.db.execute("SELECT 1")\n'
        self.assertEqual(checker.check_storage_access({path: source}, remaining={'other': ((path, 'unfinished'),)},
                         implementation=set(), closed=set(), allowed_calls={}), [])

    def test_named_connection_context_cannot_escape_its_with_item(self):
        path = 'duplum/src/duplum/fictional.py'
        key = (path, 'routed')
        options = dict(remaining={}, implementation=set(), closed={key},
                       allowed_calls={key: {'records.claude_connection_context'}})
        clean = 'def routed(records):\n    with records.claude_connection_context():\n        pass\n'
        self.assertEqual(checker.check_storage_access({path: clean}, **options), [])
        for body in ('return records.claude_connection_context()', 'return records.claude_connection_context',
                     'context = records.claude_connection_context()', 'return getattr(records, "claude_connection_context")',
                     'return hasattr(records, "claude_connection_context")'):
            with self.subTest(body=body):
                source = 'def routed(records):\n    ' + body + '\n'
                self.assertIn('connection_context_escapes_with', {kind for kind, _ in checker.check_storage_access({path: source}, **options)})

    def test_delivery_class_owns_only_the_same_exact_control_tables(self):
        expected = {'claude_mod_pairs', 'claude_mod_enrollments', 'claude_mod_decisions',
                    'claude_mod_decision_counter', 'claude_mod_reservations',
                    'claude_mod_setup_codes', 'claude_mod_grants'}
        self.assertEqual(host._CLAUDE_TABLES, expected)
        for table in sorted(expected):
            source = 'class DeliveryRecords:\n    def query(self):\n        return self.db.execute(' + repr('SELECT * FROM main.' + table) + ')\n'
            self.assertEqual(host.check_host_contract(source, module_path='delivery_records.py'), [])

    def test_control_table_permission_is_class_and_module_bounded(self):
        query = "self.db.execute('SELECT * FROM claude_mod_enrollments')"
        source = 'class DeliveryRecords:\n    def query(self):\n        return ' + query + '\n'
        for module in (None, 'other.py', 'nested/delivery_records.py'):
            self.assertIn('host-owned SQL table', [reason for _, reason in host.check_host_contract(source, module_path=module)])
        for changed in (source.replace('class DeliveryRecords:', 'class Other:'),
                        'def query(db):\n    return db.execute("SELECT * FROM claude_mod_enrollments")\n',
                        source + '\nclass DeliveryRecords:\n    pass\n',
                        source.replace('    def query', '    class Other:\n        def query').replace('        return', '            return')):
            self.assertIn('host-owned SQL table', [reason for _, reason in host.check_host_contract(changed, module_path='delivery_records.py')])
        for sql in ('SELECT * FROM controls', 'SELECT * FROM owner_attachment_links',
                    'SELECT * FROM claude_mod_unknown', 'SELECT * FROM claude_mod_enrollments_extra',
                    'SELECT * FROM claude_mod_enrollments JOIN controls ON 1=1'):
            changed = source.replace('SELECT * FROM claude_mod_enrollments', sql)
            self.assertIn('host-owned SQL table', [reason for _, reason in host.check_host_contract(changed, module_path='delivery_records.py')])

    def test_routed_save_allowed_calls_are_pinned_by_exact_content(self):
        key = ('src/officer_messaging.py', '_Requests.put')
        self.assertEqual(access.CLOSED_CALLS[key], {'DeliveryRecords._borrowed',
            'DeliveryRecords._borrowed().replace_request', 'json.dumps', 'str', 'RequestStorageError', 'self.write_in'})


if __name__ == '__main__':
    unittest.main()
