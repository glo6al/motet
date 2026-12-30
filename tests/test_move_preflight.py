"""The same move decisions with real host-owned read functions."""
from contextlib import nullcontext
import json
import sqlite3
import importlib.util
from pathlib import Path
import sys
import unittest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / 'src'))
import officer_move_preflight
from duplum.owner_protocol import Identity
from duplum.protection import HostProtectionOperation


class FixtureProtection(HostProtectionOperation):
    """Only these fabricated records use the constant clear classification."""
    def classified_rows(self, db):
        return db.execute('SELECT id,CASE WHEN (0)=0 THEN data END,(0) FROM requests')

spec = importlib.util.spec_from_file_location('isolated_move_cases', ROOT / 'duplum/tests/test_move_preflight.py')
cases = importlib.util.module_from_spec(spec)
spec.loader.exec_module(cases)


move = cases.move
records, uid, prepared = cases.records, cases.uid, cases.prepared

INTENTS = 'CREATE TABLE owner_intents (id TEXT,source_id TEXT,phase TEXT,hash TEXT,identity TEXT)'


def seed_intent(db, ident, phase, source=None):
    identity = Identity(prepared(request_id=ident))
    db.execute('INSERT INTO owner_intents VALUES (?,?,?,?,?)',
               (ident, source, phase, identity.digest, json.dumps(identity.dump())))


class HostFactsTests(cases.QuietTests):
    def reader(self, db):
        if hasattr(self, 'supplied_facts'):
            return super().reader(db)
        return lambda kinds: officer_move_preflight.read_host_facts(db, kinds)


    def test_pending_intent_and_admitting_copy_are_independent_reasons(self):
        with records() as (db, lock):
            db.execute(INTENTS)
            db.execute('CREATE TABLE owner_copies (id TEXT,data TEXT)')
            db.execute('CREATE TABLE owner_mirror_cursor (cursor INTEGER)')
            db.execute('CREATE TABLE owner_mirror_reports (id TEXT)')
            pending = uid()
            seed_intent(db, pending, 'pending')
            db.execute('INSERT INTO owner_copies VALUES (?,?)', (uid(), '{"state":"admitting"}'))
            db.commit()
            self.assertEqual(self.check(db, lock), dict(owner_intent_pending=1, owner_copy_admitting=1))
            facts = officer_move_preflight.read_host_facts(db, ())
            self.assertEqual(facts.record_reasons[pending], ('owner_intent_pending',))


    def test_report_table_is_part_of_the_complete_dormant_mirror_group(self):
        with records() as (db, lock):
            db.execute('CREATE TABLE owner_copies (id TEXT,data TEXT)')
            db.execute('CREATE TABLE owner_mirror_cursor (cursor INTEGER)')
            db.commit()
            self.assertEqual(self.check(db, lock), dict(could_not_read=1))
            db.execute('CREATE TABLE owner_mirror_reports (id TEXT)')
            db.commit()
            self.assertEqual(self.check(db, lock), {})

    def test_retry_reservation_is_not_just_an_old_unsent_message(self):
        with records() as (db, lock):
            db.execute('INSERT INTO asks VALUES (?,?,?,?)', (uid(), 'Fictional', 1,
                       json.dumps(dict(unsent=dict(state='retrying', retrying_by=uid())))))
            db.commit()
            self.assertEqual(self.check(db, lock).get('retry_reserved'), 1)


    def test_missing_namespace_partial_mirror_and_partial_attachment_groups_refuse(self):
        for statement in ('DROP TABLE foreign_ids', 'CREATE TABLE owner_copies (id TEXT,data TEXT)',
                          'CREATE TABLE owner_attachment_links (owner_request_id TEXT)'):
            with self.subTest(statement=statement), records() as (db, lock):
                db.execute(statement); db.commit()
                self.assertEqual(self.check(db, lock), dict(could_not_read=1))
        with records() as (db, lock):
            for table in ('owner_attachment_links', 'owner_attachment_outcomes'):
                db.execute('CREATE TABLE ' + table + ' (owner_request_id TEXT)')
            db.commit()
            self.assertEqual(self.check(db, lock), dict(could_not_read=1))


    def test_every_host_membership_and_allowed_delivery_provenance_overlap(self):
        with records() as (db, lock):
            row = prepared(state='answered')
            self.seed(db, row)
            control, ended, other, intent, source, copy_id = [uid() for _ in range(6)]
            db.execute('INSERT INTO controls VALUES (?,?)', (control, '{}'))
            db.execute('INSERT INTO expired_controls VALUES (?)', (ended,))
            db.execute('INSERT INTO asks VALUES (?,?,?,NULL)', (row['request_id'], 'Fictional', 1))
            db.execute('INSERT INTO request_fulfillments VALUES (?,?,?)', (row['request_id'], other, 1))
            db.execute(INTENTS)
            db.execute('CREATE TABLE owner_copies (id TEXT,data TEXT)')
            db.execute('CREATE TABLE owner_mirror_cursor (cursor INTEGER)')
            db.execute('CREATE TABLE owner_mirror_reports (id TEXT)')
            seed_intent(db, intent, 'accepted', source)
            db.execute('INSERT INTO owner_copies VALUES (?,?)', (copy_id, '{"state":"answered"}'))
            db.commit()
            with move.inspection_window(db, lock, nullcontext()) as token:
                found = move.host_kept_ids(db, token, payload_sql=FixtureProtection(), host_reader=self.reader(db))
            self.assertEqual(found, {control: frozenset({'controls.id'}), ended: frozenset({'expired_controls.id'}),
                row['request_id']: frozenset({'asks.id', 'request_fulfillments.request_id'}),
                other: frozenset({'request_fulfillments.control_request_id'}), intent: frozenset({'owner_intents.id'}),
                source: frozenset({'owner_intents.source_id'}), copy_id: frozenset({'owner_copies.id'})})
            self.assertEqual(self.check(db, lock), {})


    def test_cross_column_quarantine_is_reported_by_the_whole_quiet_check(self):
        for protected in ('owner_attachment_links', 'owner_attachment_outcomes'):
            with self.subTest(protected=protected), records() as (db, lock):
                ident = uid()
                for table in ('owner_attachment_links', 'owner_attachment_outcomes'):
                    db.execute('CREATE TABLE ' + table + ' (owner_request_id TEXT)')
                db.execute('CREATE TABLE owner_attachment_payload_permit (slot INTEGER)')
                db.execute('INSERT INTO ' + protected + ' VALUES (?)', (ident,))
                db.execute('INSERT INTO peer_reply_admissions VALUES (?,?)', (ident, 'fictional'))
                db.commit()
                self.assertEqual(self.check(db, lock), dict(cross_column_quarantine=1))


