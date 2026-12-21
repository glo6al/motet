"""The declared reservation keeps the existing owner writer and namespace checks."""
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
import json
import os
from pathlib import Path
import sqlite3
import sys
import threading
import time
import unittest
from unittest.mock import patch
import uuid

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'src'))
import officer_messaging as messaging
import peer_progress
import test_bridge_host as host_fixture
import test_attachments_owner_guards as guarded_fixture
import test_attachments_owner_startup as startup_fixture


def uid():
    return str(uuid.uuid4())


class ReservationTests(unittest.TestCase):
    setUp = host_fixture.BridgeHostTests.setUp

    def row(self, **changes):
        row = dict(request_id=uid(), agent='x:' + uid(), question='Fictional question.',
                   name='Orchard', state='sending', created=time.time(), reply='', error='')
        row.update(changes)
        return row

    def test_namespace_callbacks_stay_live_through_real_bridge_and_progress_callers(self):
        sender, client, transport = uid(), uid(), uid()
        with self.store.db:
            self.store.db.execute('INSERT INTO peer_requests VALUES (?,?,?,?,?,?,?)',
                                 (sender, client, 'fictional-target', 'hash', transport, time.time(), None))
        for state in ('conflict', 'uncertain'):
            with self.subTest(state=state), patch.object(self.store, '_peer_payload', return_value=(state, None)) as read:
                self.assertEqual(self.store.peers.result(sender, client)['state'], 'unknown')
                read.assert_called_once_with(transport)
        row = dict(request_id=transport, origin='peer', bridge_version=2)
        for store in (self.store, self.host):
            with self.subTest(store=type(store).__name__), patch.object(self.store, '_attachment_reserved', return_value=True) as reserved:
                self.assertFalse(peer_progress.ensure(store, row))
                reserved.assert_called_once_with(transport)

    def test_reserved_is_boolean_for_clear_uncertain_and_protected_ids(self):
        for value, expected in ((None, False), ('{', True), (json.dumps({'attachment_owner_version': 1}), True)):
            identity = uid()
            if value is not None:
                with self.store.db:
                    self.store.db.execute('INSERT INTO requests VALUES (?,?)', (identity, value))
            with self.subTest(value=value):
                result = self.host.reservation.reserved(identity)
                self.assertIs(type(result), bool)
                self.assertIs(result, expected)

    def test_payload_reads_classification_and_body_in_one_sql_snapshot(self):
        identity, body = uid(), json.dumps(self.row())
        with self.store.db:
            self.store.db.execute('INSERT INTO requests VALUES (?,?)', (identity, body))
        reads = []
        self.store.db.set_trace_callback(lambda sql: reads.append((sql, self.store.lock._is_owned())))
        try:
            with patch.object(self.store, '_attachment_reservation', side_effect=AssertionError('separate classification')):
                self.assertEqual(self.host.reservation.payload(identity), ('clear', (body,)))
        finally:
            self.store.db.set_trace_callback(None)
        self.assertEqual(len(reads), 1)
        self.assertTrue(reads[0][0].startswith('WITH selected AS ('))
        self.assertIn('SELECT data FROM requests WHERE requests.id=selected.id', reads[0][0])
        self.assertTrue(reads[0][1])
        self.assertFalse(self.store.db.in_transaction)
        with self.store.db:
            self.store.db.execute('UPDATE requests SET data=? WHERE id=?', ('{', identity))
        self.assertEqual(self.host.reservation.payload(identity), ('uncertain', None))

    def test_plain_slots_keep_existing_counts_lock_and_commit_without_an_early_writer(self):
        now_ms = 123456000
        rows = [self.row(created=123455, state='sending'), self.row(created=123300, state='answered'),
                self.row(created=123455, origin='peer')]
        changes, locks = [], []
        identity = uid()
        self.store.db.set_trace_callback(changes.append)
        try:
            with patch.object(self.store, '_rows', return_value=rows):
                with self.host.reservation.owner_slots(now_ms) as (counts, proof):
                    self.assertEqual(counts, (2, 1, 1))
                    self.assertIsNone(proof)
                    self.assertFalse(self.store.db.in_transaction)
                    def competing_thread():
                        acquired = self.store.lock.acquire(blocking=False)
                        locks.append(acquired)
                        if acquired:
                            self.store.lock.release()
                    thread = threading.Thread(target=competing_thread)
                    thread.start()
                    thread.join(5)
                    self.assertFalse(thread.is_alive())
                    self.assertEqual(locks, [False])
                    self.store.db.execute('INSERT INTO expired_controls VALUES (?)', (identity,))
                    with closing(sqlite3.connect(str(Path(self.store.state_dir) / 'officer-messages.sqlite3'))) as other:
                        self.assertIsNone(other.execute('SELECT id FROM expired_controls WHERE id=?', (identity,)).fetchone())
            self.assertFalse(self.store.db.in_transaction)
            self.assertEqual(self.store.db.execute('SELECT id FROM expired_controls WHERE id=?', (identity,)).fetchone(), (identity,))
        finally:
            self.store.db.set_trace_callback(None)
        self.assertNotIn('BEGIN IMMEDIATE', changes)
        self.assertIn('COMMIT', changes)

    def test_plain_slots_roll_back_a_failed_write(self):
        identity = uid()
        with self.assertRaisesRegex(RuntimeError, 'Fictional failure'):
            with self.host.reservation.owner_slots(int(time.time() * 1000)):
                self.store.db.execute('INSERT INTO expired_controls VALUES (?)', (identity,))
                raise RuntimeError('Fictional failure')
        self.assertFalse(self.store.db.in_transaction)
        self.assertIsNone(self.store.db.execute('SELECT id FROM expired_controls WHERE id=?', (identity,)).fetchone())

    def test_plain_slots_do_not_add_a_writer_and_lifetime_lock_refuses_a_second_store(self):
        identity = uid()
        with self.host.reservation.owner_slots(int(time.time() * 1000)):
            # The plain count has not started a transaction on this connection.
            with closing(sqlite3.connect(str(Path(self.store.state_dir) / 'officer-messages.sqlite3'))) as other:
                with other:
                    other.execute('INSERT INTO expired_controls VALUES (?)', (identity,))
            with self.assertRaises(OSError):
                messaging.MessagingStore(self.store.state_dir, self.store.sessions_dir)
        self.assertEqual(self.store.db.execute('SELECT id FROM expired_controls WHERE id=?', (identity,)).fetchone(), (identity,))


