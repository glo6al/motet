"""Two attached private databases with the 6a schema and masked fixture rows."""
from contextlib import nullcontext
import json
from pathlib import Path
import runpy
import sqlite3
import tempfile
import threading
import unittest
import uuid

from duplum import move_import, move_preflight, peer_lifecycle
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
        self.lock = threading.RLock()
        self.enter = move_preflight._registered_store(self.db, self.lock, lambda: (self.db, self.lock))
        self.enter.__enter__()
        self.addCleanup(self.enter.__exit__, None, None, None)
        self.payload = Mask()
        self.memberships = {}
        self.pending = 0

    def facts(self, kinds):
        attachments = frozenset(ident for ident, kind in kinds if kind == 'attachment')
        return move_preflight.HostFacts(dict(self.memberships), self.pending, 0, 0, attachments)

    def plan(self, token):
        return move_import.plan_import(self.db, token, payload_sql=self.payload, host_reader=self.facts)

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
        def no_read(_):
            self.fail('An unissued window must not read host facts.')
        with self.assertRaisesRegex(move_import.MoveImportRefused, '^could_not_read$'):
            move_import.plan_import(self.db, object(), payload_sql=self.payload, host_reader=no_read)
