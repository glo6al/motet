"""Two attached private databases with the 6a schema and masked fixture rows."""
from contextlib import closing, nullcontext
import json
import math
from pathlib import Path
import runpy
import sqlite3
import tempfile
import threading
import time
import unittest
import uuid

from duplum import historical_binding, move_import, move_preflight, namespace, owner_protocol, peer_lifecycle, storage
from duplum.attachment_marker import bind_bridge_marker
from duplum.protection import HostProtectionOperation

fixture = runpy.run_path(str(Path(__file__).with_name('split_fixture.py')))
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
        move_import.apply_import(self.db, plan)
        self.assertTrue(self.db.in_transaction)
        self.assertEqual(move_import.verify_import(self.db, plan), plan.summary)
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
                        move_import.apply_import(db, plan)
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
                move_import.apply_import(self.db, plan)
            self.db.execute('BEGIN IMMEDIATE')
            move_import.apply_import(self.db, plan)
            with self.assertRaisesRegex(move_import.MoveImportRefused, '^plan_unavailable$'):
                move_import.apply_import(self.db, plan)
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
                        move_import.apply_import(self.db, plan)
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
                    move_import.verify_import(self.db, plan)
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
                    move_import.verify_import(self.db, plan)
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
                move_import.apply_import(self.db, plan)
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
                move_import.apply_import(self.db, plan)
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
                        move_import.apply_import(self.db, plan)
                    self.assertEqual(self.db.total_changes, before)
                    self.db.rollback()
            self.db.execute('BEGIN IMMEDIATE')
            self.db.execute('ALTER TABLE main.owner_mirror_reports RENAME COLUMN first_at TO wrong_time')
            before = self.db.total_changes
            with self.assertRaisesRegex(move_import.MoveImportRefused, '^host_mirror_unprepared$'):
                move_import.apply_import(self.db, plan)
            self.assertEqual(self.db.total_changes, before)
            self.db.rollback()
            for table in ('owner_copies', 'owner_mirror_cursor', 'owner_mirror_reports'):
                self.db.execute('DROP TABLE main.' + table)
            self.db.commit()
            self.assertIsNone(storage.check_split_schema(self.db, schema='duplum', host_schema='main'))
            self.db.execute('BEGIN IMMEDIATE')
            prepare_host_mirror_as_6c(self.db)
            prepared = self.plan(token)
            move_import.apply_import(self.db, prepared)
            self.assertEqual(move_import.verify_import(self.db, prepared), prepared.summary)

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
                move_import.apply_import(self.db, plan)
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
                move_import.apply_import(self.db, plan)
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
                move_import.apply_import(self.db, plan)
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
            move_import.apply_import(self.db, plan)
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
