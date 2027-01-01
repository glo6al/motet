"""Provider closures preserve typed storage operations and host ownership."""
import ast
import importlib.util
from pathlib import Path
import sys
import unittest
from duplum import storage_access as access


def _checker_module():
    path = Path(__file__).with_name('test_delivery_storage_contract.py')
    spec = importlib.util.spec_from_file_location('_family_storage_contract_checker', path)
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


checker = _checker_module()
READERS = frozenset({
    ('duplum/src/duplum/peer_progress.py', '_snapshot'),
    ('duplum/src/duplum/codex_delivery.py', 'CodexDelivery._previous_codex_envelope'),
    ('duplum/src/duplum/antigravity_delivery.py', 'schema'),
    ('duplum/src/duplum/peer_inbox.py', 'excludes_native_id'),
    ('duplum/src/duplum/peer_inbox.py', 'recent_count'),
    ('duplum/src/duplum/peer_inbox.py', 'PeerInbox.load'),
    ('duplum/src/duplum/peer_inbox.py', 'PeerInbox.page'),
})
WRITERS = frozenset({
    ('duplum/src/duplum/antigravity_delivery.py', 'Messages.__init__'),
    ('duplum/src/duplum/antigravity_delivery.py', 'Messages.poll'),
    ('duplum/src/duplum/antigravity_delivery.py', 'Messages.report'),
    ('duplum/src/duplum/peer_inbox.py', 'schema'),
    ('duplum/src/duplum/peer_inbox.py', 'cleanup'),
    ('duplum/src/duplum/peer_inbox.py', 'PeerInbox.send'),
    ('duplum/src/duplum/peer_inbox.py', 'PeerInbox.receive'),
})
BOUNDARIES = frozenset({('duplum/src/duplum/peer_progress.py', '_store_observation')})
PRIVILEGED = frozenset({
    'antigravity_claim_definition',
    'antigravity_claim_result',
    'antigravity_claim_shadow',
    'antigravity_claim_triggers',
    'antigravity_peer_claim',
    'claude_active_agent_enrollments',
    'claude_active_derived_ids',
    'claude_active_enrollment_count',
    'claude_active_grant_receive',
    'claude_agent_by_token',
    'claude_any_active_grant',
    'claude_command_reservation',
    'claude_completion_receipt',
    'claude_connected_derived_ids',
    'claude_counter_present',
    'claude_decision',
    'claude_decision_columns',
    'claude_derived_project',
    'claude_enrollment',
    'claude_enrollment_by_token',
    'claude_enrollment_columns',
    'claude_expired_connections',
    'claude_grant_active',
    'claude_grant_by_token',
    'claude_grant_peer_receive',
    'claude_issued',
    'claude_launch_receipt',
    'claude_main_enrollment_id',
    'claude_main_grant_active',
    'claude_max_decision_seq',
    'claude_max_pair_decision_seq',
    'claude_pair',
    'claude_pair_columns',
    'claude_pair_count',
    'claude_peer_target',
    'claude_recent_connected',
    'claude_readiness_enrollment_ids',
    'claude_registration_grant',
    'claude_setup_code',
    'claude_setup_code_count',
    'claude_setup_columns',
    'claude_setup_presence',
    'codex_legacy_envelope',
    'codex_shared_client',
    'execution_active_index_definition',
    'execution_blockers',
    'execution_count',
    'execution_first_blocker',
    'execution_legacy_identity',
    'execution_open_evidence',
    'execution_payload',
    'execution_recent_open_count',
    'execution_recent_releases',
    'execution_record',
    'execution_retired_exists',
    'execution_shared_identity',
    'inbox_cursor',
    'inbox_history_count',
    'inbox_load',
    'inbox_open_count',
    'inbox_page_rows',
    'inbox_recent_count',
    'inbox_request_exists',
    'inbox_shared_client_exists',
    'inbox_target_count',
    'peer_active_session',
    'peer_launch_endpoints',
    'peer_ledger_count',
    'peer_nonce_count',
    'peer_principal',
    'peer_principal_count',
    'peer_recent_requests',
    'peer_request_hash',
    'peer_request_result',
    'peer_sent_ids',
    'peer_transaction_active',
    'peer_visible_ids',
    'progress_execution',
    'reply_active_credential_exists',
    'reply_dispatching_payloads',
    'reply_expired_payloads',
    'reply_nonce_count',
    'reply_notice_request',
    'reply_original_admission',
    'reply_payload',
    'reply_pending_payloads',
    'reply_state_counts',
    'reply_status_payloads',
    'shared_capacity_request',
    'shared_credential',
    'shared_envelope_key',
    'shared_launch_credential',
    'shared_ledger_count',
    'shared_mod_claim',
    'shared_nonce_count',
    'shared_request_created',
    'shared_request_hash',
    'shared_request_page',
    'shared_request_result',
    'shared_service_policy',
    'shared_service_present',
    'retention_shared_before',
    'retention_legacy_ids',
    'retention_request_ids',
    'retention_codex_missing',
})
WRITES = frozenset('create_antigravity_claims antigravity_launch antigravity_insert_claim antigravity_record_result inbox_schema cleanup_inbox inbox_insert_request inbox_insert_payload inbox_claim_update inbox_answer_payload inbox_reply_update'.split())
BOUNDARY_METHODS = frozenset({
    'claude_connection_context',
    '_claude_split_context',
    'claude_startup_commit',
    'peer_begin',
    'peer_commit',
    'peer_rollback',
    'progress_release',
    'progress_rollback',
    'progress_savepoint',
    'reply_tick_context',
    'reply_tick_rollback',
})


