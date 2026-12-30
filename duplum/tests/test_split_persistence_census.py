"""Exact preparing census, not a claim of arbitrary Python flow analysis.

Every named family is expanded to original function owners. Writer discovery
also follows underlying named statement operations; no module-wide permission
exists. Literal SQL, finite local aliases/concatenations, schema prefixes,
executescript statements, request upserts and named lifecycle writes are seen. Literal lifecycle imports
and their simple name/attribute aliases are resolved before call classification.
Module/class constants, direct bound-method aliases, literal getattr and named
local SQL-helper parameters are followed. Runtime-computed statement/attribute
names and arbitrary helper-return aliases
remain outside this bounded source check. Source is frozen within a test run;
parsed facts are cached once, while permissions are checked on every invocation.

Classes name the slice that qualifies a boundary, not the database containing a
writer. Row27 remains H-only and unchanged; 5c qualifies its namespace admission.
Row34 is the existing H-history write after the delivery commit: 5b2 qualifies
the existing H/D lock wait; no history database or commit is moved.
The 5b3 host cleanup owns only H requests/fulfilments; its class qualifies
the ordered D-then-H retention boundary, not the database containing its SQL.
The final four-cut ruling supersedes the plan table's older 5b3/5b4 labels.
"""
import ast
from functools import lru_cache
import hashlib
from pathlib import Path
import re
import unittest

ROOT=Path(__file__).resolve().parents[2]

TARGET_TABLES = frozenset({'antigravity_message_claims',
           'claude_mod_decision_counter',
           'claude_mod_decisions',
           'claude_mod_enrollments',
           'claude_mod_grants',
           'claude_mod_pairs',
           'claude_mod_reservations',
           'claude_mod_setup_codes',
           'foreign_ids',
           'owner_admissions',
           'owner_changes',
           'owner_historical_bindings',
           'owner_record_identity',
           'owner_refusals',
           'peer_execution',
           'peer_execution_events',
           'peer_inbox_payloads',
           'peer_inbox_requests',
           'peer_nonces',
           'peer_principals',
           'peer_reply_admissions',
           'peer_reply_deliveries',
           'peer_reply_hook_credentials',
           'peer_reply_nonces',
           'peer_requests',
           'requests',
           'shared_bridge_credentials',
           'shared_bridge_nonces',
           'shared_bridge_requests',
           'shared_bridge_service'})

FAMILIES = {'1': ('done: 5b2', 'src/officer_messaging.py', ('MessagingStore._save',)),
 '10a': ('done: 5b2', 'src/officer_messaging.py', ('MessagingStore._worker_maintenance_scope',)),
 '10b': ('done: 5b2', 'src/server.py', ('shared_directory_snapshot',)),
 '11': ('done: 5b2', 'duplum/src/duplum/peer_progress.py', ('_store_observation', 'ensure', 'observe')),
 '12': ('done: 5b2',
        'duplum/src/duplum/owner_protocol.py',
        ('BridgeAdmissions.save', 'BridgeAdmissions.prune', 'save_in', 'prune_in')),
 '13': ('done: 5b4', 'duplum/src/duplum/owner_api.py', ('enable_antigravity',)),
 '14': ('done: 5b4',
        'duplum/src/duplum/antigravity_delivery.py',
        ('Messages.poll', 'Messages.report', 'Messages.capture', 'Messages.tick')),
 '15': ('done: 5b4',
        'duplum/src/duplum/peer_reply_delivery.py',
        ('ReplyDelivery.put', 'ReplyDelivery.event_in_transaction', 'ReplyDelivery.tick')),
 '16': ('done: 5b2', 'duplum/src/duplum/peer_inbox.py', ('cleanup',)),
 '17': ('done: 5b2', 'src/officer_wake.py', ('_writer',)),
 '18': ('done: 5b2', 'duplum/src/duplum/peer_bridge.py', ('PeerBridge.send',)),
 '19': ('done: 5b2', 'duplum/src/duplum/peer_bridge.py', ('SharedBridge.send',)),
 '2': ('done: 5b2', 'src/officer_messaging.py', ('MessagingStore._write_request',)),
 '20': ('done: 5b2', 'duplum/src/duplum/peer_bridge.py', ('PeerBridge.authorize',)),
 '21': ('done: 5b2', 'duplum/src/duplum/peer_bridge.py', ('SharedBridge.authorize',)),
 '22': ('done: 5b2', 'duplum/src/duplum/peer_lifecycle.py', ('retire', '_update_payload', 'reconcile')),
 '23': ('done: 5b2',
        'duplum/src/duplum/owner_api.py',
        ('retire',
         'record_opened',
         'dismiss_waiting',
         'release_due',
         '_automatic_retire',
         '_automatic_retire_in_transaction')),
 '24': ('done: 5b4', 'duplum/src/duplum/antigravity_delivery.py', ('Messages.poll', 'Messages.report')),
 '25': ('5c',
        'src/officer_messaging.py',
        ('MessagingStore.submit_control', 'MessagingStore._reconcile_fulfillments')),
 '26': ('5c', 'src/server.py', ('officer_record_unsent', 'officer_retry_admission')),
 '27a': ('5c',
         'src/attachments_owner_transport.py',
         ('OwnerAttachmentLedger._write',
          'OwnerAttachmentLedger._admit_reserved',
          'OwnerAttachmentLedger.prune_payload')),
 '27b': ('5c', 'src/attachments_owner_guards.py', ('OwnerAttachmentGuard.write_payload',)),
 '28': ('unchanged D', 'duplum/src/duplum/peer_inbox.py', ('PeerInbox.rpc',)),
 '29': ('unchanged D',
        'duplum/src/duplum/peer_bridge.py',
        ('PeerBridge.authenticate', 'SharedBridge.authenticate')),
 '3': ('done: 5b3',
       'src/officer_messaging.py',
       ('MessagingStore._prune', 'MessagingStore._prune_rows', 'MessagingStore._hold_pruned_codex')),
 '30a': ('unchanged D', 'duplum/src/duplum/alone.py', ('AloneStore._write_request',)),
 '30b': ('unchanged D', 'duplum/src/duplum/alone_driver.py', ('Driver.tick',)),
 '31a': ('8', 'src/officer_messaging.py', ('MessagingStore.__init__',)),
 '31b': ('8', 'duplum/src/duplum/claude_delivery.py', ('ClaudeMod.__init__',)),
 '31c': ('8', 'duplum/src/duplum/peer_bridge.py', ('PeerBridge.__init__', 'SharedBridge.__init__')),
 '31d': ('8', 'duplum/src/duplum/peer_reply_delivery.py', ('ReplyDelivery.__init__',)),
 '31e': ('8', 'duplum/src/duplum/antigravity_delivery.py', ('Messages.__init__',)),
 '32': ('done: 5b2', 'duplum/src/duplum/delivery_records.py', ('DeliveryRecords.execution_update_payload',)),
 '33': ('unchanged D', 'duplum/src/duplum/owner_protocol.py', ('BridgeAdmissions._policy_refusal',)),
 '34': ('done: 5b2', 'src/officer_messaging.py', ('MessagingStore._history_outcome',)),
 '35': ('done: 5b2', 'duplum/src/duplum/claude_delivery.py', ('ClaudeMod.event',)),
 '4': ('done: 5b2', 'src/officer_messaging.py', ('MessagingStore._rows', 'MessagingStore._ordinary_row')),
 '5': ('done: 5b2',
       'src/officer_messaging.py',
       ('_Requests.put', '_Requests.save', '_Requests.rows', '_Requests.write_in')),
 '5w': ('done: 5b4', 'src/officer_messaging.py', ('_Requests.writer',)),
 '6': ('done: 5b2', 'duplum/src/duplum/peer_bridge.py', ('SharedBridge.authorize_mod_claim_in_transaction',)),
 '7': ('done: 5b2', 'duplum/src/duplum/claude_delivery.py', ('ClaudeMod.put',)),
 '8': ('done: 5b2',
       'duplum/src/duplum/claude_delivery.py',
       ('ClaudeMod.pair',
        'ClaudeMod.setup_code',
        'ClaudeMod.setup_status',
        'ClaudeMod.revoke',
        'ClaudeMod.capability',
        'ClaudeMod.peer_capability',
        'ClaudeMod.any_ready',
        'ClaudeMod.poll_call',
        'ClaudeMod.call')),
 '9': ('done: 5b2', 'duplum/src/duplum/claude_delivery.py', ('ClaudeMod.maintain', 'ClaudeMod.uncertain')),
 '6b': ('6b dormant offline', 'duplum/src/duplum/move_import.py', ('apply_import',)),
 '3o': ('done: 5b3', 'duplum/src/duplum/delivery_records.py', ('DeliveryRecords.retention_delete_request', 'DeliveryRecords.retention_shared_before', 'DeliveryRecords.retention_request_ids', 'DeliveryRecords.retention_clear_shared_preview', 'DeliveryRecords.retention_codex_missing', 'DeliveryRecords.retention_hold_codex')),
 '3p': ('done: 5b3', 'duplum/src/duplum/split_requests.py', ('SplitRequestStore._retention_after_delete', 'SplitRequestStore._retention_holds', 'SplitRequestStore._retention_one', 'SplitRequestStore.prune_in', 'SplitRequestStore._retention_expired', 'SplitRequestStore.prune', 'SplitRequestStore._retention_shared_one')),
 '3q': ('done: 5b3', 'duplum/src/duplum/owner_records.py', ('OwnerOperations.delete_historical_binding',)),
 '3s': ('done: 5b3', 'src/officer_messaging.py', ('MessagingStore._prune_split', 'MessagingStore._prune_split_host', 'MessagingStore._prune_split_host.cleanup'))}

