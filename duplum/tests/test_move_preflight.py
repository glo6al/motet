"""Read-only move decisions on fabricated authority, without host imports."""
from contextlib import contextmanager, nullcontext
import json
from pathlib import Path
import sqlite3
from tempfile import TemporaryDirectory
import threading
import unittest
import uuid
from types import SimpleNamespace
from unittest.mock import patch

from duplum import move_preflight as move, namespace, peer_bridge, peer_inbox, peer_lifecycle, peer_reply_delivery
from duplum import storage
from duplum.protection import HostProtectionOperation
from duplum.put_back_wording import VerifiedBackup, quiet_refusal_lines, quiet_wait_class
from duplum.fold_back import FoldBackFrontierRefused, request_order


class FixtureProtection(HostProtectionOperation):
    """Only these fabricated records use the constant clear classification."""
    def classified_rows(self, db):
        return db.execute('SELECT id,CASE WHEN (0)=0 THEN data END,(0) FROM requests')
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
def records(path=':memory:'):
    db = sqlite3.connect(path, check_same_thread=False)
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
        lock = threading.RLock()
        with move._registered_store(db, lock, lambda: (db, lock)):
            yield db, lock
    finally:
        db.close()


class QuietTests(unittest.TestCase):
    def reader(self, db):
        return lambda kinds: getattr(self, 'supplied_facts', move.HostFacts({}, 0, 0, 0, frozenset()))

    def check(self, db, lock):
        with move.inspection_window(db, lock, nullcontext()) as token:
            result = move.quiet_check(db, token, payload_sql=FixtureProtection(), host_reader=self.reader(db))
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

    def put_back(self, db, lock):
        with move.inspection_window(db, lock, nullcontext()) as token:
            return move.put_back_quiet_check(db, token, payload_sql=FixtureProtection(),
                                            host_reader=self.reader(db))

    def test_put_back_keeps_other_open_work_when_carrying_both_refused_kinds(self):
        with records() as (db, lock):
            conflict, refused = uid(), uid()
            db.execute('INSERT INTO peer_reply_admissions VALUES (?,?)', (conflict, 'fictional'))
            db.execute('INSERT INTO requests VALUES (?,?)', (refused, 'Fictional unreadable payload'))
            db.commit()
            self.supplied_facts = move.HostFacts({}, 0, 0, 0, frozenset({conflict}))

            self.seed(db, prepared())
            self.assertEqual(self.check(db, lock), {'cross_column_quarantine': 1})
            result = self.put_back(db, lock)
            self.assertEqual(result, (False, (('delivery_open', 1),)))
            self.assertEqual(quiet_refusal_lines(result), (
                "Can't put the records back yet: something is still unfinished. "
                "Open Motet, let it finish, then try again.",))
            self.assertFalse(db.in_transaction)

            db.execute('DELETE FROM requests WHERE id=?', (prepared()['request_id'],))
            db.commit()
            self.assertEqual(self.put_back(db, lock), (True, ()))
            self.assertEqual(db.execute('SELECT data FROM requests WHERE id=?', (refused,)).fetchone(),
                             ('Fictional unreadable payload',))
            self.assertEqual(db.execute('SELECT request_id FROM peer_reply_admissions').fetchall(),
                             [(conflict,)])

    def test_named_fault_counts_survive_cross_column_refusal_without_reading_contents(self):
        with records() as (db, lock):
            conflict = uid()
            db.execute('INSERT INTO peer_reply_admissions VALUES (?,?)', (conflict, 'fictional'))
            db.executemany('INSERT INTO peer_inbox_requests VALUES (?,?,?,?,?,?,?,?,?,?,?)', (
                (uid(), uid(), 'revision', 'hash', uid(), 1, 2, state, None, None, None)
                for state in ('queued', 'claimed')))
            db.commit()
            self.supplied_facts = move.HostFacts({}, 0, 0, 0, frozenset({conflict}),
                                                 unreadable_intents=2, stranded_retries=1)
            self.seed(db, prepared())
            faults = dict(inbox_orphaned=2, intent_unreadable=2, retry_stranded=1)
            self.assertEqual(self.check(db, lock), dict(faults, cross_column_quarantine=1))
            result = self.put_back(db, lock)
            self.assertEqual(dict(result.reasons), dict(faults, delivery_open=1))
            self.assertEqual(quiet_wait_class(result), 'N')
            self.assertFalse(db.in_transaction)

    def test_put_back_splits_retained_deliveries_without_changing_move_answer(self):
        with records() as (db, lock):
            for state in ('unknown', 'expired', 'queued', 'answered'):
                self.seed(db, prepared(request_id=uid(), state=state, launched=True))
            self.assertEqual(self.check(db, lock), {'delivery_open': 3})
            self.assertEqual(self.put_back(db, lock),
                             (False, (('delivery_open', 1), ('delivery_retained', 2))))

    def test_put_back_separates_failed_reads_from_damaged_contents(self):
        with TemporaryDirectory() as directory, records(Path(directory) / 'records.db') as (db, lock):
            path = Path(directory) / 'records.db'
            failed = (False, (('check_failed', 1),))
            damaged = (False, (('damaged', 1),))
            self.assertEqual(move.put_back_quiet_check(db, payload_sql=FixtureProtection()), failed)
            before = path.read_bytes()
            for fault in ('database is busy', 'database is locked', 'disk I/O error'):
                with self.subTest(fault=fault), patch.object(move.MoveInspectionOperations,
                        'execution_ids', side_effect=sqlite3.OperationalError(fault)):
                    self.assertEqual(self.put_back(db, lock), failed)
                    self.assertEqual(self.check(db, lock), {'could_not_read': 1})
                    self.assertFalse(db.in_transaction)
                    self.assertEqual(path.read_bytes(), before)
            with move.inspection_window(db, lock, nullcontext()) as token:
                def failed_reader(kinds):
                    raise OSError('fictional read fault')
                self.assertEqual(move.put_back_quiet_check(db, token,
                    payload_sql=FixtureProtection(), host_reader=failed_reader), failed)
            self.assertEqual(path.read_bytes(), before)
            self.assertEqual(quiet_refusal_lines(move.QuietResult(*failed)), (
                "Can't put the records back yet: Duplum's records could not be checked just now. "
                "Nothing was changed. Run this again.",
                "If it keeps happening, running it again will not fix it. The way back is then to restore "
                "a backup made before the records moved. To see your backups:",
                'duplum storage backup --list'))
            self.notice(db, 'queued')
            db.execute("UPDATE peer_reply_deliveries SET data='fictional malformed JSON'")
            db.commit()
            before = path.read_bytes()
            result = self.put_back(db, lock)
            self.assertEqual(result, damaged)
            self.assertEqual(quiet_wait_class(result), 'N')
            self.assertEqual(self.check(db, lock), {'could_not_read': 1})
            self.assertFalse(db.in_transaction)
            self.assertEqual(path.read_bytes(), before)

    def test_put_back_names_a_duplicate_admission_even_without_a_payload(self):
        with records() as (db, lock):
            row = self.peer(db, state='answered')
            db.execute('INSERT INTO peer_requests VALUES (?,?,?,?,?,?,?)',
                       ('fictional', uid(), row['agent'], 'hash', row['request_id'], 1000, 1000))
            db.commit()
            before = tuple(db.iterdump())
            self.assertIn('lifecycle_open', self.check(db, lock))
            result = self.put_back(db, lock)
            self.assertEqual(result, (False, (('admission_conflict', 1),)))
            self.assertEqual(quiet_wait_class(result), 'N')
            self.assertEqual(tuple(db.iterdump()), before)

    def test_put_back_ignores_every_counter_for_a_carried_id(self):
        for carried in ('cross', 'refused'):
            with self.subTest(carried=carried), records() as (db, lock):
                row = self.peer(db, state='unknown')
                ident = row['request_id']
                protected = frozenset()
                if carried == 'cross':
                    self.seed(db, row)
                    protected = frozenset({ident})
                else:
                    db.execute('INSERT INTO requests VALUES (?,?)', (ident, 'fictional invalid body'))
                db.execute("UPDATE peer_execution SET execution='unknown fixture state'")
                db.execute('INSERT INTO antigravity_message_claims VALUES (?,?,?)',
                           (ident, 'fictional', 'unknown fixture result'))
                db.execute('INSERT INTO peer_inbox_requests VALUES (?,?,?,?,?,?,?,?,?,?,?)',
                           (ident, uid(), 'revision', 'hash', uid(), 1, 2, 'queued', None, None, None))
                self.notice(db, 'waiting_reply', request_id=ident)
                other = uid()
                reasons = ('owner_intent_pending', 'owner_copy_admitting', 'retry_reserved',
                           'intent_unreadable', 'retry_stranded')
                self.supplied_facts = move.HostFacts({}, 2, 1, 1, protected, 1, 1,
                    {ident: reasons, other: ('owner_intent_pending',)})
                before = tuple(db.iterdump())
                self.assertEqual(self.put_back(db, lock), (False, (('owner_intent_pending', 1),)))
                self.assertEqual(tuple(db.iterdump()), before)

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
                self.assertEqual(move.quiet_check(db, token, payload_sql=FixtureProtection(), host_reader=reader).reasons,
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
                self.assertEqual(move.quiet_check(db, invalid, payload_sql=FixtureProtection()), expected)
            with move.inspection_window(db, lock, nullcontext()) as token:
                self.assertTrue(lock._is_owned())
                self.assertEqual(move.quiet_check(other, token, payload_sql=FixtureProtection()), expected)
                result = []
                thread = threading.Thread(target=lambda: result.append(move.quiet_check(db, token, payload_sql=FixtureProtection())))
                thread.start(); thread.join(5)
                self.assertFalse(thread.is_alive())
                self.assertEqual(result, [expected])
                lock.release()
                try:
                    self.assertEqual(move.quiet_check(db, token, payload_sql=FixtureProtection()), expected)
                finally:
                    lock.acquire()
            self.assertEqual(move.quiet_check(db, token, payload_sql=FixtureProtection()), expected)
            with lock:
                self.assertEqual(move.quiet_check(db, token, payload_sql=FixtureProtection()), expected)

    def test_caller_transaction_is_refused_without_rollback_of_caller_work(self):
        with records() as (db, lock):
            with move.inspection_window(db, lock, nullcontext()) as token:
                db.execute('INSERT INTO expired_controls VALUES (?)', (uid(),))
                self.assertEqual(move.quiet_check(db, token, payload_sql=FixtureProtection()).reasons, (('could_not_read', 1),))
                self.assertTrue(db.in_transaction)
                self.assertEqual(db.execute('SELECT COUNT(*) FROM expired_controls').fetchone()[0], 1)
                db.rollback()

    def test_closed_connection_is_unreadable_instead_of_quiet_or_an_exception(self):
        with records() as (db, lock), move.inspection_window(db, lock, nullcontext()) as token:
            db.close()
            self.assertEqual(move.quiet_check(db, token, payload_sql=FixtureProtection(), host_reader=self.reader(db)).reasons,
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

    def test_only_retained_plugin_unusable_completion_can_gain_a_first_reply(self):
        row = prepared(transport='claude_mod', launched=True, execution_outcome='completed',
                       capture_disposition='unusable', state='unknown', settled=True)
        self.assertTrue(move._awaiting_usable_plugin_reply(row))
        for changes in (dict(transport='codex'), dict(launched=False),
                        dict(execution_outcome='dropped'), dict(capture_disposition='withheld'),
                        dict(capture_disposition='captured'), dict(capture_disposition='pending')):
            with self.subTest(changes=changes):
                self.assertFalse(move._awaiting_usable_plugin_reply(dict(row, **changes)))
        record = dict(execution='completed', capture='unusable')
        self.assertTrue(move._awaiting_usable_plugin_reply(row, record))
        for changes in (dict(execution='retired'), dict(execution='dropped'),
                        dict(capture='captured'), dict(capture='withheld')):
            with self.subTest(changes=changes):
                self.assertFalse(move._awaiting_usable_plugin_reply(row, dict(record, **changes)))
        self.assertFalse(move._awaiting_usable_plugin_reply(dict(row, capture_disposition='withheld'), record))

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
            self.notice(db, 'failed')
            self.assertEqual(self.check(db, lock).get('receipt_owed'), 1)

    def test_queued_and_claimed_inbox_without_payload_are_not_quiet(self):
        # Before its expiry an open entry with no payload is not quiet; past it, the inbox clean-up expires it
        # and the put-back check is quiet.
        for state in ('queued', 'claimed'):
            for now, removed in ((1, 0), (3, 1)):
                with self.subTest(state=state, now=now), records() as (db, lock):
                    db.execute('INSERT INTO peer_inbox_requests VALUES (?,?,?,?,?,?,?,?,?,?,?)',
                               (uid(), uid(), 'revision', 'hash', uid(), 1, 2, state, None, None, None))
                    db.commit()
                    with db:
                        self.assertEqual(peer_inbox.cleanup(db, now), removed)
                    if removed:
                        self.assertEqual(self.check(db, lock), {})
                        self.assertEqual(dict(self.put_back(db, lock).reasons), {})
                        self.assertEqual(db.execute('SELECT state FROM peer_inbox_requests').fetchone(), ('expired',))
                    else:
                        self.assertEqual(self.check(db, lock), {'inbox_orphaned': 1})
                        self.assertEqual(dict(self.put_back(db, lock).reasons), {'inbox_orphaned': 1})
                        self.assertEqual(db.execute('SELECT state FROM peer_inbox_requests').fetchone(), (state,))

    def test_plugin_open_claim_requires_retained_row_not_command_reservations(self):
        with records() as (db, lock):
            row = prepared(agent='c:' + uid(), runtime='claude', transport='claude_mod',
                           mod_enrollment=uid(), mod_project='/fictional', state='queued', launched=True)
            for key in ('path', 'device', 'inode', 'cursor'):
                row.pop(key)
            self.seed(db, row)
            self.assertEqual(self.check(db, lock).get('plugin_open'), 1)
            with db:
                db.execute('UPDATE requests SET data=? WHERE id=?',
                           (json.dumps(dict(row, state='unknown')), row['request_id']))
            self.assertEqual(dict(self.put_back(db, lock).reasons), {'delivery_retained': 1, 'plugin_open': 1})

    def test_antigravity_claim_without_retained_payload_is_finished(self):
        with records() as (db, lock):
            db.execute('INSERT INTO antigravity_message_claims VALUES (?,?,NULL)', (uid(), 'fictional'))
            db.commit()
            self.assertEqual(self.check(db, lock), {})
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
            self.assertEqual(self.check(db, lock), dict(could_not_establish=1))
        for column, value in (('execution', 'invented'), ('capture', 'invented')):
            with self.subTest(column=column), records() as (db, lock):
                self.peer(db)
                db.execute('UPDATE peer_execution SET ' + column + '=?', (value,)); db.commit()
                self.assertEqual(self.check(db, lock), dict(could_not_establish=1))

    def test_put_back_counts_unknown_lifecycle_and_native_results_with_other_work(self):
        cases = (
            ('execution', True, False),
            ('capture', True, False),
            ('execution', False, False),
            (None, False, True),
            ('capture', True, True),
        )
        for field, payload, native in cases:
            with self.subTest(field=field, payload=payload, native=native), records() as (db, lock):
                if field is not None:
                    peer = self.peer(db)
                    if payload:
                        self.seed(db, peer)
                    db.execute('UPDATE peer_execution SET ' + field + '=?', ('fictional unknown state',))
                if native:
                    db.execute('INSERT INTO antigravity_message_claims VALUES (?,?,?)',
                               (uid(), 'fictional', 'fictional unknown result'))
                db.commit()
                self.seed(db, prepared(request_id=uid(), state='queued'))
                self.supplied_facts = move.HostFacts({}, 1, 1, 0, frozenset())
                self.assertEqual(self.check(db, lock), {'could_not_establish': 1})
                result = self.put_back(db, lock)
                self.assertEqual(dict(result.reasons), {
                    'damaged': int(field is not None) + int(native),
                    'delivery_open': 1,
                    'owner_copy_admitting': 1,
                    'owner_intent_pending': 1,
                })
                self.assertFalse(result.quiet)
                self.assertFalse(db.in_transaction)

    def test_host_membership_requires_live_evidence_and_classifiable_rows(self):
        with records() as (db, lock):
            with self.assertRaises(move.PreflightUnavailable):
                move.host_kept_ids(db, None, payload_sql=FixtureProtection())
            with self.assertRaises(move.PreflightUnavailable):
                move.cross_column_ids(db, None)
            db.execute('INSERT INTO requests VALUES (?,?)', (uid(), '{}')); db.commit()
            with move.inspection_window(db, lock, nullcontext()) as token, self.assertRaises(move.PreflightUnavailable):
                move.host_kept_ids(db, token, payload_sql=FixtureProtection())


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



    def notice(self, db, state, **changes):
        row = dict(request_id=uid(), notice_id=uid(), hook_id=uid(), receipt_hash='a' * 64,
                   attempt_id=uid(), attempted_at=1000.0, mod_enrollment=uid(),
                   source=dict(project='/fictional', agent_id='c:' + uid()), state=state)
        row.update(changes)
        db.execute('INSERT INTO peer_reply_deliveries VALUES (?,?,?,?,?,?,0)',
                   (row['request_id'], row['notice_id'], state, 999.0, 999.0, json.dumps(row)))
        db.commit()
        return row

    def test_owner_admission_ids_share_the_cross_column_gate(self):
        for table in ('owner_admissions',):
            with self.subTest(table=table), records() as (db, lock):
                for name in move._OPTIONAL_BRIDGE:
                    db.execute('CREATE TABLE ' + name + ' (id TEXT)')
                ident = uid()
                db.execute('INSERT INTO ' + table + ' VALUES (?)', (ident,)); db.commit()
                self.supplied_facts = move.HostFacts({}, 0, 0, 0, frozenset({ident}))
                self.assertEqual(self.check(db, lock), dict(cross_column_quarantine=1))

    def test_an_unregistered_or_substitute_store_lock_cannot_issue_evidence(self):
        with records() as (db, lock):
            for substitute in (threading.RLock(), threading.Condition()):
                with self.subTest(substitute=type(substitute).__name__), self.assertRaises(move.PreflightUnavailable):
                    with move.inspection_window(db, substitute, nullcontext()):
                        self.fail('A foreign lock must not issue inspection evidence.')
        db = sqlite3.connect(':memory:')
        try:
            with self.assertRaises(move.PreflightUnavailable):
                with move.inspection_window(db, threading.RLock(), nullcontext()):
                    self.fail('An unregistered connection must not issue evidence.')
        finally:
            db.close()

    def test_replacing_the_store_connection_or_lock_invalidates_its_evidence(self):
        with records() as (db, lock):
            store = SimpleNamespace(db=db, lock=lock)
            with move._registered_store(db, lock, lambda: (store.db, store.lock)), move.inspection_window(db, lock, nullcontext()) as token:
                for field in ('db', 'lock'):
                    original = getattr(store, field)
                    try:
                        setattr(store, field, object())
                        self.assertEqual(move.quiet_check(db, token, payload_sql=FixtureProtection()).reasons,
                                         (('could_not_establish', 1),))
                    finally:
                        setattr(store, field, original)

    def test_an_existing_store_registration_cannot_be_rebound_to_another_lock(self):
        with records() as (db, lock), move.inspection_window(db, lock, nullcontext()) as token:
            other = threading.RLock()
            with self.assertRaises(move.PreflightUnavailable):
                with move._registered_store(db, other, lambda: (db, other)):
                    self.fail('The same connection must keep its registered store lock.')
            self.assertTrue(move._valid(db, token))

    def test_every_host_reader_exception_becomes_could_not_read(self):
        class ReaderStopped(BaseException):
            pass
        with records() as (db, lock), move.inspection_window(db, lock, nullcontext()) as token:
            for kind in (RuntimeError, SystemExit, KeyboardInterrupt, MemoryError, ReaderStopped):
                def reader(kinds):
                    raise kind('Fictional private content must not appear.')
                with self.subTest(kind=kind.__name__):
                    try:
                        result = move.quiet_check(db, token, payload_sql=FixtureProtection(), host_reader=reader)
                    except BaseException:
                        self.fail('A host reader exception escaped the check.')
                    self.assertEqual(result, move.QuietResult(False, (('could_not_read', 1),)))
                    self.assertFalse(db.in_transaction)

    def test_pending_capture_disposition_blocks_even_without_candidate_text(self):
        with records() as (db, lock):
            self.seed(db, prepared(state='answered', capture_disposition='pending'))
            self.assertEqual(self.check(db, lock), dict(candidate_pending=1))

    def test_reply_notice_json_must_be_an_object(self):
        with records() as (db, lock):
            self.notice(db, 'queued')
            for raw in ('[]', 'null', '1', '"Fictional"'):
                with self.subTest(raw=raw):
                    with self.assertRaises(move.PreflightUnavailable):
                        move._json(raw)
                    db.execute('UPDATE peer_reply_deliveries SET data=?', (raw,)); db.commit()
                    self.assertEqual(self.check(db, lock), dict(could_not_read=1))

    def test_unknown_notice_states_and_invalid_attempt_times_are_unestablished(self):
        with records() as (db, lock):
            self.notice(db, 'dispatching')
            db.execute("UPDATE peer_reply_deliveries SET state='queued'"); db.commit()
            self.assertEqual(self.check(db, lock), dict(could_not_establish=1))
        for state in ('Dispatching', 'claimed', '', 'invented'):
            with self.subTest(state=state), records() as (db, lock):
                self.notice(db, state)
                self.assertEqual(self.check(db, lock), dict(could_not_establish=1))
        for attempted in (0, -1, True, '1000', float('inf')):
            with self.subTest(attempted=attempted), records() as (db, lock):
                self.notice(db, 'failed', attempted_at=attempted)
                self.assertEqual(self.check(db, lock), dict(could_not_establish=1))

    def test_put_back_routes_unestablished_notice_by_what_retention_can_change(self):
        for edit, expected, after in (
            ({'state': 'failed'}, 'delivery_retained', {}),
            ({'state': 'Fictional unsupported state'}, 'damaged', {'damaged': 1}),
            ({'attempted_at': 'Fictional invalid time'}, 'damaged', {'damaged': 1}),
            ({'pruned': True, 'state': 'failed'}, 'damaged', {'damaged': 1}),
        ):
            with self.subTest(edit=edit), records() as (db, lock):
                row = self.notice(db, 'unknown')
                raw = dict(row, **{key: value for key, value in edit.items() if key != 'pruned'})
                db.execute('UPDATE peer_reply_deliveries SET data=?,pruned=?',
                           (json.dumps(raw), int(edit.get('pruned', False))))
                db.commit()
                result = self.put_back(db, lock)
                self.assertEqual(result.reasons, ((expected, 1),))
                self.assertEqual(self.check(db, lock), {'could_not_establish': 1})
                self.assertEqual(result.quiet, False)
                delivery = peer_reply_delivery.ReplyDelivery(SimpleNamespace(db=db, lock=lock))
                self.assertEqual(self.put_back(db, lock), result)
                with patch.object(peer_reply_delivery.time, 'time', return_value=999 + peer_bridge.RETENTION):
                    delivery.tick()
                self.assertEqual(self.put_back(db, lock), result)
                with patch.object(peer_reply_delivery.time, 'time', return_value=1000 + peer_bridge.RETENTION):
                    delivery.tick()
                self.assertEqual(dict(self.put_back(db, lock).reasons), after)

    def test_quiet_reason_census(self):
        # The source paths and exceptional cases are recorded in the 7a review.
        census = {
            'classification_refused': 'carried unchanged',
            'cross_column_quarantine': 'carried unchanged',
            'delivery_open': 'final outcome or stored release clock',
            'delivery_retained': 'final outcome if available, otherwise payload retention',
            'candidate_pending': 'capture, withheld capture, quarantine deadline, or payload retention',
            'lifecycle_open': 'verified terminal outcome or release; evidence can outlive the payload',
            'receipt_owed': 'acknowledgement, stored release clock, or notice retention',
            'inbox_open': 'reply or payload retention',
            'inbox_orphaned': 'no payload to receive or prune',
            'intent_unreadable': 'no identity to recover',
            'retry_stranded': 'settled refusal left no active retry to recover',
            'plugin_open': 'report, usable capture, or payload retention',
            'antigravity_open': 'report or payload retention',
            'owner_intent_pending': 'exact receipt settlement; its durable intent outlives retention',
            'owner_copy_admitting': 'receipt settlement or copy retention',
            'retry_reserved': 'receipt settlement; a failed rollback can leave a reserved ask',
            'could_not_read': 'missing or unreadable evidence needs intervention',
            'could_not_establish': 'durable invalid facts need intervention; proved notice retention is classified separately',
        }
        self.assertEqual(set(census), move.REASONS | {'delivery_retained'})
        time = {'delivery_retained', 'owner_copy_admitting'}
        never = {'could_not_read', 'could_not_establish', 'intent_unreadable', 'retry_stranded', 'inbox_orphaned'}
        for reason in set(census) - move._PUT_BACK_CARRIED:
            with self.subTest(reason=reason):
                expected = 'T' if reason in time else 'N' if reason in never else 'O'
                self.assertEqual(quiet_wait_class(move.QuietResult(False, ((reason, 1),))), expected)
        self.assertEqual({reason for reason, ending in census.items() if ending == 'carried unchanged'},
                         move._PUT_BACK_CARRIED)

    def test_put_back_refusal_wording_follows_checked_reasons(self):
        retained = move.QuietResult(False, (('delivery_retained', 1),))
        self.assertEqual(quiet_refusal_lines(retained), (
            "Can't put the records back yet: a recent message has no final result. "
            "It is kept for up to a day. After that, open Motet for a minute, close it, then try again.",))
        first = ("Can't put the records back: part of Duplum's records can't be read or checked. "
                 "Nothing was changed, and trying again later will not help.")
        backup = VerifiedBackup('fictional-backup', 'duplum storage restore fictional-backup')
        for cause in ('could_not_read', 'could_not_establish', 'damaged', 'admission_conflict', 'intent_unreadable',
                      'retry_stranded', 'inbox_orphaned'):
            with self.subTest(cause=cause):
                result = move.QuietResult(False, ((cause, 1), ('delivery_retained', 1)))
                self.assertEqual(quiet_refusal_lines(result, verified_backup=backup), (
                    first, "To have the records with Motet's again, restore the backup made before they moved. "
                    "Anything since the move is not in it.", 'That backup is in:', backup.folder,
                    'To restore it:', backup.restore_command))
                # The move-date file does not exist in 7a, so this is the complete fallback.
                self.assertEqual(quiet_refusal_lines(result), (
                    first, "To have the records with Motet's again, restore the newest backup you have from before they moved. "
                    "Anything since that backup is not in it.", 'To see your backups:',
                    'duplum storage backup --list'))
        self.assertEqual(quiet_refusal_lines(move.QuietResult(True, ())), ())

    def test_wait_priority_and_frontier_refusal(self):
        cases = (
            (('delivery_retained', 'plugin_open'), 'T'),
            (('owner_copy_admitting',), 'T'),
            (('delivery_retained', 'plugin_open', 'lifecycle_open'), 'O'),
            (('delivery_open', 'plugin_open'), 'O'),
            (('delivery_retained', 'plugin_open', 'lifecycle_open', 'inbox_orphaned'), 'N'),
        )
        for reasons, expected in cases:
            with self.subTest(reasons=reasons):
                result = move.QuietResult(False, tuple((reason, 1) for reason in reasons))
                self.assertEqual(quiet_wait_class(result), expected)
                opening = quiet_refusal_lines(result)[0]
                self.assertEqual(opening, {
                    'T': "Can't put the records back yet: a recent message has no final result. "
                         "It is kept for up to a day. After that, open Motet for a minute, close it, then try again.",
                    'O': "Can't put the records back yet: something is still unfinished. "
                         "Open Motet, let it finish, then try again.",
                    'N': "Can't put the records back: part of Duplum's records can't be read or checked. "
                         "Nothing was changed, and trying again later will not help.",
                }[expected])
        with self.assertRaises(FoldBackFrontierRefused) as refused:
            request_order((), (), owner_changes_frontier=2, frontier_verified=False, latest_owner_writes={})
        self.assertEqual(quiet_refusal_lines(refused.exception), quiet_refusal_lines(
                         move.QuietResult(False, (('could_not_establish', 1),))))

    def test_notice_startup_retirement_owes_receipt_until_retention_binds_it(self):
        with records() as (db, lock):
            row = self.notice(db, 'dispatching')
            self.assertEqual(self.check(db, lock), dict(receipt_owed=1))
            delivery = peer_reply_delivery.ReplyDelivery(SimpleNamespace(db=db, lock=lock))
            self.assertEqual(delivery.get(row['request_id'])['state'], 'unknown')
            self.assertEqual(self.check(db, lock), dict(receipt_owed=1))
            for method, args in ((delivery.prepare, (row['request_id'],)), (delivery.ready, (row,))):
                with self.assertRaises(peer_bridge.PeerError) as error:
                    method(*args)
                self.assertEqual(error.exception.status, 410)
                self.assertEqual(str(error.exception), peer_reply_delivery.RETIRED)
            with patch.object(peer_reply_delivery.time, 'time', return_value=1000 + peer_bridge.RETENTION + 1):
                delivery.tick()
            self.assertTrue(delivery.get(row['request_id'])['ack_binding'])
            self.assertEqual(self.check(db, lock), {})

    def test_retired_notice_can_still_take_each_acknowledgement_until_bound(self):
        for kind in ('submitted', 'dropped', 'unknown'):
            with self.subTest(kind=kind), records() as (db, lock):
                row = self.notice(db, 'dispatching')
                delivery = peer_reply_delivery.ReplyDelivery(SimpleNamespace(db=db, lock=lock))
                self.assertEqual(self.check(db, lock), dict(receipt_owed=1))
                entry = dict(id=row['mod_enrollment'], grant_id=None, project=row['source']['project'],
                             agent=row['source']['agent_id'])
                ack = dict(generation=uid(), native_id=uid(), request_id=row['notice_id'],
                           attempt_id=row['attempt_id'], kind=kind)
                result = delivery.event_in_transaction(entry, ack); db.commit()
                self.assertEqual(result['state'], {'submitted': 'queued', 'dropped': 'failed', 'unknown': 'unknown'}[kind])
                self.assertEqual(delivery.get(row['request_id'])['error'], '')
                self.assertEqual(self.check(db, lock), {} if kind == 'submitted' else dict(receipt_owed=1))
                with patch.object(peer_reply_delivery.time, 'time', return_value=1000 + peer_bridge.RETENTION + 1):
                    delivery.tick()
                self.assertTrue(delivery.get(row['request_id'])['ack_binding'])
                self.assertEqual(self.check(db, lock), {})
                self.assertEqual(delivery.event_in_transaction(entry, ack)['state'], result['state'])

    def test_retired_notice_without_enrollment_or_attempt_cannot_be_acknowledged(self):
        for field in ('mod_enrollment', 'attempt_id'):
            with self.subTest(field=field), records() as (db, lock):
                row = self.notice(db, 'unknown', **{field: None})
                delivery = peer_reply_delivery.ReplyDelivery(SimpleNamespace(db=db, lock=lock))
                self.assertEqual(self.check(db, lock), {})
                entry = dict(id=row.get('mod_enrollment') or uid(), grant_id=None,
                             project=row['source']['project'], agent=row['source']['agent_id'])
                ack = dict(generation=uid(), native_id=uid(), request_id=row['notice_id'],
                           attempt_id=row.get('attempt_id') or uid(), kind='submitted')
                with self.assertRaises(peer_bridge.PeerError) as error:
                    delivery.event_in_transaction(entry, ack)
                self.assertEqual(error.exception.status, 409)

    def test_queued_notice_acknowledgement_is_finished_before_and_after_retention(self):
        with records() as (db, lock):
            row = self.notice(db, 'dispatching')
            self.assertEqual(self.check(db, lock), dict(receipt_owed=1))
            delivery = peer_reply_delivery.ReplyDelivery.__new__(peer_reply_delivery.ReplyDelivery)
            delivery.db, delivery.store = db, SimpleNamespace(db=db, lock=lock)
            entry = dict(id=row['mod_enrollment'], grant_id=None, project=row['source']['project'],
                         agent=row['source']['agent_id'])
            ack = dict(generation=uid(), native_id=uid(), request_id=row['notice_id'],
                       attempt_id=row['attempt_id'], kind='submitted')
            self.assertEqual(delivery.event_in_transaction(entry, ack)['state'], 'queued'); db.commit()
            self.assertFalse(delivery.get(row['request_id']).get('ack_binding'))
            self.assertEqual(self.check(db, lock), {})
            self.assertEqual(delivery.event_in_transaction(entry, ack)['state'], 'queued')
            with patch.object(peer_reply_delivery.time, 'time', return_value=1000 + peer_bridge.RETENTION + 1):
                delivery.tick()
            self.assertTrue(delivery.get(row['request_id'])['ack_binding'])
            self.assertEqual(self.check(db, lock), {})

    def test_acknowledged_failed_and_unknown_notices_are_finished(self):
        for state in ('failed', 'unknown'):
            with self.subTest(state=state), records() as (db, lock):
                self.notice(db, state, ack_binding='a' * 64)
                self.assertEqual(self.check(db, lock), {})

    def test_rollback_failure_cannot_leave_a_quiet_answer(self):
        class Connection:
            def __init__(self, db):
                self.execute = db.execute
            def rollback(self):
                raise sqlite3.OperationalError('Fictional rollback refusal.')
        with records() as (db, lock):
            proxy = Connection(db)
            with move._registered_store(proxy, lock, lambda: (proxy, lock)):
                with move.inspection_window(proxy, lock, nullcontext()) as token:
                    self.assertEqual(move.quiet_check(proxy, token, payload_sql=FixtureProtection(), host_reader=self.reader(db)).reasons,
                                     (('could_not_read', 1),))
            db.rollback()


if __name__ == '__main__':
    unittest.main()
