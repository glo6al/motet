"""Named statement writes remain separate from read-only metadata and commit owners."""
import ast
import importlib.util
from pathlib import Path
import sys
import unittest

from duplum import delivery_records, joint_records, storage_access as access


def _load_checker():
    path = Path(__file__).with_name('test_delivery_storage_contract.py')
    spec = importlib.util.spec_from_file_location('_common_write_contract_checker', path)
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


checker = _load_checker()
WRITERS = frozenset({
    ('duplum/src/duplum/delivery_records.py', 'DeliveryRecords.antigravity_insert_claim'),
    ('duplum/src/duplum/delivery_records.py', 'DeliveryRecords.antigravity_launch'),
    ('duplum/src/duplum/delivery_records.py', 'DeliveryRecords.antigravity_record_result'),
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
    ('duplum/src/duplum/delivery_records.py', 'DeliveryRecords.cleanup_inbox'),
    ('duplum/src/duplum/delivery_records.py', 'DeliveryRecords.create_antigravity_claims'),
    ('duplum/src/duplum/delivery_records.py', 'DeliveryRecords.execution_active_index'),
    ('duplum/src/duplum/delivery_records.py', 'DeliveryRecords.execution_agent_index'),
    ('duplum/src/duplum/delivery_records.py', 'DeliveryRecords.execution_create'),
    ('duplum/src/duplum/delivery_records.py', 'DeliveryRecords.execution_drop_active_index'),
    ('duplum/src/duplum/delivery_records.py', 'DeliveryRecords.execution_events_create'),
    ('duplum/src/duplum/delivery_records.py', 'DeliveryRecords.execution_insert_event'),
    ('duplum/src/duplum/delivery_records.py', 'DeliveryRecords.execution_prune_events'),
    ('duplum/src/duplum/delivery_records.py', 'DeliveryRecords.execution_replace'),
    ('duplum/src/duplum/delivery_records.py', 'DeliveryRecords.execution_retire'),
    ('duplum/src/duplum/delivery_records.py', 'DeliveryRecords.execution_trim_events'),
    ('duplum/src/duplum/delivery_records.py', 'DeliveryRecords.execution_update_payload'),
    ('duplum/src/duplum/delivery_records.py', 'DeliveryRecords.execution_withhold'),
    ('duplum/src/duplum/delivery_records.py', 'DeliveryRecords.inbox_answer_payload'),
    ('duplum/src/duplum/delivery_records.py', 'DeliveryRecords.inbox_claim_update'),
    ('duplum/src/duplum/delivery_records.py', 'DeliveryRecords.inbox_insert_payload'),
    ('duplum/src/duplum/delivery_records.py', 'DeliveryRecords.inbox_insert_request'),
    ('duplum/src/duplum/delivery_records.py', 'DeliveryRecords.inbox_reply_update'),
    ('duplum/src/duplum/delivery_records.py', 'DeliveryRecords.inbox_schema'),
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
    ('duplum/src/duplum/delivery_records.py', 'DeliveryRecords.replace_changed_request'),
    ('duplum/src/duplum/delivery_records.py', 'DeliveryRecords.replace_progress_evidence'),
    ('duplum/src/duplum/delivery_records.py', 'DeliveryRecords.replace_request'),
    ('duplum/src/duplum/delivery_records.py', 'DeliveryRecords.reply_create_credentials'),
    ('duplum/src/duplum/delivery_records.py', 'DeliveryRecords.reply_create_deliveries'),
    ('duplum/src/duplum/delivery_records.py', 'DeliveryRecords.reply_create_live_index'),
    ('duplum/src/duplum/delivery_records.py', 'DeliveryRecords.reply_create_nonces'),
    ('duplum/src/duplum/delivery_records.py', 'DeliveryRecords.reply_expire_nonces'),
    ('duplum/src/duplum/delivery_records.py', 'DeliveryRecords.reply_insert_nonce'),
    ('duplum/src/duplum/delivery_records.py', 'DeliveryRecords.reply_mark_pruned'),
    ('duplum/src/duplum/delivery_records.py', 'DeliveryRecords.reply_revoke_active_credentials'),
    ('duplum/src/duplum/delivery_records.py', 'DeliveryRecords.reply_revoke_credential'),
    ('duplum/src/duplum/delivery_records.py', 'DeliveryRecords.reply_update'),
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
    ('duplum/src/duplum/delivery_records.py', 'DeliveryRecords.retention_clear_shared_preview'),
    ('duplum/src/duplum/delivery_records.py', 'DeliveryRecords.retention_delete_request'),
    ('duplum/src/duplum/delivery_records.py', 'DeliveryRecords.retention_hold_codex'),
})
CLOSED = frozenset({
    ('src/officer_messaging.py', '_Requests.write_in'),
    ('duplum/src/duplum/claude_delivery.py', 'ClaudeMod.put'),
    ('duplum/src/duplum/alone.py', 'AloneStore._write_request'),
    ('duplum/src/duplum/antigravity_delivery.py', 'Messages.__init__'),
    ('duplum/src/duplum/antigravity_delivery.py', 'Messages.poll'),
    ('duplum/src/duplum/antigravity_delivery.py', 'Messages.report'),
    ('duplum/src/duplum/claude_delivery.py', 'ClaudeMod._end_connections'),
    ('duplum/src/duplum/claude_delivery.py', 'ClaudeMod._receipt_only'),
    ('duplum/src/duplum/claude_delivery.py', 'ClaudeMod._revoke'),
    ('duplum/src/duplum/claude_delivery.py', 'ClaudeMod._store_decision'),
    ('duplum/src/duplum/claude_delivery.py', 'ClaudeMod.decision_call'),
    ('duplum/src/duplum/claude_delivery.py', 'ClaudeMod.enroll'),
    ('duplum/src/duplum/claude_delivery.py', 'ClaudeMod.event'),
    ('duplum/src/duplum/claude_delivery.py', 'ClaudeMod.maintain'),
    ('duplum/src/duplum/claude_delivery.py', 'ClaudeMod.note_pending_receipts'),
    ('duplum/src/duplum/claude_delivery.py', 'ClaudeMod.poll'),
    ('duplum/src/duplum/claude_delivery.py', 'ClaudeMod.register'),
    ('duplum/src/duplum/claude_delivery.py', 'ClaudeMod.reserve'),
    ('duplum/src/duplum/claude_delivery.py', 'ClaudeMod.setup'),
    ('duplum/src/duplum/namespace.py', 'Namespace._reserve'),
    ('duplum/src/duplum/namespace.py', 'Namespace.backfill'),
    ('duplum/src/duplum/namespace.py', 'schema'),
    ('duplum/src/duplum/peer_bridge.py', 'PeerBridge.rpc'),
    ('duplum/src/duplum/peer_bridge.py', 'SharedBridge.authorize_mod_claim_in_transaction'),
    ('duplum/src/duplum/peer_bridge.py', 'issue_service_credential'),
    ('duplum/src/duplum/peer_bridge.py', 'schema'),
    ('duplum/src/duplum/peer_bridge.py', 'shared_schema'),
    ('duplum/src/duplum/peer_inbox.py', 'PeerInbox.receive'),
    ('duplum/src/duplum/peer_inbox.py', 'PeerInbox.send'),
    ('duplum/src/duplum/peer_inbox.py', 'cleanup'),
    ('duplum/src/duplum/peer_inbox.py', 'schema'),
    ('duplum/src/duplum/peer_lifecycle.py', '_update_payload'),
    ('duplum/src/duplum/peer_lifecycle.py', 'migrate'),
    ('duplum/src/duplum/peer_lifecycle.py', 'reconcile'),
    ('duplum/src/duplum/peer_lifecycle.py', 'record_event'),
    ('duplum/src/duplum/peer_lifecycle.py', 'retire'),
    ('duplum/src/duplum/peer_lifecycle.py', 'schema'),
    ('duplum/src/duplum/peer_progress.py', '_write'),
    ('duplum/src/duplum/peer_recovery.py', 'settle'),
    ('duplum/src/duplum/peer_reply_delivery.py', 'ReplyDelivery._revoke'),
    ('duplum/src/duplum/peer_reply_delivery.py', 'ReplyDelivery.event_in_transaction'),
    ('duplum/src/duplum/peer_reply_delivery.py', 'ReplyDelivery.put'),
    ('duplum/src/duplum/peer_reply_delivery.py', 'create_schema'),
    ('duplum/src/duplum/peer_reply_delivery.py', 'revoke_offline.revoke'),
    ('src/officer_messaging.py', '_Requests.put'),
    ('duplum/src/duplum/owner_protocol.py', 'BridgeAdmissions._policy_refusal'),
    ('duplum/src/duplum/owner_protocol.py', 'BridgeAdmissions._prune_record'),
    ('duplum/src/duplum/owner_protocol.py', 'BridgeAdmissions._refuse'),
    ('duplum/src/duplum/owner_protocol.py', 'save_in'),
    ('duplum/src/duplum/owner_protocol.py', 'prune_in'),
    ('duplum/src/duplum/owner_protocol.py', '_prune_record_in'),
    ('duplum/src/duplum/split_requests.py', 'SplitRequestStore.write_in'),
    ('duplum/src/duplum/split_requests.py', 'SplitRequestStore._retention_holds'),
    ('duplum/src/duplum/split_requests.py', 'SplitRequestStore._retention_after_delete'),
    ('duplum/src/duplum/split_requests.py', 'SplitRequestStore.prune_in'),
})