# Exact writer entries refused in split until 5c; shared H statements remain.
REFUSAL_FAMILIES = {
 '25': ('refuses_until_5c', 'src/officer_messaging.py',
        ('MessagingStore.submit_control', 'MessagingStore._reconcile_fulfillments')),
 '26': ('refuses_until_5c', 'src/server.py',
        ('officer_record_unsent', 'officer_retry_admission')),
}

WRITERS = {
 ('duplum/src/duplum/move_import.py', 'apply_import_d'): '6b dormant offline',
 ('duplum/src/duplum/move_import.py', 'apply_import_h'): '6b dormant offline',
 ('duplum/src/duplum/move_records.py', 'MoveSingleBridgeOperations.insert_request_row'): '6b dormant offline',
 ('duplum/src/duplum/move_records.py', 'MoveSingleBridgeOperations.insert_admission_row'): '6b dormant offline',
 ('duplum/src/duplum/move_records.py', 'MoveSingleBridgeOperations.insert_identity_row'): '6b dormant offline',
 ('duplum/src/duplum/move_records.py', 'MoveSingleBridgeOperations.write_historical'): '6b dormant offline',
 ('duplum/src/duplum/move_records.py', 'MoveSingleBridgeOperations.reserve_host_id'): '6b dormant offline',
 ('duplum/src/duplum/move_records.py', 'MoveSingleBridgeOperations.clear_frontier'): '6b dormant offline',
 ('duplum/src/duplum/move_records.py', 'MoveSingleBridgeOperations.write_frontier'): '6b dormant offline',
 ('duplum/src/duplum/move_import.py', 'apply_import'): '6b dormant offline',
 ('duplum/src/duplum/move_records.py', 'MoveBridgeOperations.clear_frontier'): '6b dormant offline',
 ('duplum/src/duplum/move_records.py', 'MoveBridgeOperations.write_imported_admission'): '6b dormant offline',
 ('duplum/src/duplum/move_records.py', 'MoveBridgeOperations.write_imported_identity'): '6b dormant offline',
 ('duplum/src/duplum/move_records.py', 'MoveBridgeOperations.copy_request'): '6b dormant offline',
 ('duplum/src/duplum/move_records.py', 'MoveBridgeOperations.reserve_host_id'): '6b dormant offline',
 ('duplum/src/duplum/move_records.py', 'MoveBridgeOperations.write_frontier'): '6b dormant offline',
 ('duplum/src/duplum/move_records.py', 'MoveBridgeOperations.write_historical'): '6b dormant offline',
 ('duplum/src/duplum/move_records.py', 'MoveHostOperations.delete_moved'): '6b dormant offline',
 ('duplum/src/duplum/move_records.py', 'MoveHostOperations.write_copy'): '6b dormant offline',
 ('duplum/src/duplum/move_records.py', 'MoveHostOperations.write_cursor'): '6b dormant offline',
 ('duplum/src/duplum/alone.py', 'AloneStore._write_request'): 'unchanged D',
 ('duplum/src/duplum/antigravity_delivery.py', 'Messages.poll'): 'done: 5b4',
 ('duplum/src/duplum/antigravity_delivery.py', 'Messages.report'): 'done: 5b4',
 ('duplum/src/duplum/claude_delivery.py', 'ClaudeMod.__init__'): '8',
 ('duplum/src/duplum/claude_delivery.py', 'ClaudeMod._end_connections'): 'done: 5b2',
 ('duplum/src/duplum/claude_delivery.py', 'ClaudeMod._receipt_only'): 'done: 5b2',
 ('duplum/src/duplum/claude_delivery.py', 'ClaudeMod._revoke'): 'done: 5b2',
 ('duplum/src/duplum/claude_delivery.py', 'ClaudeMod._store_decision'): 'done: 5b2',
 ('duplum/src/duplum/claude_delivery.py', 'ClaudeMod.call'): 'done: 5b2',
 ('duplum/src/duplum/claude_delivery.py', 'ClaudeMod.enroll'): 'done: 5b2',
 ('duplum/src/duplum/claude_delivery.py', 'ClaudeMod.event'): 'done: 5b2',
 ('duplum/src/duplum/claude_delivery.py', 'ClaudeMod.maintain'): 'done: 5b2',
 ('duplum/src/duplum/claude_delivery.py', 'ClaudeMod.note_pending_receipts'): 'done: 5b2',
 ('duplum/src/duplum/claude_delivery.py', 'ClaudeMod.pair'): 'done: 5b2',
 ('duplum/src/duplum/claude_delivery.py', 'ClaudeMod.poll'): 'done: 5b2',
 ('duplum/src/duplum/claude_delivery.py', 'ClaudeMod.put'): 'done: 5b2',
 ('duplum/src/duplum/claude_delivery.py', 'ClaudeMod.register'): 'done: 5b2',
 ('duplum/src/duplum/claude_delivery.py', 'ClaudeMod.reserve'): 'done: 5b2',
 ('duplum/src/duplum/claude_delivery.py', 'ClaudeMod.setup'): 'done: 5b2',
 ('duplum/src/duplum/claude_delivery.py', 'ClaudeMod.setup_code'): 'done: 5b2',
 ('duplum/src/duplum/cli/watch_peer.py', 'main'): 'unchanged D',
 ('duplum/src/duplum/delivery_records.py', 'DeliveryRecords.antigravity_insert_claim'): 'done: 5b4',
 ('duplum/src/duplum/delivery_records.py', 'DeliveryRecords.antigravity_launch'): 'done: 5b4',
 ('duplum/src/duplum/delivery_records.py', 'DeliveryRecords.antigravity_record_result'): 'done: 5b4',
 ('duplum/src/duplum/delivery_records.py', 'DeliveryRecords.claude_clear_connection'): 'done: 5b2',
 ('duplum/src/duplum/delivery_records.py', 'DeliveryRecords.claude_deactivate_agent'): 'done: 5b2',
 ('duplum/src/duplum/delivery_records.py', 'DeliveryRecords.claude_deactivate_enrollment'): 'done: 5b2',
 ('duplum/src/duplum/delivery_records.py', 'DeliveryRecords.claude_delete_agent_pairs'): 'done: 5b2',
 ('duplum/src/duplum/delivery_records.py', 'DeliveryRecords.claude_delete_expired_pairs'): 'done: 5b2',
 ('duplum/src/duplum/delivery_records.py', 'DeliveryRecords.claude_delete_expired_reservations'): 'done: 5b2',
 ('duplum/src/duplum/delivery_records.py', 'DeliveryRecords.claude_delete_expired_setup_codes'): 'done: 5b2',
 ('duplum/src/duplum/delivery_records.py', 'DeliveryRecords.claude_delete_pair'): 'done: 5b2',
 ('duplum/src/duplum/delivery_records.py', 'DeliveryRecords.claude_delete_setup_codes'): 'done: 5b2',
 ('duplum/src/duplum/delivery_records.py', 'DeliveryRecords.claude_expire_generation'): 'done: 5b2',
 ('duplum/src/duplum/delivery_records.py', 'DeliveryRecords.claude_heartbeat'): 'done: 5b2',
 ('duplum/src/duplum/delivery_records.py', 'DeliveryRecords.claude_insert_counter'): '8',
 ('duplum/src/duplum/delivery_records.py', 'DeliveryRecords.claude_insert_derived_enrollment'): 'done: 5b2',
 ('duplum/src/duplum/delivery_records.py', 'DeliveryRecords.claude_insert_grant'): 'done: 5b2',
 ('duplum/src/duplum/delivery_records.py', 'DeliveryRecords.claude_insert_manual_enrollment'): 'done: 5b2',
 ('duplum/src/duplum/delivery_records.py', 'DeliveryRecords.claude_insert_pair'): 'done: 5b2',
 ('duplum/src/duplum/delivery_records.py', 'DeliveryRecords.claude_insert_reservation'): 'done: 5b2',
 ('duplum/src/duplum/delivery_records.py', 'DeliveryRecords.claude_insert_setup_code'): 'done: 5b2',
 ('duplum/src/duplum/delivery_records.py', 'DeliveryRecords.claude_pending_evidence'): 'done: 5b2',
 ('duplum/src/duplum/delivery_records.py', 'DeliveryRecords.claude_reconnect'): 'done: 5b2',
 ('duplum/src/duplum/delivery_records.py', 'DeliveryRecords.claude_reset_connections'): '8',
 ('duplum/src/duplum/delivery_records.py', 'DeliveryRecords.claude_revoke_derived_enrollments'): 'done: 5b2',
 ('duplum/src/duplum/delivery_records.py', 'DeliveryRecords.claude_revoke_grants'): 'done: 5b2',
 ('duplum/src/duplum/delivery_records.py', 'DeliveryRecords.claude_set_decision_seq'): 'done: 5b2',
 ('duplum/src/duplum/delivery_records.py', 'DeliveryRecords.claude_set_issued'): 'done: 5b2',
 ('duplum/src/duplum/delivery_records.py', 'DeliveryRecords.claude_set_project'): 'done: 5b2',
 ('duplum/src/duplum/delivery_records.py', 'DeliveryRecords.claude_set_receipt_only'): 'done: 5b2',
 ('duplum/src/duplum/delivery_records.py', 'DeliveryRecords.claude_store_decision'): 'done: 5b2',
 ('duplum/src/duplum/delivery_records.py', 'DeliveryRecords.claude_trim_reservations'): 'done: 5b2',
 ('duplum/src/duplum/delivery_records.py', 'DeliveryRecords.claude_update_registration'): 'done: 5b2',
 ('duplum/src/duplum/delivery_records.py', 'DeliveryRecords.cleanup_inbox'): 'done: 5b2',
 ('duplum/src/duplum/delivery_records.py', 'DeliveryRecords.execution_insert_event'): 'done: 5b2',
 ('duplum/src/duplum/delivery_records.py', 'DeliveryRecords.execution_prune_events'): 'done: 5b2',
 ('duplum/src/duplum/delivery_records.py', 'DeliveryRecords.execution_replace'): 'done: 5b2',
 ('duplum/src/duplum/delivery_records.py', 'DeliveryRecords.execution_retire'): 'done: 5b2',
 ('duplum/src/duplum/delivery_records.py', 'DeliveryRecords.execution_trim_events'): 'done: 5b2',
 ('duplum/src/duplum/delivery_records.py', 'DeliveryRecords.execution_update_payload'): 'done: 5b2',
 ('duplum/src/duplum/delivery_records.py', 'DeliveryRecords.execution_withhold'): 'done: 5b2',
 ('duplum/src/duplum/delivery_records.py', 'DeliveryRecords.inbox_answer_payload'): 'unchanged D',
 ('duplum/src/duplum/delivery_records.py', 'DeliveryRecords.inbox_claim_update'): 'unchanged D',
 ('duplum/src/duplum/delivery_records.py', 'DeliveryRecords.inbox_insert_payload'): 'unchanged D',
 ('duplum/src/duplum/delivery_records.py', 'DeliveryRecords.inbox_insert_request'): 'unchanged D',
 ('duplum/src/duplum/delivery_records.py', 'DeliveryRecords.inbox_reply_update'): 'unchanged D',
 ('duplum/src/duplum/delivery_records.py', 'DeliveryRecords.insert_delivery_request'): 'unchanged D',
 ('duplum/src/duplum/delivery_records.py', 'DeliveryRecords.peer_expire_nonces'): 'unchanged D',
 ('duplum/src/duplum/delivery_records.py', 'DeliveryRecords.peer_insert_admission'): 'unchanged D',
 ('duplum/src/duplum/delivery_records.py', 'DeliveryRecords.peer_insert_nonce'): 'unchanged D',
 ('duplum/src/duplum/delivery_records.py', 'DeliveryRecords.peer_insert_principal'): 'unchanged D',
 ('duplum/src/duplum/delivery_records.py', 'DeliveryRecords.peer_revoke_endpoint'): 'unchanged D',
 ('duplum/src/duplum/delivery_records.py', 'DeliveryRecords.peer_set_launched'): 'unchanged D',
 ('duplum/src/duplum/delivery_records.py', 'DeliveryRecords.peer_set_receiving'): 'unchanged D',
 ('duplum/src/duplum/delivery_records.py', 'DeliveryRecords.replace_changed_request'): 'done: 5b2',
 ('duplum/src/duplum/delivery_records.py', 'DeliveryRecords.replace_progress_evidence'): 'done: 5b2',
 ('duplum/src/duplum/delivery_records.py', 'DeliveryRecords.replace_request'): 'done: 5b2',
 ('duplum/src/duplum/delivery_records.py', 'DeliveryRecords.reply_expire_nonces'): 'done: 5b4',
 ('duplum/src/duplum/delivery_records.py', 'DeliveryRecords.reply_insert_nonce'): 'done: 5b4',
 ('duplum/src/duplum/delivery_records.py', 'DeliveryRecords.reply_mark_pruned'): 'done: 5b4',
 ('duplum/src/duplum/delivery_records.py', 'DeliveryRecords.reply_revoke_active_credentials'): 'done: 5b4',
 ('duplum/src/duplum/delivery_records.py', 'DeliveryRecords.reply_revoke_credential'): 'done: 5b4',
 ('duplum/src/duplum/delivery_records.py', 'DeliveryRecords.reply_update'): 'done: 5b4',
 ('duplum/src/duplum/delivery_records.py', 'DeliveryRecords.shared_expire_nonces'): 'unchanged D',
 ('duplum/src/duplum/delivery_records.py', 'DeliveryRecords.shared_insert_admission'): 'unchanged D',
 ('duplum/src/duplum/delivery_records.py', 'DeliveryRecords.shared_insert_credential'): 'unchanged D',
 ('duplum/src/duplum/delivery_records.py', 'DeliveryRecords.shared_insert_nonce'): 'unchanged D',
 ('duplum/src/duplum/delivery_records.py', 'DeliveryRecords.shared_insert_service'): 'unchanged D',
 ('duplum/src/duplum/delivery_records.py', 'DeliveryRecords.shared_set_launched'): 'unchanged D',
 ('duplum/src/duplum/delivery_records.py', 'DeliveryRecords.shared_update_policy'): 'done: 5b4',
 ('duplum/src/duplum/delivery_records.py', 'DeliveryRecords.update_delivery_request'): 'unchanged D',
 ('duplum/src/duplum/namespace.py', 'Namespace._reserve'): 'unchanged D',
 ('duplum/src/duplum/namespace_records.py', 'NamespaceOperations.insert_foreign'): 'unchanged D',
 ('duplum/src/duplum/offline_records.py', 'OfflineOperations.revoke_credential'): 'unchanged D',
 ('duplum/src/duplum/offline_records.py', 'OfflineOperations.settle_execution'): 'unchanged D',
 ('duplum/src/duplum/owner_admin_records.py', 'OwnerAdminOperations.update_release_evidence'): 'unchanged D',
 ('duplum/src/duplum/owner_api.py', '_automatic_retire_in_transaction'): 'done: 5b2',
 ('duplum/src/duplum/owner_api.py', 'dismiss_waiting'): 'done: 5b2',
 ('duplum/src/duplum/owner_api.py', 'enable_antigravity'): 'done: 5b4',
 ('duplum/src/duplum/owner_api.py', 'record_opened'): 'done: 5b2',
 ('duplum/src/duplum/owner_api.py', 'release_due'): 'done: 5b2',
 ('duplum/src/duplum/owner_api.py', 'retire'): 'done: 5b2',
 ('duplum/src/duplum/owner_protocol.py', 'BridgeAdmissions._policy_refusal'): 'unchanged D',
 ('duplum/src/duplum/owner_protocol.py', 'BridgeAdmissions._refuse'): 'unchanged D',
 ('duplum/src/duplum/owner_protocol.py', 'BridgeAdmissions.admit'): 'unchanged D',
 ('duplum/src/duplum/owner_protocol.py', 'BridgeAdmissions.trim_changes'): 'unchanged D',
 ('duplum/src/duplum/owner_protocol.py', '_prune_record_in'): 'unchanged D',
 ('duplum/src/duplum/owner_protocol.py', 'save_in'): 'done: 5b2',
 ('duplum/src/duplum/owner_records.py', 'OwnerOperations.delete_identity'): 'unchanged D',
 ('duplum/src/duplum/owner_records.py', 'OwnerOperations.delete_request'): 'unchanged D',
 ('duplum/src/duplum/owner_records.py', 'OwnerOperations.insert_accepted_admission'): 'unchanged D',
 ('duplum/src/duplum/owner_records.py', 'OwnerOperations.insert_delete_change'): 'unchanged D',
 ('duplum/src/duplum/owner_records.py', 'OwnerOperations.insert_first_change'): 'unchanged D',
 ('duplum/src/duplum/owner_records.py', 'OwnerOperations.insert_identity'): 'unchanged D',
 ('duplum/src/duplum/owner_records.py', 'OwnerOperations.insert_refusal'): 'unchanged D',
 ('duplum/src/duplum/owner_records.py', 'OwnerOperations.insert_refused_admission'): 'unchanged D',
 ('duplum/src/duplum/owner_records.py', 'OwnerOperations.insert_request'): 'unchanged D',
 ('duplum/src/duplum/owner_records.py', 'OwnerOperations.insert_update_change'): 'unchanged D',
 ('duplum/src/duplum/owner_records.py', 'OwnerOperations.trim_changes'): 'unchanged D',
 ('duplum/src/duplum/owner_records.py', 'OwnerOperations.update_request'): 'unchanged D',
 ('duplum/src/duplum/owner_records.py', 'OwnerOperations.update_revision'): 'unchanged D',
 ('duplum/src/duplum/peer_bridge.py', 'PeerBridge.authenticate'): 'unchanged D',
 ('duplum/src/duplum/peer_bridge.py', 'PeerBridge.authorize'): 'done: 5b2',
 ('duplum/src/duplum/peer_bridge.py', 'PeerBridge.send'): 'done: 5b2',
 ('duplum/src/duplum/peer_bridge.py', 'SharedBridge.authenticate'): 'unchanged D',
 ('duplum/src/duplum/peer_bridge.py', 'SharedBridge.authorize'): 'done: 5b2',
 ('duplum/src/duplum/peer_bridge.py', 'SharedBridge.authorize_mod_claim_in_transaction'): 'done: 5b2',
 ('duplum/src/duplum/peer_bridge.py', 'SharedBridge.send'): 'done: 5b2',
 ('duplum/src/duplum/peer_bridge.py', 'enroll'): 'unchanged D',
 ('duplum/src/duplum/peer_bridge.py', 'initialize_service'): 'unchanged D',
 ('duplum/src/duplum/peer_bridge.py', 'issue_service_credential'): 'unchanged D',
 ('duplum/src/duplum/peer_bridge.py', 'shared_schema'): '8',
 ('duplum/src/duplum/peer_bridge.py', 'update_endpoint'): 'unchanged D',
 ('duplum/src/duplum/peer_bridge.py', 'update_service_policy'): 'unchanged D',
 ('duplum/src/duplum/peer_inbox.py', 'PeerInbox.receive'): 'unchanged D',
 ('duplum/src/duplum/peer_inbox.py', 'PeerInbox.send'): 'unchanged D',
 ('duplum/src/duplum/peer_inbox.py', 'cleanup'): 'done: 5b2',
 ('duplum/src/duplum/peer_lifecycle.py', '_update_payload'): 'done: 5b2',
 ('duplum/src/duplum/peer_lifecycle.py', 'reconcile'): 'done: 5b2',
 ('duplum/src/duplum/peer_lifecycle.py', 'record_event'): 'done: 5b2',
 ('duplum/src/duplum/peer_lifecycle.py', 'retire'): 'done: 5b2',
 ('duplum/src/duplum/peer_progress.py', '_write'): 'done: 5b2',
 ('duplum/src/duplum/peer_recovery.py', 'recover'): 'unchanged D',
 ('duplum/src/duplum/peer_recovery.py', 'settle'): 'unchanged D',
 ('duplum/src/duplum/peer_reply_delivery.py', 'ReplyDelivery._revoke'): 'unchanged D',
 ('duplum/src/duplum/peer_reply_delivery.py', 'ReplyDelivery.authenticate'): 'unchanged D',
 ('duplum/src/duplum/peer_reply_delivery.py', 'ReplyDelivery.put'): 'done: 5b4',
 ('duplum/src/duplum/peer_reply_delivery.py', 'ReplyDelivery.tick'): 'done: 5b4',
 ('duplum/src/duplum/peer_reply_delivery.py', 'revoke_offline.revoke'): 'unchanged D',
 ('duplum/src/duplum/split_requests.py', 'SplitRequestStore.write_in'): 'done: 5b2',
 ('src/attachments_owner_guards.py', 'OwnerAttachmentGuard.write_payload'): '5c',
 ('src/attachments_owner_transport.py', 'OwnerAttachmentLedger._admit_reserved'): '5c',
 ('src/attachments_owner_transport.py', 'OwnerAttachmentLedger._write'): '5c',
 ('src/attachments_owner_transport.py', 'OwnerAttachmentLedger.prune_payload'): '5c',
 ('src/officer_messaging.py', 'MessagingStore._hold_pruned_codex'): 'done: 5b3',
 ('src/officer_messaging.py', 'MessagingStore._prune_rows'): 'done: 5b3',
 ('src/officer_messaging.py', 'MessagingStore._save'): 'done: 5b4',
 ('src/officer_messaging.py', 'MessagingStore._write_request'): 'done: 5b2',
 ('src/officer_messaging.py', '_Requests.put'): 'done: 5b2',
 ('src/officer_messaging.py', '_Requests.write_in'): 'done: 5b2',
 ('duplum/src/duplum/split_requests.py', 'SplitRequestStore.save'): 'done: 5b2',
 ('duplum/src/duplum/delivery_records.py', 'DeliveryRecords.retention_delete_request'): 'done: 5b3',
 ('duplum/src/duplum/delivery_records.py', 'DeliveryRecords.retention_clear_shared_preview'): 'done: 5b3',
 ('duplum/src/duplum/delivery_records.py', 'DeliveryRecords.retention_hold_codex'): 'done: 5b3',
 ('duplum/src/duplum/split_requests.py', 'SplitRequestStore._retention_after_delete'): 'done: 5b3',
 ('duplum/src/duplum/split_requests.py', 'SplitRequestStore._retention_holds'): 'done: 5b3',
 ('duplum/src/duplum/split_requests.py', 'SplitRequestStore.prune_in'): 'done: 5b3',
 ('duplum/src/duplum/owner_records.py', 'OwnerOperations.delete_historical_binding'): 'done: 5b3',
 ('src/officer_messaging.py', 'MessagingStore._prune_split_host.cleanup'): 'done: 5b3'}