class HostReaderChecks(unittest.TestCase):
    def read(self, db, request_kinds=()):
        return officer_move_preflight.read_host_facts(db, request_kinds)

    def assert_unavailable(self, db, request_kinds=()):
        with self.assertRaises(move.PreflightUnavailable) as error:
            self.read(db, request_kinds)
        self.assertEqual(str(error.exception), 'Host records could not be read.')

    def mirror(self, db):
        db.execute('CREATE TABLE owner_copies (id TEXT,data TEXT)')
        db.execute('CREATE TABLE owner_mirror_cursor (cursor INTEGER)')
        db.execute('CREATE TABLE owner_mirror_reports (id TEXT)')

    def guard(self, db, *, absent=None):
        for table, declaration in (('owner_attachment_links', 'owner_request_id TEXT'),
                                   ('owner_attachment_outcomes', 'owner_request_id TEXT'),
                                   ('owner_attachment_payload_permit', 'slot INTEGER')):
            if table != absent:
                db.execute('CREATE TABLE ' + table + ' (' + declaration + ')')

    def test_each_missing_host_table_is_a_direct_unavailable_read(self):
        for table in ('controls', 'expired_controls', 'asks', 'request_fulfillments'):
            with self.subTest(table=table), records() as (db, _):
                db.execute('DROP TABLE ' + table)
                db.commit()
                self.assert_unavailable(db)

    def test_each_half_of_a_mirror_requires_its_partner(self):
        for statement in ('CREATE TABLE owner_copies (id TEXT,data TEXT)',
                          'CREATE TABLE owner_mirror_cursor (cursor INTEGER)'):
            with self.subTest(statement=statement), records() as (db, _):
                db.execute(statement)
                db.commit()
                self.assert_unavailable(db)

    def test_an_intent_table_without_a_mirror_is_unavailable(self):
        with records() as (db, _):
            db.execute('CREATE TABLE owner_intents (id TEXT,source_id TEXT,phase TEXT)')
            db.commit()
            self.assert_unavailable(db)

    def test_each_missing_attachment_safeguard_partner_is_unavailable(self):
        for absent in ('owner_attachment_links', 'owner_attachment_outcomes',
                       'owner_attachment_payload_permit'):
            with self.subTest(absent=absent), records() as (db, _):
                self.guard(db, absent=absent)
                db.commit()
                self.assert_unavailable(db)

    def test_invalid_host_request_memberships_are_not_returned(self):
        for ident in (None, ''):
            for kind in ('attachment', 'legacy', 'unsent'):
                with self.subTest(ident=ident, kind=kind), records() as (db, _):
                    self.assert_unavailable(db, ((ident, kind),))

    def test_invalid_attachment_memberships_are_not_returned(self):
        for table in ('owner_attachment_links', 'owner_attachment_outcomes'):
            for ident in (None, ''):
                with self.subTest(table=table, ident=ident), records() as (db, _):
                    self.guard(db)
                    db.execute('INSERT INTO ' + table + ' VALUES (?)', (ident,))
                    db.commit()
                    self.assert_unavailable(db)

    def test_decisions_and_copies_must_decode_to_objects(self):
        for raw in ('[]', 'null', '7', '"Fictional record"', '{'):
            for target in ('decision', 'copy'):
                with self.subTest(raw=raw, target=target), records() as (db, _):
                    if target == 'decision':
                        db.execute('INSERT INTO asks VALUES (?,?,?,?)', (uid(), 'Fictional', 1, raw))
                    else:
                        self.mirror(db)
                        db.execute('INSERT INTO owner_copies VALUES (?,?)', (uid(), raw))
                    db.commit()
                    self.assert_unavailable(db)

    def test_host_request_kinds_are_kept_but_delivery_kinds_are_not_host_memberships(self):
        with records() as (db, _):
            kinds = tuple((uid(), kind) for kind in ('attachment', 'legacy', 'unsent',
                                                    'owner_codex', 'owner_claude',
                                                    'owner_antigravity', 'peer', 'refuse'))
            found = self.read(db, kinds)
            self.assertEqual(found.memberships,
                {ident: frozenset({kind}) for ident, kind in kinds[:3]})
            self.assertEqual(found[1:4], (0, 0, 0))

    def test_pending_copy_and_retry_counts_are_independent_of_retained_memberships(self):
        with records() as (db, _):
            self.mirror(db)
            db.execute(INTENTS)
            for phase in ('pending', 'accepted', 'refused', 'admitted_but_pruned'):
                seed_intent(db, uid(), phase)
            for state in ('admitting', 'answered', 'unknown'):
                db.execute('INSERT INTO owner_copies VALUES (?,?)', (uid(), json.dumps(dict(state=state))))
            for state in ('retrying', 'ready', 'retried'):
                db.execute('INSERT INTO asks VALUES (?,?,?,?)',
                           (uid(), 'Fictional', 1, json.dumps(dict(unsent=dict(state=state)))))
            db.commit()
            found = self.read(db)
            self.assertEqual(found[1:4], (1, 1, 1))
            self.assertEqual(len(found.memberships), 10)

    def test_window_issuer_requires_observable_current_lock_ownership(self):
        class UnverifiableLock:
            def __enter__(self):
                return self

            def __exit__(self, *args):
                pass

        class UnownedLock(UnverifiableLock):
            def _is_owned(self):
                return False

        for lock in (UnverifiableLock(), UnownedLock()):
            with self.subTest(lock=type(lock).__name__), records() as (db, _):
                with self.assertRaises(move.PreflightUnavailable):
                    with move.inspection_window(db, lock, nullcontext()):
                        self.fail('An issuer without lock evidence must not create a window.')



if __name__ == '__main__':
    unittest.main()