def statement_writer_failures(source):
    """The terminal methods execute one named statement and return its cursor."""
    classes = [node for node in ast.parse(source).body
               if isinstance(node, ast.ClassDef) and node.name == 'DeliveryRecords']
    if len(classes) != 1:
        return ['implementation_class']
    methods = {node.name: node for node in classes[0].body if isinstance(node, ast.FunctionDef)}
    expected = {'replace_request': 'INSERT OR REPLACE INTO requests VALUES',
                'replace_changed_request': 'INSERT OR REPLACE INTO requests SELECT',
                'replace_progress_evidence': 'UPDATE peer_execution SET evidence='}
    failures = []
    for name, prefix in expected.items():
        method = methods.get(name)
        if method is None:
            failures.append(name + ':missing')
            continue
        calls = [node for node in ast.walk(method) if isinstance(node, ast.Call)]
        if (len(calls) != 1 or not isinstance(calls[0].func, ast.Attribute)
                or calls[0].func.attr != 'execute'
                or ast.dump(calls[0].func.value, include_attributes=False)
                != ast.dump(ast.parse('self.db', mode='eval').body, include_attributes=False)):
            failures.append(name + ':statement_boundary')
            continue
        args = calls[0].args
        if (not args or not isinstance(args[0], ast.Constant) or not isinstance(args[0].value, str)
                or not ' '.join(args[0].value.split()).startswith(prefix)):
            failures.append(name + ':statement_kind')
    return failures