PAIRS = {'P1': (('src/officer_messaging.py', 'MessagingStore._prune_rows', 'sql', 'DELETE FROM request_fulfillments'),
        ('src/officer_messaging.py', 'MessagingStore._prune_rows', 'sql', 'DELETE FROM requests'),
        ('src/officer_messaging.py', 'MessagingStore._prune_rows', 'sql', 'UPDATE shared_bridge_requests')),
 'P2': (('src/attachments_owner_transport.py',
         'OwnerAttachmentLedger._transaction',
         'sql',
         'BEGIN IMMEDIATE'),
        ('src/attachments_owner_transport.py',
         'OwnerAttachmentLedger.ordinary_writer',
         'call',
         'self._transaction'),
        ('src/officer_messaging.py', 'MessagingStore._write_request', 'call', 'proof.record'),
        ('src/officer_messaging.py', 'MessagingStore._save', 'call', 'self._split_requests.save'),
        ('duplum/src/duplum/split_requests.py',
         'SplitRequestStore.save',
         'call',
         'operations.commit_transaction'),
        ('duplum/src/duplum/split_requests.py',
         'SplitRequestStore.write_in',
         'call',
         'owner_protocol.save_in')),
 'P3': (('src/officer_messaging.py', 'MessagingStore.submit', 'call', 'self.reservation.owner_slots'),
        ('src/officer_messaging.py', 'MessagingStore.submit', 'call', 'self._save'),
        ('src/officer_messaging.py', '_Reservation.owner_slots', 'call', 'store.db.commit')),
 'P4': (('duplum/src/duplum/antigravity_delivery.py',
         'Messages.poll',
         'call',
         'DeliveryRecords._borrowed().antigravity_insert_claim'),
        ('duplum/src/duplum/antigravity_delivery.py',
         'Messages.report',
         'call',
         'DeliveryRecords._borrowed().antigravity_record_result')),
 'P5': (('src/officer_messaging.py', 'MessagingStore._reconcile_fulfillments', 'call', 'self._rows'),
        ('src/officer_messaging.py',
         'MessagingStore._reconcile_fulfillments',
         'sql',
         'INSERT OR IGNORE INTO request_fulfillments')),
 'P6': (('src/officer_messaging.py', 'MessagingStore._existing_control', 'sql', 'SELECT 1 FROM requests'),
        ('src/managed_claude_http.py', 'handle_http', 'sql', 'SELECT 1 FROM requests'),
        ('src/server.py', 'officer_record_unsent', 'sql', 'UPDATE main.asks')),
 'P7': (('duplum/src/duplum/owner_api.py', 'enable_antigravity', 'call', 'writer'),
        ('duplum/src/duplum/owner_api.py',
         'enable_antigravity',
         'call',
         'DeliveryRecords._borrowed().shared_update_policy'))}

