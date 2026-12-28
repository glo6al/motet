"""Read-only move decisions on fabricated authority, without host imports."""
from contextlib import contextmanager, nullcontext
import json
import sqlite3
import threading
import unittest
import uuid

from duplum import move_preflight as move, namespace, peer_bridge, peer_inbox, peer_lifecycle, peer_reply_delivery
from duplum import storage
def prepared(**changes):
    row = dict(request_id='11111111-1111-4111-8111-111111111111',
        agent='x:22222222-2222-4222-8222-222222222222', name='Fictional', question='Fictional question',
        author='owner', envelope='Fictional envelope', created=1000.0, state='sending', launched=False,
        reply='', error='', runtime='codex', path='/fictional/record.jsonl', device=1, inode=2, cursor=0)
    row.update(changes)
    return row



def uid():
    return str(uuid.uuid4())


@contextmanager
def records():
    db = sqlite3.connect(':memory:', check_same_thread=False)
    try:
        peer_bridge.shared_schema(db)
        peer_inbox.schema(db)
        peer_reply_delivery.create_schema(db)
        db.execute('CREATE TABLE antigravity_message_claims (id TEXT PRIMARY KEY,token TEXT NOT NULL,result TEXT)')
        db.execute(namespace.FOREIGN_SQL)
        db.execute('CREATE TABLE controls (id TEXT PRIMARY KEY,data TEXT NOT NULL)')
        db.execute('CREATE TABLE expired_controls (id TEXT PRIMARY KEY)')
        db.execute('CREATE TABLE asks (id TEXT PRIMARY KEY,user_text TEXT NOT NULL,created REAL NOT NULL,decision TEXT)')
        db.execute('CREATE TABLE request_fulfillments (request_id TEXT PRIMARY KEY,control_request_id TEXT NOT NULL,confirmed_at REAL NOT NULL)')
        present = {row[0] for row in db.execute("SELECT name FROM sqlite_master WHERE type='table'")}
        for table in storage.BRIDGE_TABLES - present:
            db.execute('CREATE TABLE ' + table + ' (fixture INTEGER)')
        db.commit()
        yield db, threading.RLock()
    finally:
        db.close()