def keys(names):
    return {('duplum/src/duplum/delivery_records.py', 'DeliveryRecords.' + name) for name in names}


class FamilyStorageContractTests(unittest.TestCase):
    def test_four_complete_families_and_exactly_fifteen_owners_close(self):
        for family in ('progress', 'codex_delivery', 'antigravity_delivery', 'inbox'):
            self.assertNotIn(family, access.REMAINING_FAMILIES)
        remaining = {item for members in access.REMAINING_FAMILIES.values() for item in members}
        self.assertEqual((len(access.REMAINING_FAMILIES), len(remaining)), (11, 94))
        owners = READERS | WRITERS | BOUNDARIES
        self.assertEqual(len(owners), 15)
        self.assertTrue(READERS <= access.CLOSED_READERS)
        self.assertTrue(WRITERS <= access.CLOSED_WRITERS)
        self.assertEqual(access.CLOSED_BOUNDARIES, BOUNDARIES | {
            ('duplum/src/duplum/antigravity.py', '_metadata'),
            ('duplum/src/duplum/codex_transcript.py', 'index'),
            ('duplum/src/duplum/cli/watch_bridge_preflight.py', 'inspect'),
            ('duplum/src/duplum/cli/watch_peer.py', 'main'),
            ('duplum/src/duplum/move_preflight.py', 'quiet_check'),
            ('duplum/src/duplum/peer_recovery.py', 'recover'),
            ('duplum/src/duplum/alone.py', 'AloneStore.__init__'),
            ('duplum/src/duplum/alone_driver.py', 'Driver.run'),
            ('duplum/src/duplum/alone_driver.py', 'Driver.tick'),
            ('duplum/src/duplum/namespace.py', 'Namespace.reserve'),
            ('duplum/src/duplum/storage.py', '_full_sync'),
            ('duplum/src/duplum/storage.py', 'initialize_proof'),
            ('duplum/src/duplum/storage.py', 'open_checked'),
            ('duplum/src/duplum/storage.py', 'recover'),
            ('duplum/src/duplum/peer_reply_delivery.py', 'ReplyDelivery.authenticate'),
            ('duplum/src/duplum/peer_reply_delivery.py', 'ReplyDelivery.tick'),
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
            ('duplum/src/duplum/claude_delivery.py', 'ClaudeMod.__init__'),
            ('duplum/src/duplum/claude_delivery.py', 'ClaudeMod.any_ready'),
            ('duplum/src/duplum/claude_delivery.py', 'ClaudeMod.call'),
            ('duplum/src/duplum/claude_delivery.py', 'ClaudeMod.capability'),
            ('duplum/src/duplum/claude_delivery.py', 'ClaudeMod.pair'),
            ('duplum/src/duplum/claude_delivery.py', 'ClaudeMod.peer_capability'),
            ('duplum/src/duplum/claude_delivery.py', 'ClaudeMod.poll_call'),
            ('duplum/src/duplum/claude_delivery.py', 'ClaudeMod.revoke'),
            ('duplum/src/duplum/claude_delivery.py', 'ClaudeMod.setup_code'),
            ('duplum/src/duplum/claude_delivery.py', 'ClaudeMod.setup_status'),
            ('duplum/src/duplum/owner_api.py', 'enable_antigravity'),
            ('duplum/src/duplum/owner_api.py', 'release_due'),
            ('duplum/src/duplum/owner_protocol.py', 'BridgeAdmissions._transaction'),
            ('duplum/src/duplum/owner_protocol.py', 'BridgeAdmissions.admit'),
            ('duplum/src/duplum/owner_protocol.py', 'BridgeAdmissions.changes'),
            ('duplum/src/duplum/owner_protocol.py', 'BridgeAdmissions.refuse_missing'),
            ('duplum/src/duplum/owner_protocol.py', 'BridgeAdmissions.save'),
            ('duplum/src/duplum/owner_protocol.py', 'BridgeAdmissions.prune'),
            ('duplum/src/duplum/owner_protocol.py', 'BridgeAdmissions.trim_changes'),
            ('duplum/src/duplum/owner_protocol.py', 'initialize'),
            ('duplum/src/duplum/split_requests.py', 'SplitRequestStore._held'),
            ('duplum/src/duplum/split_requests.py', 'SplitRequestStore.save'),
            ('duplum/src/duplum/split_requests.py', 'SplitRequestStore.prune'),
            ('src/officer_messaging.py', 'MessagingStore._split_requests'),
            ('src/officer_messaging.py', '_Requests.writer'),
        })
        self.assertFalse(owners & remaining)
        self.assertTrue(owners <= set(access.CLOSED_CALLS))
        self.assertTrue(all(None not in access.CLOSED_CALLS[key] for key in owners))

    def test_named_implementations_keep_exact_read_write_and_boundary_roles(self):
        self.assertEqual(access.PRIVILEGED_IMPLEMENTATION_READERS, keys(PRIVILEGED))
        self.assertEqual(access.IMPLEMENTATION_BOUNDARIES, keys(BOUNDARY_METHODS))
        self.assertTrue(keys(WRITES) <= access.IMPLEMENTATION_WRITERS)
        self.assertEqual((len(access.PRIVILEGED_IMPLEMENTATION_READERS), len(access.IMPLEMENTATION_WRITERS),
                          len(access.IMPLEMENTATION_BOUNDARIES)), (105, 113, 11))
        self.assertFalse(access.IMPLEMENTATION_READERS & access.IMPLEMENTATION_WRITERS)
        self.assertFalse(access.IMPLEMENTATION_READERS & access.IMPLEMENTATION_BOUNDARIES)
        self.assertFalse(access.IMPLEMENTATION_WRITERS & access.IMPLEMENTATION_BOUNDARIES)

    def test_privileged_queries_do_not_widen_the_original_metadata_firewall(self):
        original = keys({'admission_metadata', 'other_admission', 'transport_metadata',
                         'require_admission_reads', 'foreign_class', 'delivery_membership'})
        self.assertEqual(access.DELIVERY_IMPLEMENTATION_READERS, original)
        self.assertFalse(original & access.PRIVILEGED_IMPLEMENTATION_READERS)
        self.assertEqual(access.IMPLEMENTATION_READERS, original | access.JOINT_IMPLEMENTATION_READERS
                         | access.PRIVILEGED_IMPLEMENTATION_READERS)
        self.assertTrue(keys({'shared_envelope_key', 'inbox_load', 'inbox_page_rows'})
                        <= access.PRIVILEGED_IMPLEMENTATION_READERS)

    def test_opaque_operations_are_forbidden_in_privileged_delivery_readers_too(self):
        path = 'duplum/src/duplum/delivery_records.py'
        key = (path, 'DeliveryRecords.shared_envelope_key')
        for expression in ('db.blobopen', 'db.iterdump', 'getattr(db, "backup")'):
            with self.subTest(expression=expression):
                source = 'class DeliveryRecords:\n    def shared_envelope_key(self, db):\n        return ' + expression + '\n'
                failures = checker.check_storage_access({path: source}, remaining={},
                    implementation={key}, closed=set(), allowed_calls={})
                self.assertIn('delivery_reader_opaque_access', {kind for kind, _ in failures})

    def test_callee_names_support_only_literal_string_subscripts(self):
        self.assertEqual(checker._call_name(ast.parse("record['evidence'].get", mode='eval').body),
                         "record['evidence'].get")
        for value in ('record[key].get', 'record[0].get', 'record[None].get'):
            with self.subTest(value=value):
                self.assertIsNone(checker._call_name(ast.parse(value, mode='eval').body))

    def test_dynamic_subscript_forwarding_is_not_a_literal_callee_permission(self):
        path = 'duplum/src/duplum/fictional.py'
        key = (path, 'reader')
        allowed = {key: {"record['evidence'].get"}}
        options = dict(remaining={}, implementation=set(), closed={key}, allowed_calls=allowed)
        source = "def reader(record):\n    return record['evidence'].get('key')\n"
        self.assertEqual(checker.check_storage_access({path: source}, **options), [])
        failures = checker.check_storage_access({path: source.replace("['evidence']", '[key]')}, **options)
        self.assertIn('unlisted_closed_call', {kind for kind, _ in failures})

    def test_each_host_family_says_which_direct_access_stays_host_owned(self):
        host = {name for name in access.REMAINING_FAMILIES if name.startswith('host_remaining_')}
        self.assertEqual(set(access.HOST_FAMILY_SCOPE), host)
        self.assertEqual(len(host), 11)
        for family, (kind, description) in access.HOST_FAMILY_SCOPE.items():
            with self.subTest(family=family):
                self.assertIn(kind, ('host', 'mixed'))
                self.assertTrue(description.strip())
        for family in ('host_remaining_officer_actions', 'host_remaining_officer_wake'):
            self.assertEqual(access.HOST_FAMILY_SCOPE[family][0], 'host')

    def test_native_provider_readers_are_closed_external_connection_boundaries(self):
        external = {('duplum/src/duplum/antigravity.py', '_metadata'),
                    ('duplum/src/duplum/codex_transcript.py', 'index')}
        self.assertEqual(access.CLOSED_BOUNDARIES & external, external)
        self.assertFalse(external & (access.CLOSED_READERS | access.CLOSED_WRITERS))
        self.assertFalse(external & (access.IMPLEMENTATION_READERS | access.IMPLEMENTATION_WRITERS
                                     | access.IMPLEMENTATION_BOUNDARIES))


if __name__ == '__main__':
    unittest.main()