FAMILY_SIGNATURE = '5a7e718a24733c1a8dcbe5ba52fa8e5d3963bb5539a3d898a375f62d2161d5bd'
WRITER_SIGNATURE = 'ad6ae68b5d36c49c7fa8b27346e8d02a0b0696ce707b7ef6447927c8498e87c2'
PAIR_SIGNATURE = 'c75374e955351b204cc0127c6277fec48999e65c6a5dc3a0ee7a314c4874541e'

_SQL_NAME = r'(?:"(?:[^"]|"")*"|`(?:[^`]|``)*`|\[(?:[^\]]|\]\])*\]|[A-Za-z_][A-Za-z_0-9]*)'
DML = re.compile(r'\b(?:INSERT\s+(?:OR\s+\w+\s+)?INTO|REPLACE\s+INTO|'
    r'UPDATE\s+(?:OR\s+\w+\s+)?|DELETE\s+FROM)\s*(?:' + _SQL_NAME +
    r'\s*\.\s*)?(?P<table>' + _SQL_NAME + ')', re.I)
SQLCALLS=frozenset({'execute','executemany','executescript','_execute'})
LIFECYCLE_WRITERS=frozenset({'retire','reconcile','_update_payload','record_event','migrate'})

def name(n):
 if isinstance(n,ast.Name):return n.id
 if isinstance(n,ast.Attribute):return name(n.value)+'.'+n.attr
 if isinstance(n,ast.Call):return name(n.func)+'()'
 return '?'

