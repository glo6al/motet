"""Unsent evidence uses D authority before H's existing write transaction.

Two real SQLite files, bounded fixture locks, no provider or helper threads.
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
import server
from duplum.namespace import Namespace
from test_split_refusals_until_5c import refusal_fixture


def uid():
    return str(uuid.uuid4())


def snapshot(db):
    return tuple(db.iterdump()), db.total_changes, db.in_transaction


class UnsentHostIdTests(unittest.TestCase):
    def ask(self, f, ident=None, *, retry_from=None):
        ident = ident or uid()
        decision = dict(kind='relay', agent=f.row['agent'], name='Fictional delivery',
                        question='Inspect a fictional parser.', ordinary_send=True)
        if retry_from:
            decision['retry_from'] = retry_from
        f.store.claim_ask(ident, 'Tell Fictional delivery to inspect a fictional parser.')
        f.store.decide_ask(ident, decision)
        return ident, decision

    def record(self, ident, decision, reason='A fictional not-submitted result.'):
        return server.officer_record_unsent(ident, decision, messaging.MessageNotSubmitted(503, reason))

    def test_free_ask_records_and_replays_without_reserving_its_future_delivery_id(self):
        with refusal_fixture() as f:
            ident, decision = self.ask(f)
            before_d = snapshot(f.db)
            self.record(ident, decision)
            retained = server.officer_last_unsent()
            self.assertEqual(retained['request_id'], ident)
            self.assertEqual(retained['decision']['refusal']['delivery'], 'not_submitted')
            self.assertIsNone(f.db.execute('SELECT class FROM foreign_ids WHERE id=?', (ident,)).fetchone())
            self.assertEqual(snapshot(f.db), before_d)
            self.assertFalse(f.store.db.in_transaction)

    def test_bridge_delivery_blocks_recording_and_the_latest_unsent_lookup(self):
        with refusal_fixture() as f:
            ident, decision = self.ask(f, f.ident)
            before = snapshot(f.store.db)
            self.assertIsNone(self.record(ident, decision))
            self.assertEqual(snapshot(f.store.db), before)
            decision['unsent'] = dict(agent=decision['agent'], question=decision['question'],
                                     name=decision['name'], state='unsent', time=f.now)
            with f.h, f.store.db:
                f.store.db.execute('UPDATE asks SET decision=? WHERE id=?', (json.dumps(decision), ident))
            before = snapshot(f.store.db)
            self.assertIsNone(server.officer_last_unsent())
            self.assertEqual(snapshot(f.store.db), before)

    def test_every_reserved_class_refuses_without_host_writes(self):
        with refusal_fixture() as f:
            for category in ('attachment', 'control', 'managed'):
                ident, decision = self.ask(f)
                Namespace(f.db, f.d).reserve(ident, category)
                before_h, before_d = snapshot(f.store.db), snapshot(f.db)
                with self.assertRaises(messaging.MessagingError) as caught:
                    self.record(ident, decision)
                self.assertEqual(caught.exception.status, 409)
                self.assertEqual(str(caught.exception), 'That identifier belongs to another owner or peer operation.')
                self.assertEqual(snapshot(f.store.db), before_h)
                self.assertEqual(snapshot(f.db), before_d)

    def test_retry_source_is_read_before_h_writer_and_both_updates_settle_together(self):
        with refusal_fixture() as f:
            source_id, source = self.ask(f)
            self.record(source_id, source)
            ident, retry = self.ask(f, retry_from=source_id)
            observations, statements = [], []
            original = Namespace.host_id_status
            def checked(ns, value):
                observations.append((f.h.depth, f.d.depth, f.store.db.in_transaction, f.db.in_transaction, len(statements)))
                return original(ns, value)
            f.store.db.set_trace_callback(statements.append)
            try:
                with patch.object(Namespace, 'host_id_status', checked):
                    self.record(ident, retry, 'Another fictional refusal.')
            finally:
                f.store.db.set_trace_callback(None)
            self.assertTrue(observations)
            self.assertTrue(all(h and d and not ht and not dt for h, d, ht, dt, _ in observations),
                            'An authority lookup ran inside H writer or without H-before-D.')
            current_read = next(i for i, sql in enumerate(statements)
                                if sql.startswith('SELECT decision FROM main.asks WHERE id='))
            self.assertTrue(all(position <= current_read for *_, position in observations),
                            'Retry source was re-read inside the host settlement region.')
            current = json.loads(f.store.db.execute('SELECT decision FROM asks WHERE id=?', (ident,)).fetchone()[0])
            source = json.loads(f.store.db.execute('SELECT decision FROM asks WHERE id=?', (source_id,)).fetchone()[0])
            self.assertEqual(current['refusal']['delivery'], 'not_submitted')
            self.assertEqual(source['unsent']['reason'], 'Another fictional refusal.')
            self.assertFalse(f.store.db.in_transaction)
            self.assertFalse(f.db.in_transaction)

    def test_a_failed_current_update_rolls_back_the_source_refresh_too(self):
        with refusal_fixture() as f:
            source_id, source = self.ask(f)
            self.record(source_id, source)
            ident, retry = self.ask(f, retry_from=source_id)
            with f.store.db:
                f.store.db.execute("CREATE TRIGGER fictional_refusal BEFORE UPDATE ON asks WHEN NEW.id='" + ident +
                                   "' BEGIN SELECT RAISE(ABORT,'fictional failure'); END")
            before = tuple(f.store.db.iterdump())
            with self.assertRaisesRegex(sqlite3.IntegrityError, 'fictional failure'):
                self.record(ident, retry, 'A different fictional reason.')
            self.assertEqual(tuple(f.store.db.iterdump()), before)
            self.assertFalse(f.store.db.in_transaction)

    def test_busy_or_missing_bridge_never_authorizes_evidence_or_a_late_lookup(self):
        with refusal_fixture() as f:
            ident, decision = self.ask(f)
            self.record(ident, decision)
            before_h = snapshot(f.store.db)
            path = next(row[2] for row in f.db.execute('PRAGMA database_list') if row[1] == 'main')
            with closing(sqlite3.connect(path, timeout=.02)) as other:
                other.execute('BEGIN EXCLUSIVE')
                try:
                    for action in (lambda: self.record(ident, decision), server.officer_last_unsent):
                        with self.assertRaises(messaging.MessagingError) as caught:
                            action()
                        self.assertEqual(caught.exception.status, 503)
                finally:
                    other.rollback()
            self.assertEqual(snapshot(f.store.db), before_h)
            with f.db:
                f.db.execute('DROP TABLE foreign_ids')
            for action in (lambda: self.record(ident, decision), server.officer_last_unsent):
                with self.assertRaises(messaging.MessagingError) as caught:
                    action()
                self.assertEqual(caught.exception.status, 503)
            self.assertEqual(snapshot(f.store.db), before_h)

    def test_existing_host_transaction_is_not_settled_by_recording(self):
        with refusal_fixture() as f:
            ident, decision = self.ask(f)
            f.store.db.execute('BEGIN IMMEDIATE')
            before = snapshot(f.store.db)
            try:
                with self.assertRaises(messaging.MessagingError) as caught:
                    self.record(ident, decision)
                self.assertEqual(caught.exception.status, 503)
                self.assertEqual(snapshot(f.store.db), before)
            finally:
                f.store.db.rollback()


if __name__ == '__main__':
    unittest.main()
