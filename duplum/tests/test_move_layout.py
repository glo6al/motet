"""The future layout is data and preserves the trimmed change frontier."""
from contextlib import closing
import sqlite3
import threading
import unittest

from duplum import owner_protocol, storage


class LayoutDataTests(unittest.TestCase):
    def test_every_future_bridge_table_and_owner_protocol_table_has_an_owner(self):
        self.assertEqual(len(storage.SPLIT_BRIDGE_TABLES), 32)
        self.assertEqual(storage.SPLIT_BRIDGE_TABLES, storage.BRIDGE_TABLES | {
            'requests', 'duplum_meta', 'sqlite_sequence', 'owner_admissions', 'owner_refusals',
            'owner_record_identity', 'owner_changes', 'owner_historical_bindings'})
        for name in storage.BRIDGE_TABLES | {'owner_admissions', 'owner_refusals', 'owner_record_identity', 'owner_changes'}:
            with self.subTest(name=name):
                self.assertEqual(storage.TABLE_MAP[name].owner, 'bridge')
                self.assertEqual(storage.TABLE_MAP[name].transfer, 'whole')

    def test_host_records_and_attachment_authority_stay_and_requests_split_by_row(self):
        self.assertEqual(len(storage.TABLE_MAP), 48)
        for name in ('controls', 'expired_controls', 'asks', 'request_fulfillments',
                     'owner_intents', 'owner_copies', 'owner_mirror_cursor', 'owner_mirror_reports',
                     'owner_attachment_links', 'owner_attachment_outcomes',
                     'owner_attachment_payload_permit', 'owner_attachment_namespace_identity',
                     'owner_claude_attachment_claims', 'owner_claude_attachment_version', 'motet_codex_opens'):
            with self.subTest(name=name):
                self.assertIn(name, storage.TABLE_MAP)
                self.assertEqual(storage.TABLE_MAP[name].owner, 'host')
                self.assertEqual(storage.TABLE_MAP[name].transfer, 'stay')
        self.assertEqual(storage.TABLE_MAP['owner_mirror_reports'], ('host', 'stay', 'owner_protocol'))
        self.assertEqual(storage.TABLE_MAP['requests'], ('both', 'split_rows', 'ordinary'))
        self.assertEqual(storage.TABLE_MAP['duplum_partner_digest'], ('host', 'new_binding', 'split'))
        self.assertEqual(storage.TABLE_MAP['duplum_meta'], ('bridge', 'new_binding', 'split'))
        self.assertEqual(storage.TABLE_MAP['owner_historical_bindings'], ('bridge', 'historical_import', 'split'))
        self.assertEqual(storage.TABLE_MAP['sqlite_sequence'].transfer, 'selected_counter')

    def test_named_indexes_distinguish_executable_and_table_declared_indexes(self):
        explicit = {name: rule.table for name, rule in storage.INDEX_MAP.items() if rule.creation == 'explicit'}
        self.assertEqual(explicit, dict(storage.INDEXES,
                                       owner_claude_attachment_busy='owner_claude_attachment_claims'))
        self.assertEqual(len(explicit), 16)
        self.assertEqual(len(storage.INDEX_MAP), 59)
        self.assertEqual(storage.INDEX_MAP['sqlite_autoindex_peer_requests_2'].creation, 'table_declaration')
        self.assertEqual(storage.INDEX_MAP['sqlite_autoindex_owner_mirror_reports_1'],
                         ('owner_mirror_reports', 'table_declaration'))
        for rule in storage.INDEX_MAP.values():
            self.assertIn(rule.table, storage.TABLE_MAP)

    def test_shared_safeguards_pin_the_retained_and_retired_triggers(self):
        self.assertEqual(len(storage.TRIGGER_MAP), 46)
        for name, rule in storage.TRIGGER_MAP.items():
            with self.subTest(name=name):
                self.assertIn(rule.table, storage.TABLE_MAP)
                if name.startswith('owner_attachment_guard_v1_'):
                    retained = rule.table in ('requests', 'controls', 'expired_controls', 'asks', 'request_fulfillments')
                    self.assertEqual(rule.owners, ('host',) if retained else ())
                    self.assertEqual(rule.transfer, 'keep_host_attachment_guard' if retained else
                                     'retire_shared_attachment_guard')
                else:
                    self.assertEqual(rule.owners, ('bridge',))
                    self.assertEqual(rule.transfer, 'rebind_request_policy' if rule.table == 'requests' else
                                     'new_binding_namespace' if rule.table == 'owner_historical_bindings' else 'whole')
        self.assertEqual({name for name, rule in storage.TRIGGER_MAP.items()
                          if rule.transfer == 'new_binding_namespace'}, {
            'duplum_foreign_ids_owner_historical_bindings_id_insert',
            'duplum_foreign_ids_owner_historical_bindings_id_update'})
        self.assertEqual(sum('bridge' in rule.owners for rule in storage.TRIGGER_MAP.values()), 16)

    def test_production_opener_layout_is_the_declared_bridge_side(self):
        self.assertEqual(storage.PRODUCTION_LAYOUT.tables, storage.SPLIT_BRIDGE_TABLES - {'sqlite_sequence'})
        self.assertIn('owner_changes', storage.PRODUCTION_LAYOUT.tables)
        self.assertNotIn('owner_intents', storage.PRODUCTION_LAYOUT.tables)
        self.assertNotIn('owner_mirror_reports', storage.PRODUCTION_LAYOUT.tables)
        self.assertNotIn('duplum_partner_digest', storage.PRODUCTION_LAYOUT.tables)

    def test_change_counter_is_kept_even_after_real_writer_trims_every_change(self):
        row = dict(request_id='11111111-1111-4111-8111-111111111111',
                   agent='x:22222222-2222-4222-8222-222222222222', name='Orchard',
                   question='A fictional question.', author='owner', envelope='A fictional envelope.',
                   created=1000.0, state='sending', launched=False, reply='', error='', runtime='codex',
                   path='/fictional/transcript.jsonl', device=1, inode=2, cursor=0)
        with closing(sqlite3.connect(':memory:')) as conn:
            owner_protocol.initialize(conn)
            bridge = owner_protocol.BridgeAdmissions(conn, threading.RLock())
            identity = owner_protocol.Identity(row)
            bridge.admit(identity, now=1001)
            head = bridge.changes(0)['cursor']
            self.assertGreater(head, 0)
            bridge.trim_changes(head)
            self.assertEqual(conn.execute('SELECT count(*) FROM owner_changes').fetchone(), (0,))
            self.assertEqual(storage.CHANGE_COUNTER['transfer'], 'exact_value_even_when_log_empty')
            self.assertEqual(storage.CHANGE_COUNTER['other_sequence_entries'], 'keep_with_their_owning_side')
            counter = storage.CHANGE_COUNTER
            self.assertEqual(conn.execute('SELECT ' + counter['column'] + ' FROM ' + counter['table'] +
                                          ' WHERE name=?', (counter['name'],)).fetchone(), (head,))
            self.assertEqual(bridge.changes(head)['cursor'], head)
            self.assertTrue(bridge.changes(0)['gap'])


if __name__ == '__main__':
    unittest.main()