@unittest.skipIf(os.name == 'nt', 'POSIX private owner fixture')
class GuardedReservationTests(unittest.TestCase):
    setUp = startup_fixture.StartupTests.setUp
    open_store = startup_fixture.StartupTests.open_store
    close_store = startup_fixture.StartupTests.close_store
    bind = startup_fixture.StartupTests.bind
    scheduler = startup_fixture.StartupTests.scheduler
    ordinary_row = startup_fixture.StartupTests.ordinary_row

    def test_guarded_slots_keep_the_real_combined_counts_proof_and_commit(self):
        self.bind()
        self.workers[0].checkpoint()
        row = self.ordinary_row(state='sending')
        path = str(self.db_path)
        with self.store.reservation.owner_slots(int(time.time() * 1000)) as (counts, proof):
            self.assertEqual(counts, (0, 0, 0))
            self.assertTrue(self.store.lock._is_owned())
            self.assertTrue(self.store.db.in_transaction)
            self.assertIsNotNone(proof)
            self.store._save(row, commit=False, ordinary_proof=proof)
            self.assertEqual(proof.changes, 1)
            with closing(sqlite3.connect(path)) as other:
                self.assertIsNone(other.execute('SELECT id FROM requests WHERE id=?', (row['request_id'],)).fetchone())
        self.assertFalse(self.store.db.in_transaction)
        with closing(sqlite3.connect(path)) as other:
            self.assertEqual(other.execute('SELECT id FROM requests WHERE id=?', (row['request_id'],)).fetchone(), (row['request_id'],))


class ConcurrentReservationTests(unittest.TestCase):
    setUp = guarded_fixture.MessagingGuardTests.setUp
    open_store = guarded_fixture.MessagingGuardTests.open_store
    close_store = guarded_fixture.MessagingGuardTests.close_store
    installed = guarded_fixture.MessagingGuardTests.installed
    row = guarded_fixture.MessagingGuardTests.row

    def test_ordinary_service_and_attachment_admission_share_the_last_guarded_slot(self):
        guarded_fixture.one_thread(self)
        ledger = self.installed()
        for _ in range(messaging.MAX_PENDING - 1):
            identity = uid()
            guarded_fixture.insert(self.store.db, 'requests', (identity, json.dumps(self.row(identity, state='unknown'))))
        self.store.db.commit()
        ledger.rebuild_directory()
        barrier = threading.Barrier(2)
        now_ms = int(time.time() * 1000)
        ordinary = self.row(uid(), state='sending', age=0)
        attachment = guarded_fixture.admission(self.agent)
        def ordinary_call():
            barrier.wait(timeout=3)
            try:
                with self.store.bridge_host.reservation.owner_slots(now_ms) as (counts, proof):
                    self.store._check_owner_slots(*counts)
                    self.store._save(ordinary, commit=False, ordinary_proof=proof)
                return True
            except (messaging.MessagingError, guarded_fixture.guards.OwnerGuardError):
                return False
        def attachment_call():
            barrier.wait(timeout=3)
            try:
                ledger.admit(attachment, now_ms=now_ms)
                return True
            except guarded_fixture.owner.LedgerError:
                return False
        with ThreadPoolExecutor(max_workers=2) as pool:
            first, second = pool.submit(ordinary_call), pool.submit(attachment_call)
            self.assertEqual(sum((first.result(timeout=5), second.result(timeout=5))), 1)
        self.assertEqual(self.store.db.execute('SELECT count(*) FROM requests').fetchone(), (messaging.MAX_PENDING,))
        ledger.rebuild_directory()
        with self.store.reservation.owner_slots(now_ms) as (counts, _):
            self.assertEqual(counts[1], messaging.MAX_PENDING)


if __name__ == '__main__':
    unittest.main()
