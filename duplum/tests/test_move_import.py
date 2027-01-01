"""Two attached private databases with the 6a schema and masked fixture rows."""
from contextlib import closing, contextmanager, nullcontext
import json
import math
from pathlib import Path
import runpy
import sqlite3
import subprocess
import sys
import tempfile
import threading
import time
from types import SimpleNamespace
import unittest
from unittest.mock import patch
import uuid

from duplum import historical_binding, move_digest, move_import, move_preflight, namespace, owner_protocol, peer_lifecycle, storage
from duplum.attachment_marker import bind_bridge_marker
from duplum.protection import HostProtectionOperation

fixture = runpy.run_path(str(Path(__file__).with_name('split_fixture.py')))
attached_oracle = SimpleNamespace(**runpy.run_path(str(Path(__file__).with_name('move_import_oracle.py'))))
build_split_pair = fixture['build_split_pair']


def uid(number):
    return str(uuid.UUID(int=number))


def owner(number, **changes):
    return dict(dict(request_id=uid(number), name='Fictional chat', agent='x:' + uid(100),
                     question='Fictional question ✓', state='answered', reply='Fictional reply',
                     error='', created=1000.0, launched=True, author='owner', runtime='codex',
                     path='/fictional/record.jsonl', inode=8, cursor=3, envelope='Fictional envelope'), **changes)


def prepare_host_mirror_as_6c(db):
    for table in ('owner_copies', 'owner_mirror_cursor', 'owner_mirror_reports'):
        db.execute(fixture['HOST_TABLE_SQL'][table])
    db.execute('INSERT INTO main.owner_mirror_cursor VALUES (1,0)')


class Mask(HostProtectionOperation):
    def classified_rows(self, db):
        marker = uid(9)
        return db.execute('SELECT id,CASE WHEN id<>? THEN data END,id=? FROM main.requests', (marker, marker))


