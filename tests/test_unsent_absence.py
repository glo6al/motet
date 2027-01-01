"""A definitive refusal is absence only for the retained host intent.

Every case uses real fixture files and real admission records. No provider,
worker, network server, child process or auxiliary thread is started.
"""
from contextlib import closing
import copy
import json
from pathlib import Path
import sqlite3
import sys
import unittest
from unittest.mock import patch
import uuid

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'src'))
import officer_messaging as messaging
import officer_owner_admission as host_admission
import server
from duplum import owner_protocol as protocol
from duplum.host_ids import UnsentAbsence
from duplum.namespace import Namespace
from duplum.storage_views import StorageViews
from test_split_refusals_until_5c import refusal_fixture
import test_host_id_unsent as existing


def uid():
    return str(uuid.uuid4())


def rows(db):
    return tuple(db.iterdump()), db.total_changes, db.in_transaction


class UnsentAbsenceTests(unittest.TestCase):
    def ask(self, f):
        return existing.UnsentHostIdTests.ask(self, f)

    def record(self, ident, decision):
        return existing.UnsentHostIdTests.record(self, ident, decision)

    def identity(self, f, ident, decision, **changes):
        row = dict(f.row, request_id=ident, question=decision['question'],
                   created=f.now, state='sending', launched=False)
        row.update(changes)
        return protocol.Identity(row)

    def host_intent(self, f, identity, *, phase='refused', digest=None, result=None):
        # The dormant initializer is explicit. These retained cells are the
        # production table's exact shape; no H row is copied from the caller.
        host_admission.initialize(f.store)
        if result is None:
            result = dict(delivery='not_submitted', request_id=identity.id)
        with f.h, f.store.db:
            f.store.db.execute('INSERT INTO owner_intents VALUES (?,?,?,?,?,?,?,?,?,?)',
                (identity.id, identity.digest if digest is None else digest, phase,
                 json.dumps(identity.dump()), '{}', '{}', None, None, None,
                 json.dumps(result)))

    def admission(self, f, identity, *, kind='not_submitted', accept=False, prune=False):
        bridge = protocol.BridgeAdmissions(f.db, f.d)
        refusal = None if accept else protocol.Refusal(kind, 503, 'A fictional admission refusal.')
        receipt = bridge.admit(identity, now=f.now, refusal=refusal)
        self.assertEqual(receipt['outcome'], 'accepted' if accept else 'refused')
        if prune:
            bridge.prune(identity.id, identity.digest)
        return receipt

    def install_case(self, f, ident, decision, shape):
        identity = self.identity(f, ident, decision)
        if shape != 'free' and not shape.startswith('reservation:'):
            if shape != 'no_host_intent':
                self.host_intent(f, identity, phase='pending' if shape == 'pending' else 'refused')
            if shape == 'other_hash':
                other = self.identity(f, ident, decision, envelope=identity.row['envelope'] + ' Different.')
                self.admission(f, other)
            else:
                self.admission(f, identity, kind='generic' if shape == 'other_kind' else 'not_submitted',
                               accept=shape in ('accepted', 'pruned'), prune=shape == 'pruned')
        if shape.startswith('reservation:'):
            Namespace(f.db, f.d).reserve(ident, shape.partition(':')[2])
        return identity

    def test_eleven_classes_in_both_evidence_orders(self):
        shapes = ('free', 'settled', 'pending', 'other_kind', 'accepted', 'pruned',
                  'other_hash', 'no_host_intent', 'reservation:attachment',
                  'reservation:control', 'reservation:managed')
        allowed = {'free', 'settled', 'pending'}
        for evidence_first in (False, True):
            for shape in shapes:
                with self.subTest(evidence_first=evidence_first, shape=shape), refusal_fixture() as f:
                    ident, decision = self.ask(f)
                    if evidence_first:
                        self.record(ident, decision)
                        self.assertEqual(server.officer_last_unsent()['request_id'], ident)
                    identity = self.install_case(f, ident, decision, shape)
                    before_h, before_d = rows(f.store.db), rows(f.db)
                    digest = None if shape in ('free', 'no_host_intent') or shape.startswith('reservation:') else identity.digest
                    fact = f.store.bridge_host.unsent_absence(ident, digest)
                    expected = (UnsentAbsence.FREE if shape == 'free' else
                                UnsentAbsence.REFUSED_NOT_SUBMITTED if shape in ('settled', 'pending') else
                                UnsentAbsence.OCCUPIED)
                    self.assertIs(fact, expected)
                    self.assertEqual(rows(f.store.db), before_h)
                    self.assertEqual(rows(f.db), before_d)
                    if shape.startswith('reservation:'):
                        with self.assertRaises(messaging.MessagingError):
                            self.record(ident, decision)
                    else:
                        self.record(ident, decision)
                    saved = server.officer_last_unsent()
                    if shape in allowed:
                        self.assertEqual(saved['request_id'], ident)
                        self.assertEqual(saved['decision']['refusal']['delivery'], 'not_submitted')
                    else:
                        self.assertIsNone(saved)
                        self.assertEqual(rows(f.store.db), before_h)
                    self.assertEqual(rows(f.db), before_d)
                    self.assertFalse(f.store.db.in_transaction)
                    self.assertFalse(f.db.in_transaction)

    def test_busy_and_unavailable_in_both_evidence_orders(self):
        for evidence_first in (False, True):
            for failure in ('busy', 'unavailable'):
                with self.subTest(evidence_first=evidence_first, failure=failure), refusal_fixture() as f:
                    ident, decision = self.ask(f)
                    if evidence_first:
                        self.record(ident, decision)
                    before = rows(f.store.db)
                    path = next(row[2] for row in f.db.execute('PRAGMA database_list') if row[1] == 'main')
                    with closing(sqlite3.connect(path, timeout=.02)) as blocker:
                        if failure == 'busy':
                            blocker.execute('BEGIN EXCLUSIVE')
                        else:
                            with f.db:
                                f.db.execute('DROP TABLE owner_admissions')
                        try:
                            with self.assertRaises(messaging.peer_admin.ReadUnavailable):
                                f.store.bridge_host.unsent_absence(ident, None)
                            actions = [lambda: self.record(ident, decision)]
                            if evidence_first:
                                actions.append(server.officer_last_unsent)
                            else:
                                self.assertIsNone(server.officer_last_unsent())
                            for action in actions:
                                with self.assertRaises(messaging.MessagingError) as caught:
                                    action()
                                self.assertEqual(caught.exception.status, 503)
                                self.assertEqual(rows(f.store.db), before)
                        finally:
                            blocker.rollback()

    def test_h_phase_and_result_must_match_even_with_a_definitive_d_refusal(self):
        cases = (('accepted', None), ('admitted_but_pruned', None),
                 ('refused', dict(delivery='unknown', request_id='wrong')),
                 ('refused', dict(delivery='not_submitted', request_id='wrong')))
        for phase, result in cases:
            with self.subTest(phase=phase, result=result), refusal_fixture() as f:
                ident, decision = self.ask(f)
                identity = self.identity(f, ident, decision)
                self.host_intent(f, identity, phase=phase, result=result)
                self.admission(f, identity)
                self.assertIs(f.store.bridge_host.unsent_absence(ident, identity.digest),
                              UnsentAbsence.REFUSED_NOT_SUBMITTED)
                before = rows(f.store.db)
                self.record(ident, decision)
                self.assertIsNone(server.officer_last_unsent())
                self.assertEqual(rows(f.store.db), before)

    def test_hash_is_taken_only_from_the_retained_intent_not_the_ask(self):
        with refusal_fixture() as f:
            ident, decision = self.ask(f)
            identity = self.identity(f, ident, decision)
            self.host_intent(f, identity)
            self.admission(f, identity)
            poisoned = dict(decision, hash='cd' * 32, intent_hash='ef' * 32)
            with f.h, f.store.db:
                f.store.db.execute('UPDATE asks SET decision=? WHERE id=?', (json.dumps(poisoned), ident))
            self.record(ident, poisoned)
            saved = server.officer_last_unsent()
            self.assertEqual(saved['request_id'], ident)
            self.assertEqual(saved['decision']['hash'], 'cd' * 32)
            self.assertEqual(saved['decision']['refusal']['delivery'], 'not_submitted')

    def test_reservation_still_blocks_a_matching_refused_admission(self):
        for category in ('attachment', 'control', 'managed'):
            with self.subTest(category=category), refusal_fixture() as f:
                ident, decision = self.ask(f)
                identity = self.identity(f, ident, decision)
                self.host_intent(f, identity)
                self.admission(f, identity)
                # A damaged/crossing state is intentionally constructed: a
                # matching refusal can never override an independent reservation.
                with f.db:
                    f.db.execute('INSERT INTO foreign_ids VALUES (?,?)', (ident, category))
                self.assertIs(f.store.bridge_host.unsent_absence(ident, identity.digest), UnsentAbsence.OCCUPIED)
                before = rows(f.store.db)
                with self.assertRaises(messaging.MessagingError):
                    self.record(ident, decision)
                self.assertEqual(rows(f.store.db), before)

    def test_changed_intent_between_fact_and_host_transaction_never_writes_evidence(self):
        for change in ('hash', 'phase', 'id'):
            for lookup in (False, True):
                with self.subTest(change=change, lookup=lookup), refusal_fixture() as f:
                    ident, decision = self.ask(f)
                    if lookup:
                        self.record(ident, decision)
                    identity = self.identity(f, ident, decision)
                    self.host_intent(f, identity)
                    self.admission(f, identity)
                    original = type(f.store.bridge_host).unsent_absence
                    changed = []
                    def fact(endpoint, request_id, digest):
                        value = original(endpoint, request_id, digest)
                        self.assertFalse(f.store.db.in_transaction)
                        with f.store.db:
                            replacement = 'ab' * 32 if change == 'hash' else 'accepted' if change == 'phase' else uid()
                            f.store.db.execute('UPDATE owner_intents SET ' + change + '=? WHERE id=?',
                                               (replacement, ident))
                        changed.append(rows(f.store.db))
                        return value
                    with patch.object(type(f.store.bridge_host), 'unsent_absence', fact):
                        if lookup:
                            self.assertIsNone(server.officer_last_unsent())
                        else:
                            self.record(ident, decision)
                    self.assertEqual(len(changed), 1)
                    self.assertEqual(rows(f.store.db), changed[0])

    def test_matching_refusal_evidence_equals_the_real_shared_path(self):
        for phase in ('pending', 'refused'):
            with self.subTest(phase=phase), refusal_fixture() as f:
                ident, decision = self.ask(f)
                raw = f.store.db.execute('SELECT decision FROM asks WHERE id=?', (ident,)).fetchone()[0]
                identity = self.identity(f, ident, decision)
                self.host_intent(f, identity, phase=phase)
                self.admission(f, identity)
                original = f.views
                try:
                    f.views = StorageViews.shared(f.store.db, f.h)
                    self.record(ident, decision)
                    expected = server.officer_last_unsent()
                finally:
                    f.views = original
                with f.h, f.store.db:
                    f.store.db.execute('UPDATE asks SET decision=? WHERE id=?', (raw, ident))
                self.record(ident, decision)
                self.assertEqual(server.officer_last_unsent(), expected)

    def intent_without_d_requires_matching_refusal(self, phase):
        for evidence_first in (False, True):
            for d_refusal in (False, True):
                with self.subTest(phase=phase, evidence_first=evidence_first,
                                  d_refusal=d_refusal), refusal_fixture() as f:
                    ident, decision = self.ask(f)
                    if evidence_first:
                        self.record(ident, decision)
                    identity = self.identity(f, ident, decision)
                    self.host_intent(f, identity, phase=phase)
                    if d_refusal:
                        self.admission(f, identity)
                    before_h, before_d = rows(f.store.db), rows(f.db)
                    self.assertIs(f.store.bridge_host.unsent_absence(ident, identity.digest),
                                  UnsentAbsence.REFUSED_NOT_SUBMITTED if d_refusal else
                                  UnsentAbsence.FREE)
                    self.record(ident, decision)
                    saved = server.officer_last_unsent()
                    if d_refusal:
                        self.assertEqual(saved['request_id'], ident)
                        self.assertEqual(saved['decision']['refusal']['delivery'], 'not_submitted')
                    else:
                        self.assertIsNone(saved, 'A retained intent became a retry source without D confirmation.')
                        self.assertEqual(rows(f.store.db), before_h,
                                         'A send in progress was recorded as never sent.')
                        self.assertIsNone(f.db.execute('SELECT 1 FROM requests WHERE id=?', (ident,)).fetchone())
                        self.assertIsNone(f.db.execute('SELECT 1 FROM owner_admissions WHERE id=?', (ident,)).fetchone())
                    self.assertEqual(rows(f.db), before_d)

    def test_pending_intent_with_empty_d_cannot_record_or_supply_a_retry_source(self):
        self.intent_without_d_requires_matching_refusal('pending')

    def test_refused_intent_with_empty_d_cannot_record_or_supply_a_retry_source(self):
        self.intent_without_d_requires_matching_refusal('refused')

    def assert_no_evidence_written(self, f, ident, decision):
        before_h, before_d = rows(f.store.db), rows(f.db)
        self.record(ident, decision)
        self.assertIsNone(server.officer_last_unsent())
        self.assertEqual(rows(f.store.db), before_h)
        self.assertEqual(rows(f.db), before_d)

    def test_request_body_beside_matching_refusal_is_still_occupied(self):
        with refusal_fixture() as f:
            ident, decision = self.ask(f)
            identity = self.identity(f, ident, decision)
            self.host_intent(f, identity)
            self.admission(f, identity)
            with f.d, f.db:
                f.db.execute('INSERT INTO requests VALUES (?,?)',
                             (ident, json.dumps(identity.row)))
            self.assertIs(f.store.bridge_host.unsent_absence(ident, identity.digest),
                          UnsentAbsence.OCCUPIED)
            self.assert_no_evidence_written(f, ident, decision)

    def test_host_delivery_value_must_be_not_submitted_with_the_matching_id(self):
        with refusal_fixture() as f:
            ident, decision = self.ask(f)
            identity = self.identity(f, ident, decision)
            self.host_intent(f, identity, result=dict(delivery='unknown', request_id=ident))
            self.admission(f, identity)
            self.assertIs(f.store.bridge_host.unsent_absence(ident, identity.digest),
                          UnsentAbsence.REFUSED_NOT_SUBMITTED)
            self.assert_no_evidence_written(f, ident, decision)

    def assert_d_damage_is_unavailable(self, f, ident, decision, digest):
        before_h, before_d = rows(f.store.db), rows(f.db)
        with self.assertRaises(messaging.peer_admin.ReadUnavailable):
            f.store.bridge_host.unsent_absence(ident, digest)
        with self.assertRaises(messaging.MessagingError) as caught:
            self.record(ident, decision)
        self.assertEqual(caught.exception.status, 503)
        self.assertIsNone(server.officer_last_unsent())
        self.assertEqual(rows(f.store.db), before_h)
        self.assertEqual(rows(f.db), before_d)

    def test_stored_d_refusal_must_pass_the_real_receipt_validator(self):
        with refusal_fixture() as f:
            ident, decision = self.ask(f)
            identity = self.identity(f, ident, decision)
            self.host_intent(f, identity)
            self.admission(f, identity)
            with f.d, f.db:
                f.db.execute('UPDATE owner_refusals SET status=200 WHERE id=? AND hash=?',
                             (ident, identity.digest))
            self.assert_d_damage_is_unavailable(f, ident, decision, identity.digest)

    def test_d_refused_binding_without_its_profile_is_unavailable_not_free(self):
        with refusal_fixture() as f:
            ident, decision = self.ask(f)
            identity = self.identity(f, ident, decision)
            self.host_intent(f, identity)
            self.admission(f, identity)
            with f.d, f.db:
                f.db.execute('DELETE FROM owner_refusals WHERE id=? AND hash=?',
                             (ident, identity.digest))
            self.assert_d_damage_is_unavailable(f, ident, decision, identity.digest)

    def seed_occupied_d_membership(self, f, ident, decision, table):
        # Full persisted row shapes, matching the corresponding production
        # statement writers. Each fixture has exactly this one new membership.
        identity = self.identity(f, ident, decision)
        statements = {
            'requests': ('INSERT INTO requests VALUES (?,?)',
                         (ident, json.dumps(identity.row))),
            'peer_requests': ('INSERT INTO peer_requests VALUES (?,?,?,?,?,?,?)',
                              (uid(), uid(), f.row['agent'], 'ab' * 32, ident, f.now, None)),
            'shared_bridge_requests': ('INSERT INTO shared_bridge_requests VALUES (?,?,?,?,?,?,?,?,?)',
                                      (uid(), f.row['agent'], '{}', 'ab' * 32, ident, uid(),
                                       f.now, None, 'Fictional message')),
            'peer_execution': ('INSERT INTO peer_execution VALUES (?,?,?,?,?,?)',
                               (ident, f.row['agent'], f.now, 'reserved', 'pending', '{}')),
            'peer_execution_events': ('INSERT INTO peer_execution_events VALUES (?,?,?,?,?,?,?,?,?)',
                                      (uid(), ident, 'retired', 'owner_requested_clear_unresolved_attempt',
                                       f.now, f.now, 'uncertain', 'retired', 'ab' * 32)),
            'peer_reply_admissions': ('INSERT INTO peer_reply_admissions VALUES (?,?)',
                                     (ident, 'ab' * 32)),
        }
        statement, parameters = statements[table]
        with f.d, f.db:
            f.db.execute(statement, parameters)

    def test_each_non_admission_d_membership_is_occupied_and_never_unsent_evidence(self):
        for table in ('requests', 'peer_requests', 'shared_bridge_requests',
                      'peer_execution', 'peer_execution_events', 'peer_reply_admissions'):
            with self.subTest(table=table), refusal_fixture() as f:
                ident, decision = self.ask(f)
                self.seed_occupied_d_membership(f, ident, decision, table)
                self.assertIsNone(f.db.execute('SELECT 1 FROM owner_admissions WHERE id=?', (ident,)).fetchone())
                self.assertIs(f.store.bridge_host.unsent_absence(ident, None),
                              UnsentAbsence.OCCUPIED)
                self.assert_no_evidence_written(f, ident, decision)

    def test_d_fact_has_one_read_transaction_and_no_h_statement(self):
        with refusal_fixture() as f:
            ident, decision = self.ask(f)
            identity = self.identity(f, ident, decision)
            self.host_intent(f, identity)
            self.admission(f, identity)
            host_sql, bridge_sql = [], []
            f.store.db.set_trace_callback(host_sql.append)
            f.db.set_trace_callback(bridge_sql.append)
            try:
                self.assertIs(f.store.bridge_host.unsent_absence(ident, identity.digest),
                              UnsentAbsence.REFUSED_NOT_SUBMITTED)
            finally:
                f.store.db.set_trace_callback(None)
                f.db.set_trace_callback(None)
            self.assertEqual(host_sql, [])
            self.assertEqual([sql for sql in bridge_sql if sql in ('BEGIN', 'COMMIT', 'ROLLBACK')],
                             ['BEGIN', 'COMMIT'])
            self.assertFalse(f.store.db.in_transaction)
            self.assertFalse(f.db.in_transaction)


if __name__ == '__main__':
    unittest.main()