def strings(n,aliases):
 if isinstance(n,ast.Constant) and isinstance(n.value,str):return (n.value,)
 if isinstance(n,(ast.Name,ast.Attribute)):return aliases.get(name(n),())
 if isinstance(n,(ast.Tuple,ast.List,ast.Set)):return tuple(v for item in n.elts for v in strings(item,aliases))
 if isinstance(n,ast.BinOp) and isinstance(n.op,ast.Add):
  left,right=strings(n.left,aliases),strings(n.right,aliases)
  if len(left)*len(right)>256:
   raise AssertionError('Census literal product exceeds its fixed bound.')
  if sum(len(a)+len(b) for a in left for b in right)>4000000:
   raise AssertionError('Census literal bytes exceed their fixed bound.')
  return tuple(a+b for a in left for b in right)
 if isinstance(n,ast.JoinedStr):return (''.join(x.value if isinstance(x,ast.Constant) and isinstance(x.value,str) else '?' for x in n.values),)
 if isinstance(n,ast.BinOp) and isinstance(n.op,ast.Mod):return strings(n.left,aliases)
 if isinstance(n,ast.Call) and isinstance(n.func,ast.Attribute) and n.func.attr=='format':return strings(n.func.value,aliases)
 return ()

def _identifier(value):
 if value[:1] in ('"','`') and value[-1:]==value[:1]:
  quote=value[0];return value[1:-1].replace(quote+quote,quote).lower()
 if value.startswith('[') and value.endswith(']'):return value[1:-1].replace(']]',']').lower()
 return value.lower()


def _resolved_call(value,symbols):
 seen=set()
 for _ in range(32):
  if value in seen or len(value)>8192:
   raise AssertionError('Census alias expansion exceeds its fixed bound.')
  seen.add(value)
  prefixes=[key for key in symbols if value==key or value.startswith(key+'.')]
  if not prefixes:return value
  prefix=max(prefixes,key=len);replaced=symbols[prefix]+value[len(prefix):]
  if replaced==value or symbols[prefix].startswith(prefix+'.'):return replaced
  value=replaced
 raise AssertionError('Census alias expansion exceeds its fixed bound.')