class MoveFixture(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.pair = build_split_pair(Path(tmp.name) / 'fictional-host')
        self.db = sqlite3.connect(self.pair['host_text'])
        self.addCleanup(self.db.close)
        self.db.execute('ATTACH DATABASE ? AS duplum', (str(self.pair['database']),))
        self.assertTrue(bind_bridge_marker(self.db))
        self.lock = threading.RLock()
        self.enter = move_preflight._registered_store(self.db, self.lock, lambda: (self.db, self.lock))
        self.enter.__enter__()
        self.addCleanup(self.enter.__exit__, None, None, None)
        self.payload = Mask()
        self.memberships = {}
        self.protected = frozenset()
        self.pending = 0

    def facts(self, kinds):
        return move_preflight.HostFacts(dict(self.memberships), self.pending, 0, 0, self.protected)

    def plan(self, token):
        return move_import.plan_import(self.db, token, payload_sql=self.payload, host_reader=self.facts, now=1001)

    def window(self):
        return move_preflight.inspection_window(self.db, self.lock, nullcontext())

    def seed(self, row):
        stored = json.dumps(row, indent=1, ensure_ascii=False)
        self.db.execute('INSERT INTO main.requests VALUES (?,?)', (row['request_id'], stored))
        return stored

    def seed_peer(self, number=4):
        row = owner(number, origin='peer', bridge_version=2, bound_turn='fictional-turn', capture_disposition='captured',
                    execution_outcome='completed')
        self.db.execute('INSERT INTO main.shared_bridge_requests VALUES (?,?,?,?,?,?,?,?,?)',
                        (uid(73), row['agent'], '{}', 'fictional-hash', row['request_id'],
                         uid(74), row['created'], row['created'], 'Fictional preview'))
        peer_lifecycle.reconcile(self.db, row)
        del row['question']
        return self.seed(row)

    def seed_all(self):
        self.seed(owner(1))
        claude = owner(2, agent='c:' + uid(100), runtime='claude', transport='claude_mod',
                       mod_enrollment=uid(101), mod_project='fictional-project')
        for field in ('path', 'inode', 'cursor'):
            del claude[field]
        self.seed(claude)
        self.seed(owner(3, agent='a:' + uid(100), runtime='antigravity', transport='antigravity_messages',
                        device=1, ag_identity=dict(path='/fictional/record.jsonl', device=1, inode=8),
                        target_project='fictional-project'))
        self.seed_peer()
        legacy = owner(5, agent='c:' + uid(100), runtime='claude', launched=False, state='failed',
                       channel=dict(session_id=uid(7), instance_id=uid(8), port=19001, token_hash='a' * 64))
        for field in ('path', 'inode', 'cursor'):
            del legacy[field]
        self.seed(legacy)
        unsent = owner(6, launched=False, state='failed')
        for field in ('path', 'inode', 'cursor', 'runtime'):
            del unsent[field]
        self.seed(unsent)
        self.db.execute('INSERT INTO main.requests VALUES (?,?)', (uid(9), 'Fictional masked bytes'))

    def test_plan_separates_all_kinds_without_writing_and_has_content_free_summary(self):
        self.seed_all()
        self.memberships = {uid(1): frozenset(('asks.id',)), uid(10): frozenset(('controls.id',))}
        self.db.commit()
        before = self.db.total_changes
        with self.window() as token:
            plan = self.plan(token)
        self.assertEqual(self.db.total_changes, before)
        self.assertEqual(dict(plan.summary.kinds), {
            'attachment': 1, 'legacy': 1, 'owner_antigravity': 1, 'owner_claude': 1,
            'owner_codex': 1, 'peer': 1, 'unsent': 1,
        })
        self.assertEqual(plan.summary.reservations, 4)
        self.assertEqual(plan.inverse.reservations, (uid(5), uid(6), uid(9), uid(10)))
        self.assertNotIn(uid(1), repr(plan))
        self.assertNotIn('Fictional', repr(plan))

    def test_refused_classification_and_open_work_are_content_free(self):
        self.seed(owner(1, unexpected='Fictional unsafe value'))
        self.db.commit()
        before = self.db.total_changes
        with self.window() as token, self.assertRaises(move_import.MoveImportRefused) as failed:
            self.plan(token)
        self.assertEqual((failed.exception.reason, failed.exception.counts),
                         ('classification_refused', (('unknown_fields', 1),)))
        self.assertEqual(self.db.total_changes, before)
        self.db.execute('DELETE FROM main.requests')
        self.seed(owner(1, state='queued', launched=False))
        with self.window() as token, self.assertRaises(move_import.MoveImportRefused) as failed:
            self.plan(token)
        self.assertEqual((failed.exception.reason, failed.exception.counts),
                         ('not_quiet', (('delivery_open', 1),)))

    def test_unissued_window_refuses_before_host_facts_are_read(self):
        calls = []
        def reader(kinds):
            calls.append(kinds)
            return self.facts(kinds)

        with self.assertRaisesRegex(move_import.MoveImportRefused, '^could_not_read$'):
            move_import.plan_import(self.db, object(), payload_sql=self.payload, host_reader=reader, now=1001)
        self.assertEqual(calls, [])

    def test_ended_control_overlap_refuses_instead_of_reserving_a_moved_delivery(self):
        self.seed(owner(1))
        self.memberships = {uid(1): frozenset(('expired_controls.id',))}
        before = self.db.total_changes
        with self.window() as token, self.assertRaisesRegex(move_import.MoveImportRefused, '^ended_delivery_collision$'):
            self.plan(token)
        self.assertEqual(self.db.total_changes, before)

    def apply(self, token):
        plan = self.plan(token)
        self.db.execute('BEGIN IMMEDIATE')
        attached_oracle.apply_import(self.db, plan)
        self.assertTrue(self.db.in_transaction)
        self.assertEqual(attached_oracle.verify_import(self.db, plan), plan.summary)
        return plan

    def test_apply_keeps_exact_peer_and_owner_bytes_and_can_round_trip(self):
        self.seed_all()
        admission, identity = self.seed_admitted(20)
        previous = (uid(20), admission[1], 1000, 4000, 4, json.dumps(owner(20, reply='Earlier display')),
                    json.dumps(dict(warnings=['Fictional warning'], opened=[])), 0)
        self.db.execute('INSERT INTO main.owner_copies VALUES (?,?,?,?,?,?,?,?)', previous)
        self.db.commit()
        before = dict(self.db.execute('SELECT id,CAST(data AS BLOB) FROM main.requests'))
        with self.window() as token:
            plan = self.apply(token)
            moved = dict(self.db.execute('SELECT id,CAST(data AS BLOB) FROM duplum.requests'))
            self.assertEqual(moved, {uid(number): before[uid(number)] for number in (1, 2, 3, 4, 20)})
            self.assertEqual(dict(self.db.execute('SELECT id,CAST(data AS BLOB) FROM main.requests')),
                             {uid(number): before[uid(number)] for number in (5, 6, 9)})
            bindings = {ident: json.loads(raw) for ident, raw in
                        self.db.execute('SELECT id,record FROM duplum.owner_historical_bindings')}
            self.assertEqual(set(bindings), {uid(1), uid(2), uid(3)})
            for ident, binding in bindings.items():
                self.assertTrue(historical_binding.is_canonical(ident, binding))
                digest, rev = self.db.execute('SELECT hash,rev FROM main.owner_copies WHERE id=?', (ident,)).fetchone()
                self.assertEqual((digest, rev), (binding['record_hash'], 0))
            self.assertEqual(self.db.execute('SELECT * FROM duplum.owner_admissions').fetchall(), [admission])
            self.assertEqual(self.db.execute('SELECT * FROM duplum.owner_record_identity').fetchall(), [(uid(20), identity)])
            self.assertEqual(self.db.execute('SELECT COUNT(*) FROM duplum.owner_changes').fetchone(), (0,))
            for ident, _ in plan.inverse.requests:
                self.db.execute('INSERT INTO main.requests SELECT * FROM duplum.requests WHERE id=?', (ident,))
                self.db.execute('DELETE FROM duplum.requests WHERE id=?', (ident,))
            for ident, earlier in plan.inverse.copies:
                self.db.execute('DELETE FROM main.owner_copies WHERE id=?', (ident,))
                if earlier is not None:
                    self.db.execute('INSERT INTO main.owner_copies VALUES (?,?,?,?,?,?,?,?)', earlier)
            for ident in plan.inverse.reservations:
                self.db.execute('DELETE FROM duplum.foreign_ids WHERE id=?', (ident,))
            self.assertEqual(dict(self.db.execute('SELECT id,CAST(data AS BLOB) FROM main.requests')), before)
            self.assertEqual(self.db.execute('SELECT * FROM main.owner_copies').fetchall(), [previous])
            self.assertEqual(self.db.execute('SELECT * FROM main.owner_admissions').fetchall(), [admission])
            self.assertEqual(self.db.execute('SELECT COUNT(*) FROM duplum.foreign_ids').fetchone(), (0,))

    def test_kept_ids_trigger_all_delivery_columns_but_moved_id_and_peer_client_do_not(self):
        original = self.seed_peer()
        self.memberships = {uid(4): frozenset(('asks.id',)), uid(12): frozenset(('controls.id',))}
        legacy = owner(5, agent='c:' + uid(100), runtime='claude', launched=False, state='failed',
                       channel=dict(session_id=uid(7), instance_id=uid(8), port=19001, token_hash='a' * 64))
        for field in ('path', 'inode', 'cursor'):
            del legacy[field]
        self.seed(legacy)
        self.db.execute('INSERT INTO main.requests VALUES (?,?)', (uid(9), 'Fictional masked bytes'))
        self.protected = frozenset((uid(9),))
        self.db.commit()
        with self.window() as token, self.assertRaisesRegex(move_import.MoveImportRefused, '^attachment_namespace_unprepared$'):
            self.plan(token)
        self.db.execute("INSERT INTO main.foreign_ids VALUES (?,'attachment')", (uid(9),))
        self.db.execute("INSERT INTO duplum.foreign_ids VALUES (?,'attachment')", (uid(9),))
        self.db.execute('INSERT INTO duplum.shared_bridge_requests SELECT * FROM main.shared_bridge_requests')
        self.db.commit()
        with self.window() as token:
            self.apply(token)
            self.db.commit()
        self.assertEqual(dict(self.db.execute('SELECT * FROM duplum.foreign_ids')),
                         {uid(5): 'host_kept', uid(9): 'attachment', uid(12): 'host_kept'})
        self.db.execute('UPDATE duplum.requests SET data=? WHERE id=?', (original, uid(4)))
        self.db.commit()
        self.assertEqual(self.db.execute('SELECT client_id,transport_id FROM duplum.shared_bridge_requests').fetchone(),
                         (uid(73), uid(4)))
        self.db.execute('INSERT INTO duplum.requests VALUES (?,?)', (uid(73), '{}'))
        self.db.commit()
        for statement in ('INSERT INTO duplum.requests VALUES (?,\'{}\')',
                          "INSERT INTO duplum.peer_requests VALUES ('fictional', 'fictional', 'fictional', 'fictional', ?, 1, NULL)",
                          "INSERT INTO duplum.shared_bridge_requests VALUES ('fictional', 'fictional', '{}', 'fictional', ?, 'fictional', 1, NULL, '')"):
            with self.subTest(statement=statement), self.assertRaisesRegex(sqlite3.IntegrityError, namespace.CONFLICT):
                self.db.execute(statement, (uid(5),))

    def test_preserves_old_notes_and_expiry_and_uses_inclusive_expiry_for_new_history(self):
        authored = owner(1)
        self.seed(authored)
        self.seed(owner(2))
        with_no_author = owner(3)
        del with_no_author['author']
        self.seed(with_no_author)
        notes = dict(warnings=['Fictional warning'], opened=[dict(at=1010, outcome='opened')])
        self.db.execute('INSERT INTO main.owner_copies VALUES (?,?,?,?,?,?,?,?)',
                        (uid(1), 'a' * 64, 1000, 4000, 7, json.dumps(dict(authored, reply='Earlier display')),
                         json.dumps(notes), 0))
        self.db.commit()
        with self.window() as token:
            self.apply(token)
        digest, revision, expiry, data, annotations = self.db.execute(
            'SELECT hash,rev,expiry,data,annotations FROM main.owner_copies WHERE id=?', (uid(1),)).fetchone()
        self.assertEqual((digest, revision, expiry), ('a' * 64, 7, 4000))
        self.assertEqual((json.loads(data), json.loads(annotations)), (authored, notes))
        expiry, = self.db.execute('SELECT expiry FROM main.owner_copies WHERE id=?', (uid(2),)).fetchone()
        self.assertEqual(expiry, math.nextafter(87400, math.inf))
        raw, = self.db.execute('SELECT data FROM main.owner_copies WHERE id=?', (uid(3),)).fetchone()
        self.assertEqual(json.loads(raw)['author'], 'unknown')
        raw, = self.db.execute('SELECT data FROM duplum.requests WHERE id=?', (uid(3),)).fetchone()
        self.assertNotIn('author', json.loads(raw))

    def test_unbound_apply_refuses_before_moving_any_request(self):
        stored = self.seed(owner(1))
        self.db.commit()
        with closing(sqlite3.connect(self.pair['host_text'])) as db:
            db.execute('ATTACH DATABASE ? AS duplum', (str(self.pair['database']),))
            with move_preflight._registered_store(db, self.lock, lambda: (db, self.lock)):
                with move_preflight.inspection_window(db, self.lock, nullcontext()) as token:
                    plan = move_import.plan_import(db, token, payload_sql=self.payload,
                                                   host_reader=self.facts, now=1001)
                    db.execute('BEGIN IMMEDIATE')
                    with self.assertRaisesRegex(move_import.MoveImportRefused, '^could_not_apply$'):
                        attached_oracle.apply_import(db, plan)
                    self.assertEqual(db.execute('SELECT * FROM main.requests').fetchall(), [(uid(1), stored)])
                    self.assertEqual(db.execute('SELECT * FROM duplum.requests').fetchall(), [])
                    self.assertEqual(db.execute('SELECT * FROM main.owner_copies').fetchall(), [])
                    db.rollback()

    def test_writer_required_rollback_leaves_both_files_exact_and_plan_cannot_reapply(self):
        self.seed(owner(1))
        self.db.commit()
        paths = (self.pair['host_text'], self.pair['database'])
        before = tuple(path.read_bytes() for path in paths)
        with self.window() as token:
            plan = self.plan(token)
            with self.assertRaisesRegex(move_import.MoveImportRefused, '^writer_required$'):
                attached_oracle.apply_import(self.db, plan)
            self.db.execute('BEGIN IMMEDIATE')
            attached_oracle.apply_import(self.db, plan)
            with self.assertRaisesRegex(move_import.MoveImportRefused, '^plan_unavailable$'):
                attached_oracle.apply_import(self.db, plan)
            self.db.rollback()
        self.assertEqual(tuple(path.read_bytes() for path in paths), before)
        for path in paths:
            with closing(sqlite3.connect(path)) as observer:
                expected = 1 if path == paths[0] else 0
                self.assertEqual(observer.execute('SELECT COUNT(*) FROM requests').fetchone(), (expected,))

    def test_rechecks_bytes_and_host_membership_before_writing(self):
        stored = self.seed(owner(1))
        self.db.commit()
        with self.window() as token:
            for change in ('body', 'membership', 'open_work'):
                with self.subTest(change=change):
                    plan = self.plan(token)
                    self.db.execute('BEGIN IMMEDIATE')
                    if change == 'body':
                        self.db.execute('UPDATE main.requests SET data=? WHERE id=?', (stored + '\n', uid(1)))
                    elif change == 'membership':
                        self.memberships[uid(13)] = frozenset(('asks.id',))
                    else:
                        self.pending = 1
                    before = self.db.total_changes
                    with self.assertRaises(move_import.MoveImportRefused) as failed:
                        attached_oracle.apply_import(self.db, plan)
                    self.assertEqual(failed.exception.reason, 'not_quiet' if change == 'open_work' else 'source_changed')
                    self.assertEqual(self.db.total_changes, before)
                    self.db.rollback()
                    self.memberships.clear()
                    self.pending = 0

    def test_carries_empty_log_counter_without_inventing_one_on_older_source(self):
        for older in (False, True):
            with self.subTest(older=older):
                if older:
                    for table in ('owner_admissions', 'owner_record_identity', 'owner_refusals', 'owner_changes'):
                        self.db.execute('DROP TABLE main.' + table)
                self.db.commit()
                with self.window() as token:
                    self.apply(token)
                self.assertEqual(self.db.execute('SELECT cursor FROM main.owner_mirror_cursor').fetchone(),
                                 (0 if older else fixture['OWNER_CHANGE_FRONTIER'],))
                self.assertEqual(self.db.execute('SELECT COUNT(*) FROM duplum.owner_changes').fetchone(), (0,))
                self.db.rollback()

    def test_verify_checks_payloads_bindings_memberships_and_both_frontiers(self):
        self.seed(owner(1))
        self.db.execute('INSERT INTO main.requests VALUES (?,?)', (uid(9), 'Fictional masked bytes'))
        self.memberships = {uid(14): frozenset(('asks.id',))}
        self.db.commit()
        for change in (
            'UPDATE duplum.requests SET data=data||char(32)',
            'DELETE FROM duplum.owner_historical_bindings',
            'DELETE FROM duplum.foreign_ids',
            'DELETE FROM main.owner_copies',
            'DELETE FROM main.owner_mirror_cursor',
            'DELETE FROM main.requests',
            "UPDATE duplum.sqlite_sequence SET seq=0 WHERE name='owner_changes'",
        ):
            with self.subTest(change=change), self.window() as token:
                plan = self.apply(token)
                self.db.execute(change)
                with self.assertRaisesRegex(move_import.MoveImportRefused, '^verification_failed$'):
                    attached_oracle.verify_import(self.db, plan)
                self.db.rollback()

    def seed_admitted(self, number):
        row = owner(number)
        self.seed(row)
        identity = owner_protocol.Identity(row)
        encoded = json.dumps(identity.dump(), indent=2)
        saved = (uid(number), identity.digest, 'accepted', 1001, 5)
        self.db.execute('INSERT INTO main.owner_admissions VALUES (?,?,?,?,?)', saved)
        self.db.execute('INSERT INTO main.owner_record_identity VALUES (?,?)', (saved[0], encoded))
        return saved, encoded

    def test_existing_protocol_binding_is_preserved_exclusively(self):
        for copied in (False, True):
            with self.subTest(copied=copied), self.window() as token:
                saved, encoded = self.seed_admitted(1)
                self.seed(owner(2))
                if copied:
                    self.db.execute('INSERT INTO duplum.owner_admissions VALUES (?,?,?,?,?)', saved)
                    self.db.execute('INSERT INTO duplum.owner_record_identity VALUES (?,?)', (saved[0], encoded))
                self.db.commit()
                plan = self.apply(token)
                self.assertEqual(self.db.execute('SELECT * FROM duplum.owner_admissions').fetchall(), [saved])
                self.assertEqual(self.db.execute('SELECT * FROM duplum.owner_record_identity').fetchall(), [(saved[0], encoded)])
                self.assertEqual(self.db.execute('SELECT id FROM duplum.owner_historical_bindings').fetchall(), [(uid(2),)])
                self.assertEqual(self.db.execute('SELECT hash,rev FROM main.owner_copies WHERE id=?',
                                                (saved[0],)).fetchone(), (saved[1], saved[4]))
                self.db.execute('UPDATE duplum.owner_admissions SET rev=6')
                with self.assertRaisesRegex(move_import.MoveImportRefused, '^verification_failed$'):
                    attached_oracle.verify_import(self.db, plan)
                self.db.rollback()
                self.db.execute('DELETE FROM main.requests')
                self.db.execute('DELETE FROM main.owner_admissions')
                self.db.execute('DELETE FROM main.owner_record_identity')
                self.db.commit()

    def test_two_binding_kinds_refuse_before_any_write(self):
        self.seed_admitted(1)
        historical = move_import.row_import.HistoricalBinding(
            uid(1), self.db.execute('SELECT data FROM main.requests WHERE id=?', (uid(1),)).fetchone()[0])
        self.db.commit()
        with self.window() as token:
            plan = self.plan(token)
            plan._owners[0]['bridge']['historical_binding'] = historical
            self.db.execute('BEGIN IMMEDIATE')
            before = self.db.total_changes
            with self.assertRaisesRegex(move_import.MoveImportRefused, '^owner_binding_conflict$'):
                attached_oracle.apply_import(self.db, plan)
            self.assertEqual(self.db.total_changes, before)

    def test_active_capacity_refuses_before_writing(self):
        for number in range(1, 259):
            if number != 9:
                self.seed(owner(number))
        self.db.commit()
        with self.window() as token:
            plan = self.plan(token)
            self.db.execute('BEGIN IMMEDIATE')
            before = self.db.total_changes
            with self.assertRaisesRegex(move_import.MoveImportRefused, '^host_mirror_capacity$'):
                attached_oracle.apply_import(self.db, plan)
            self.assertEqual(self.db.total_changes, before)
            self.db.rollback()
    def test_missing_partial_and_changed_mirror_group_refuse_before_writing(self):
        self.seed(owner(1))
        self.db.commit()
        with self.window() as token:
            plan = self.plan(token)
            for missing in (('owner_mirror_reports',), ('owner_copies', 'owner_mirror_cursor', 'owner_mirror_reports')):
                with self.subTest(missing=missing):
                    self.db.execute('BEGIN IMMEDIATE')
                    for table in missing:
                        self.db.execute('DROP TABLE main.' + table)
                    before = self.db.total_changes
                    with self.assertRaisesRegex(move_import.MoveImportRefused, '^host_mirror_unprepared$'):
                        attached_oracle.apply_import(self.db, plan)
                    self.assertEqual(self.db.total_changes, before)
                    self.db.rollback()
            self.db.execute('BEGIN IMMEDIATE')
            self.db.execute('ALTER TABLE main.owner_mirror_reports RENAME COLUMN first_at TO wrong_time')
            before = self.db.total_changes
            with self.assertRaisesRegex(move_import.MoveImportRefused, '^host_mirror_unprepared$'):
                attached_oracle.apply_import(self.db, plan)
            self.assertEqual(self.db.total_changes, before)
            self.db.rollback()
            for table in ('owner_copies', 'owner_mirror_cursor', 'owner_mirror_reports'):
                self.db.execute('DROP TABLE main.' + table)
            self.db.commit()
            self.assertIsNone(storage.check_split_schema(self.db, schema='duplum', host_schema='main'))
            self.db.execute('BEGIN IMMEDIATE')
            prepare_host_mirror_as_6c(self.db)
            prepared = self.plan(token)
            attached_oracle.apply_import(self.db, prepared)
            self.assertEqual(attached_oracle.verify_import(self.db, prepared), prepared.summary)

    def test_ten_thousand_rows_on_attached_files(self):
        self.seed(owner(1))
        sample = owner(2, launched=False, state='failed')
        for field in ('path', 'inode', 'cursor', 'runtime'):
            del sample[field]
        self.db.executemany('INSERT INTO main.requests VALUES (?,?)',
                            ((uid(number), json.dumps(dict(sample, request_id=uid(number))))
                             for number in range(1000, 10999)))
        self.db.commit()
        with self.window() as token:
            started = time.monotonic()
            plan = self.apply(token)
            self.assertLess(time.monotonic() - started, 15)
        self.assertEqual(dict(plan.summary.kinds), {'owner_codex': 1, 'unsent': 9999})
        self.assertEqual(plan.summary.reservations, 9999)

    def write_snapshot(self):
        tables = (
            ('main', 'requests'), ('main', 'owner_copies'), ('main', 'owner_mirror_cursor'),
            ('duplum', 'requests'), ('duplum', 'owner_admissions'), ('duplum', 'owner_record_identity'),
            ('duplum', 'owner_historical_bindings'), ('duplum', 'foreign_ids'), ('duplum', 'sqlite_sequence'),
        )
        return tuple(tuple(self.db.execute(f'SELECT * FROM {schema}.{table} ORDER BY rowid'))
                     for schema, table in tables)

    def test_aborted_second_delete_restores_both_databases_inside_caller_writer(self):
        self.seed(owner(1))
        self.seed(owner(2))
        self.db.execute(f'''CREATE TRIGGER main.fictional_abort BEFORE DELETE ON requests
                       WHEN OLD.id='{uid(2)}' BEGIN SELECT RAISE(ABORT,'Fictional delete failure.'); END''')
        self.db.commit()
        with self.window() as token:
            self.db.execute('BEGIN IMMEDIATE')
            self.db.execute('INSERT INTO main.owner_mirror_cursor VALUES (1,845)')
            plan = self.plan(token)
            before = self.write_snapshot()
            with self.assertRaisesRegex(move_import.MoveImportRefused, '^could_not_apply$'):
                attached_oracle.apply_import(self.db, plan)
            self.assertTrue(self.db.in_transaction)
            self.assertEqual(self.write_snapshot(), before)
            self.db.commit()
        self.assertEqual(self.write_snapshot(), before)

    def test_locked_host_restores_bridge_writes_in_deferred_transaction(self):
        self.seed(owner(1))
        self.seed(owner(2))
        self.db.commit()
        self.db.execute('PRAGMA busy_timeout=0')
        with self.window() as token, closing(sqlite3.connect(self.pair['host_text'], timeout=0)) as other:
            plan = self.plan(token)
            other.execute('BEGIN IMMEDIATE')
            self.db.execute('BEGIN')
            before = self.write_snapshot()
            with self.assertRaisesRegex(move_import.MoveImportRefused, '^could_not_apply$'):
                attached_oracle.apply_import(self.db, plan)
            self.assertTrue(self.db.in_transaction)
            self.assertEqual(self.write_snapshot(), before)
            other.rollback()
            self.db.commit()
        self.assertEqual(self.write_snapshot(), before)

    def test_full_bridge_restores_both_sides(self):
        for number in (1, 2, 3):
            self.seed(owner(number, reply='F' * 60000))
        self.db.commit()
        with self.window() as token:
            plan = self.plan(token)
            pages, = self.db.execute('PRAGMA duplum.page_count').fetchone()
            page_size, = self.db.execute('PRAGMA duplum.page_size').fetchone()
            self.db.execute(f'PRAGMA duplum.max_page_count={pages + math.ceil(200000 / page_size)}')
            self.db.execute('BEGIN IMMEDIATE')
            before = self.write_snapshot()
            with self.assertRaisesRegex(move_import.MoveImportRefused, '^could_not_apply$'):
                attached_oracle.apply_import(self.db, plan)
            self.assertEqual(self.write_snapshot(), before)
            self.db.commit()
        self.assertEqual(self.write_snapshot(), before)

    def test_pruned_owner_and_peer_ids_are_not_reserved_against_carried_bindings(self):
        self.seed_admitted(1)
        self.seed_peer()
        self.db.execute('DELETE FROM main.requests')
        self.db.execute('DELETE FROM main.owner_record_identity')
        self.memberships = {
            uid(1): frozenset(('owner_intents.id',)),
            uid(4): frozenset(('asks.id',)),
            uid(73): frozenset(('asks.id',)),
        }
        for table in ('owner_admissions', 'shared_bridge_requests', 'peer_execution', 'peer_execution_events'):
            self.db.execute(f'INSERT INTO duplum.{table} SELECT * FROM main.{table}')
        self.db.commit()
        with self.window() as token:
            plan = self.apply(token)
            self.assertEqual(plan.inverse.reservations, (uid(73),))
            self.db.execute('UPDATE duplum.owner_admissions SET rev=6 WHERE id=?', (uid(1),))
            self.db.execute("UPDATE duplum.shared_bridge_requests SET preview='' WHERE transport_id=?", (uid(4),))
            self.db.commit()

    def assert_no_writes(self, plan, refused):
        before = self.db.total_changes
        with self.assertRaisesRegex(move_import.MoveImportRefused, '^' + refused + '$'):
            attached_oracle.apply_import(self.db, plan)
        self.assertEqual(self.db.total_changes, before)

    def test_fresh_plan_cannot_apply_to_the_populated_target(self):
        self.seed(owner(1))
        self.db.commit()
        with self.window() as token:
            self.apply(token)
            self.db.commit()
            fresh = self.plan(token)
            self.db.execute('BEGIN IMMEDIATE')
            self.assert_no_writes(fresh, 'target_already_populated')

    def test_target_namespace_change_refuses(self):
        self.seed(owner(1))
        self.db.commit()
        with self.window() as token:
            plan = self.plan(token)
            self.db.execute('BEGIN IMMEDIATE')
            self.db.execute("INSERT INTO duplum.foreign_ids VALUES (?,'host_kept')", (uid(10),))
            self.assert_no_writes(plan, 'target_namespace_changed')

    def test_foreign_id_cannot_collide_with_moved_delivery(self):
        self.seed(owner(1))
        self.db.execute("INSERT INTO main.foreign_ids VALUES (?,'host_kept')", (uid(1),))
        self.db.commit()
        with self.window() as token, self.assertRaisesRegex(move_import.MoveImportRefused, '^foreign_delivery_collision$'):
            self.plan(token)

    def test_existing_binding_mismatch_refuses(self):
        saved, identity = self.seed_admitted(1)
        self.db.execute('INSERT INTO duplum.owner_admissions VALUES (?,?,?,?,?)', (*saved[:4], 6))
        self.db.execute('INSERT INTO duplum.owner_record_identity VALUES (?,?)', (saved[0], identity))
        self.db.commit()
        with self.window() as token:
            plan = self.plan(token)
            self.db.execute('BEGIN IMMEDIATE')
            self.assert_no_writes(plan, 'owner_binding_conflict')

    def test_plan_digest_binds_original_revision_and_identity_bytes(self):
        self.seed_admitted(1)
        self.db.commit()
        for change in ("UPDATE main.owner_admissions SET rev=6",
                       "UPDATE main.owner_record_identity SET identity=identity||char(10)"):
            with self.subTest(change=change), self.window() as token:
                plan = self.plan(token)
                self.db.execute('BEGIN IMMEDIATE')
                self.db.execute(change)
                self.assert_no_writes(plan, 'source_changed')
                self.db.rollback()

    @contextmanager
    def split_window(self, host):
        with move_preflight._registered_store(host, self.lock, lambda: (host, self.lock)):
            with move_preflight.inspection_window(host, self.lock, nullcontext()) as token:
                yield lambda: move_import.plan_import(host, token, payload_sql=self.payload,
                                                      host_reader=self.facts, now=1001)

    @staticmethod
    def readonly(path):
        return closing(sqlite3.connect(path.as_uri() + '?mode=ro', uri=True))

    def cloned_pair(self):
        self.db.commit()
        root = self.pair['host_text'].parent
        copies = root / 'split-host.db', root / 'split-bridge.db'
        for original, copy in zip((self.pair['host_text'], self.pair['database']), copies):
            with self.readonly(original) as source, closing(sqlite3.connect(copy)) as target:
                source.backup(target)
        return copies

    def apply_split_bridge(self, paths):
        with self.readonly(paths[0]) as host, closing(sqlite3.connect(paths[1])) as bridge:
            self.assertTrue(bind_bridge_marker(bridge))
            with self.split_window(host) as plan_import:
                host.execute('BEGIN')
                plan = plan_import()
                bridge.execute('BEGIN IMMEDIATE')
                move_import.apply_import_d(bridge, host, plan)
                self.assertEqual(move_import.verify_import_d(bridge, plan), plan.summary)
                self.assertTrue(bridge.in_transaction)
                bridge.commit()
                host.rollback()
        return plan._digest

    def apply_split_host(self, paths, expected_digest):
        with closing(sqlite3.connect(paths[0])) as host, self.readonly(paths[1]) as bridge:
            with self.split_window(host) as plan_import:
                host.execute('BEGIN IMMEDIATE')
                bridge.execute('BEGIN')
                plan = plan_import()
                self.assertEqual(plan._digest, expected_digest)
                move_import.apply_import_h(host, bridge, plan, expected_digest=expected_digest)
                self.assertEqual(move_import.verify_import_h(host, plan), plan.summary)
                self.assertTrue(host.in_transaction)
                host.commit()
                bridge.rollback()

    def assert_attached_matches_paths(self, paths, digest):
        with self.window() as token:
            plan = self.apply(token)
            self.db.commit()
        self.assertEqual(digest, plan._digest)
        for original, copy in zip((self.pair['host_text'], self.pair['database']), paths):
            with self.readonly(original) as attached, self.readonly(copy) as split:
                self.assertEqual(move_digest.digest_d(split), move_digest.digest_d(attached))

    def assert_split_matches_attached(self):
        paths = self.cloned_pair()
        digest = self.apply_split_bridge(paths)
        self.apply_split_host(paths, digest)
        self.assert_attached_matches_paths(paths, digest)

    def test_split_matches_attached_import_for_a_pair_with_all_row_kinds(self):
        self.seed_all()
        self.memberships = {uid(1): frozenset(('asks.id',)), uid(10): frozenset(('controls.id',))}
        self.assert_split_matches_attached()

    def test_split_equivalence_uses_the_frozen_attached_writer_and_verifier(self):
        self.seed(owner(1))
        self.seed_peer()
        unavailable = AssertionError('The product attached path cannot supply the oracle.')
        with patch.object(move_import, 'apply_import', side_effect=unavailable, create=True), \
                patch.object(move_import, 'verify_import', side_effect=unavailable, create=True):
            self.assert_split_matches_attached()
        self.assertEqual(self.db.execute('SELECT id FROM main.requests').fetchall(), [])
        self.assertEqual(self.db.execute('SELECT rowid,id FROM duplum.requests ORDER BY rowid').fetchall(),
                         [(1, uid(1)), (2, uid(4))])

    def test_split_matches_attached_import_with_original_admission_and_display_copy(self):
        saved, identity = self.seed_admitted(1)
        self.seed(owner(2))
        self.db.execute('INSERT INTO duplum.owner_admissions VALUES (?,?,?,?,?)', saved)
        self.db.execute('INSERT INTO duplum.owner_record_identity VALUES (?,?)', (saved[0], identity))
        previous = (uid(1), saved[1], 1000, 4000, 4, json.dumps(owner(1, reply='Earlier display')),
                    json.dumps(dict(warnings=['Fictional warning'], opened=[])), 0)
        self.db.execute('INSERT INTO main.owner_copies VALUES (?,?,?,?,?,?,?,?)', previous)
        self.assert_split_matches_attached()

    def test_split_matches_attached_import_with_pruned_admission_and_peer_traffic(self):
        self.seed_admitted(1)
        self.db.execute('DELETE FROM main.requests')
        self.db.execute('DELETE FROM main.owner_record_identity')
        self.seed_peer()
        self.memberships = {
            uid(1): frozenset(('owner_intents.id',)), uid(4): frozenset(('asks.id',)),
            uid(73): frozenset(('asks.id',)),
        }
        for table in ('owner_admissions', 'shared_bridge_requests', 'peer_execution', 'peer_execution_events'):
            self.db.execute(f'INSERT INTO duplum.{table} SELECT * FROM main.{table}')
        self.assert_split_matches_attached()

    def test_split_matches_attached_import_without_the_old_owner_table_group(self):
        for table in ('owner_admissions', 'owner_record_identity', 'owner_refusals', 'owner_changes'):
            self.db.execute('DROP TABLE main.' + table)
        self.seed(owner(1))
        self.assert_split_matches_attached()

    def test_split_copies_exact_request_rowids_and_original_binding_rowids(self):
        self.seed_all()
        self.seed_admitted(20)
        for table, rowid in (('owner_admissions', 41), ('owner_record_identity', 71)):
            self.db.execute('UPDATE main.' + table + ' SET rowid=? WHERE id=?', (rowid, uid(20)))
        paths = self.cloned_pair()
        with self.readonly(paths[0]) as source:
            original = [tuple(source.execute('SELECT rowid,* FROM ' + table + ' WHERE id=?', (uid(20),)))
                        for table in ('requests', 'owner_admissions', 'owner_record_identity')]
        self.assertEqual([rows[0][0] for rows in original], [8, 41, 71])
        digest = self.apply_split_bridge(paths)
        self.apply_split_host(paths, digest)
        with self.readonly(paths[1]) as target:
            copied = [tuple(target.execute('SELECT rowid,* FROM ' + table + ' WHERE id=?', (uid(20),)))
                      for table in ('requests', 'owner_admissions', 'owner_record_identity')]
        self.assertEqual(copied, original)
        # 6c ruling 4 requires the attached writer to preserve the same source positions.
        self.assert_attached_matches_paths(paths, digest)

    def assert_split_refused(self, db, reason, operation, *args, **kwargs):
        before = db.total_changes, db.in_transaction
        with self.assertRaisesRegex(move_import.MoveImportRefused, '^' + reason + '$'):
            operation(*args, **kwargs)
        self.assertEqual((db.total_changes, db.in_transaction), before)

    def test_split_guards_bind_bridge_apply_to_the_host_snapshot_and_evidence(self):
        self.seed(owner(1))
        paths = self.cloned_pair()
        with self.readonly(paths[0]) as host, closing(sqlite3.connect(paths[1])) as bridge:
            self.assertTrue(bind_bridge_marker(bridge))
            with self.split_window(host) as plan_import:
                host.execute('BEGIN')
                plan = plan_import()
                bridge.execute('BEGIN IMMEDIATE')
                host.rollback()
                self.assert_split_refused(bridge, 'plan_unavailable',
                                          move_import.apply_import_d, bridge, host, plan)
                host.execute('BEGIN')
                plan = plan_import()
            self.assert_split_refused(bridge, 'plan_unavailable',
                                      move_import.apply_import_d, bridge, host, plan)

    def test_split_guards_reject_bridge_verify_after_evidence_expires(self):
        self.seed(owner(1))
        paths = self.cloned_pair()
        with self.readonly(paths[0]) as host, closing(sqlite3.connect(paths[1])) as bridge:
            self.assertTrue(bind_bridge_marker(bridge))
            with self.split_window(host) as plan_import:
                host.execute('BEGIN')
                plan = plan_import()
                bridge.execute('BEGIN IMMEDIATE')
                move_import.apply_import_d(bridge, host, plan)
                self.assertEqual(move_import.verify_import_d(bridge, plan), plan.summary)
            self.assert_split_refused(bridge, 'plan_unavailable', move_import.verify_import_d, bridge, plan)

    def test_split_guards_bind_host_apply_to_its_own_writer(self):
        self.seed(owner(1))
        paths = self.cloned_pair()
        digest = self.apply_split_bridge(paths)
        other_path = paths[0].with_name('other-fictional-host.db')
        with self.readonly(paths[0]) as host, self.readonly(paths[1]) as bridge, \
                closing(sqlite3.connect(other_path)) as other:
            host.backup(other)
            bridge.execute('BEGIN')
            with self.split_window(host) as plan_import:
                plan = plan_import()
                self.assert_split_refused(host, 'source_changed', move_import.apply_import_h,
                                          host, bridge, plan, expected_digest=digest)
                self.assert_split_refused(host, 'source_changed', move_import.verify_import_h, host, plan)
                host.execute('BEGIN')
                plan = plan_import()
                other.execute('BEGIN IMMEDIATE')
                self.assert_split_refused(other, 'source_changed', move_import.apply_import_h,
                                          other, bridge, plan, expected_digest=digest)
                self.assert_split_refused(other, 'source_changed', move_import.verify_import_h, other, plan)

    def change_host_in_child(self, path, sql, values):
        code = ('from contextlib import closing; import json, sqlite3, sys\n'
                'with closing(sqlite3.connect(sys.argv[1], isolation_level=None)) as db:\n'
                '    assert db.execute(sys.argv[2], json.loads(sys.argv[3])).rowcount == 1')
        command = [sys.executable, '-B', '-c', code, str(path), sql, json.dumps(values)]
        with subprocess.Popen(command, stdout=subprocess.PIPE, stderr=subprocess.PIPE) as child:
            try:
                _, error = child.communicate(timeout=15)
            except subprocess.TimeoutExpired:
                child.kill()
                child.communicate()
                self.fail('The external fixture writer did not finish.')
        self.assertEqual(child.returncode, 0, error.decode(errors='replace'))

    def assert_stale_host_plan(self, operation):
        self.seed(owner(1))
        notes_sql = ('INSERT INTO owner_copies VALUES (?,?,1000,4000,7,?,?,0) '
                     'ON CONFLICT(id) DO UPDATE SET annotations=excluded.annotations')
        copy = (uid(1), 'a' * 64, json.dumps(owner(1)))
        old_notes = json.dumps(dict(opened=[], warnings=['Fictional first note']))
        new_notes = json.dumps(dict(opened=[dict(at=1010, outcome='opened')],
                                    warnings=['Fictional later note']))
        mutations = (
            ('display notes', notes_sql, (*copy, new_notes)),
            ('owner change frontier', "UPDATE sqlite_sequence SET seq=999 WHERE name='owner_changes'", ()),
            ('reserved ID', "INSERT INTO foreign_ids VALUES (?,'host_kept')", (uid(202),)),
        )
        for has_existing_copy in (False, True):
            if has_existing_copy:
                self.db.execute(notes_sql, (*copy, old_notes))
            for label, sql, values in mutations:
                with self.subTest(has_existing_copy=has_existing_copy, mutation=label):
                    paths = self.cloned_pair()
                    expected = self.apply_split_bridge(paths)
                    with closing(sqlite3.connect(paths[0])) as host, self.readonly(paths[1]) as bridge, \
                            self.split_window(host) as plan_import:
                        bridge.execute('BEGIN')
                        if operation is move_import.verify_import_h:
                            host.execute('BEGIN IMMEDIATE')
                            plan = plan_import()
                            move_import.apply_import_h(host, bridge, plan, expected_digest=expected)
                            self.assertEqual(operation(host, plan), plan.summary)
                            host.commit()
                        else:
                            plan = plan_import()
                        self.assertFalse(host.in_transaction)
                        self.change_host_in_child(paths[0], sql, values)
                        host.execute('BEGIN IMMEDIATE')
                        before = move_digest.digest_d(host)
                        if operation is move_import.verify_import_h:
                            self.assert_split_refused(host, 'source_changed', operation, host, plan)
                        else:
                            self.assert_split_refused(host, 'source_changed', operation, host, bridge, plan,
                                                      expected_digest=expected)
                        self.assertEqual(move_digest.digest_d(host), before)

    def test_host_apply_refuses_each_external_change_since_planning(self):
        self.assert_stale_host_plan(move_import.apply_import_h)

    def test_host_verify_refuses_each_external_change_since_planning(self):
        self.assert_stale_host_plan(move_import.verify_import_h)

    def test_host_apply_refuses_a_commit_from_a_second_connection_in_this_process(self):
        self.seed(owner(1))
        paths = self.cloned_pair()
        expected = self.apply_split_bridge(paths)
        with closing(sqlite3.connect(paths[0])) as host, self.readonly(paths[1]) as bridge, \
                self.split_window(host) as plan_import:
            plan = plan_import()
            self.assertFalse(host.in_transaction)
            # The first connection has no live read transaction. The second uses one
            # ordinary autocommit statement and closes before BEGIN IMMEDIATE on H.
            with closing(sqlite3.connect(paths[0], isolation_level=None)) as other:
                other.execute("UPDATE sqlite_sequence SET seq=999 WHERE name='owner_changes'")
            host.execute('BEGIN IMMEDIATE')
            bridge.execute('BEGIN')
            self.assert_split_refused(host, 'source_changed', move_import.apply_import_h,
                                      host, bridge, plan, expected_digest=expected)

    def test_host_plan_remains_valid_through_mirror_preparation_in_its_writer(self):
        self.seed(owner(1))
        for table in ('owner_copies', 'owner_mirror_cursor', 'owner_mirror_reports'):
            self.db.execute('DROP TABLE main.' + table)
        paths = self.cloned_pair()
        expected = self.apply_split_bridge(paths)
        with closing(sqlite3.connect(paths[0])) as host, self.readonly(paths[1]) as bridge, \
                self.split_window(host) as plan_import:
            host.execute('BEGIN IMMEDIATE')
            bridge.execute('BEGIN')
            plan = plan_import()
            prepare_host_mirror_as_6c(host)
            move_import.apply_import_h(host, bridge, plan, expected_digest=expected)
            self.assertEqual(move_import.verify_import_h(host, plan), plan.summary)

    def test_split_guards_reject_host_verify_after_evidence_expires(self):
        self.seed(owner(1))
        paths = self.cloned_pair()
        digest = self.apply_split_bridge(paths)
        with closing(sqlite3.connect(paths[0])) as host, self.readonly(paths[1]) as bridge:
            bridge.execute('BEGIN')
            with self.split_window(host) as plan_import:
                host.execute('BEGIN IMMEDIATE')
                plan = plan_import()
                move_import.apply_import_h(host, bridge, plan, expected_digest=digest)
                self.assertEqual(move_import.verify_import_h(host, plan), plan.summary)
            self.assert_split_refused(host, 'plan_unavailable', move_import.verify_import_h, host, plan)

    def test_split_guards_reject_reusing_a_bridge_plan_even_after_rollback(self):
        self.seed(owner(1))
        paths = self.cloned_pair()
        with self.readonly(paths[0]) as host, closing(sqlite3.connect(paths[1])) as bridge:
            self.assertTrue(bind_bridge_marker(bridge))
            with self.split_window(host) as plan_import:
                host.execute('BEGIN')
                plan = plan_import()
                bridge.execute('BEGIN IMMEDIATE')
                move_import.apply_import_d(bridge, host, plan)
                bridge.rollback()
                bridge.execute('BEGIN IMMEDIATE')
                self.assert_split_refused(bridge, 'plan_unavailable',
                                          move_import.apply_import_d, bridge, host, plan)

    def test_split_guards_reject_reusing_a_host_plan_even_after_rollback(self):
        self.seed(owner(1))
        paths = self.cloned_pair()
        digest = self.apply_split_bridge(paths)
        with closing(sqlite3.connect(paths[0])) as host, self.readonly(paths[1]) as bridge:
            bridge.execute('BEGIN')
            with self.split_window(host) as plan_import:
                host.execute('BEGIN IMMEDIATE')
                plan = plan_import()
                move_import.apply_import_h(host, bridge, plan, expected_digest=digest)
                host.rollback()
                host.execute('BEGIN IMMEDIATE')
                self.assert_split_refused(host, 'plan_unavailable', move_import.apply_import_h,
                                          host, bridge, plan, expected_digest=digest)

    def test_split_guards_require_host_apply_even_if_all_rows_already_match(self):
        self.db.execute('INSERT INTO main.owner_mirror_cursor VALUES (1,?)',
                        (fixture['OWNER_CHANGE_FRONTIER'],))
        paths = self.cloned_pair()
        with closing(sqlite3.connect(paths[0])) as host, self.split_window(host) as plan_import:
            host.execute('BEGIN IMMEDIATE')
            plan = plan_import()
            self.assert_split_refused(host, 'plan_unavailable', move_import.verify_import_h, host, plan)

    def test_split_guards_refuse_a_bridge_with_only_a_historical_binding(self):
        self.seed(owner(1))
        paths = self.cloned_pair()
        with self.readonly(paths[0]) as host, closing(sqlite3.connect(paths[1])) as bridge:
            self.assertTrue(bind_bridge_marker(bridge))
            with self.split_window(host) as plan_import:
                host.execute('BEGIN')
                plan = plan_import()
                bridge.execute('BEGIN IMMEDIATE')
                record = historical_binding.canonical_record(uid(2), json.dumps(owner(2)))
                bridge.execute('INSERT INTO owner_historical_bindings VALUES (?,?)', (uid(2), json.dumps(record)))
                self.assert_split_refused(bridge, 'target_already_populated',
                                          move_import.apply_import_d, bridge, host, plan)

    def test_split_bridge_refuses_stale_source_and_conflicting_target(self):
        self.seed_admitted(1)
        self.db.commit()
        cases = (
            ('source_changed', "UPDATE requests SET data=data||char(10)", None),
            ('target_already_populated', None, "INSERT INTO requests VALUES ('fictional-id','{}')"),
            ('target_namespace_changed', None, "INSERT INTO foreign_ids VALUES ('fictional-id','host_kept')"),
            ('owner_binding_conflict', None, f"INSERT INTO owner_admissions VALUES ('{uid(1)}',"
                                              "'fictional-hash','refused',1001,0)"),
        )
        with self.readonly(self.pair['host_text']) as host, closing(sqlite3.connect(self.pair['database'])) as bridge:
            self.assertTrue(bind_bridge_marker(bridge))
            for reason, host_sql, bridge_sql in cases:
                with self.subTest(reason=reason), self.split_window(host) as plan_import:
                    host.execute('BEGIN')
                    plan = plan_import()
                    with self.assertRaisesRegex(move_import.MoveImportRefused, '^writer_required$'):
                        move_import.apply_import_d(bridge, host, plan)
                    if host_sql:
                        host.rollback()
                        self.db.execute(host_sql)
                        self.db.commit()
                        host.execute('BEGIN')
                    bridge.execute('BEGIN IMMEDIATE')
                    if bridge_sql:
                        bridge.execute(bridge_sql)
                    before = bridge.total_changes
                    with self.assertRaisesRegex(move_import.MoveImportRefused, '^' + reason + '$'):
                        move_import.apply_import_d(bridge, host, plan)
                    self.assertEqual(bridge.total_changes, before)
                    bridge.rollback()
                    host.rollback()

    def test_split_host_refuses_stale_source_mirror_or_bridge_before_any_write(self):
        self.seed(owner(1))
        paths = self.cloned_pair()
        expected_digest = self.apply_split_bridge(paths)
        with closing(sqlite3.connect(paths[0])) as host, self.readonly(paths[1]) as bridge:
            for reason in ('source_changed', 'host_mirror_unprepared', 'host_mirror_capacity', 'verification_failed'):
                with self.subTest(reason=reason), self.split_window(host) as plan_import:
                    host.execute('BEGIN IMMEDIATE')
                    bridge.execute('BEGIN')
                    plan = plan_import()
                    if reason == 'source_changed':
                        host.execute('UPDATE requests SET data=data||char(10)')
                        plan = plan_import()
                    elif reason == 'host_mirror_unprepared':
                        host.execute('DROP TABLE owner_mirror_reports')
                    elif reason == 'host_mirror_capacity':
                        host.executemany('INSERT INTO owner_copies VALUES (?,?,1000,4000,0,?,?,0)',
                                         ((uid(n), 'fictitious-hash', '{}', '{}') for n in range(100, 356)))
                        plan = plan_import()
                    if reason == 'verification_failed':
                        bridge.rollback()
                        with closing(sqlite3.connect(paths[1])) as mutable:
                            self.assertTrue(bind_bridge_marker(mutable))
                            mutable.execute('UPDATE requests SET data=data||char(10)')
                            mutable.commit()
                        bridge.execute('BEGIN')
                    before = host.total_changes
                    with self.assertRaisesRegex(move_import.MoveImportRefused, '^' + reason + '$'):
                        step_one_digest = plan._digest if reason == 'host_mirror_capacity' else expected_digest
                        move_import.apply_import_h(host, bridge, plan, expected_digest=step_one_digest)
                    self.assertEqual(host.total_changes, before)
                    host.rollback()
                    bridge.rollback()

    def test_split_verifiers_compare_all_owned_records_including_explicit_rowids(self):
        self.seed(owner(1))
        self.seed_admitted(2)
        unsent = owner(8, launched=False, state='failed')
        for field in ('path', 'inode', 'cursor', 'runtime'):
            del unsent[field]
        self.seed(unsent)
        self.memberships = {uid(10): frozenset(('controls.id',))}
        paths = self.cloned_pair()
        with self.readonly(paths[0]) as host, closing(sqlite3.connect(paths[1])) as bridge:
            self.assertTrue(bind_bridge_marker(bridge))
            with self.split_window(host) as plan_import:
                host.execute('BEGIN')
                plan = plan_import()
                bridge.execute('BEGIN IMMEDIATE')
                move_import.apply_import_d(bridge, host, plan)
                for change in (
                    'UPDATE requests SET rowid=rowid+100',
                    'UPDATE requests SET data=data||char(32)',
                    'DELETE FROM owner_historical_bindings',
                    'UPDATE owner_admissions SET rev=rev+1',
                    'UPDATE owner_record_identity SET identity=identity||char(32)',
                    'DELETE FROM foreign_ids',
                    "UPDATE sqlite_sequence SET seq=0 WHERE name='owner_changes'",
                ):
                    with self.subTest(change=change):
                        bridge.execute('SAVEPOINT fictional_probe')
                        bridge.execute(change)
                        with self.assertRaisesRegex(move_import.MoveImportRefused, '^verification_failed$'):
                            move_import.verify_import_d(bridge, plan)
                        bridge.execute('ROLLBACK TO fictional_probe')
                        bridge.execute('RELEASE fictional_probe')
                bridge.commit()
                host.rollback()
        with closing(sqlite3.connect(paths[0])) as host, self.readonly(paths[1]) as bridge:
            with self.split_window(host) as plan_import:
                host.execute('BEGIN IMMEDIATE')
                bridge.execute('BEGIN')
                plan_h = plan_import()
                move_import.apply_import_h(host, bridge, plan_h, expected_digest=plan._digest)
                for change in ('DELETE FROM requests', 'DELETE FROM owner_copies',
                               'UPDATE owner_mirror_cursor SET cursor=0'):
                    with self.subTest(change=change):
                        host.execute('SAVEPOINT fictional_probe')
                        host.execute(change)
                        with self.assertRaisesRegex(move_import.MoveImportRefused, '^verification_failed$'):
                            move_import.verify_import_h(host, plan_h)
                        host.execute('ROLLBACK TO fictional_probe')
                        host.execute('RELEASE fictional_probe')
                host.rollback()

    def test_split_rolls_back_side_locally_if_the_second_row_write_fails(self):
        self.seed(owner(1))
        self.seed(owner(2))
        paths = self.cloned_pair()
        with self.readonly(paths[0]) as host, closing(sqlite3.connect(paths[1])) as bridge:
            self.assertTrue(bind_bridge_marker(bridge))
            bridge.execute(f'''CREATE TRIGGER fictional_reject BEFORE INSERT ON requests
                           WHEN NEW.id='{uid(2)}' BEGIN SELECT RAISE(ABORT,'Fictional rejected write.'); END''')
            with self.split_window(host) as plan_import:
                host.execute('BEGIN')
                plan = plan_import()
                bridge.execute('BEGIN IMMEDIATE')
                before = move_digest.digest_d(bridge)
                with self.assertRaisesRegex(move_import.MoveImportRefused, '^could_not_apply$'):
                    move_import.apply_import_d(bridge, host, plan)
                self.assertEqual(move_digest.digest_d(bridge), before)
                self.assertTrue(bridge.in_transaction)
                bridge.rollback()
                host.rollback()
            bridge.execute('DROP TRIGGER fictional_reject')
        expected_digest = self.apply_split_bridge(paths)
        with closing(sqlite3.connect(paths[0])) as host, self.readonly(paths[1]) as bridge:
            host.execute(f'''CREATE TRIGGER fictional_reject BEFORE DELETE ON requests
                         WHEN OLD.id='{uid(2)}' BEGIN SELECT RAISE(ABORT,'Fictional rejected write.'); END''')
            with self.split_window(host) as plan_import:
                host.execute('BEGIN IMMEDIATE')
                bridge.execute('BEGIN')
                plan = plan_import()
                before = move_digest.digest_d(host)
                with self.assertRaisesRegex(move_import.MoveImportRefused, '^could_not_apply$'):
                    move_import.apply_import_h(host, bridge, plan, expected_digest=expected_digest)
                self.assertEqual(move_digest.digest_d(host), before)
                self.assertTrue(host.in_transaction)
                host.rollback()
