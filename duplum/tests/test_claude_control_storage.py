"""Control storage keeps the adapter's original reads, writes and bindings."""
import os
from contextlib import nullcontext
import sqlite3
import tempfile
import threading
from types import SimpleNamespace
import unittest
from unittest.mock import patch
import uuid

from duplum import claude_delivery as adapter
from duplum import delivery_records, peer_bridge

# Original statements at this extraction boundary; opaque values pin positions.
CONTROL_OPERATIONS = (
('claude_delete_expired_pairs', 'DELETE FROM claude_mod_pairs WHERE expires<=?', 1),
('claude_delete_expired_setup_codes', 'DELETE FROM claude_mod_setup_codes WHERE expires<=?', 1),
('claude_delete_expired_reservations', 'DELETE FROM claude_mod_reservations WHERE created<=?', 1),
('claude_set_receipt_only', 'UPDATE claude_mod_enrollments SET receipt_only=? WHERE id=?', 2),
('claude_revoke_grants', 'UPDATE claude_mod_grants SET active=0', 0),
('claude_revoke_derived_enrollments', 'UPDATE claude_mod_enrollments SET active=0,generation=NULL,last_seen=0 WHERE grant_id IS NOT NULL', 0),
('claude_delete_setup_codes', 'DELETE FROM claude_mod_setup_codes', 0),
('claude_insert_grant', 'INSERT INTO claude_mod_grants (id,token_hash,created,active,peer_receive) VALUES (?,?,?,1,?)', 4),
('claude_store_decision', 'INSERT OR REPLACE INTO claude_mod_decisions (agent,latest_seq,opted_out,opted_out_seq) VALUES (?,?,?,?)', 4),
('claude_set_issued', 'UPDATE claude_mod_decision_counter SET issued=? WHERE id=1', 1),
('claude_set_decision_seq', 'UPDATE claude_mod_enrollments SET decision_seq=? WHERE id=?', 2),
('claude_deactivate_agent', 'UPDATE claude_mod_enrollments SET active=0,generation=NULL WHERE agent=?', 1),
('claude_insert_manual_enrollment', 'INSERT INTO claude_mod_enrollments (id,token_hash,agent,project,generation,last_seen,active,decision_seq) VALUES (?,?,?,?,?,?,1,?)', 7),
('claude_delete_pair', 'DELETE FROM claude_mod_pairs WHERE code_hash=?', 1),
('claude_expire_generation', 'UPDATE claude_mod_enrollments SET generation=NULL WHERE id=?', 1),
('claude_delete_agent_pairs', 'DELETE FROM claude_mod_pairs WHERE agent=?', 1),
('claude_insert_pair', 'INSERT INTO claude_mod_pairs (code_hash,agent,project,expires,decision_seq) VALUES (?,?,?,?,?)', 5),
('claude_insert_setup_code', 'INSERT INTO claude_mod_setup_codes (code_hash,expires,peer_receive) VALUES (?,?,?)', 3),
('claude_insert_reservation', 'INSERT INTO claude_mod_reservations (command_id,seq,created) VALUES (?,?,?)', 3),
('claude_trim_reservations', 'DELETE FROM claude_mod_reservations WHERE command_id IN (SELECT command_id FROM claude_mod_reservations ORDER BY created DESC, seq DESC LIMIT -1 OFFSET ?)', 1),
('claude_clear_connection', 'UPDATE claude_mod_enrollments SET generation=NULL,last_seen=0 WHERE id=?', 1),
('claude_deactivate_enrollment', 'UPDATE claude_mod_enrollments SET active=0,generation=NULL WHERE id=?', 1),
('claude_insert_derived_enrollment', 'INSERT INTO claude_mod_enrollments\n                (id,token_hash,agent,project,generation,last_seen,active,grant_id,client_id,connection_seq,peer_protocol,reply_notice_protocol,lifecycle_protocol,peer_envelope_limit,release_protocol)\n                VALUES (?,?,?,?,?,?,1,?,?,?,?,?,?,?,?)', 14),
('claude_peer_target', 'SELECT target FROM shared_bridge_requests WHERE transport_id=?', 1),
('claude_expired_connections', 'SELECT id FROM claude_mod_enrollments WHERE generation IS NOT NULL AND last_seen<?', 1),
('claude_enrollment', 'SELECT id,agent,project,generation,last_seen,active,grant_id,client_id,connection_seq,peer_protocol,reply_notice_protocol,lifecycle_protocol,peer_envelope_limit,receipt_only,decision_seq,release_protocol FROM claude_mod_enrollments WHERE id=?', 1),
('claude_active_derived_ids', 'SELECT id FROM claude_mod_enrollments WHERE active=1 AND grant_id IS NOT NULL', 0),
('claude_setup_code', 'SELECT expires,peer_receive FROM claude_mod_setup_codes WHERE code_hash=?', 1),
('claude_decision', 'SELECT latest_seq,opted_out,opted_out_seq FROM claude_mod_decisions WHERE agent=?', 1),
('claude_active_agent_enrollments', 'SELECT id FROM claude_mod_enrollments WHERE agent=? AND active=1', 1),
('claude_agent_by_token', 'SELECT agent FROM claude_mod_enrollments WHERE active=1 AND token_hash=?', 1),
('claude_registration_grant', 'SELECT id,token_hash FROM claude_mod_grants WHERE active=1 AND token_hash=?', 1),
('claude_update_registration', 'UPDATE claude_mod_enrollments SET generation=?,client_id=?,connection_seq=?,last_seen=?,peer_protocol=?,reply_notice_protocol=?,lifecycle_protocol=?,peer_envelope_limit=?,release_protocol=? WHERE id=?', 10),
('claude_enrollment_by_token', 'SELECT id,token_hash FROM claude_mod_enrollments WHERE active=1 AND token_hash=?', 1),
('claude_pair', 'SELECT agent,project,expires,decision_seq FROM claude_mod_pairs WHERE code_hash=?', 1),
('claude_main_enrollment_id', 'SELECT id FROM main.claude_mod_enrollments WHERE agent=? AND active=1', 1),
('claude_main_grant_active', 'SELECT 1 FROM main.claude_mod_grants WHERE id=? AND active=1', 1),
('claude_reconnect', 'UPDATE claude_mod_enrollments SET generation=?,last_seen=?,decision_seq=? WHERE id=?', 4),
('claude_setup_presence', 'SELECT 1 FROM claude_mod_grants WHERE active=1 UNION ALL SELECT 1 FROM claude_mod_enrollments WHERE active=1 LIMIT 1', 0),
('claude_active_grant_receive', 'SELECT peer_receive FROM claude_mod_grants WHERE active=1', 0),
('claude_connected_derived_ids', 'SELECT id FROM claude_mod_enrollments WHERE active=1 AND grant_id IS NOT NULL AND generation IS NOT NULL', 0),
('claude_issued', 'SELECT issued FROM claude_mod_decision_counter WHERE id=1', 0),
('claude_command_reservation', 'SELECT seq FROM claude_mod_reservations WHERE command_id=?', 1),
('claude_grant_by_token', 'SELECT id FROM claude_mod_grants WHERE active=1 AND token_hash=?', 1),
('claude_set_project', 'UPDATE claude_mod_enrollments SET project=? WHERE id=?', 2),
('claude_grant_peer_receive', 'SELECT peer_receive FROM claude_mod_grants WHERE id=? AND active=1', 1),
('claude_active_enrollment_count', 'SELECT COUNT(*) FROM claude_mod_enrollments WHERE active=1', 0),
('claude_derived_project', 'SELECT project FROM claude_mod_enrollments WHERE agent=? AND active=1 AND grant_id IS NOT NULL', 1),
('claude_pair_count', 'SELECT COUNT(*) FROM claude_mod_pairs', 0),
('claude_setup_code_count', 'SELECT COUNT(*) FROM claude_mod_setup_codes', 0),
('claude_any_active_grant', 'SELECT 1 FROM claude_mod_grants WHERE active=1 LIMIT 1', 0),
('claude_recent_connected', 'SELECT 1 FROM claude_mod_enrollments WHERE active=1 AND generation IS NOT NULL AND receipt_only=0 AND last_seen>?', 1),
('claude_grant_active', 'SELECT 1 FROM claude_mod_grants WHERE id=? AND active=1', 1),
)