def _lexical_facts(source, tree=None):
 scopes={};calls={};sql={}
 def walk(n,prefix=(),owner='<module>',aliases=None,symbols=None):
  aliases={} if aliases is None else aliases
  symbols={} if symbols is None else symbols
  if isinstance(n,(ast.FunctionDef,ast.AsyncFunctionDef,ast.ClassDef)):
   prefix=prefix+(n.name,);owner='.'.join(prefix);scopes[owner]=n
   aliases=dict(aliases);symbols=dict(symbols)
   if isinstance(n,(ast.FunctionDef,ast.AsyncFunctionDef)):
    parameters=(*n.args.posonlyargs,*n.args.args,*n.args.kwonlyargs)
    for parameter in parameters:symbols.pop(parameter.arg,None)
    for parameter in (n.args.vararg,n.args.kwarg):
     if parameter is not None:symbols.pop(parameter.arg,None)
  if isinstance(n,ast.ImportFrom):
   for imported in n.names:
    local=imported.asname or imported.name
    if n.module=='duplum' and imported.name=='peer_lifecycle':symbols[local]='peer_lifecycle'
    elif n.module=='duplum.peer_lifecycle':symbols[local]='peer_lifecycle.'+imported.name
  elif isinstance(n,ast.Import):
   for imported in n.names:
    if imported.name=='duplum.peer_lifecycle':symbols[imported.asname or imported.name]='peer_lifecycle'
  if isinstance(n,(ast.Assign,ast.AnnAssign)) and n.value is not None:
   for target in (n.targets if isinstance(n,ast.Assign) else [n.target]):
    if isinstance(target,ast.Name):
     aliases[target.id]=strings(n.value,aliases)
     resolved=_resolved_call(name(n.value),symbols)
     if isinstance(n.value,(ast.Name,ast.Attribute)) and (resolved=='peer_lifecycle' or resolved.startswith('peer_lifecycle.')):
      symbols[target.id]=resolved
     else:symbols.pop(target.id,None)
  if isinstance(n,(ast.For,ast.AsyncFor)) and isinstance(n.target,ast.Name):aliases[n.target.id]=strings(n.iter,aliases)
  if isinstance(n,(ast.GeneratorExp,ast.ListComp,ast.SetComp,ast.DictComp)):
   aliases=dict(aliases)
   for generator in n.generators:
    if isinstance(generator.target,ast.Name):aliases[generator.target.id]=strings(generator.iter,aliases)
  if isinstance(n,ast.Call):
   call=_resolved_call(name(n.func),symbols);calls.setdefault(owner,[]).append((call,n.lineno,n))
   if call.rsplit('.',1)[-1] in SQLCALLS and n.args:
    sql.setdefault(owner,[]).extend((text,n.lineno) for text in strings(n.args[0],aliases))
  for child in ast.iter_child_nodes(n):walk(child,prefix,owner,aliases,symbols)
 walk(ast.parse(source) if tree is None else tree);return scopes,calls,sql


def _local_nodes(node):
 yield node
 for child in ast.iter_child_nodes(node):
  if not isinstance(child,(ast.FunctionDef,ast.AsyncFunctionDef,ast.ClassDef,ast.Lambda)):
   yield from _local_nodes(child)


def _sql_constants(nodes, inherited):
 env=dict(inherited)
 for node in nodes:
  if isinstance(node,(ast.Assign,ast.AnnAssign)) and node.value is not None:
   targets=node.targets if isinstance(node,ast.Assign) else [node.target]
   values=strings(node.value,env)
   if values:
    for target in targets:
     if isinstance(target,(ast.Name,ast.Attribute)):env[name(target)]=values
 return env


def _forward_literals(body,inherited):
 # Resolve each finite declaration once. Forward chains need at most one
 # round per declaration; self-concatenation is never replayed repeatedly.
 pending=[node for node in body if isinstance(node,(ast.Assign,ast.AnnAssign)) and node.value is not None]
 env=dict(inherited)
 for _ in range(len(pending)+1):
  rest=[];progress=False
  for node in pending:
   values=strings(node.value,env)
   if not values:rest.append(node);continue
   for target in (node.targets if isinstance(node,ast.Assign) else [node.target]):
    if isinstance(target,(ast.Name,ast.Attribute)):env[name(target)]=values
   progress=True
  if not progress or not rest:return env
  pending=rest
 raise AssertionError('Census forward-constant propagation exceeds its declaration bound.')


def _call_target(node, symbols, literals):
 if isinstance(node,ast.Call) and isinstance(node.func,ast.Name) and node.func.id=='getattr' and len(node.args)>=2:
  names=strings(node.args[1],literals)
  if len(names)==1:return _call_target(node.args[0],symbols,literals)+'.'+names[0]
 if isinstance(node,ast.Attribute):value=_call_target(node.value,symbols,literals)+'.'+node.attr
 elif isinstance(node,ast.Call):value=_call_target(node.func,symbols,literals)+'()'
 else:value=name(node)
 return _resolved_call(value,symbols)