class QuietTests(unittest.TestCase):
    def reader(self, db):
        return lambda kinds: getattr(self, 'supplied_facts', move.HostFacts({}, 0, 0, 0, frozenset()))

    def check(self, db, lock):
        with move.inspection_window(db, lock, nullcontext()) as token:
            result = move.quiet_check(db, token, payload_sql='0', host_reader=self.reader(db))
        self.assertTrue(set(dict(result.reasons)) <= move.REASONS)
        return dict(result.reasons)

    def seed(self, db, row):
        db.execute('INSERT INTO requests VALUES (?,?)', (row['request_id'], json.dumps(row)))
        db.commit()

    def test_host_counts_and_protected_membership_are_distinct_inputs(self):
        for index, code in ((1, 'owner_intent_pending'), (2, 'owner_copy_admitting'), (3, 'retry_reserved')):
            with self.subTest(code=code), records() as (db, lock):
                values = [{}, 0, 0, 0, frozenset()]
                values[index] = 2
                self.supplied_facts = move.HostFacts(*values)
                self.assertEqual(self.check(db, lock), {code: 2})
        with records() as (db, lock):
            ident = uid()
            db.execute('INSERT INTO peer_reply_admissions VALUES (?,?)', (ident, 'fictional')); db.commit()
            self.supplied_facts = move.HostFacts({}, 0, 0, 0, frozenset({ident}))
            self.assertEqual(self.check(db, lock), dict(cross_column_quarantine=1))

    def test_missing_or_invalid_host_facts_refuse(self):
        with records() as (db, lock), move.inspection_window(db, lock, nullcontext()) as token:
            valid = move.HostFacts({}, 0, 0, 0, frozenset())
            invalid = [None, tuple(valid), valid._replace(memberships=[]),
                       valid._replace(protected_ids=[]), valid._replace(protected_ids=frozenset({''}))]
            for field in ('pending_intents', 'admitting_copies', 'retry_reservations'):
                invalid.extend((valid._replace(**{field: True}), valid._replace(**{field: -1})))
            for memberships in ({'': frozenset({'source'})}, {'id': []}, {'id': frozenset()},
                                {'id': frozenset({None})}, {'id': frozenset({''})}):
                invalid.append(valid._replace(memberships=memberships))
            for reader in (None, *(lambda kinds, value=value: value for value in invalid)):
                self.assertEqual(move.quiet_check(db, token, payload_sql='0', host_reader=reader).reasons,
                                 (('could_not_read', 1),))

    def peer(self, db, *, state='queued', launched=True):
        row = prepared(origin='peer', bridge_version=2, state=state, launched=launched)
        db.execute('INSERT INTO shared_bridge_requests VALUES (?,?,?,?,?,?,?,?,?)',
                   (uid(), row['agent'], '{}', 'hash', row['request_id'], uid(), row['created'],
                    row['created'] if launched else None, 'Fictional preview'))
        peer_lifecycle.reconcile(db, row)
        db.commit()
        return row

    def test_empty_store_and_permanently_burned_reservation_are_quiet(self):
        with records() as (db, lock):
            self.assertEqual(self.check(db, lock), {})
            namespace.Namespace(db, lock).reserve(uid())
            self.assertEqual(self.check(db, lock), {})
            db.execute('DROP TABLE claude_mod_reservations')
            db.execute('CREATE TABLE claude_mod_reservations (command_id TEXT,seq INTEGER,created REAL)')
            db.execute('INSERT INTO claude_mod_reservations VALUES (?,1,1)', (uid(),)); db.commit()
            self.assertEqual(self.check(db, lock), {})

    def test_evidence_is_required_scoped_connection_bound_and_thread_bound(self):
        with records() as (db, lock), records() as (other, _):
            expected = move.QuietResult(False, (('could_not_establish', 1),))
            for invalid in (None, True, object(), move._Window()):
                self.assertEqual(move.quiet_check(db, invalid, payload_sql='0'), expected)
            with move.inspection_window(db, lock, nullcontext()) as token:
                self.assertTrue(lock._is_owned())
                self.assertEqual(move.quiet_check(other, token, payload_sql='0'), expected)
                result = []
                thread = threading.Thread(target=lambda: result.append(move.quiet_check(db, token, payload_sql='0')))
                thread.start(); thread.join(5)
                self.assertFalse(thread.is_alive())
                self.assertEqual(result, [expected])
                lock.release()
                try:
                    self.assertEqual(move.quiet_check(db, token, payload_sql='0'), expected)
                finally:
                    lock.acquire()
            self.assertEqual(move.quiet_check(db, token, payload_sql='0'), expected)
            with lock:
                self.assertEqual(move.quiet_check(db, token, payload_sql='0'), expected)

    def test_caller_transaction_is_refused_without_rollback_of_caller_work(self):
        with records() as (db, lock):
            with move.inspection_window(db, lock, nullcontext()) as token:
                db.execute('INSERT INTO expired_controls VALUES (?)', (uid(),))
                self.assertEqual(move.quiet_check(db, token, payload_sql='0').reasons, (('could_not_read', 1),))
                self.assertTrue(db.in_transaction)
                self.assertEqual(db.execute('SELECT COUNT(*) FROM expired_controls').fetchone()[0], 1)
                db.rollback()

    def test_closed_connection_is_unreadable_instead_of_quiet_or_an_exception(self):
        with records() as (db, lock), move.inspection_window(db, lock, nullcontext()) as token:
            db.close()
            self.assertEqual(move.quiet_check(db, token, payload_sql='0', host_reader=self.reader(db)).reasons,
                             (('could_not_read', 1),))

    def test_each_open_owner_state_and_unpublished_candidate_refuses(self):
        for state in ('sending', 'queued', 'awaiting_reply', 'unknown', 'expired', 'quarantined'):
            with self.subTest(state=state), records() as (db, lock):
                row = prepared(state=state, launched=state != 'sending')
                if state == 'quarantined':
                    row['candidate_reply'] = 'Fictional candidate'
                self.seed(db, row)
                self.assertEqual(self.check(db, lock).get('delivery_open'), 1)
                if state == 'quarantined':
                    self.assertEqual(self.check(db, lock).get('candidate_pending'), 1)

    def test_finished_owner_rows_and_real_peer_release_proof_override_unknown_payload(self):
        for row in (prepared(state='answered'), prepared(state='failed'),
                    prepared(state='unknown', launched=True, settled=True, capture_disposition='withheld')):
            with self.subTest(row=row['state']), records() as (db, lock):
                self.seed(db, row)
                self.assertEqual(self.check(db, lock), {})
        with records() as (db, lock):
            row = self.peer(db)
            self.seed(db, row)
            with db:
                peer_lifecycle.retire(db, row['request_id'], peer_lifecycle.RETIRE_REASON)
            self.assertEqual(self.check(db, lock), {})

    def test_lifecycle_without_payload_and_missing_execution_record_are_not_quiet(self):
        with records() as (db, lock):
            row = self.peer(db)
            self.assertEqual(self.check(db, lock).get('lifecycle_open'), 1)
            db.execute('DELETE FROM peer_execution'); db.commit()
            self.assertEqual(self.check(db, lock).get('lifecycle_open'), 1)

    def test_owed_receipt_survives_missing_payload(self):
        with records() as (db, lock):
            row = self.peer(db)
            record = peer_lifecycle.get(db, row['request_id'])
            self.assertTrue(peer_lifecycle.note_receipt_wait(record['evidence']))
            db.execute('UPDATE peer_execution SET evidence=?', (json.dumps(record['evidence']),)); db.commit()
            self.assertEqual(self.check(db, lock).get('receipt_owed'), 1)

    def test_retired_notice_with_unacknowledged_attempt_still_owes_receipt(self):
        with records() as (db, lock):
            db.execute('INSERT INTO peer_reply_deliveries VALUES (?,?,?,?,?,?,?)',
                       (uid(), uid(), 'failed', 1000, 1000, json.dumps(dict(attempted_at=999, attempt_id=uid())), 1))
            db.commit()
            self.assertEqual(self.check(db, lock).get('receipt_owed'), 1)

    def test_queued_and_claimed_inbox_without_payload_are_not_quiet(self):
        for state in ('queued', 'claimed'):
            with self.subTest(state=state), records() as (db, lock):
                db.execute('INSERT INTO peer_inbox_requests VALUES (?,?,?,?,?,?,?,?,?,?,?)',
                           (uid(), uid(), 'revision', 'hash', uid(), 1, 2, state, None, None, None))
                db.commit()
                self.assertEqual(self.check(db, lock).get('inbox_open'), 1)

    def test_plugin_open_claim_requires_retained_row_not_command_reservations(self):
        with records() as (db, lock):
            row = prepared(agent='c:' + uid(), runtime='claude', transport='claude_mod',
                           mod_enrollment=uid(), mod_project='/fictional', state='queued', launched=True)
            for key in ('path', 'device', 'inode', 'cursor'):
                row.pop(key)
            self.seed(db, row)
            self.assertEqual(self.check(db, lock).get('plugin_open'), 1)

    def test_antigravity_claim_without_payload_is_not_quiet_until_result(self):
        with records() as (db, lock):
            db.execute('INSERT INTO antigravity_message_claims VALUES (?,?,NULL)', (uid(), 'fictional'))
            db.commit()
            self.assertEqual(self.check(db, lock).get('antigravity_open'), 1)
            db.execute("UPDATE antigravity_message_claims SET result='accepted'"); db.commit()
            self.assertEqual(self.check(db, lock), {})



    def test_refused_classification_has_its_own_reason_and_leaks_no_content(self):
        with records() as (db, lock):
            db.execute('INSERT INTO requests VALUES (?,?)', (uid(), 'Fictional private details'))
            db.commit()
            self.assertEqual(self.check(db, lock), dict(classification_refused=1))

    def test_missing_required_tables_partial_optional_groups_and_damaged_records_fail_closed(self):
        for table in ('requests', 'peer_requests', 'shared_bridge_requests', 'peer_principals', 'peer_execution',
                      'peer_inbox_requests', 'peer_reply_deliveries', 'antigravity_message_claims',
                      'peer_execution_events', 'peer_reply_admissions'):
            with self.subTest(table=table), records() as (db, lock):
                db.execute('DROP TABLE ' + table); db.commit()
                self.assertEqual(self.check(db, lock), dict(could_not_read=1))
        with records() as (db, lock):
            db.execute('CREATE TABLE owner_admissions (id TEXT)'); db.commit()
            self.assertEqual(self.check(db, lock), dict(could_not_read=1))


    def test_missing_payload_or_credential_table_cannot_be_hidden_by_an_empty_ledger(self):
        for table in storage.BRIDGE_TABLES:
            with self.subTest(table=table), records() as (db, lock):
                db.execute('DROP TABLE ' + table); db.commit()
                self.assertEqual(self.check(db, lock), dict(could_not_read=1))

    def test_unreadable_authority_and_denied_read_refuse_without_contents(self):
        with records() as (db, lock):
            self.peer(db)
            db.execute('UPDATE peer_execution SET evidence=?', ('Fictional secret',)); db.commit()
            self.assertEqual(self.check(db, lock), dict(could_not_read=1))
            db.execute("UPDATE peer_execution SET execution='completed',capture='captured',evidence='[]'"); db.commit()
            self.assertEqual(self.check(db, lock), dict(could_not_read=1))
        with records() as (db, lock):
            db.set_authorizer(lambda action, *rest: sqlite3.SQLITE_DENY if action == sqlite3.SQLITE_READ
                              and rest[0] == 'peer_execution' else sqlite3.SQLITE_OK)
            try:
                self.assertEqual(self.check(db, lock), dict(could_not_read=1))
            finally:
                db.set_authorizer(None)

    def test_damaged_result_and_lifecycle_state_refuse_instead_of_guessing_finished(self):
        with records() as (db, lock):
            db.execute('INSERT INTO antigravity_message_claims VALUES (?,?,?)', (uid(), 'fictional', 'invented'))
            db.commit()
            self.assertEqual(self.check(db, lock), dict(could_not_read=1))
        for column, value in (('execution', 'invented'), ('capture', 'invented')):
            with self.subTest(column=column), records() as (db, lock):
                self.peer(db)
                db.execute('UPDATE peer_execution SET ' + column + '=?', (value,)); db.commit()
                self.assertEqual(self.check(db, lock), dict(could_not_read=1))

    def test_host_membership_requires_live_evidence_and_classifiable_rows(self):
        with records() as (db, lock):
            with self.assertRaises(move.PreflightUnavailable):
                move.host_kept_ids(db, None, payload_sql='0')
            with self.assertRaises(move.PreflightUnavailable):
                move.cross_column_ids(db, None)
            db.execute('INSERT INTO requests VALUES (?,?)', (uid(), '{}')); db.commit()
            with move.inspection_window(db, lock, nullcontext()) as token, self.assertRaises(move.PreflightUnavailable):
                move.host_kept_ids(db, token, payload_sql='0')


    def test_cross_column_guard_membership_without_payload_is_a_distinct_reason(self):
        self.assertEqual(namespace.BRIDGE_COLUMNS, (
            ('peer_requests', 'transport_id'), ('shared_bridge_requests', 'transport_id'),
            ('peer_execution', 'request_id'), ('peer_execution_events', 'request_id'),
            ('peer_reply_admissions', 'request_id')))
        for table, column in namespace.BRIDGE_COLUMNS:
            with self.subTest(table=table), records() as (db, lock):
                # Fabricated damaged legacy membership: no producer may create this now.
                db.execute('DROP TABLE ' + table)
                db.execute('CREATE TABLE ' + table + ' (' + column + ' TEXT)')
                ident = uid()
                db.execute('INSERT INTO ' + table + ' VALUES (?)', (ident,))
                for name in ('owner_attachment_links', 'owner_attachment_outcomes'):
                    db.execute('CREATE TABLE ' + name + ' (owner_request_id TEXT)')
                db.execute('CREATE TABLE owner_attachment_payload_permit (slot INTEGER)')
                db.execute('INSERT INTO owner_attachment_outcomes VALUES (?)', (ident,))
                db.commit()
                with move.inspection_window(db, lock, nullcontext()) as token:
                    self.assertEqual(move.cross_column_ids(db, token, protected_ids=frozenset({ident})), frozenset({ident}))



if __name__ == '__main__':
    unittest.main()