class ControlStatementCases(unittest.TestCase):
    def test_every_named_control_operation_preserves_sql_bindings_and_raw_cursor(self):
        calls, cursor = [], object()
        class Connection:
            def execute(self, *args):
                calls.append(args)
                return cursor
            def commit(self):
                raise AssertionError('The caller owns commit.')
            def rollback(self):
                raise AssertionError('The caller owns rollback.')
        view = delivery_records.DeliveryRecords._borrowed(Connection())
        for name, sql, arity in CONTROL_OPERATIONS:
            values = tuple(b'opaque\x00-' + bytes((index + 1,)) for index in range(arity))
            with self.subTest(operation=name):
                calls.clear()
                self.assertIs(getattr(view, name)(*values), cursor)
                self.assertEqual(calls, [(sql, values) if arity else (sql,)])

    def test_every_named_control_operation_propagates_the_same_database_error(self):
        failure = sqlite3.OperationalError('Fictional database failure.')
        class Connection:
            def execute(self, *args):
                raise failure
            def commit(self):
                raise AssertionError('No commit on failure.')
            def rollback(self):
                raise AssertionError('No rollback on failure.')
        view = delivery_records.DeliveryRecords._borrowed(Connection())
        for name, sql, arity in CONTROL_OPERATIONS:
            with self.subTest(operation=name), self.assertRaises(sqlite3.OperationalError) as caught:
                getattr(view, name)(*tuple(range(arity)))
            self.assertIs(caught.exception, failure)