def facts(source):
 """Finite module/class constants, direct aliases and named local SQL helpers.

 No statement is executed. SQL supplied to a named helper is attributed to its
 executing owner. Module/class forward declarations have a declaration-count
 bound; helper propagation has eight rounds and refuses on exhaustion. General
 object assignments are not converted into symbolic call aliases.
 """
 tree=ast.parse(source);scopes,calls,sql=_lexical_facts(source,tree)
 # Module constants are collected before function bodies, even when defined
 # after the function. Classes contribute self.SQL and Class.SQL explicitly.
 module_literals=_forward_literals(tree.body,{})
 class_literals={}
 for owner,node in scopes.items():
  if isinstance(node,ast.ClassDef):
   values=_forward_literals(node.body,module_literals)
   values.update({'self.'+key:value for key,value in tuple(values.items()) if '.' not in key})
   values.update({owner+'.'+key:value for key,value in tuple(values.items()) if '.' not in key})
   class_literals[owner]=values
 # Class-qualified constants are available to external functions as well.
 for parent,values in class_literals.items():
  module_literals.update({key:value for key,value in values.items() if key.startswith(parent+'.')})
 incoming={};envs={};local={}
 functions={owner:node for owner,node in scopes.items() if isinstance(node,(ast.FunctionDef,ast.AsyncFunctionDef))}
 def callee_owner(call,owner):
  if call.startswith('self.'):
   candidate=owner.rsplit('.',1)[0]+'.'+call[5:]
   return candidate if candidate in functions else None
  cleaned=call.replace('().','.')
  parts=owner.split('.')[:-1]
  for end in range(len(parts),-1,-1):
   candidate='.'.join(parts[:end]+[cleaned])
   if candidate in functions:return candidate
  return None
 # Propagate SQL only into helpers that can reach a statement operation;
 # user-facing formatting/JSON helpers do not need string argument inference.
 sql_helpers={owner for owner,function in functions.items()
              if any(isinstance(node,ast.Attribute) and node.attr in SQLCALLS
                     for node in _local_nodes(function))}
 graph={(owner,callee_owner(call,owner)) for owner,items in calls.items()
        for call,_,_ in items if owner in functions}
 while True:
  extended=sql_helpers|{owner for owner,target in graph if target in sql_helpers}
  if extended==sql_helpers:break
  sql_helpers=extended
 local={owner:tuple(_local_nodes(function)) for owner,function in functions.items()}
 imports=tuple(node for node in tree.body if isinstance(node,(ast.Import,ast.ImportFrom)))
 for iteration in range(8):
  changed=False
  for owner,function in functions.items():
   nodes=local[owner]
   inherited=dict(module_literals)
   for parent,values in class_literals.items():
    if owner.startswith(parent+'.'):inherited.update(values)
   inherited.update(incoming.get(owner,{}))
   literals=_sql_constants(nodes,inherited);envs[owner]=literals
   symbols={}
   for node in (*imports,*nodes):
    if isinstance(node,ast.ImportFrom):
     for item in node.names:
      full=(node.module+'.' if node.module else '')+item.name
      if full=='duplum.peer_lifecycle':full='peer_lifecycle'
      elif full.startswith('duplum.peer_lifecycle.'):full=full.removeprefix('duplum.')
      symbols[item.asname or item.name]=full
    elif isinstance(node,ast.Import):
     for item in node.names:
      full='peer_lifecycle' if item.name=='duplum.peer_lifecycle' else item.name
      symbols[item.asname or item.name]=full
    elif isinstance(node,(ast.Assign,ast.AnnAssign)) and node.value is not None:
     targets=node.targets if isinstance(node,ast.Assign) else [node.target]
     if isinstance(node.value,(ast.Name,ast.Attribute,ast.Call)):
      value=_call_target(node.value,symbols,literals)
      tail=value.rsplit('.',1)[-1]
      # Only relevant operation aliases are needed. General assignments such
      # as node=node.parent are not symbolic call aliases and used to expand
      # without a repeated string. Constructor results are not followed here.
      relevant=(tail in SQLCALLS or tail in {'replace_request','replace_changed_request'}
                or value=='peer_lifecycle' or value.startswith('peer_lifecycle.'))
      if relevant:
       for target in targets:
        if isinstance(target,ast.Name) and not strings(node.value,literals):
         symbols[target.id]=value if not value.startswith(target.id+'.') else '__census_bound__.'+tail
   for node in nodes:
    if not isinstance(node,ast.Call):continue
    call=_call_target(node.func,symbols,literals)
    item=(call,node.lineno,node)
    if not any(old[0]==call and old[2] is node for old in calls.get(owner,())):calls.setdefault(owner,[]).append(item)
    if call.rsplit('.',1)[-1] in SQLCALLS and node.args:
     for text in strings(node.args[0],literals):
      item=(text,node.lineno)
      if item not in sql.setdefault(owner,[]):sql[owner].append(item)
    target=callee_owner(call,owner)
    if target is None or target not in sql_helpers:continue
    signature=functions[target].args
    formals=[value.arg for value in (*signature.posonlyargs,*signature.args)]
    if call.startswith('self.') or '().' in call:formals=formals[1:]
    bindings=list(zip(formals,node.args))+[(value.arg,value.value) for value in node.keywords if value.arg is not None]
    for key,value in bindings:
     values=strings(value,literals)
     if not values:continue
     old=incoming.setdefault(target,{}).get(key,())
     merged=tuple(sorted(set(old)|set(values)))
     if merged!=old:incoming[target][key]=merged;changed=True
  if not changed:break
 else:raise AssertionError('Named SQL-helper propagation exceeds its fixed bound.')
 return scopes,calls,sql


def writers(sources):
 fs={p:facts(s) for p,s in sources.items()};found={};methods={}
 for p,(_,calls,sql) in fs.items():
  for owner,items in sql.items():
   tables = TARGET_TABLES
   if p == 'duplum/src/duplum/move_records.py':
    tables = tables | {'owner_copies', 'owner_mirror_cursor', 'sqlite_sequence'}
   hits={_identifier(m.group('table')) for s,line in items for m in DML.finditer(s)}&tables
   if hits:
    found[p,owner]=('sql',tuple(sorted(hits)))
    if p.endswith(('/delivery_records.py','/namespace_records.py','/offline_records.py','/owner_records.py','/owner_admin_records.py','/move_records.py')) and '.' in owner:methods.setdefault(owner.rsplit('.',1)[-1],set()).add((p,owner))
 for p,(_,calls,sql) in fs.items():
  for owner,items in calls.items():
   for call,line,node in items:
    last=call.rsplit('.',1)[-1]
    if last in ('replace_request','replace_changed_request','write_in') or (call.startswith('peer_lifecycle.') and last in LIFECYCLE_WRITERS) or last in methods:
     old=found.get((p,owner),('call',()))
     found[p,owner]=(old[0],tuple(sorted(set(old[1])|{call})))
 return found,fs,methods


@lru_cache(maxsize=1)
def current_sources():
 return {path.relative_to(ROOT).as_posix():path.read_text(encoding='utf-8')
    for folder in (ROOT/'src',ROOT/'duplum/src/duplum') for path in folder.rglob('*.py')}


@lru_cache(maxsize=1)
def current_facts():
 return writers(current_sources())


def signature(value):
 return hashlib.sha256(repr(sorted(value.items())).encode()).hexdigest()


def pair_failures(parsed, pairs=PAIRS):
 failures=[]
 for label,anchors in pairs.items():
  for path,owner,kind,wanted in anchors:
   index=1 if kind=='call' else 2
   values=[item[0] for item in parsed[path][index].get(owner,())]
   if not any(value==wanted if kind=='call' else wanted in value for value in values):
    failures.append((label,path,owner,kind,wanted))
 return failures


