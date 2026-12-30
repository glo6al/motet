"""Inbox storage through real authenticated calls on disposable SQLite records."""
from contextlib import ExitStack
import sqlite3
import threading
from types import SimpleNamespace
import unittest
from unittest.mock import patch
import uuid

from duplum import delivery_records, peer_bridge, peer_inbox

NOW = 1_700_000_000_000


def uid():
    return str(uuid.uuid4())


class Connection(sqlite3.Connection):
    commit_error = None
    many_error = None
    many_prefix = None

    def commit(self):
        if self.commit_error is not None:
            raise self.commit_error
        return super().commit()

    def executemany(self, sql, parameters):
        if self.many_error is not None and sql.startswith(self.many_prefix):
            raise self.many_error
        return super().executemany(sql, parameters)


class InboxStorageCases(unittest.TestCase):
    def setUp(self):
        self.db = sqlite3.connect(':memory:', factory=Connection)
        self.addCleanup(self.db.close)
        peer_bridge.shared_schema(self.db)
        peer_inbox.schema(self.db)
        self.db.commit()
        self.credential = peer_bridge.initialize_service(self.db, {'providers': ['codex', 'claude']})
        self.lock = threading.RLock()
        self.store = SimpleNamespace(db=self.db, lock=self.lock, state_dir=None)
        self.service = peer_inbox.PeerInbox(self.store)
        self.config = dict(version=1, inbox_id=uid(), label=peer_inbox.LABEL, receiver_key='1' * 64)
        self.config['inbox_revision'] = peer_inbox.revision(self.config)
        self.service.config = self.config

    def test_real_round_trip_claim_and_answer_are_idempotent(self):
        sent = self.send()
        ident = sent['request_id']
        self.assertFalse(sent['duplicate'])
        self.assertTrue(self.send(ident=ident)['duplicate'])
        first = self.claim(ident)
        self.assertEqual((first['state'], first['text']), ('claimed', 'Fictional inbox message.'))
        self.assertEqual(self.claim(ident), first)
        self.assertFalse(self.answer(ident)['duplicate'])
        statements = []
        self.db.set_trace_callback(statements.append)
        try:
            self.assertTrue(self.answer(ident)['duplicate'])
        finally:
            self.db.set_trace_callback(None)
        self.assertFalse(any(sql.startswith(('INSERT', 'UPDATE', 'DELETE')) for sql in statements))
        saved = self.call('get_inbox_reply', {'request_id': ident})
        self.assertEqual((saved['state'], saved['answer']), ('replied', 'Fictional inbox reply.'))
        with self.assertRaises(peer_bridge.PeerError) as changed:
            self.answer(ident, text='Different fictional reply.')
        self.assertEqual((changed.exception.status, str(changed.exception)),
                         (409, 'This inbox request already has a different answer.'))
        self.assertFalse(self.db.in_transaction)

    def test_send_named_reads_and_writes_keep_order_lock_and_transaction(self):
        names = ('inbox_shared_client_exists', 'shared_envelope_key', 'inbox_load', 'inbox_history_count',
                 'inbox_open_count', 'inbox_target_count', 'inbox_recent_count',
                 'inbox_insert_request', 'inbox_insert_payload')
        seen = []
        def spy(name):
            original = getattr(delivery_records.DeliveryRecords, name)
            def call(view, *args):
                self.assertIs(view.db, self.db)
                self.assertTrue(self.lock._is_owned())
                self.assertTrue(self.db.in_transaction)
                seen.append(name)
                return original(view, *args)
            return call
        with ExitStack() as held:
            for name in names:
                held.enter_context(patch.object(delivery_records.DeliveryRecords, name, spy(name)))
            sent = self.send()
        self.assertEqual(seen, list(names))
        self.assertEqual(self.db.execute('SELECT state FROM peer_inbox_requests WHERE request_id=?',
                                        (sent['request_id'],)).fetchone(), ('queued',))
        self.assertFalse(self.db.in_transaction)
    def call(self, method, args=None, *, now=NOW):
        args = dict(args or {})
        run, nonce, target = 'fictional-run', '2' * 64, None
        if method in peer_inbox.RECEIVER:
            args['receiver_proof'] = peer_inbox.receiver_proof(self.config['receiver_key'],
                self.credential['credential_id'], run, nonce, method, args)
            target = (args['inbox_id'], args['inbox_revision'])
        with patch.object(peer_inbox, 'now_ms', return_value=now):
            return self.service.rpc(method, args, self.credential['credential_id'], run, nonce, target)

    def target(self):
        return {key: self.config[key] for key in ('inbox_id', 'inbox_revision')}

    def send(self, *, ident=None, text='Fictional inbox message.', now=NOW):
        return self.call('send_inbox_message', dict(self.target(), request_id=ident or uid(), text=text), now=now)

    def claim(self, ident, *, token='3' * 64, now=NOW):
        return self.call('claim_inbox_message', dict(self.target(), request_id=ident, claim_token=token), now=now)

    def answer(self, ident, *, text='Fictional inbox reply.', token='3' * 64, now=NOW):
        return self.call('answer_inbox_message', dict(self.target(), request_id=ident,
                         claim_token=token, answer=text), now=now)

    def seed(self, ident, created, *, state='queued', scope=None, expires=None):
        scope = scope or self.target()
        expires = NOW + peer_inbox.RETENTION_MS if expires is None else expires
        view = delivery_records.DeliveryRecords._borrowed(self.db)
        view.inbox_insert_request(ident, scope['inbox_id'], scope['inbox_revision'], '4' * 64,
                                  self.credential['credential_id'], created, expires)
        view.inbox_insert_payload(ident, expires, 'Fictional historical body.', 'Fictional preview.', None)
        if state != 'queued':
            self.db.execute('UPDATE peer_inbox_requests SET state=? WHERE request_id=?', (state, ident))
        self.db.commit()

    def test_schema_wrapper_routes_to_named_schema_without_owning_a_commit(self):
        seen = []
        def schema(view):
            self.assertIs(view.db, self.db)
            seen.append(view.db)
            return object()
        with patch.object(delivery_records.DeliveryRecords, 'inbox_schema', schema):
            self.assertIsNone(peer_inbox.schema(self.db))
        self.assertEqual(seen, [self.db])
        before = self.db.execute("SELECT name,sql FROM sqlite_master ORDER BY name").fetchall()
        peer_inbox.schema(self.db)
        self.assertEqual(self.db.execute("SELECT name,sql FROM sqlite_master ORDER BY name").fetchall(), before)
        self.assertFalse(self.db.in_transaction)
        self.db.execute('BEGIN')
        try:
            peer_inbox.schema(self.db)
            self.assertTrue(self.db.in_transaction)
        finally:
            self.db.rollback()

    def test_inbox_schema_preserves_all_six_original_statements(self):
        statements = []
        class Connection:
            def execute(self, sql):
                statements.append(sql)
                return object()
            def commit(self):
                raise AssertionError('The caller owns the commit.')
            def rollback(self):
                raise AssertionError('The caller owns the rollback.')
        self.assertIsNone(delivery_records.DeliveryRecords._borrowed(Connection()).inbox_schema())
        self.assertEqual(statements, [
            """CREATE TABLE IF NOT EXISTS peer_inbox_requests (
        request_id TEXT PRIMARY KEY, inbox_id TEXT NOT NULL, inbox_revision TEXT NOT NULL,
        payload_hash TEXT NOT NULL, credential_id TEXT NOT NULL,
        created_at INTEGER NOT NULL, expires_at INTEGER NOT NULL,
        state TEXT NOT NULL CHECK(state IN ('queued','claimed','replied','expired')),
        claimed_at INTEGER, claim_hash TEXT, answer_hash TEXT)""",
            """CREATE TABLE IF NOT EXISTS peer_inbox_payloads (
        request_id TEXT PRIMARY KEY REFERENCES peer_inbox_requests(request_id), expires_at INTEGER NOT NULL,
        text TEXT NOT NULL, text_preview TEXT NOT NULL, declared_sender TEXT, answer TEXT)""",
            'CREATE INDEX IF NOT EXISTS peer_inbox_history ON peer_inbox_requests(created_at,request_id)',
            'CREATE INDEX IF NOT EXISTS peer_inbox_target ON peer_inbox_requests(inbox_id,created_at,request_id)',
            """CREATE INDEX IF NOT EXISTS peer_inbox_open ON peer_inbox_requests(inbox_id,inbox_revision,created_at,request_id)
                  WHERE state IN ('queued','claimed')""",
            'CREATE INDEX IF NOT EXISTS peer_inbox_expiry ON peer_inbox_payloads(expires_at,request_id)',
        ])

    def test_maintenance_membership_load_and_page_keep_each_named_route(self):
        ident = self.send()['request_id']
        names = ('cleanup_inbox', 'inbox_request_exists', 'inbox_recent_count',
                 'inbox_load', 'inbox_cursor', 'inbox_page_rows')
        seen = []
        def spy(name):
            original = getattr(delivery_records.DeliveryRecords, name)
            def call(view, *args):
                self.assertIs(view.db, self.db)
                self.assertTrue(self.db.in_transaction)
                seen.append(name)
                return original(view, *args)
            return call
        self.db.execute('BEGIN')
        try:
            with self.lock, ExitStack() as held:
                for name in names:
                    held.enter_context(patch.object(delivery_records.DeliveryRecords, name, spy(name)))
                self.assertEqual(peer_inbox.cleanup(self.db, NOW), 0)
                self.assertIsNone(peer_inbox.excludes_native_id(self.db, uid()))
                self.assertEqual(peer_inbox.recent_count(self.db, NOW), 1)
                self.assertIsNone(self.service.load(uid(), NOW, required=False))
                self.assertEqual(self.service.page(NOW, cursor=ident), {'requests': [], 'next_cursor': None})
            self.assertEqual(seen, list(names))
            self.assertTrue(self.db.in_transaction)
        finally:
            self.db.rollback()

    def test_cleanup_is_bounded_ordered_hidden_work_in_the_callers_transaction(self):
        ids = sorted((uid(), uid(), uid()))
        # Heap order, identifier order and expiry order deliberately disagree.
        for index, expires in ((0, NOW), (2, NOW - 1), (1, NOW - 1)):
            self.seed(ids[index], NOW - 10, expires=expires)
        # A covering index must not hide a missing explicit ordering clause.
        self.db.execute('DROP INDEX peer_inbox_expiry')
        self.db.commit()
        with patch.object(peer_inbox, 'CLEANUP_ROWS', 1):
            self.db.execute('BEGIN')
            trace = []
            self.db.set_trace_callback(trace.append)
            try:
                self.assertEqual(peer_inbox.cleanup(self.db, NOW), 1)
            finally:
                self.db.set_trace_callback(None)
            self.assertTrue(self.db.in_transaction)
            self.assertEqual(self.db.execute('SELECT state FROM peer_inbox_requests WHERE request_id=?', (ids[0],)).fetchone(), ('queued',))
            self.assertEqual(self.db.execute('SELECT state FROM peer_inbox_requests WHERE request_id=?', (ids[1],)).fetchone(), ('expired',))
            self.assertEqual(self.db.execute('SELECT state FROM peer_inbox_requests WHERE request_id=?', (ids[2],)).fetchone(), ('queued',))
            # The open-entry statement has its own bound, so it runs after a full payload batch too.
            self.assertEqual([sql.split()[0] for sql in trace], ['SELECT', 'DELETE', 'UPDATE', 'UPDATE'])
            self.db.rollback()
            self.assertEqual(self.db.execute('SELECT COUNT(*) FROM peer_inbox_payloads').fetchone(), (3,))
            self.assertEqual(peer_inbox.cleanup(self.db, NOW - 2), 0)
            self.assertEqual(peer_inbox.cleanup(self.db, NOW), 1)
            self.assertEqual(peer_inbox.cleanup(self.db, NOW), 1)
            self.assertEqual(peer_inbox.cleanup(self.db, NOW), 1)
            self.db.commit()
        self.assertEqual(self.db.execute('SELECT COUNT(*) FROM peer_inbox_requests').fetchone(), (3,))
        self.assertEqual(self.db.execute('SELECT COUNT(*) FROM peer_inbox_payloads').fetchone(), (0,))

    def test_cleanup_failure_after_delete_leaves_rollback_to_its_caller(self):
        ident = uid()
        self.seed(ident, NOW - 10, expires=NOW)
        error = sqlite3.OperationalError('Fictional cleanup mark unavailable.')
        self.db.many_prefix, self.db.many_error = 'UPDATE peer_inbox_requests', error
        self.db.execute('BEGIN')
        try:
            with self.assertRaises(sqlite3.OperationalError) as caught:
                peer_inbox.cleanup(self.db, NOW)
            self.assertIs(caught.exception, error)
            self.assertTrue(self.db.in_transaction)
            self.assertEqual(self.db.execute('SELECT COUNT(*) FROM peer_inbox_payloads').fetchone(), (0,))
            self.assertEqual(self.db.execute('SELECT state FROM peer_inbox_requests').fetchone(), ('queued',))
        finally:
            self.db.many_error = None
            self.db.rollback()
        self.assertEqual(self.db.execute('SELECT COUNT(*) FROM peer_inbox_payloads').fetchone(), (1,))

    def orphan(self, ident, created, *, state='queued', expires=NOW):
        # The state a build before the fix may have left: an open entry whose payload row is gone.
        self.seed(ident, created, state=state, expires=expires)
        self.db.execute('DELETE FROM peer_inbox_payloads WHERE request_id=?', (ident,))
        self.db.commit()

    def states(self, db=None):
        return dict((db or self.db).execute('SELECT request_id,state FROM peer_inbox_requests').fetchall())

    def shown(self, now):
        """Everything a reader shows, each call on its own copy so no call changes another."""
        def copy():
            db = sqlite3.connect(':memory:', factory=Connection)
            self.db.backup(db)
            service = peer_inbox.PeerInbox(SimpleNamespace(db=db, lock=threading.RLock(), state_dir=None))
            service.config = self.config
            return db, service
        def outcome(method, args):
            db, service = copy()
            saved = self.service
            self.service = service
            try:
                pages, cursor = [], None
                while True:
                    try:
                        page = self.call(method, dict(args, **({'cursor': cursor} if cursor else {})), now=now)
                    except peer_bridge.PeerError as error:
                        return pages + [(error.status, str(error))]
                    if method not in ('list_inbox_requests', 'check_inbox'):
                        return page
                    pages.append(page)
                    cursor = page['next_cursor']
                    if cursor is None:
                        return pages
            finally:
                self.service = saved
                db.close()
        ids = sorted(self.states())
        result = {'list': outcome('list_inbox_requests', {}), 'check': outcome('check_inbox', self.target())}
        for ident in ids:
            token = dict(self.target(), request_id=ident, claim_token='3' * 64)
            result[ident] = dict(
                reply=outcome('get_inbox_reply', {'request_id': ident}),
                claim=outcome('claim_inbox_message', token),
                answer=outcome('answer_inbox_message', dict(token, answer='Fictional inbox reply.')),
                send=outcome('send_inbox_message', dict(self.target(), request_id=ident, text='Fictional inbox message.')))
        view = delivery_records.DeliveryRecords._borrowed(self.db)
        result['counts'] = (view.inbox_open_count(self.config['inbox_id'], now), view.inbox_history_count(),
                            view.inbox_target_count(self.config['inbox_id'], 0), view.inbox_recent_count(0),
                            peer_inbox.recent_count(self.db, now),
                            [view.inbox_request_exists(ident) for ident in ids],
                            [view.inbox_cursor(ident) for ident in ids])
        return result

    def test_cleanup_expires_open_entries_whose_payload_is_gone_and_readers_show_the_same(self):
        queued, claimed, early, replied, later, live = sorted(uid() for _ in range(6))
        self.orphan(queued, NOW - 30)
        self.orphan(claimed, NOW - 20, state='claimed', expires=NOW - 5)
        self.orphan(early, NOW - 40, expires=NOW - 1000)
        self.orphan(replied, NOW - 10, state='replied')
        self.orphan(later, NOW - 50, expires=NOW + 1)
        self.seed(live, NOW - 60, state='claimed', expires=NOW + 1000)
        self.db.execute('UPDATE peer_inbox_requests SET claim_hash=? WHERE request_id=?',
                        (peer_bridge.digest(bytes.fromhex('3' * 64)), live))
        self.db.commit()
        before = self.shown(NOW)
        self.db.execute('BEGIN')
        trace = []
        self.db.set_trace_callback(trace.append)
        try:
            self.assertEqual(peer_inbox.cleanup(self.db, NOW), 3)
        finally:
            self.db.set_trace_callback(None)
        self.assertTrue(self.db.in_transaction)
        self.assertEqual([sql.split()[0] for sql in trace], ['SELECT', 'UPDATE'])
        self.db.commit()
        self.assertEqual(self.states(), {queued: 'expired', claimed: 'expired', early: 'expired',
                                         replied: 'replied', later: 'queued', live: 'claimed'})
        self.assertEqual(self.db.execute('SELECT request_id FROM peer_inbox_payloads').fetchall(), [(live,)])
        self.assertEqual(self.shown(NOW), before)
        self.assertEqual(before[queued]['reply']['state'], 'expired')
        self.assertEqual(before[later]['reply'], [(503, 'Inbox request payload is unavailable.')])
        self.assertEqual(before[live]['claim']['text'], 'Fictional historical body.')
        self.assertEqual(peer_inbox.cleanup(self.db, NOW), 0)

    def test_open_entry_cleanup_has_its_own_bound_and_order_and_is_never_starved(self):
        ids = sorted(uid() for _ in range(6))
        # Rowid, identifier and expiry order disagree for the entries without a payload.
        for index, expires in ((0, NOW), (3, NOW - 3), (1, NOW - 2)):
            self.orphan(ids[index], NOW - 10, expires=expires)
        # Two due payload rows fill the payload part's whole bound.
        self.seed(ids[2], NOW - 10, expires=NOW - 9)
        self.seed(ids[4], NOW - 10, expires=NOW - 8)
        open_gone = [ids[3], ids[1], ids[0]]
        with patch.object(peer_inbox, 'CLEANUP_ROWS', 2):
            self.db.execute('BEGIN')
            self.assertEqual(peer_inbox.cleanup(self.db, NOW), 2)
            self.assertEqual({ident for ident, state in self.states().items() if state == 'expired'},
                             {ids[2], ids[4], open_gone[0], open_gone[1]})
            self.db.rollback()
            self.assertEqual(peer_inbox.cleanup(self.db, NOW - 3), 2)
            self.assertEqual({ident for ident, state in self.states().items() if state == 'expired'},
                             {ids[2], ids[4], ids[3]})
            self.db.rollback()
            runs = []
            while True:
                runs.append(peer_inbox.cleanup(self.db, NOW))
                if runs[-1] != peer_inbox.CLEANUP_ROWS:
                    break
            self.db.commit()
        self.assertEqual(runs, [2, 1])
        self.assertEqual(set(self.states().values()), {'expired'})
        self.assertEqual(self.db.execute('SELECT COUNT(*) FROM peer_inbox_payloads').fetchone(), (0,))

    def test_a_row_with_no_request_id_takes_no_slot_it_does_not_change_and_the_drain_finishes(self):
        ids = sorted(uid() for _ in range(3))
        for ident in ids:
            self.orphan(ident, NOW - 10, expires=NOW - 1)
        # A damaged row with no identifier, due first; ordinary sends never write one.
        self.db.execute("""INSERT INTO peer_inbox_requests VALUES (NULL,?,?,?,?,?,?,'queued',NULL,NULL,NULL)""",
                        (self.config['inbox_id'], self.config['inbox_revision'], '4' * 64,
                         self.credential['credential_id'], NOW - 20, NOW - 100))
        self.db.commit()
        with patch.object(peer_inbox, 'CLEANUP_ROWS', 2):
            runs = []
            with self.db:
                while True:
                    runs.append(peer_inbox.cleanup(self.db, NOW))
                    if runs[-1] != peer_inbox.CLEANUP_ROWS:
                        break
        self.assertEqual(runs, [2, 2, 0])
        self.assertEqual(self.db.execute("SELECT COUNT(*) FROM peer_inbox_requests WHERE state<>'expired'").fetchone(), (0,))
        self.assertEqual(self.db.execute('SELECT state FROM peer_inbox_requests WHERE request_id IS NULL').fetchone(),
                         ('expired',))

    def nameless_payloads(self, count, expires):
        # Damaged payload rows with no request_id; nothing writes one, but the table allows it.
        self.db.executemany('INSERT INTO peer_inbox_payloads VALUES (NULL,?,?,?,NULL,NULL)',
                            [(expires, 'Fictional damaged body.', 'Fictional preview.')] * count)
        self.db.commit()

    def nameless(self):
        return self.db.execute('SELECT COUNT(*) FROM peer_inbox_payloads WHERE request_id IS NULL').fetchone()[0]

    def test_due_payload_rows_with_no_request_id_take_no_slot_and_stay_where_they_are(self):
        self.nameless_payloads(peer_inbox.CLEANUP_ROWS, NOW - 100)
        with self.db:
            self.assertEqual(peer_inbox.cleanup(self.db, NOW), 0)
        self.assertEqual(self.nameless(), peer_inbox.CLEANUP_ROWS)
        # Beside valid due entries, those drain completely and the drain ends; a fixed number of calls, so no hang.
        ids = sorted(uid() for _ in range(5))
        for ident in ids:
            self.seed(ident, NOW - 10, expires=NOW - 1)
        with self.db:
            self.assertEqual([peer_inbox.cleanup(self.db, NOW) for _ in range(3)], [5, 0, 0])
        with patch.object(peer_inbox, 'CLEANUP_ROWS', 2):
            for ident in ids:
                self.db.execute("UPDATE peer_inbox_requests SET state='queued' WHERE request_id=?", (ident,))
                self.db.execute('INSERT INTO peer_inbox_payloads VALUES (?,?,?,?,NULL,NULL)',
                                (ident, NOW - 1, 'Fictional body.', 'Fictional preview.'))
            self.db.commit()
            with self.db:
                self.assertEqual([peer_inbox.cleanup(self.db, NOW) for _ in range(4)], [2, 2, 1, 0])
        self.assertEqual(set(self.states().values()), {'expired'})
        self.assertEqual(self.db.execute('SELECT COUNT(*) FROM peer_inbox_payloads WHERE request_id IS NOT NULL').fetchone(), (0,))
        self.assertEqual(self.nameless(), peer_inbox.CLEANUP_ROWS)

    def test_an_entry_that_still_has_a_payload_row_is_never_expired_by_the_open_entry_part(self):
        ident = uid()
        # A damaged record: its payload row expires after the request does.
        self.seed(ident, NOW - 10, state='claimed', expires=NOW)
        self.db.execute('UPDATE peer_inbox_payloads SET expires_at=? WHERE request_id=?', (NOW + 1000, ident))
        self.db.execute('UPDATE peer_inbox_requests SET claim_hash=? WHERE request_id=?',
                        (peer_bridge.digest(bytes.fromhex('3' * 64)), ident))
        self.db.commit()
        before = self.shown(NOW - 1)
        with self.db:
            self.assertEqual(peer_inbox.cleanup(self.db, NOW), 0)
        self.assertEqual(self.states(), {ident: 'claimed'})
        self.assertEqual(self.db.execute('SELECT COUNT(*) FROM peer_inbox_payloads').fetchone(), (1,))
        # With the clock set back, the answer it accepted before the clean-up is still accepted.
        self.assertEqual(self.shown(NOW - 1), before)
        self.assertEqual(before[ident]['answer']['state'], 'replied')

    def test_clock_set_back_after_the_clean_up_reads_a_damaged_entry_as_expired(self):
        # Named difference (ruling 1): before this clean-up these readers gave 503 for such an entry.
        queued, claimed = sorted((uid(), uid()))
        self.orphan(queued, NOW - 10)
        self.orphan(claimed, NOW - 10, state='claimed')
        self.db.execute('UPDATE peer_inbox_requests SET claim_hash=? WHERE request_id=?',
                        (peer_bridge.digest(bytes.fromhex('3' * 64)), claimed))
        self.db.commit()
        unavailable = [(503, 'Inbox request payload is unavailable.')]
        before = self.shown(NOW - 1)
        self.assertEqual((before[queued]['reply'], before[claimed]['claim'], before[claimed]['answer'], before['check']),
                         (unavailable, unavailable, unavailable, unavailable))
        with self.db:
            self.assertEqual(peer_inbox.cleanup(self.db, NOW), 2)
        after = self.shown(NOW - 1)
        expired = [(410, 'Inbox request has expired.')]
        for ident in (queued, claimed):
            self.assertEqual((after[ident]['reply']['state'], after[ident]['claim'], after[ident]['answer']),
                             ('expired', expired, expired))
        self.assertEqual(after['check'], [{'requests': [], 'next_cursor': None}])
        # The same clock change also takes them out of the open-capacity count; every other count is unchanged.
        self.assertEqual((before['counts'][0], after['counts'][0]), (2, 0))
        self.assertEqual(after['counts'][1:], before['counts'][1:])

    def test_open_entry_cleanup_failure_leaves_the_payload_delete_to_the_callers_rollback(self):
        due, gone = uid(), uid()
        self.seed(due, NOW - 10, expires=NOW)
        self.orphan(gone, NOW - 10, expires=NOW)
        error = sqlite3.OperationalError('Fictional open entry mark unavailable.')
        original = Connection.execute
        def execute(db, sql, *args):
            if sql.startswith("UPDATE peer_inbox_requests SET state='expired' WHERE rowid IN"):
                raise error
            return original(db, sql, *args)
        self.db.execute('BEGIN')
        try:
            with patch.object(Connection, 'execute', execute), self.assertRaises(sqlite3.OperationalError) as caught:
                peer_inbox.cleanup(self.db, NOW)
            self.assertIs(caught.exception, error)
            self.assertTrue(self.db.in_transaction)
            self.assertEqual(self.states(), {due: 'expired', gone: 'queued'})
        finally:
            self.db.rollback()
        self.assertEqual(self.states(), {due: 'queued', gone: 'queued'})
        self.assertEqual(self.db.execute('SELECT request_id FROM peer_inbox_payloads').fetchall(), [(due,)])

    def test_capacity_and_rate_reads_keep_scope_state_and_strict_time_edges(self):
        identities = [uid() for _ in range(5)]
        self.seed(identities[0], NOW, expires=NOW + 1000)
        self.seed(identities[1], NOW - peer_inbox.HOUR_MS, state='claimed', expires=NOW + 1000)
        self.seed(identities[2], NOW + 1, state='replied', expires=NOW + 1000)
        self.seed(identities[3], NOW + 2, expires=NOW)
        other = dict(inbox_id=uid(), inbox_revision='5' * 64)
        self.seed(identities[4], NOW + 3, scope=other, expires=NOW + 1000)
        view = delivery_records.DeliveryRecords._borrowed(self.db)
        self.assertEqual(view.inbox_history_count(), 5)
        self.assertEqual(view.inbox_open_count(self.config['inbox_id'], NOW), 2)
        self.assertEqual(view.inbox_target_count(self.config['inbox_id'], NOW - peer_inbox.HOUR_MS), 3)
        self.assertEqual(view.inbox_recent_count(NOW), 3)
        self.assertEqual(peer_inbox.recent_count(self.db, NOW + peer_inbox.RETENTION_MS), 3)
        self.assertIsNotNone(view.inbox_request_exists(identities[0]))
        self.assertIsNone(view.inbox_request_exists(uid()))
        self.assertIsNone(peer_inbox.excludes_native_id(self.db, uid()))
        with self.assertRaises(peer_bridge.PeerError) as caught:
            peer_inbox.excludes_native_id(self.db, identities[0])
        self.assertEqual((caught.exception.status, str(caught.exception)),
                         (409, 'This request identifier belongs to another Motet transport.'))

    def test_shared_key_read_is_live_and_cross_transport_check_keeps_first_refusal(self):
        with patch.object(delivery_records.DeliveryRecords, 'shared_envelope_key', return_value=None):
            with self.assertRaises(peer_bridge.PeerError) as unavailable:
                self.send()
        self.assertEqual((unavailable.exception.status, str(unavailable.exception)),
                         (503, 'Shared Motet service key is unavailable.'))
        ident = uid()
        self.db.execute('INSERT INTO shared_bridge_requests VALUES (?,?,?,?,?,?,?,?,?)',
                        (ident, 'x:' + uid(), '{}', 'hash', uid(), 'credential', 100, None, 'preview'))
        self.db.commit()
        with patch.object(delivery_records.DeliveryRecords, 'shared_envelope_key',
                          side_effect=AssertionError('The earlier transport refusal must win.')):
            with self.assertRaises(peer_bridge.PeerError) as conflict:
                self.send(ident=ident)
        self.assertEqual((conflict.exception.status, str(conflict.exception)),
                         (409, 'This request identifier belongs to another Motet transport.'))
        self.assertEqual(self.db.execute('SELECT COUNT(*) FROM peer_inbox_requests').fetchone(), (0,))

    def test_send_both_inserts_roll_back_at_payload_faults_and_commit_failure(self):
        original = delivery_records.DeliveryRecords.inbox_insert_payload
        for phase in ('before_payload', 'after_payload', 'commit'):
            error = sqlite3.OperationalError('Fictional inbox insert failure.')
            ident = uid()
            def write(view, *args):
                self.assertTrue(self.db.in_transaction)
                self.assertIsNotNone(self.db.execute('SELECT 1 FROM peer_inbox_requests WHERE request_id=?', (ident,)).fetchone())
                if phase == 'before_payload':
                    raise error
                result = original(view, *args)
                if phase == 'after_payload':
                    raise error
                self.db.commit_error = error
                return result
            try:
                with self.subTest(phase=phase), patch.object(delivery_records.DeliveryRecords, 'inbox_insert_payload', write):
                    with self.assertRaises(sqlite3.OperationalError) as caught:
                        self.send(ident=ident)
                    self.assertIs(caught.exception, error)
            finally:
                self.db.commit_error = None
            self.assertFalse(self.db.in_transaction)
            self.assertIsNone(self.db.execute('SELECT 1 FROM peer_inbox_requests WHERE request_id=?', (ident,)).fetchone())
            self.assertIsNone(self.db.execute('SELECT 1 FROM peer_inbox_payloads WHERE request_id=?', (ident,)).fetchone())

    def test_claim_and_answer_named_updates_keep_the_serialized_order(self):
        ident = self.send()['request_id']
        seen = []
        def spy(name):
            original = getattr(delivery_records.DeliveryRecords, name)
            def call(view, *args):
                self.assertIs(view.db, self.db)
                self.assertTrue(self.db.in_transaction)
                self.assertTrue(self.lock._is_owned())
                seen.append(name)
                return original(view, *args)
            return call
        names = ('inbox_claim_update', 'inbox_answer_payload', 'inbox_reply_update')
        with ExitStack() as held:
            for name in names:
                held.enter_context(patch.object(delivery_records.DeliveryRecords, name, spy(name)))
            self.claim(ident)
            self.answer(ident)
        self.assertEqual(seen, list(names))
        self.assertFalse(self.db.in_transaction)

    def test_answer_payload_and_tombstone_roll_back_together_at_each_final_fault(self):
        original = delivery_records.DeliveryRecords.inbox_reply_update
        for phase in ('before_state', 'after_state', 'commit'):
            ident = self.send()['request_id']
            self.claim(ident)
            error = sqlite3.OperationalError('Fictional inbox answer failure.')
            def write(view, *args):
                self.assertTrue(self.db.in_transaction)
                self.assertEqual(self.db.execute('SELECT answer FROM peer_inbox_payloads WHERE request_id=?', (ident,)).fetchone(),
                                 ('Fictional inbox reply.',))
                if phase == 'before_state':
                    raise error
                result = original(view, *args)
                if phase == 'after_state':
                    raise error
                self.db.commit_error = error
                return result
            try:
                with self.subTest(phase=phase), patch.object(delivery_records.DeliveryRecords, 'inbox_reply_update', write):
                    with self.assertRaises(sqlite3.OperationalError) as caught:
                        self.answer(ident)
                    self.assertIs(caught.exception, error)
            finally:
                self.db.commit_error = None
            self.assertFalse(self.db.in_transaction)
            self.assertEqual(self.db.execute('SELECT state,answer_hash FROM peer_inbox_requests WHERE request_id=?', (ident,)).fetchone(),
                             ('claimed', None))
            self.assertEqual(self.db.execute('SELECT answer FROM peer_inbox_payloads WHERE request_id=?', (ident,)).fetchone(), (None,))

    def test_load_keeps_expiry_join_boundary_and_the_existing_sql_prefix_route(self):
        ident = self.send()['request_id']
        expires = NOW + peer_inbox.RETENTION_MS
        self.assertEqual(self.service.load(ident, expires - 1)['text'], 'Fictional inbox message.')
        self.assertIsNone(self.service.load(ident, expires)['text'])
        with patch.object(peer_inbox, '_JOIN', peer_inbox._JOIN.replace('p.expires_at>?', 'p.expires_at>=?')):
            self.assertEqual(self.service.load(ident, expires)['text'], 'Fictional inbox message.')
        with patch.object(peer_inbox, '_SELECT', 'SELECT missing_inbox_column'):
            with self.assertRaises(sqlite3.OperationalError):
                self.service.load(ident, NOW)
            with self.assertRaises(sqlite3.OperationalError):
                self.service.page(NOW)
        self.assertIsNone(self.service.load(uid(), NOW, required=False))
        with self.assertRaises(peer_bridge.PeerError) as absent:
            self.service.load(uid(), NOW)
        self.assertEqual((absent.exception.status, str(absent.exception)), (404, 'Inbox request not found.'))

    def test_page_cursor_order_lookahead_and_receiver_scope_stay_exact(self):
        ids = sorted(uid() for _ in range(3))
        for ident in ids:
            self.seed(ident, NOW - 1)
        with patch.object(peer_inbox, 'PAGE_ROWS', 2):
            first = self.call('list_inbox_requests')
            self.assertEqual([row['request_id'] for row in first['requests']], ids[::-1][:2])
            self.assertEqual(first['next_cursor'], ids[1])
            second = self.call('list_inbox_requests', {'cursor': first['next_cursor']})
            self.assertEqual([row['request_id'] for row in second['requests']], [ids[0]])
            self.assertIsNone(second['next_cursor'])
        with self.assertRaises(peer_bridge.PeerError) as missing:
            self.call('list_inbox_requests', {'cursor': uid()})
        self.assertEqual((missing.exception.status, str(missing.exception)), (400, 'Unknown inbox request cursor.'))

    def test_receiver_page_excludes_terminal_expired_and_other_revision_rows(self):
        queued, claimed = uid(), uid()
        self.seed(queued, NOW - 1)
        self.seed(claimed, NOW - 2, state='claimed')
        self.seed(uid(), NOW - 3, state='replied')
        self.seed(uid(), NOW - 4, expires=NOW)
        other = dict(inbox_id=uid(), inbox_revision='6' * 64)
        foreign = uid()
        self.seed(foreign, NOW - 5, scope=other)
        self.seed(uid(), NOW - 6, scope=dict(inbox_id=self.config['inbox_id'], inbox_revision='7' * 64))
        self.seed(uid(), NOW - 7, scope=dict(inbox_id=uid(), inbox_revision=self.config['inbox_revision']))
        result = self.call('check_inbox', self.target())
        self.assertEqual([row['request_id'] for row in result['requests']], [queued, claimed])
        with self.assertRaises(peer_bridge.PeerError) as wrong:
            self.call('check_inbox', dict(self.target(), cursor=foreign))
        self.assertEqual((wrong.exception.status, str(wrong.exception)), (400, 'Unknown inbox request cursor.'))

    def test_each_raw_owner_keeps_the_original_database_error_instance(self):
        error = sqlite3.OperationalError('Fictional inbox records unavailable.')
        class Broken:
            def execute(self, *args):
                raise error
        db = Broken()
        service = peer_inbox.PeerInbox(SimpleNamespace(db=db, lock=self.lock, state_dir=None))
        service.config = self.config
        ident = self.send()['request_id']
        row = self.service.load(ident, NOW)
        claim = dict(self.target(), request_id=ident, claim_token='3' * 64)
        answer_row = dict(row, state='claimed', claim_hash=peer_bridge.digest(bytes.fromhex('3' * 64)))
        calls = (lambda: peer_inbox.schema(db), lambda: peer_inbox.cleanup(db, NOW),
                 lambda: peer_inbox.excludes_native_id(db, ident), lambda: peer_inbox.recent_count(db, NOW),
                 lambda: service.load(ident, NOW), lambda: service.page(NOW),
                 lambda: service.page(NOW, cursor=ident),
                 lambda: service.send(dict(self.target(), request_id=ident, text='Fictional text.'), 'credential', NOW),
                 lambda: service.receive('claim_inbox_message', claim, row, NOW),
                 lambda: service.receive('answer_inbox_message', dict(claim, answer='Fictional answer.'), answer_row, NOW))
        for number, call in enumerate(calls):
            with self.subTest(owner=number), self.assertRaises(sqlite3.OperationalError) as caught:
                call()
            self.assertIs(caught.exception, error)


if __name__ == '__main__':
    unittest.main()
