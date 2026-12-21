"""Owner admission boundaries, using real disposable storage and no transports."""
from contextlib import closing, contextmanager
import json
from pathlib import Path
import sqlite3
import sys
import time
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'src'))
import officer_messaging as messaging
import test_attachments_owner_guards as fixtures
from test_attachments_owner_transport import FaultConnection


PENDING = 'Too many unresolved message deliveries are being tracked. Older messages may still run; no new message was sent.'
HISTORY = 'Message history is at its storage limit. No new message was sent.'
RECENT = 'Too many messages were submitted in the last minute. No new message was sent.'


class OwnerAdmissionFenceTests(unittest.TestCase):
    @contextmanager
    def fixture(self, guarded):
        connect = sqlite3.connect
        def fault_connection(*args, **kwargs):
            kwargs.setdefault('factory', FaultConnection)
            return connect(*args, **kwargs)
        f = fixtures.MessagingGuardTests(methodName='runTest')
        with patch.object(sqlite3, 'connect', side_effect=fault_connection):
            f.setUp()
            try:
                ledger = f.installed() if guarded else None
                yield f, ledger
            finally:
                if f.store is not None:
                    f.store.db.commit_fault = ''
                f.doCleanups()

    def seed(self, f, number, *, state='answered', age=120, **extra):
        for _ in range(number):
            ident = fixtures.uid()
            fixtures.insert(f.store.db, 'requests', (ident, json.dumps(f.row(ident, state=state, age=age, **extra))))
        f.store.db.commit()

    def refusal(self, f, text, *, identity=None, admission=None):
        with self.assertRaises(messaging.MessagingError) as caught:
            f.store.submit(f.agent, 'A distinct fictional instruction.', identity or fixtures.uid(), f.agents,
                           **({'admission': admission} if admission else {}))
        self.assertEqual(caught.exception.status, 429)
        self.assertEqual(str(caught.exception), text)

    def test_pending_history_and_recent_exact_boundaries_on_both_paths(self):
        for guarded in (False, True):
            for count, state, age, text in ((7, 'unknown', 120, PENDING),
                                             (255, 'answered', 120, HISTORY),
                                             (9, 'answered', 1, RECENT)):
                with self.subTest(guarded=guarded, boundary=text), self.fixture(guarded) as (f, ledger):
                    self.seed(f, count, state=state, age=age)
                    if ledger:
                        ledger.rebuild_directory()
                    self.assertEqual(f.new_message()['state'], 'sending')
                    self.refusal(f, text)

    def test_combined_attachment_and_ordinary_boundaries_use_the_same_slots(self):
        for count, state, age, text in ((6, 'unknown', 120, PENDING),
                                         (254, 'answered', 120, HISTORY),
                                         (8, 'answered', 1, RECENT)):
            with self.subTest(boundary=text), self.fixture(True) as (f, ledger):
                self.seed(f, count, state=state, age=age)
                ledger.rebuild_directory()
                native = fixtures.admission(f.agent)
                ledger.admit(native, now_ms=int(time.time() * 1000))
                self.assertEqual(f.new_message()['state'], 'sending')
                self.refusal(f, text)

    def test_live_limits_and_slot_checker_are_used_by_both_paths(self):
        for guarded in (False, True):
            for constant, state, expected in (('MAX_PENDING', 'unknown', PENDING),
                                                ('MAX_RECORDS', 'answered', HISTORY)):
                with self.subTest(guarded=guarded, constant=constant), self.fixture(guarded) as (f, ledger):
                    self.seed(f, 1, state=state)
                    if ledger:
                        ledger.rebuild_directory()
                    with patch.object(messaging, constant, 1), patch.object(
                            f.store, '_check_owner_slots', wraps=f.store._check_owner_slots) as check:
                        self.refusal(f, expected)
                    self.assertEqual(check.call_count, 1)

    def test_old_class_slot_checker_patch_decides_both_admissions(self):
        for guarded in (False, True):
            with self.subTest(guarded=guarded), self.fixture(guarded) as (f, ledger):
                ident = fixtures.uid()
                with patch.object(messaging.MessagingStore, '_check_owner_slots',
                                  side_effect=messaging.MessagingError(429, 'Fictional live slot refusal.')) as check:
                    with self.assertRaises(messaging.MessagingError) as caught:
                        f.store.submit(f.agent, 'A fictional instruction.', ident, f.agents,
                                       admission=lambda: self.fail('The slot checker must decide before the hook'))
                self.assertEqual((caught.exception.status, str(caught.exception)), (429, 'Fictional live slot refusal.'))
                self.assertEqual(check.call_count, 1)
                self.assertIsNone(f.store.db.execute('SELECT 1 FROM requests WHERE id=?', (ident,)).fetchone())

    def test_pending_refusal_precedes_history_and_history_precedes_recent(self):
        for guarded in (False, True):
            with self.subTest(guarded=guarded), self.fixture(guarded) as (f, ledger):
                self.seed(f, 10, state='unknown', age=1)
                if ledger:
                    ledger.rebuild_directory()
                with patch.object(messaging, 'MAX_RECORDS', 10):
                    self.refusal(f, PENDING)
                with patch.object(messaging, 'MAX_PENDING', 11), patch.object(messaging, 'MAX_RECORDS', 10):
                    self.refusal(f, HISTORY)

    def test_peer_rows_do_not_consume_owner_slots_on_either_path(self):
        for guarded in (False, True):
            with self.subTest(guarded=guarded), self.fixture(guarded) as (f, ledger):
                f.peer(age=1)
                if ledger:
                    ledger.rebuild_directory()
                with patch.object(messaging, 'MAX_PENDING', 1), patch.object(messaging, 'MAX_RECORDS', 1):
                    self.assertEqual(f.new_message()['state'], 'sending')

    def test_guarded_late_protected_id_precedes_duplicate_and_full_slots(self):
        with self.fixture(True) as (f, ledger):
            ident = fixtures.uid()
            self.seed(f, 8, state='unknown')
            fixtures.insert(f.store.db, 'requests', (ident, json.dumps(f.row(ident))))
            fixtures.held_key(f.store.db, ident)
            f.store.db.commit()
            ledger.rebuild_directory()
            # Bypass only the preliminary lookup, modeling a conflicting ID that
            # appears after that lookup but before the guarded writer rechecks it.
            with patch.object(f.store, '_existing_submission', return_value=None):
                with self.assertRaises(messaging.MessagingError) as caught:
                    f.store.submit(f.agent, 'A different fictional prompt.', ident, f.agents,
                                   admission=lambda: self.fail('A protected ID cannot enter the hook'))
            self.assertEqual((caught.exception.status, str(caught.exception)),
                             (409, 'That identifier is protected by owner attachment storage.'))

    def test_guarded_late_duplicate_precedes_full_slots_and_hook(self):
        with self.fixture(True) as (f, ledger):
            ident = fixtures.uid()
            self.seed(f, 8, state='unknown')
            fixtures.insert(f.store.db, 'requests', (ident, json.dumps(f.row(ident))))
            f.store.db.commit()
            ledger.rebuild_directory()
            # The actual guarded duplicate check must win even if the early
            # lookup completed before this competing record became visible.
            with patch.object(f.store, '_existing_submission', return_value=None):
                with self.assertRaises(messaging.MessagingError) as caught:
                    f.store.submit(f.agent, 'A different fictional prompt.', ident, f.agents,
                                   admission=lambda: self.fail('A duplicate cannot enter the hook'))
            self.assertEqual((caught.exception.status, str(caught.exception)),
                             (409, 'That identifier is reserved for a different operation.'))

    def test_slots_precede_hook_and_hook_refusal_precedes_row_write(self):
        for guarded in (False, True):
            with self.subTest(guarded=guarded), self.fixture(guarded) as (f, ledger):
                self.seed(f, 8, state='unknown')
                if ledger:
                    ledger.rebuild_directory()
                self.refusal(f, PENDING, admission=lambda: self.fail('Full slots must win before the hook'))
            with self.subTest(guarded=guarded, refusal='hook'), self.fixture(guarded) as (f, ledger):
                @contextmanager
                def refuse():
                    raise messaging.MessageNotSubmitted(409, 'The earlier conversation changed.')
                    yield
                with patch.object(f.store, '_write_request', side_effect=AssertionError('The writer must not run')):
                    with self.assertRaises(messaging.MessageNotSubmitted) as caught:
                        f.store.submit(f.agent, 'A fictional instruction.', fixtures.uid(), f.agents, admission=refuse)
                self.assertEqual(str(caught.exception), 'The earlier conversation changed.')

    def test_retry_consumption_and_row_commit_or_rollback_together(self):
        for guarded in (False, True):
            for outcome in ('commit', 'abort', 'write_failure', 'commit_failure'):
                with self.subTest(guarded=guarded, outcome=outcome), self.fixture(guarded) as (f, ledger):
                    request, retry = fixtures.uid(), fixtures.uid()
                    db = f.store.db
                    db.execute('INSERT INTO asks VALUES (?,?,?,?)',
                               (retry, 'A fictional unsent instruction.', time.time(), json.dumps({'retry_state': 'unsent'})))
                    db.commit()
                    @contextmanager
                    def consume_retry():
                        db.execute('UPDATE asks SET decision=? WHERE id=?',
                                   (json.dumps({'retry_state': 'consumed'}), retry))
                        if outcome == 'abort':
                            raise messaging.MessageNotSubmitted(409, 'The earlier conversation changed.')
                        if outcome == 'commit_failure':
                            db.commit_fault = 'before'
                        try:
                            yield
                        finally:
                            # The admission fence cannot release before the durable
                            # outcome. An independent reader sees both writes or neither.
                            with closing(sqlite3.connect(f.path)) as observer:
                                row = observer.execute('SELECT 1 FROM requests WHERE id=?', (request,)).fetchone()
                                decision = json.loads(observer.execute('SELECT decision FROM asks WHERE id=?', (retry,)).fetchone()[0])
                            self.assertEqual(bool(row), outcome == 'commit')
                            self.assertEqual(decision['retry_state'], 'consumed' if outcome == 'commit' else 'unsent')
                    write = f.store._write_request
                    def failing_write(*args, **kwargs):
                        write(*args, **kwargs)
                        if outcome == 'write_failure':
                            raise sqlite3.OperationalError('Fictional row write failure')
                    with patch.object(f.store, '_write_request', side_effect=failing_write):
                        if outcome == 'commit':
                            f.store.submit(f.agent, 'A fictional retried instruction.', request, f.agents, admission=consume_retry)
                        else:
                            with self.assertRaises((messaging.MessageNotSubmitted, sqlite3.OperationalError)):
                                f.store.submit(f.agent, 'A fictional retried instruction.', request, f.agents, admission=consume_retry)
                    db.commit_fault = ''
                    self.assertFalse(db.in_transaction)
                    self.assertEqual(bool(db.execute('SELECT 1 FROM requests WHERE id=?', (request,)).fetchone()), outcome == 'commit')
                    self.assertEqual(json.loads(db.execute('SELECT decision FROM asks WHERE id=?', (retry,)).fetchone()[0])['retry_state'],
                                     'consumed' if outcome == 'commit' else 'unsent')


if __name__ == '__main__':
    unittest.main()