class SplitPersistenceCensusTests(unittest.TestCase):
 def test_exact_families_classes_and_original_function_owners(self):
  self.assertEqual(signature(FAMILIES),FAMILY_SIGNATURE)
  self.assertEqual(signature(WRITERS),WRITER_SIGNATURE)
  self.assertEqual(signature(PAIRS),PAIR_SIGNATURE)
  self.assertEqual(set(FAMILIES),{'1','2','3','3o','3p','3q','3s','4','5','5w','6','7','8','9','10a','10b','11','12',
      '13','14','15','16','17','18','19','20','21','22','23','24','25','26','27a','27b','28','29',
      '30a','30b','31a','31b','31c','31d','31e','32','33','34','35','6b'})
  _,parsed,_=current_facts()
  for key,(category,path,owners) in FAMILIES.items():
   with self.subTest(family=key):
    self.assertIn(category,{'5b2','done: 5b2','done: 5b3','done: 5b4','5b3','5b4','5c','5d','8','unchanged D','6b dormant offline'})
    self.assertTrue(owners)
    for owner in owners:self.assertIn(owner,parsed[path][0],(path,owner))

 def test_control_and_retry_families_are_split_refusals_until_5c(self):
  self.assertEqual(REFUSAL_FAMILIES, {
   '25': ('refuses_until_5c', 'src/officer_messaging.py',
          ('MessagingStore.submit_control', 'MessagingStore._reconcile_fulfillments')),
   '26': ('refuses_until_5c', 'src/server.py',
          ('officer_record_unsent', 'officer_retry_admission')),
  })
  for key, (status, path, owners) in REFUSAL_FAMILIES.items():
   self.assertEqual(status, 'refuses_until_5c')
   self.assertEqual(FAMILIES[key], ('5c', path, owners))

 def test_every_request_bridge_and_protocol_writer_has_one_exact_class(self):
  found,_,_=current_facts()
  self.assertEqual(set(found),set(WRITERS),
      'Unlisted or missing persistence owner(s): '+repr(sorted(set(found)^set(WRITERS))))
  for key,category in WRITERS.items():
   with self.subTest(owner=key):self.assertIn(category,{'5b2','done: 5b2','done: 5b3','done: 5b4','5b3','5b4','5c','5d','8','unchanged D','6b dormant offline'})

 def test_each_cross_side_pair_keeps_its_real_structural_anchors(self):
  _,parsed,_=current_facts()
  self.assertEqual(set(PAIRS),{'P1','P2','P3','P4','P5','P6','P7'})
  self.assertEqual(pair_failures(parsed),[])

 def test_every_pair_anchor_is_independently_required(self):
  _,parsed,_=current_facts()
  for label,anchors in PAIRS.items():
   for path,owner,kind,wanted in anchors:
    with self.subTest(pair=label,owner=owner,anchor=wanted):
     index=1 if kind=='call' else 2
     trial=dict(parsed);facts_for_file=list(parsed[path]);items=dict(facts_for_file[index])
     items[owner]=[item for item in items[owner]
        if not (item[0]==wanted if kind=='call' else wanted in item[0])]
     facts_for_file[index]=items;trial[path]=tuple(facts_for_file)
     self.assertIn((label,path,owner,kind,wanted),pair_failures(trial))

 def test_stray_upsert_and_lifecycle_and_statement_writers_are_named(self):
  plants={
   'request': 'def extra(records,row):\n    records.replace_request(row["id"],row)\n',
   'changed': 'def extra(records,row):\n    records.replace_changed_request(row["id"],row)\n',
   'lifecycle': 'def extra(db,row):\n    peer_lifecycle.reconcile(db,row)\n',
   'lifecycle_module_alias': 'from duplum import peer_lifecycle as lifecycle\ndef extra(db,row):\n    lifecycle.reconcile(db,row)\n',
   'lifecycle_import_alias': 'import duplum.peer_lifecycle as lifecycle\ndef extra(db,row):\n    lifecycle.reconcile(db,row)\n',
   'lifecycle_function_alias': 'from duplum.peer_lifecycle import retire as r\ndef extra(db,row):\n    r(db,row)\n',
   'lifecycle_assigned_module': 'from duplum import peer_lifecycle as lifecycle\ndef extra(db,row):\n    module=lifecycle\n    module.reconcile(db,row)\n',
   'lifecycle_assigned_function': 'from duplum.peer_lifecycle import retire\ndef extra(db,row):\n    alias=retire\n    alias(db,row)\n',

   'sql': 'def extra(db):\n    db.execute("DELETE FROM main.peer_execution")\n',
   'script': 'def extra(db):\n    SQL="DELETE FROM main.peer_execution"\n    db.executescript("BEGIN; UPDATE requests SET data=1; "+SQL+"; COMMIT;")\n',
   'format': 'def extra(db):\n    SQL="UPDATE requests SET data={}".format(1)\n    db.execute(SQL)\n',
   'percent': 'def extra(db):\n    SQL="UPDATE requests SET data=%s" % 1\n    db.execute(SQL)\n',
   'fstring': 'def extra(db):\n    db.execute(f"UPDATE requests SET data={1}")\n',
  }
  for kind,source in plants.items():
   with self.subTest(kind=kind):
    found,_,_=writers({'src/stray.py':source})
    self.assertEqual(set(found),{('src/stray.py','extra')})
    self.assertTrue(set(found)-set(WRITERS))

 def test_quoted_schema_and_table_identifiers_are_writers(self):
  statements=(
    ('UPDATE "main"."requests" SET data=1','requests'),
    ('UPDATE [main].[requests] SET data=1','requests'),
    ('UPDATE `main`.`requests` SET data=1','requests'),
    ('INSERT INTO "main"."requests" VALUES (1,2)','requests'),
    ('DELETE FROM [main].[peer_execution]','peer_execution'),
    ('DELETE FROM `main`.`peer_execution`','peer_execution'),
    ('UPDATE "requests" SET data=1','requests'),
  )
  for statement,table in statements:
   with self.subTest(statement=statement):
    source='def extra(db):\n    db.execute('+repr(statement)+')\n'
    found,_,_=writers({'src/stray.py':source})
    self.assertEqual(set(found),{('src/stray.py','extra')})
    self.assertIn(table,found[('src/stray.py','extra')][1])

 def test_five_literal_sql_and_named_operation_shapes_cannot_hide_a_writer(self):
  plants={
   'parameter_helper': ('def run(db, statement):\n    db.execute(statement)\ndef extra(db):\n    run(db, "UPDATE requests SET data=1")\n', 'run'),
   'constant_after_function': ('def extra(db):\n    db.execute(SQL)\nSQL="DELETE FROM peer_execution"\n', 'extra'),
   'class_constant': ('class Extra:\n    SQL="UPDATE requests SET data=1"\n    def write(self, db):\n        db.execute(self.SQL)\n', 'Extra.write'),
   'bound_operation': ('def extra(ops):\n    write=ops.replace_request\n    write("id", "data")\n', 'extra'),
   'literal_getattr': ('def extra(ops):\n    getattr(ops,"replace_request")("id", "data")\n', 'extra'),
  }
  for label,(source,owner) in plants.items():
   with self.subTest(shape=label):
    found,_,_=writers({'src/stray.py':source})
    self.assertIn(('src/stray.py',owner),found)
    self.assertIn(('src/stray.py',owner),set(found)-set(WRITERS))

 def test_forward_chains_external_class_constants_and_alias_growth_are_bounded(self):
  source='def extra(db):\n    db.execute(SQL0)\n'
  source+=''.join('SQL%d=SQL%d\n' % (index,index+1) for index in range(10))
  source+='SQL10="UPDATE requests SET data=1"\n'
  self.assertIn(('src/stray.py','extra'),writers({'src/stray.py':source})[0])
  source='class Constants:\n    SQL="UPDATE requests SET data=1"\ndef extra(db):\n    db.execute(Constants.SQL)\n'
  self.assertIn(('src/stray.py','extra'),writers({'src/stray.py':source})[0])
  source='def extra(node,ops):\n    node=node.parent\n    write=ops.replace_request\n    write("id","data")\n'
  self.assertIn(('src/stray.py','extra'),writers({'src/stray.py':source})[0])
  with self.assertRaisesRegex(AssertionError,'alias expansion'):
   _resolved_call('x',{'x':'y','y':'x'})
  self.assertEqual(_resolved_call('datetime',{'datetime':'datetime.datetime'}),'datetime.datetime')
  with self.assertRaisesRegex(AssertionError,'literal product'):
   strings(ast.parse('LEFT + RIGHT').body[0].value,{'LEFT':tuple(str(n) for n in range(17)),'RIGHT':tuple(str(n) for n in range(17))})

 def test_underlying_named_operations_are_tracked_without_a_module_exemption(self):
  source={'duplum/src/duplum/delivery_records.py':
      'class DeliveryRecords:\n    def update_request(self,ident):\n        self.db.execute("UPDATE requests SET data=? WHERE id=?",(1,ident))\n',
      'src/stray.py':'def extra(operations):\n    operations.update_request("id")\n'}
  found,_,_=writers(source)
  self.assertEqual(set(found),{('duplum/src/duplum/delivery_records.py','DeliveryRecords.update_request'),
      ('src/stray.py','extra')})
  self.assertIn(('src/stray.py','extra'),set(found)-set(WRITERS))

 def test_missing_family_and_relabel_are_not_permitted(self):
  found,_,_=current_facts()
  key=('src/officer_messaging.py','_Requests.put')
  changed=dict(WRITERS);del changed[key]
  self.assertIn(key,set(found)-set(changed))
  changed=dict(WRITERS);changed[key]='unchanged D'
  self.assertNotEqual(signature(changed),WRITER_SIGNATURE)

 def test_target_tables_track_the_real_bridge_and_dormant_protocol_layout(self):
  tree=ast.parse(current_sources()['duplum/src/duplum/storage.py'])
  values={target.id:node.value for node in tree.body if isinstance(node,ast.Assign)
     for target in node.targets if isinstance(target,ast.Name)}
  bridge=ast.literal_eval(values['BRIDGE_TABLES'].args[0])
  protocol=ast.literal_eval(values['_OWNER_PROTOCOL_TABLES'].args[0])
  self.assertEqual(TARGET_TABLES,set(bridge)|set(protocol)|{'requests','owner_historical_bindings'})


if __name__=='__main__':unittest.main()