class CommonWriteContractTests(unittest.TestCase):
    def test_terminal_writers_are_separate_from_every_reader_firewall(self):
        self.assertEqual(access.IMPLEMENTATION_WRITERS, WRITERS)
        self.assertFalse(WRITERS & access.IMPLEMENTATION_READERS)
        self.assertFalse(WRITERS & access.DELIVERY_IMPLEMENTATION_READERS)
        self.assertFalse(WRITERS & access.JOINT_IMPLEMENTATION_READERS)

    def test_only_the_raw_free_write_wrappers_close(self):
        self.assertEqual(access.CLOSED_WRITERS, CLOSED)
        remaining = {item for members in access.REMAINING_FAMILIES.values() for item in members}
        self.assertFalse(CLOSED & remaining)
        for item in (('src/officer_messaging.py', 'MessagingStore._write_request'),):
            self.assertIn(item, remaining)
        self.assertTrue(CLOSED <= set(access.CLOSED_CALLS))

    def test_writer_implementations_own_one_statement_and_no_transaction_or_other_call(self):
        source = Path(delivery_records.__file__).read_text(encoding='utf-8')
        self.assertEqual(statement_writer_failures(source), [])

    def test_statement_boundary_notices_an_added_commit_or_begin(self):
        source = '''class DeliveryRecords:
    def replace_request(self, ident, payload):
        return self.db.execute('INSERT OR REPLACE INTO requests VALUES (?,?)', (ident, payload))
    def replace_changed_request(self, ident, payload):
        return self.db.execute('INSERT OR REPLACE INTO requests SELECT ?,?', (ident, payload))
    def replace_progress_evidence(self, parameters):
        return self.db.execute('UPDATE peer_execution SET evidence=?', parameters)
'''
        self.assertEqual(statement_writer_failures(source), [])
        added_commit = source.replace("        return self.db.execute('INSERT OR REPLACE INTO requests VALUES", "        self.db.commit()\n        return self.db.execute('INSERT OR REPLACE INTO requests VALUES")
        self.assertIn('replace_request:statement_boundary', statement_writer_failures(added_commit))
        added_begin = source.replace('INSERT OR REPLACE INTO requests VALUES (?,?)', 'BEGIN IMMEDIATE')
        self.assertIn('replace_request:statement_kind', statement_writer_failures(added_begin))

    def test_joint_reservation_is_a_named_closed_callback_not_a_raw_implementation(self):
        key = ('duplum/src/duplum/joint_records.py', 'JointRecords.reserved')
        self.assertIn(key, access.CLOSED_READERS)
        self.assertNotIn(key, access.IMPLEMENTATION_READERS | access.IMPLEMENTATION_WRITERS | access.IMPLEMENTATION_BOUNDARIES)
        self.assertEqual(access.CLOSED_CALLS[key], {'host_check'})

    def test_joint_reservation_preserves_the_exact_callback_result_and_exception_without_storage_access(self):
        class NoStorage:
            def __getattr__(self, name):
                raise AssertionError('The reservation delegate must not inspect storage.')
        value, marker, calls = joint_records.JointRecords(NoStorage()), object(), []
        request_id = object()
        def callback(ident):
            calls.append(ident)
            return marker
        self.assertIs(value.reserved(request_id, callback), marker)
        self.assertEqual(calls, [request_id])
        error = RuntimeError('Fictional unavailable safeguard.')
        def unavailable(ident):
            self.assertIs(ident, request_id)
            raise error
        with self.assertRaises(RuntimeError) as caught:
            value.reserved(request_id, unavailable)
        self.assertIs(caught.exception, error)

    def test_closed_write_wrappers_cannot_regain_raw_or_unlisted_forwarding_calls(self):
        path = 'duplum/src/duplum/fictional.py'
        key = (path, 'write')
        allowed = {key: {'records.replace_request'}}
        clean = 'def write(db):\n    return records.replace_request("id", "payload")\n'
        options = dict(remaining={}, implementation=set(), closed={key}, allowed_calls=allowed)
        self.assertEqual(checker.check_storage_access({path: clean}, **options), [])
        for source, reason in ((clean + '    db.execute("SELECT 1")\n', 'closed_reader_raw_access'),
                               (clean.replace('records.replace_request', 'raw_helper'), 'unlisted_closed_call')):
            with self.subTest(reason=reason):
                failures = checker.check_storage_access({path: source}, **options)
                self.assertIn(reason, {kind for kind, _ in failures})

    def test_delivery_only_readers_cannot_use_opaque_methods_or_capture_their_aliases(self):
        path = 'duplum/src/duplum/delivery_records.py'
        key = (path, 'DeliveryRecords.admission_metadata')
        options = dict(remaining={}, implementation={key}, closed=set(), allowed_calls={})
        for operation in ('blobopen', 'iterdump', 'backup'):
            for expression in ('db.' + operation, 'getattr(db, ' + repr(operation) + ')'):
                with self.subTest(operation=operation, expression=expression):
                    source = ('class DeliveryRecords:\n    def admission_metadata(self, db):\n'
                              '        return ' + expression + '\n')
                    failures = checker.check_storage_access({path: source}, **options)
                    self.assertIn('delivery_reader_opaque_access', {kind for kind, _ in failures})

    def test_opaque_access_inside_a_named_reader_nested_helper_is_still_forbidden(self):
        path = 'duplum/src/duplum/delivery_records.py'
        source = ('class DeliveryRecords:\n    def admission_metadata(self, db):\n'
                  '        def helper():\n            return db.blobopen\n'
                  '        return helper()\n')
        key = (path, 'DeliveryRecords.admission_metadata.helper')
        # Classifying the nested helper cannot make it a delivery-only read.
        failures = checker.check_storage_access({path: source}, remaining={},
            implementation={key}, closed=set(), allowed_calls={})
        self.assertIn('delivery_reader_opaque_access', {kind for kind, _ in failures})

    def test_only_the_two_classified_offline_owners_may_back_up_a_database(self):
        permitted = (('duplum/src/duplum/offline_records.py', 'OfflineOperations.recovery_snapshot'),
                     ('duplum/src/duplum/offline_records.py', 'OfflineOperations.preflight_snapshot'))
        for path, name in permitted:
            with self.subTest(owner=name):
                source = ('class OfflineOperations:\n    def ' + name.split('.')[-1]
                          + '(self, destination):\n        return self.db.backup(destination)\n')
                options = dict(remaining={'offline': ((path, name),)}, implementation=set(),
                               closed=set(), allowed_calls={})
                self.assertEqual(checker.check_storage_access({path: source}, **options), [])
                failures = checker.check_storage_access({path: source}, remaining={},
                    implementation=set(), closed=set(), allowed_calls={})
                self.assertIn('unclassified_raw_access', {kind for kind, _ in failures})
        path, name = 'duplum/src/duplum/fictional.py', 'already_classified'
        source = 'def ' + name + '(db, destination):\n    return db.backup(destination)\n'
        failures = checker.check_storage_access({path: source},
            remaining={'unfinished': ((path, name),)}, implementation=set(), closed=set(), allowed_calls={})
        self.assertIn('unlisted_backup_access', {kind for kind, _ in failures})


if __name__ == '__main__':
    unittest.main()
