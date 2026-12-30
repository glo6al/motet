"""Fresh ask authority precedes H writes; retained interpretation replays first.

Real, explicitly split SQLite files and the existing bounded ranked locks are
used. No provider, model, server, native command or auxiliary thread is started.
"""
from contextlib import closing
import json
from pathlib import Path
import sqlite3
import sys
import unittest
from unittest.mock import patch
import uuid

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'src'))
import _duplum_path
import officer_messaging as messaging
from duplum.namespace import Namespace
from duplum.split_requests import SplitNotReady
from test_split_refusals_until_5c import refusal_fixture


def uid():
    return str(uuid.uuid4())


def snapshot(db):
    return tuple(db.iterdump()), db.total_changes, db.in_transaction


class AskHostIdTests(unittest.TestCase):
    text = 'Inspect the fictional parser once.'

    def test_fresh_free_and_delivery_ids_are_claimed_without_a_reservation(self):
        with refusal_fixture() as f:
            before_d = snapshot(f.db)
            for ident in (uid(), f.ident):
                with self.subTest(delivery=ident == f.ident):
                    self.assertIsNone(f.store.claim_ask(ident, self.text))
                    self.assertEqual(f.store.db.execute(
                        'SELECT user_text,decision FROM asks WHERE id=?', (ident,)).fetchone(),
                        (self.text, None))
                    self.assertIsNone(f.db.execute('SELECT class FROM foreign_ids WHERE id=?', (ident,)).fetchone())
                    self.assertFalse(f.store.db.in_transaction)
                    self.assertFalse(f.db.in_transaction)
                    self.assertEqual(snapshot(f.db), before_d)

    def test_every_reserved_class_including_a_burned_attachment_id_refuses_without_h_writes(self):
        with refusal_fixture() as f:
            for category in ('attachment', 'control', 'managed'):
                with self.subTest(category=category):
                    ident = uid()
                    Namespace(f.db, f.d).reserve(ident, category)
                    before_h, before_d = snapshot(f.store.db), snapshot(f.db)
                    with self.assertRaises(messaging.MessagingError) as caught:
                        f.store.claim_ask(ident, self.text)
                    self.assertEqual(caught.exception.status, 409)
                    self.assertEqual(str(caught.exception),
                                     'That identifier belongs to another owner or peer operation.')
                    self.assertEqual(snapshot(f.store.db), before_h)
                    self.assertEqual(snapshot(f.db), before_d)

    def test_busy_or_missing_delivery_namespace_never_creates_an_ask(self):
        with refusal_fixture() as f:
            path = next(row[2] for row in f.db.execute('PRAGMA database_list') if row[1] == 'main')
            before_h = snapshot(f.store.db)
            with closing(sqlite3.connect(path, timeout=.02)) as other:
                other.execute('BEGIN EXCLUSIVE')
                try:
                    with self.assertRaises(messaging.MessagingError) as caught:
                        f.store.claim_ask(uid(), self.text)
                    self.assertEqual(caught.exception.status, 503)
                    self.assertEqual(str(caught.exception), str(SplitNotReady()))
                finally:
                    other.rollback()
            self.assertEqual(snapshot(f.store.db), before_h)
            self.assertFalse(f.db.in_transaction)
            with f.db:
                f.db.execute('DROP TABLE foreign_ids')
            with self.assertRaises(messaging.MessagingError) as caught:
                f.store.claim_ask(uid(), self.text)
            self.assertEqual(caught.exception.status, 503)
            self.assertEqual(str(caught.exception), str(SplitNotReady()))
            self.assertEqual(snapshot(f.store.db), before_h)
            self.assertFalse(f.db.in_transaction)

    def test_decided_and_pending_ask_replays_return_before_the_bridge_read(self):
        with refusal_fixture() as f:
            decided, pending = uid(), uid()
            self.assertIsNone(f.store.claim_ask(decided, self.text))
            decision = dict(kind='none', text='A fictional retained answer.')
            self.assertEqual(f.store.decide_ask(decided, decision), decision)
            self.assertIsNone(f.store.claim_ask(pending, self.text))
            before_h, before_d = snapshot(f.store.db), snapshot(f.db)
            with patch.object(Namespace, 'host_id_status',
                              side_effect=AssertionError('A retained ask read D.')) as status:
                self.assertEqual(f.store.claim_ask(decided, self.text), decision)
                with self.assertRaises(messaging.MessagingError) as caught:
                    f.store.claim_ask(pending, self.text)
                self.assertEqual(caught.exception.status, 409)
                self.assertEqual(str(caught.exception),
                                 'Request interpretation already started; check status. It will not be resent.')
                status.assert_not_called()
            self.assertEqual(snapshot(f.store.db), before_h)
            self.assertEqual(snapshot(f.db), before_d)

    def test_authority_is_read_under_h_then_d_before_the_first_host_write(self):
        with refusal_fixture() as f:
            observed, statements = [], []
            original = Namespace.host_id_status
            def checked(namespace, ident):
                observed.append((f.h.depth, f.d.depth, f.store.db.in_transaction,
                                 f.db.in_transaction, len(statements)))
                return original(namespace, ident)
            f.store.db.set_trace_callback(statements.append)
            try:
                with patch.object(Namespace, 'host_id_status', checked):
                    self.assertIsNone(f.store.claim_ask(uid(), self.text))
            finally:
                f.store.db.set_trace_callback(None)
            self.assertEqual(len(observed), 1)
            h, d, h_transaction, d_transaction, position = observed[0]
            self.assertTrue(h and d, 'Namespace read lacks ordered H/D ownership.')
            self.assertFalse(h_transaction, 'The D read happened inside H writer.')
            self.assertFalse(d_transaction, 'The endpoint borrowed a foreign D transaction.')
            self.assertFalse(any(sql.lstrip().upper().startswith(('BEGIN', 'INSERT', 'UPDATE', 'DELETE'))
                                 for sql in statements[:position]))
            self.assertTrue(any(sql.lstrip().upper().startswith('INSERT INTO ASKS')
                                for sql in statements[position:]))
            self.assertFalse(f.store.db.in_transaction)
            self.assertFalse(f.db.in_transaction)

    def test_untyped_or_unavailable_status_never_authorizes_a_fresh_ask(self):
        from duplum.host_ids import HostIdStatus, HostIdState
        with refusal_fixture() as f:
            before_h, before_d = snapshot(f.store.db), snapshot(f.db)
            for value in ('free', None, HostIdStatus(HostIdState.UNAVAILABLE)):
                with self.subTest(value_type=type(value).__name__):
                    with patch.object(type(f.store.bridge_host), 'host_id_status', return_value=value):
                        with self.assertRaises(messaging.MessagingError) as caught:
                            f.store.claim_ask(uid(), self.text)
                        self.assertEqual(caught.exception.status, 503)
            self.assertEqual(snapshot(f.store.db), before_h)
            self.assertEqual(snapshot(f.db), before_d)

    def test_policy_requires_the_existing_host_lock_and_refuses_unknown_kinds(self):
        with refusal_fixture() as f:
            before_h, before_d = snapshot(f.store.db), snapshot(f.db)
            with self.assertRaises(messaging.MessagingError) as caught:
                f.store._host_id(uid(), 'ask')
            self.assertEqual(caught.exception.status, 503)
            with f.h:
                with self.assertRaisesRegex(ValueError, 'Unknown host ID rule'):
                    f.store._host_id(uid(), 'invented')
            self.assertEqual(snapshot(f.store.db), before_h)
            self.assertEqual(snapshot(f.db), before_d)

    def test_validation_and_changed_text_refuse_before_any_bridge_read(self):
        with refusal_fixture() as f:
            ident = uid()
            self.assertIsNone(f.store.claim_ask(ident, self.text))
            before_h, before_d = snapshot(f.store.db), snapshot(f.db)
            with patch.object(Namespace, 'host_id_status',
                              side_effect=AssertionError('Invalid or replay text reached D.')) as status:
                for request_id, text, code in (('not-an-id', self.text, 400),
                                              (uid(), '', 400),
                                              (ident, 'Different fictional text.', 409)):
                    with self.subTest(code=code):
                        with self.assertRaises(messaging.MessagingError) as caught:
                            f.store.claim_ask(request_id, text)
                        self.assertEqual(caught.exception.status, code)
                status.assert_not_called()
            self.assertEqual(snapshot(f.store.db), before_h)
            self.assertEqual(snapshot(f.db), before_d)


if __name__ == '__main__':
    unittest.main()