class Connection(sqlite3.Connection):
    execute_error = None
    execute_prefix = None
    def execute(self, sql, parameters=()):
        if self.execute_error is not None and sql.startswith(self.execute_prefix):
            raise self.execute_error
        return super().execute(sql, parameters)


class Requests:
    mode = 'shared'

    def __init__(self):
        self.items = {}
        self.writes = []
    def rows(self):
        return [dict(row) for row in self.items.values()]
    def put(self, row):
        self.writes.append(dict(row))
        self.items[row['request_id']] = dict(row)


class ControlAdapterCases(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.project = os.path.realpath(self.temp.name)
        self.db = sqlite3.connect(':memory:', factory=Connection)
        self.addCleanup(self.db.close)
        peer_bridge.shared_schema(self.db)
        self.requests = Requests()
        self.mount = None
        attachments = SimpleNamespace(mount=lambda: self.mount,
                                      bind=lambda value: setattr(self, 'mount', value), busy=lambda agent: False)
        self.store = SimpleNamespace(db=self.db, lock=threading.RLock(), requests=self.requests,
                                     worker_failed=False, attachments=attachments,
                                     reservation=SimpleNamespace(host_scope=nullcontext))
        self.mod = adapter.ClaudeMod(self.store)
        self.sid = str(uuid.uuid4())
        self.agent = 'c:' + self.sid
        self.item = dict(runtime='Claude', cwd=self.project, name='Fictional chat')
        self.agents = {self.agent: self.item}
        self.clock = patch.object(adapter.time, 'time', return_value=1_700_000_000.25)
        self.clock.start()
        self.addCleanup(self.clock.stop)
        self.now = adapter.time.time()

    def rows(self, table):
        return self.db.execute('SELECT * FROM ' + table).fetchall()

    def manual(self):
        pairing = self.mod.pair(self.agent, self.agents, 1234)
        result = self.mod.call('enroll', dict(code=pairing['pair_code'], native_id=self.sid,
                                            project=self.project), agents=self.agents)
        return result, self.mod.get(result['enrollment_id'])

    def automatic(self, *, peer_receive=True, protocol=1):
        setup = self.mod.setup_code(1234, peer_receive=peer_receive)
        grant = self.mod.call('setup', dict(code=setup['pair_code']), port=1234)
        data = dict(native_id=self.sid, project=self.project, client_id=str(uuid.uuid4()), connection_seq=1,
                    peer_protocol=protocol, lifecycle_protocol=2, peer_envelope_limit=100000,
                    reply_notice_protocol=1, release_protocol=1)
        registered = self.mod.call('register', data, grant['grant'], agents=self.agents)
        return grant, data, registered, self.mod.get(registered['enrollment_id'])

    def test_pair_enroll_connect_and_disconnect_use_the_named_control_operations(self):
        original = delivery_records.DeliveryRecords.claude_insert_manual_enrollment
        seen = []
        def insertion(view, *values):
            seen.append(values)
            return original(view, *values)
        with patch.object(delivery_records.DeliveryRecords, 'claude_insert_manual_enrollment', insertion):
            result, entry = self.manual()
        self.assertEqual(len(seen), 1)
        self.assertEqual(seen[0][0], result['enrollment_id'])
        self.assertEqual(self.rows('claude_mod_pairs'), [])
        self.assertEqual(entry['agent'], self.agent)
        self.assertEqual(self.mod.authenticate(result['token']), entry)
        self.assertEqual(self.mod.active_entry(self.agent), entry)
        connected = self.mod.call('connect', dict(native_id=self.sid, project=self.project),
                                  result['token'], agents=self.agents)
        current = self.mod.get(result['enrollment_id'])
        self.assertNotEqual(current['generation'], entry['generation'])
        self.assertEqual(connected['generation'], current['generation'])
        self.assertEqual(self.mod.call('disconnect', dict(native_id=self.sid, generation=current['generation']),
                                      result['token'], agents=self.agents), {'disconnected': True})
        self.assertIsNone(self.mod.get(entry['id'])['generation'])
        self.assertFalse(self.mod.any_ready())

    def test_setup_registration_readiness_and_revoke_use_the_real_control_records(self):
        self.assertFalse(self.mod.setup_present())
        self.assertEqual(self.mod.setup_status(), dict(version=1, authorized=False, connected_chats=0, peer_receive=False))
        grant, data, result, entry = self.automatic()
        self.assertTrue(self.mod.setup_present())
        self.assertEqual(self.mod.registration_access(data, grant['grant'])[0], entry['grant_id'])
        self.assertEqual(self.mod.authenticate(result['token']), entry)
        self.assertEqual(self.mod.setup_status(), dict(version=1, authorized=True, connected_chats=1, peer_receive=True))
        self.assertEqual(self.mod.capability(self.agent, self.item)[:2], (True, entry))
        self.assertEqual(self.mod.peer_capability(self.agent, self.item)[:2], (True, entry))
        self.assertTrue(self.mod.any_ready())
        self.assertEqual(self.mod.attachment_entry(self.agent, self.item), entry)
        self.assertEqual(self.mod.revoke(), dict(version=1, revoked=True))
        self.assertFalse(self.mod.setup_present())
        self.assertFalse(self.mod.get(entry['id'])['active'])
        self.assertEqual(self.rows('claude_mod_setup_codes'), [])

    def test_registration_reconnect_preserves_protocol_fields_and_refuses_stale_episode(self):
        grant, data, first, old = self.automatic()
        later = dict(data, connection_seq=2, peer_protocol=0, reply_notice_protocol=0,
                     lifecycle_protocol=0, peer_envelope_limit=4000, release_protocol=0)
        result = self.mod.call('register', later, grant['grant'], agents=self.agents)
        new = self.mod.get(result['enrollment_id'])
        self.assertEqual(new['id'], old['id'])
        self.assertNotEqual(new['generation'], old['generation'])
        self.assertEqual(tuple(new[name] for name in ('client_id','connection_seq','peer_protocol',
                         'reply_notice_protocol','lifecycle_protocol','peer_envelope_limit','release_protocol')),
                         (later['client_id'],2,0,0,0,4000,0))
        unchanged = self.rows('claude_mod_enrollments')
        with self.assertRaises(adapter.ModError) as caught:
            self.mod.call('register', data, grant['grant'], agents=self.agents)
        self.assertEqual(caught.exception.code, 'stale_connection')
        self.assertEqual(self.rows('claude_mod_enrollments'), unchanged)

    def test_owner_tickets_recover_repeat_and_keep_the_original_order(self):
        result, entry = self.manual()
        command = str(uuid.uuid4()) + ':1'
        request = dict(reserve=True, command_id=command)
        reserved = self.mod.call('decision', request, result['token'])
        self.assertEqual(self.mod.call('decision', dict(request, recover=True), result['token']), reserved)
        self.assertEqual(self.mod.call('decision', request, result['token']), reserved)
        issued = self.mod._issued()
        self.assertEqual(issued, reserved['decision_seq'])
        chosen = self.mod.call('decision', dict(native_id=self.sid, opted_out=True,
                                              decision_seq=issued), result['token'])
        self.assertTrue(chosen['opted_out'])
        self.assertEqual(self.mod._decision(self.agent), (issued, True, issued))
        self.assertTrue(self.mod.call('decision', dict(native_id=self.sid, query=True), result['token'])['opted_out'])
        self.assertIsNone(self.mod.get(entry['id'])['generation'])
        with self.assertRaises(adapter.ModError) as caught:
            self.mod.call('decision', dict(reserve=True, command_id=str(uuid.uuid4())+':2', recover=True), result['token'])
        self.assertEqual(caught.exception.code, 'not_reserved')
        self.assertEqual(self.mod._issued(), issued)

    def test_exact_expiry_and_lease_boundaries_and_reservation_trim_are_preserved(self):
        result, entry = self.manual()
        self.db.execute('INSERT INTO claude_mod_pairs VALUES (?,?,?,?,?)', ('before','other','p',self.now-1,0))
        self.db.execute('INSERT INTO claude_mod_pairs VALUES (?,?,?,?,?)', ('equal','other','p',self.now,0))
        self.db.execute('INSERT INTO claude_mod_pairs VALUES (?,?,?,?,?)', ('after','other','p',self.now+1,0))
        self.db.execute('INSERT INTO claude_mod_setup_codes VALUES (?,?,?)', ('equal',self.now,0))
        self.db.execute('INSERT INTO claude_mod_setup_codes VALUES (?,?,?)', ('after',self.now+1,0))
        self.db.execute('INSERT INTO claude_mod_reservations VALUES (?,?,?)', ('equal',1,self.now-adapter.RESERVATION_TTL))
        self.db.execute('INSERT INTO claude_mod_reservations VALUES (?,?,?)', ('after',2,self.now-adapter.RESERVATION_TTL+1))
        self.db.execute('UPDATE claude_mod_enrollments SET last_seen=? WHERE id=?', (self.now-adapter.LEASE,entry['id']))
        self.mod.maintain()
        self.assertEqual(self.db.execute('SELECT code_hash FROM claude_mod_pairs').fetchall(), [('after',)])
        self.assertEqual(self.db.execute('SELECT code_hash FROM claude_mod_setup_codes').fetchall(), [('after',)])
        self.assertEqual(self.db.execute('SELECT command_id FROM claude_mod_reservations').fetchall(), [('after',)])
        self.assertIsNotNone(self.mod.get(entry['id'])['generation'])  # maintenance uses strict <
        self.assertFalse(self.mod.any_ready())                        # readiness uses strict >
        self.db.execute('UPDATE claude_mod_enrollments SET last_seen=? WHERE id=?', (self.now-adapter.LEASE-0.01,entry['id']))
        self.mod.maintain()
        self.assertIsNone(self.mod.get(entry['id'])['generation'])
        with patch.object(adapter, 'RESERVATION_LIMIT', 2):
            first = self.mod.reserve('command-a')
            second = self.mod.reserve('command-b')
            third = self.mod.reserve('command-c')
        kept = self.db.execute('SELECT command_id,seq FROM claude_mod_reservations ORDER BY seq').fetchall()
        self.assertEqual(kept, [('command-b',second),('command-c',third)])
        self.assertLess(first, second)

    def test_maintenance_keeps_the_request_and_progress_callback_order(self):
        result, entry = self.manual()
        source = dict(request_id='ordinary', transport=adapter.TRANSPORT, origin='owner', agent=self.agent,
                      state='sending', created=self.now-adapter.TTL, launched=False, mod_enrollment=entry['id'])
        self.requests.items[source['request_id']] = source
        order = []
        real_put = self.requests.put
        def put(row):
            order.append('put')
            real_put(row)
        with patch.object(adapter.peer_lifecycle, 'reconcile', side_effect=lambda *a,**k: order.append('reconcile')), \
                patch.object(self.requests, 'put', side_effect=put), \
                patch.object(adapter.peer_progress, 'ensure', side_effect=lambda *a,**k: order.append('progress')):
            self.mod.maintain()
        saved = self.requests.items['ordinary']
        self.assertEqual(saved['state'], 'failed')
        self.assertEqual(order, ['reconcile','put','progress'])
        self.assertEqual(saved['created'], source['created'])

    def test_owner_and_peer_readiness_keep_distinct_grant_rules_and_receipt_only(self):
        grant, data, result, entry = self.automatic(peer_receive=False)
        self.assertEqual(self.mod.readiness_cause(self.agent, entry, self.item), '')
        self.assertEqual(self.mod.readiness_cause(self.agent, entry, self.item, peer=True), 'receiving_off')
        self.mod._receipt_only(entry['id'], True)
        entry = self.mod.get(entry['id'])
        self.assertEqual(self.mod.readiness_cause(self.agent, entry, self.item), 'receipt_only')
        self.assertIsNone(self.mod.attachment_entry(self.agent, self.item))
        self.db.execute('UPDATE claude_mod_grants SET active=0')
        self.assertIsNone(self.mod.attachment_entry(self.agent, self.item))
        self.assertEqual(self.mod.readiness_cause(self.agent, None), 'not_set_up')
        self.assertEqual(self.mod.readiness_cause(self.agent, None, peer=True), 'unverified')

    def test_peer_row_requires_the_exact_shared_target_and_mutable_shape(self):
        row = dict(request_id='transport-id', origin='peer', bridge_version=2, runtime='claude',
                   transport=adapter.TRANSPORT, agent=self.agent, mod_project=self.project,
                   target_project=self.project, mod_enrollment=str(uuid.uuid4()))
        self.db.execute('INSERT INTO shared_bridge_requests VALUES (?,?,?,?,?,?,?,?,?)',
                        ('client-id','other-target','{}','hash','transport-id','credential',self.now,None,'preview'))
        self.assertFalse(self.mod.peer_row(row))
        self.db.execute('UPDATE shared_bridge_requests SET target=?', (self.agent,))
        self.assertTrue(self.mod.peer_row(row))
        for key, value in (('origin','owner'),('bridge_version',1),('runtime','codex'),
                           ('transport','other'),('target_project','other'),('mod_enrollment','invalid')):
            with self.subTest(field=key):
                self.assertFalse(self.mod.peer_row(dict(row, **{key:value})))
        self.assertFalse(self.mod.peer_row(dict(row, request_id='absent')))

    def test_failed_control_write_rolls_back_the_existing_context_with_error_identity(self):
        first = self.mod.setup_code(1234)
        self.db.execute('INSERT INTO claude_mod_grants VALUES (?,?,?,?,?)', ('old','old-hash',self.now,1,0))
        self.db.commit()
        failure = sqlite3.OperationalError('Fictional grant insertion failure.')
        self.db.execute_prefix = 'INSERT INTO claude_mod_grants'
        self.db.execute_error = failure
        try:
            with self.assertRaises(sqlite3.OperationalError) as caught:
                self.mod.call('setup', dict(code=first['pair_code']), port=1234)
        finally:
            self.db.execute_error = None
        self.assertIs(caught.exception, failure)
        self.assertEqual(self.db.execute('SELECT active FROM claude_mod_grants WHERE id=?', ('old',)).fetchone(), (1,))
        self.assertIsNotNone(self.db.execute('SELECT 1 FROM claude_mod_setup_codes WHERE code_hash=?',
                                            (adapter.digest(first['pair_code']),)).fetchone())
        self.assertFalse(self.db.in_transaction)

    def test_named_controls_preserve_the_callers_transaction_and_exact_rollback(self):
        view = delivery_records.DeliveryRecords._borrowed(self.db)
        self.db.execute('BEGIN')
        view.claude_insert_pair('hash', self.agent, self.project, self.now, 0)
        view.claude_store_decision(self.agent, 1, 1, 1)
        self.assertTrue(self.db.in_transaction)
        self.db.rollback()
        self.assertEqual(self.rows('claude_mod_pairs'), [])
        self.assertEqual(self.mod._decision(self.agent), (0,False,0))

    def test_old_get_and_issued_replacements_and_named_get_still_reach_real_callers(self):
        result, entry = self.manual()
        marker = dict(entry, project='Fictional retained project')
        with patch.object(self.mod, 'get', return_value=marker) as get:
            self.assertIs(self.mod.active_entry(self.agent), marker)
            get.assert_called_once_with(entry['id'])
        prior = self.mod._issued()
        with patch.object(self.mod, '_issued', return_value=prior+10):
            seq = self.mod.reserve()
        self.assertEqual(seq, prior+11)
        original = delivery_records.DeliveryRecords.claude_enrollment
        seen = []
        def read(view, ident):
            seen.append(ident)
            return original(view, ident)
        with patch.object(delivery_records.DeliveryRecords, 'claude_enrollment', read):
            self.assertEqual(self.mod.authenticate(result['token']), self.mod.get(entry['id']))
        self.assertEqual(seen, [entry['id'],entry['id']])


if __name__ == '__main__':
    unittest.main()
