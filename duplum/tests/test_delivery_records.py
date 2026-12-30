"""Named reads borrow existing storage boundaries, without delivery bodies."""
import sqlite3
import threading
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from duplum import delivery_records, namespace, owner_api, peer_bridge, peer_lifecycle


class ReadCases(unittest.TestCase):
    def setUp(self):
        self.db = sqlite3.connect(':memory:')
        self.addCleanup(self.db.close)
        peer_bridge.shared_schema(self.db)
        self.db.execute(namespace.FOREIGN_SQL)
        self.db.commit()
        self.lock = threading.RLock()
        self.reads = delivery_records.DeliveryRecords(self.db, self.lock)

    def shared(self, ident, *, target='x:native', created=100.0, launched=None):
        self.db.execute('INSERT INTO shared_bridge_requests VALUES (?,?,?,?,?,?,?,?,?)',
                        ('shared-' + str(ident), target, 'unparsed snapshot', 'hash', ident,
                         'credential', created, launched, 'Fictional preview'))

    def legacy(self, ident, *, runtime='codex', native='native', created=100.0, launched=None, principal=True):
        endpoint = 'endpoint-' + str(ident)
        if principal:
            self.db.execute('INSERT INTO peer_principals VALUES (?,?,?,?,?,?,?,?,?,?,?)',
                            (endpoint, 'Fictional', runtime, native, '/fictional', 'declared',
                             'unparsed identity', 'secret', 1, 1, created))
        self.db.execute('INSERT INTO peer_requests VALUES (?,?,?,?,?,?,?)',
                        ('sender', 'legacy-' + str(ident), endpoint, 'hash', ident, created, launched))

    def test_public_surface_is_named_reads_and_construction_has_no_io(self):
        kind = delivery_records.DeliveryRecords
        self.assertEqual({name for name in vars(kind) if not name.startswith('_') and callable(getattr(kind, name))},
            {'admission_metadata', 'antigravity_claim_definition', 'antigravity_claim_result', 'antigravity_claim_shadow', 'antigravity_claim_triggers', 'antigravity_insert_claim', 'antigravity_launch', 'antigravity_peer_claim', 'antigravity_record_result', 'claude_active_agent_enrollments', 'claude_active_derived_ids', 'claude_active_enrollment_count', 'claude_active_grant_receive', 'claude_add_enrollment_column', 'claude_add_issued_column', 'claude_add_pair_decision_column', 'claude_add_receive_column', 'claude_agent_by_token', 'claude_any_active_grant', 'claude_clear_connection', 'claude_command_reservation', 'claude_completion_receipt', 'claude_connected_derived_ids', 'claude_connection_context', 'claude_counter_present', 'claude_create_active_agent_index', 'claude_create_agent_index', 'claude_create_counter', 'claude_create_decisions', 'claude_create_enrollments', 'claude_create_grants', 'claude_create_pairs', 'claude_create_reservation_index', 'claude_create_reservations', 'claude_create_setup_codes', 'claude_deactivate_agent', 'claude_deactivate_enrollment', 'claude_decision', 'claude_decision_columns', 'claude_delete_agent_pairs', 'claude_delete_expired_pairs', 'claude_delete_expired_reservations', 'claude_delete_expired_setup_codes', 'claude_delete_pair', 'claude_delete_setup_codes', 'claude_derived_project', 'claude_enrollment', 'claude_enrollment_by_token', 'claude_enrollment_columns', 'claude_expire_generation', 'claude_expired_connections', 'claude_grant_active', 'claude_grant_by_token', 'claude_grant_peer_receive', 'claude_heartbeat', 'claude_insert_counter', 'claude_insert_derived_enrollment', 'claude_insert_grant', 'claude_insert_manual_enrollment', 'claude_insert_pair', 'claude_insert_reservation', 'claude_insert_setup_code', 'claude_issued', 'claude_launch_receipt', 'claude_main_enrollment_id', 'claude_main_grant_active', 'claude_max_decision_seq', 'claude_max_pair_decision_seq', 'claude_pair', 'claude_pair_columns', 'claude_pair_count', 'claude_peer_target', 'claude_pending_evidence', 'claude_recent_connected', 'claude_readiness_enrollment_ids', 'claude_reconnect', 'claude_registration_grant', 'claude_reset_connections', 'claude_revoke_derived_enrollments', 'claude_revoke_grants', 'claude_set_decision_seq', 'claude_set_issued', 'claude_set_project', 'claude_set_receipt_only', 'claude_setup_code', 'claude_setup_code_count', 'claude_setup_columns', 'claude_setup_presence', 'claude_startup_commit', 'claude_store_decision', 'claude_trim_reservations', 'claude_update_registration', 'cleanup_inbox', 'codex_legacy_envelope', 'codex_shared_client', 'create_antigravity_claims', 'delivery_membership', 'execution_active_index', 'execution_active_index_definition', 'execution_agent_index', 'execution_blockers', 'execution_count', 'execution_create', 'execution_drop_active_index', 'execution_events_create', 'execution_first_blocker', 'execution_insert_event', 'execution_legacy_identity', 'execution_open_evidence', 'execution_payload', 'execution_prune_events', 'execution_recent_open_count', 'execution_recent_releases', 'execution_record', 'execution_replace', 'execution_retire', 'execution_retired_exists', 'execution_shared_identity', 'execution_trim_events', 'execution_update_payload', 'execution_withhold', 'foreign_class', 'inbox_answer_payload', 'inbox_claim_update', 'inbox_cursor', 'inbox_history_count', 'inbox_insert_payload', 'inbox_insert_request', 'inbox_load', 'inbox_open_count', 'inbox_page_rows', 'inbox_recent_count', 'inbox_reply_update', 'inbox_request_exists', 'inbox_schema', 'inbox_shared_client_exists', 'inbox_target_count', 'insert_delivery_request', 'other_admission', 'peer_active_session', 'peer_begin', 'peer_commit', 'peer_create_created_index', 'peer_create_ledger', 'peer_create_nonces', 'peer_create_payloads', 'peer_create_principals', 'peer_create_reply_admissions', 'peer_create_session_index', 'peer_create_target_index', 'peer_expire_nonces', 'peer_insert_admission', 'peer_insert_nonce', 'peer_insert_principal', 'peer_launch_endpoints', 'peer_ledger_count', 'peer_nonce_count', 'peer_principal', 'peer_principal_count', 'peer_recent_requests', 'peer_request_hash', 'peer_request_result', 'peer_revoke_endpoint', 'peer_rollback', 'peer_sent_ids', 'peer_set_launched', 'peer_set_receiving', 'peer_transaction_active', 'peer_visible_ids', 'progress_execution', 'progress_release', 'progress_rollback', 'progress_savepoint', 'replace_changed_request', 'replace_progress_evidence', 'replace_request', 'reply_active_credential_exists', 'reply_create_credentials', 'reply_create_deliveries', 'reply_create_live_index', 'reply_create_nonces', 'reply_dispatching_payloads', 'reply_expire_nonces', 'reply_expired_payloads', 'reply_insert_nonce', 'reply_mark_pruned', 'reply_nonce_count', 'reply_notice_request', 'reply_original_admission', 'reply_payload', 'reply_pending_payloads', 'reply_revoke_active_credentials', 'reply_revoke_credential', 'reply_state_counts', 'reply_status_payloads', 'reply_tick_context', 'reply_tick_rollback', 'reply_update', 'require_admission_reads', 'shared_capacity_request', 'shared_create_created_index', 'shared_create_credentials', 'shared_create_ledger', 'shared_create_nonces', 'shared_create_service', 'shared_create_target_index', 'shared_credential', 'shared_envelope_key', 'shared_expire_nonces', 'shared_insert_admission', 'shared_insert_credential', 'shared_insert_nonce', 'shared_insert_service', 'shared_launch_credential', 'shared_ledger_count', 'shared_mod_claim', 'shared_nonce_count', 'shared_request_created', 'shared_request_hash', 'shared_request_page', 'shared_request_result', 'shared_service_policy', 'shared_service_present', 'shared_set_launched', 'shared_update_policy', 'transport_metadata', 'update_delivery_request', 'retention_delete_request', 'retention_shared_before', 'retention_legacy_ids', 'retention_request_ids', 'retention_clear_shared_preview', 'retention_codex_missing', 'retention_hold_codex'})
        marker = object()
        with patch.object(threading, 'RLock', side_effect=AssertionError('No replacement lock.')), \
                patch.object(sqlite3, 'connect', side_effect=AssertionError('No database open.')), \
                patch('builtins.open', side_effect=AssertionError('No file open.')):
            value, borrowed = kind(marker, self.lock), kind._borrowed(marker)
        self.assertIs(value.db, marker)
        self.assertIs(value.lock, self.lock)
        self.assertIs(borrowed.db, marker)
        self.assertIsNone(borrowed.lock)

    def test_admission_metadata_preserves_shared_precedence_and_collision_refusal(self):
        self.legacy('same', runtime='claude', native='legacy', created=10.25, launched=11.5)
        self.shared('same', target='a:shared', created=20.25, launched=21.5)
        self.db.commit()
        expected = ('a:shared', 20.25, 21.5, 2)
        self.assertEqual(self.reads.admission_metadata('same'), {'same': expected})
        self.assertEqual(peer_lifecycle.metadata(self.db, 'same'), {'same': expected})
        self.assertTrue(peer_lifecycle.has_admission(self.db, 'same'))
        self.assertIsNone(peer_lifecycle.exact_admission(self.db, 'same'))
        self.assertEqual(self.reads.other_admission('same', 2), (1,))
        self.assertEqual(self.reads.other_admission('same', 1), (1,))
        self.assertIsNone(self.reads.other_admission('absent', 2))
        with self.db:
            self.db.execute('DELETE FROM peer_requests WHERE transport_id=?', ('same',))
        self.assertEqual(peer_lifecycle.exact_admission(self.db, 'same'), expected)

    def test_each_exact_admission_branch_checks_the_other_ledger(self):
        self.legacy('legacy', runtime='claude', native='native-c', launched=102.0)
        self.shared('shared', launched=103.0)
        self.db.commit()
        self.assertEqual(peer_lifecycle.exact_admission(self.db, 'legacy'), ('c:native-c', 100.0, 102.0, 1))
        self.assertEqual(peer_lifecycle.exact_admission(self.db, 'shared'), ('x:native', 100.0, 103.0, 2))
        self.assertIsNone(peer_lifecycle.exact_admission(self.db, 'absent'))

    def test_presence_keeps_opaque_keys_and_a_missing_principal(self):
        self.shared(b'binary-key', target=b'binary-target')
        self.legacy('orphan', principal=False)
        self.db.commit()
        self.assertTrue(peer_lifecycle.has_admission(self.db, b'binary-key'))
        self.assertEqual(self.reads.admission_metadata(b'binary-key'),
                         {b'binary-key': (b'binary-target', 100.0, None, 2)})
        self.assertEqual(self.reads.admission_metadata('orphan'), {'orphan': ('', 100.0, None, 1)})
        transported = self.reads.transport_metadata(transport_ids=('orphan', b'binary-key'))
        self.assertIsNone(transported['orphan']['agent_id'])
        self.assertEqual(transported[b'binary-key']['agent_id'], b'binary-target')
        self.assertIsNone(transported[b'binary-key']['native_id'])

    def test_strict_and_permissive_readers_keep_different_missing_table_rules(self):
        for missing in ('peer_requests', 'shared_bridge_requests'):
            with self.subTest(missing=missing):
                declaration = self.db.execute('SELECT sql FROM sqlite_master WHERE name=?', (missing,)).fetchone()[0]
                with self.db:
                    self.db.execute('DROP TABLE ' + missing)
                try:
                    self.assertEqual(self.reads.transport_metadata(), {})
                    with self.assertRaises(sqlite3.OperationalError):
                        self.reads.admission_metadata('absent')
                    with self.assertRaises(sqlite3.OperationalError):
                        self.reads.require_admission_reads()
                    for call in (lambda: owner_api.peer_ids(SimpleNamespace(db=self.db), ()),
                                 lambda: owner_api.launches(SimpleNamespace(db=self.db), 'x:native', 0)):
                        with self.assertRaises(owner_api.ReadUnavailable) as refused:
                            call()
                        self.assertIsInstance(refused.exception.__cause__, sqlite3.OperationalError)
                finally:
                    with self.db:
                        self.db.execute(declaration)

    def test_none_presence_short_circuits_but_empty_transport_ids_read_schema(self):
        with patch.object(peer_lifecycle, 'metadata', side_effect=AssertionError('No broad read.')):
            self.assertFalse(peer_lifecycle.has_admission(self.db, None))
        trace = []
        self.db.set_trace_callback(trace.append)
        try:
            self.assertEqual(self.reads.transport_metadata(transport_ids=()), {})
        finally:
            self.db.set_trace_callback(None)
        self.assertEqual(trace, ["SELECT name FROM sqlite_master WHERE type='table'"])
        closed = sqlite3.connect(':memory:')
        closed.close()
        with self.assertRaises(sqlite3.ProgrammingError):
            peer_bridge.transport_metadata(closed, transport_ids=())

    def test_transport_filters_keep_strict_creation_and_inclusive_launch_edges(self):
        self.shared('old', created=99.0, launched=105.0)
        self.shared('creation-edge', created=100.0, launched=105.0)
        self.shared('launch-edge', created=101.0, launched=105.0)
        self.shared('launch-old', created=102.0, launched=104.999)
        self.shared('not-launched', created=103.0)
        self.shared('bad-launch', created=104.0, launched='unreadable-launch')
        self.db.commit()
        found = self.reads.transport_metadata(since=100.0, launched_since=105.0)
        self.assertEqual(set(found), {'launch-edge', 'bad-launch'})
        self.assertEqual(found['launch-edge']['launched_at'], 105.0)
        self.assertEqual(found['bad-launch']['launched_at'], 'unreadable-launch')
        self.assertEqual(set(self.reads.transport_metadata(transport_ids=(x for x in ('old', 'launch-old')))),
                         {'old', 'launch-old'})

    def test_transport_target_filter_and_raw_value_projection_are_unchanged(self):
        self.legacy('legacy-c', runtime='claude', native='same-native')
        self.legacy('legacy-x', runtime='codex', native='same-native')
        self.shared('shared-c', target='c:same-native')
        self.shared('shared-x', target='x:same-native')
        self.shared('raw', target=b'raw-target', created='raw-created', launched=b'raw-launch')
        self.db.commit()
        self.assertEqual(set(self.reads.transport_metadata(agent_id='c:same-native')), {'legacy-c', 'shared-c'})
        self.assertEqual(set(self.reads.transport_metadata(agent_id='x:same-native')), {'legacy-x', 'shared-x'})
        self.assertEqual(self.reads.transport_metadata(transport_ids=('raw',))['raw'],
                         dict(version=2, agent_id=b'raw-target', native_id=None,
                              created='raw-created', launched_at=b'raw-launch'))

    def test_transport_precedence_does_not_reorder_existing_legacy_keys(self):
        self.legacy('legacy-first')
        self.legacy('same')
        self.shared('shared-only')
        self.shared('same', target='a:latest', launched=120.0)
        self.db.commit()
        found = self.reads.transport_metadata()
        self.assertEqual(list(found), ['legacy-first', 'same', 'shared-only'])
        self.assertEqual(found['same']['version'], 2)
        self.assertEqual(found['same']['agent_id'], 'a:latest')

    def test_metadata_keeps_raw_native_type_error_instead_of_normalizing(self):
        self.legacy('blob-native', native=b'opaque-native')
        self.db.commit()
        with self.assertRaises(TypeError):
            self.reads.admission_metadata('blob-native')
        self.assertEqual(self.reads.transport_metadata()['blob-native']['agent_id'], 'x:opaque-native')

    def test_required_probes_precede_empty_lookup_without_a_store_lock_attribute(self):
        trace = []
        self.db.set_trace_callback(trace.append)
        try:
            self.assertEqual(owner_api.peer_ids(SimpleNamespace(db=self.db), ()), {})
        finally:
            self.db.set_trace_callback(None)
        self.assertEqual(trace, ['SELECT transport_id FROM peer_requests LIMIT 0',
                                 'SELECT transport_id FROM shared_bridge_requests LIMIT 0',
                                 "SELECT name FROM sqlite_master WHERE type='table'"])

    def test_named_reads_never_read_bodies_or_end_the_callers_transaction(self):
        self.shared('kept')
        self.db.execute('CREATE TABLE caller_probe (value TEXT)')
        self.db.commit()
        self.db.execute('BEGIN')
        self.db.execute("INSERT INTO caller_probe VALUES ('uncommitted')")
        changes, trace = self.db.total_changes, []
        self.db.set_trace_callback(trace.append)
        self.db.set_authorizer(lambda action, table, *rest:
            sqlite3.SQLITE_DENY if action == sqlite3.SQLITE_READ and table == 'requests' else sqlite3.SQLITE_OK)
        try:
            self.assertIn('kept', self.reads.admission_metadata())
            self.assertIsNone(self.reads.other_admission('kept', 2))
            self.assertIn('kept', self.reads.transport_metadata())
            self.reads.require_admission_reads()
            self.assertIsNone(self.reads.foreign_class('absent'))
            self.assertTrue(self.db.in_transaction)
            self.assertEqual(self.db.total_changes, changes)
            self.assertTrue(all(sql.lstrip().upper().startswith('SELECT') for sql in trace), trace)
        finally:
            self.db.set_authorizer(lambda *args: sqlite3.SQLITE_OK)
            self.db.set_trace_callback(None)
            self.db.rollback()
        self.assertEqual(self.db.execute('SELECT * FROM caller_probe').fetchall(), [])

    def test_foreign_class_preserves_absence_opaque_keys_and_raw_classes(self):
        for ident, category in (('text-key', 'attachment'), (b'binary-key', b'binary-class'), (17, 'other-class')):
            self.db.execute('INSERT INTO foreign_ids VALUES (?,?)', (ident, category))
        self.db.commit()
        pool = namespace.Namespace(self.db, self.lock)
        for ident, expected in (('text-key', 'attachment'), (b'binary-key', b'binary-class'), (17, 'other-class'),
                                ('absent', None)):
            with self.subTest(ident=ident):
                self.assertEqual(pool.foreign_class(ident), expected)
        with self.db:
            self.db.execute('DROP TABLE foreign_ids')
        with self.assertRaises(sqlite3.OperationalError):
            pool.foreign_class('text-key')

    def test_old_global_patch_routes_reach_actual_composite_reads(self):
        marker = {'id': ('x:changed', 11, None, 2)}
        with patch.object(peer_lifecycle, 'metadata', return_value=marker) as lookup:
            self.assertTrue(peer_lifecycle.has_admission(self.db, 'id'))
            self.assertEqual(peer_lifecycle.exact_admission(self.db, 'id'), marker['id'])
            self.assertEqual(lookup.call_args_list[0].args, (self.db, 'id'))
        with patch.object(peer_bridge, 'transport_metadata', return_value=marker) as lookup:
            self.assertIs(owner_api.peer_ids(SimpleNamespace(db=self.db), ('id',)), marker)
            self.assertIs(owner_api.launches(SimpleNamespace(db=self.db), 'x:changed', 10), marker)
            self.assertEqual(lookup.call_args_list[0].kwargs, dict(transport_ids=('id',)))
            self.assertEqual(lookup.call_args_list[1].kwargs, dict(agent_id='x:changed', launched_since=10))

    def test_each_object_read_changes_its_real_compatibility_caller(self):
        records, marker = delivery_records.DeliveryRecords, {'id': ('x:changed', 11, None, 2)}
        with patch.object(records, 'admission_metadata', return_value=marker):
            self.assertIs(peer_lifecycle.metadata(self.db, 'id'), marker)
            self.assertTrue(peer_lifecycle.has_admission(self.db, 'id'))
        self.shared('shared')
        self.db.commit()
        with patch.object(records, 'other_admission', return_value=(1,)):
            self.assertIsNone(peer_lifecycle.exact_admission(self.db, 'shared'))
        with patch.object(records, 'transport_metadata', return_value=marker):
            self.assertIs(peer_bridge.transport_metadata(self.db), marker)
            self.assertIs(owner_api.peer_ids(SimpleNamespace(db=self.db), ()), marker)
        error = sqlite3.OperationalError('no such table: fictional')
        with patch.object(records, 'require_admission_reads', side_effect=error):
            with self.assertRaises(owner_api.ReadUnavailable) as caught:
                owner_api.launches(SimpleNamespace(db=self.db), 'x:changed', 10)
            self.assertIs(caught.exception.__cause__, error)
        with patch.object(records, 'foreign_class', return_value='changed'):
            self.assertEqual(namespace.Namespace(self.db, self.lock).foreign_class('id'), 'changed')

    def test_non_missing_errors_keep_their_instance_through_raw_and_owner_reads(self):
        class Broken:
            def execute(self, *args):
                raise error
        for error in (sqlite3.OperationalError('database is locked'), sqlite3.DatabaseError('damaged page'),
                      sqlite3.ProgrammingError('closed connection'), ValueError('malformed row')):
            for call in (lambda: peer_lifecycle.metadata(Broken(), 'id'),
                         lambda: peer_bridge.transport_metadata(Broken()),
                         lambda: owner_api.peer_ids(SimpleNamespace(db=Broken()), ('id',)),
                         lambda: owner_api.launches(SimpleNamespace(db=Broken()), 'x:id', 0),
                         lambda: namespace.Namespace(Broken(), self.lock).foreign_class('id')):
                with self.subTest(error=type(error).__name__), self.assertRaises(type(error)) as caught:
                    call()
                self.assertIs(caught.exception, error)

    def test_namespace_uses_one_captured_lock_and_reads_connection_after_entry(self):
        other = sqlite3.connect(':memory:')
        self.addCleanup(other.close)
        other.execute(namespace.FOREIGN_SQL)
        other.execute("INSERT INTO foreign_ids VALUES ('id','new-connection')")
        other.commit()
        events = []
        class Lock:
            owned = False
            def __enter__(lock):
                events.append('enter')
                lock.owned = True
                pool.db, pool.lock = other, object()
                return lock
            def __exit__(lock, *args):
                events.append('exit')
                lock.owned = False
        lock = Lock()
        pool = namespace.Namespace(self.db, lock)
        original = delivery_records.DeliveryRecords.foreign_class
        def read(view, ident):
            events.append('read')
            self.assertTrue(lock.owned)
            self.assertIs(view.lock, lock)
            self.assertIs(view.db, other)
            return original(view, ident)
        with patch.object(delivery_records.DeliveryRecords, 'foreign_class', autospec=True, side_effect=read):
            self.assertEqual(pool.foreign_class('id'), 'new-connection')
        self.assertEqual(events, ['enter', 'read', 'exit'])


if __name__ == '__main__':
    unittest.main()
