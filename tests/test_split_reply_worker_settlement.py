"""Real D maintenance/save commits; no provider, thread or child is started.

The existing worker fixture supplies its declared detached transport seams.
These cases qualify settlement and durable observations, not a live transport.
Retained reply notices have no current producer, so their old shape is fixture
input, maintained by the real ReplyDelivery.tick path.
"""
from contextlib import closing
import json
from pathlib import Path
import sqlite3
import sys
import unittest
import uuid

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'src'))

import test_worker_wake_ordered_regions as worker
from duplum import peer_bridge


def host_snapshot(f):
    return tuple(f.store.db.iterdump()), f.store.db.total_changes


def delivery_snapshot(observer, ident):
    raw = observer.execute('SELECT data FROM requests WHERE id=?', (ident,)).fetchone()
    binding = observer.execute('SELECT hash,rev FROM owner_admissions WHERE id=?', (ident,)).fetchone()
    changes = observer.execute('SELECT seq,hash,rev,kind FROM owner_changes WHERE id=? ORDER BY seq',
                               (ident,)).fetchall()
    return raw, binding, changes


class SplitReplyWorkerSettlementTests(unittest.TestCase):
    def idle(self, f):
        self.assertFalse(f.store.db.in_transaction, 'H has an unfinished writer.')
        self.assertFalse(f.db.in_transaction, 'D has an unfinished writer.')
        self.assertEqual((f.h.depth, f.d.depth), (0, 0))

    def test_real_reply_tick_commits_private_tombstone_and_revocation_only_on_delivery(self):
        with worker.worker_fixture(True) as f:
            ident, notice, hook, enrollment, attempt = (str(uuid.uuid4()) for _ in range(5))
            old = f.now - peer_bridge.RETENTION - .25
            retained = dict(request_id=ident, notice_id=notice, hook_id=hook,
                state='pending', attempt_id=attempt, attempted_at=old,
                mod_enrollment=enrollment, source=dict(agent_id=f.row['agent'], project='fictional-project'),
                receipt_hash='b' * 64, text='Fictional retained reply.', error='')
            # The feature is retired: retained rows are historical fixture input.
            with f.h, f.d, f.db:
                f.db.execute('INSERT INTO peer_reply_hook_credentials VALUES (?,?,1,?,?)',
                             (hook, 'a' * 64, json.dumps(['codex']), old))
                f.db.execute('INSERT INTO peer_reply_deliveries VALUES (?,?,?,?,?,?,0)',
                             (ident, notice, 'pending', old, old, json.dumps(retained)))
            before = host_snapshot(f)
            with closing(sqlite3.connect(str(f.root / 'delivery.sqlite3'), timeout=.05)) as observer:
                self.assertEqual(observer.execute('SELECT pruned FROM peer_reply_deliveries WHERE request_id=?',
                                                  (ident,)).fetchone(), (0,))
                self.assertIsNone(f.store.reply_delivery.tick())
                state, raw, pruned = observer.execute(
                    'SELECT state,data,pruned FROM peer_reply_deliveries WHERE request_id=?', (ident,)).fetchone()
                tombstone = json.loads(raw)
                self.assertEqual((state, pruned), ('failed', 1))
                self.assertNotIn('text', tombstone)
                self.assertNotIn('source', tombstone)
                self.assertEqual(tombstone['ack_binding'], peer_bridge.digest((enrollment + '\0' + attempt).encode()))
                self.assertEqual(observer.execute('SELECT active FROM peer_reply_hook_credentials WHERE id=?',
                                                  (hook,)).fetchone(), (0,))
                self.assertEqual(host_snapshot(f), before, 'Reply maintenance wrote H.')
                self.idle(f)
                committed = tuple(observer.iterdump())
                f.store.reply_delivery.tick()
                self.assertEqual(tuple(observer.iterdump()), committed, 'A tombstone was rewritten on replay.')
                self.idle(f)

    def test_real_worker_save_windows_commit_the_owner_row_and_revision_together(self):
        for region, expected in (('W03', 'failed'), ('W04', 'queued'), ('W07', 'answered')):
            with self.subTest(region=region), worker.worker_fixture(True, region) as f:
                with closing(sqlite3.connect(str(f.root / 'delivery.sqlite3'), timeout=.05)) as observer:
                    before = delivery_snapshot(observer, f.ident)
                    entered = []
                    def reached():
                        entered.append((f.h.depth > 0, f.d.depth > 0, f.store.db.in_transaction))
                    with worker.worker_probe(f, reached) as seen:
                        f.action()
                    expected_saves = 2 if region == 'W04' else 1
                    # The final reconciliation saves the unchanged row once
                    # more; that call must not advance its revision again.
                    self.assertEqual(len(seen), expected_saves + 1, 'The real worker save windows changed.')
                    self.assertEqual(entered, [(True, True, False)])
                    raw, binding, changes = delivery_snapshot(observer, f.ident)
                    row = json.loads(raw[0])
                    self.assertEqual(row['state'], expected)
                    if region == 'W04':
                        self.assertTrue(row['launched'])
                    if region == 'W07':
                        self.assertEqual(row['reply'], 'The fictional parser passed.')
                    self.assertEqual(binding, (before[1][0], before[1][1] + expected_saves))
                    self.assertEqual(len(changes), len(before[2]) + expected_saves)
                    self.assertEqual(changes[-1][1:3], binding)
                    self.idle(f)

    def test_completed_worker_delivery_save_survives_a_later_host_rollback(self):
        with worker.worker_fixture(True, 'W07') as f:
            with f.h, f.store.db:
                f.store.db.execute('CREATE TABLE fictional_later_host_write(value TEXT)')
            with closing(sqlite3.connect(str(f.root / 'delivery.sqlite3'), timeout=.05)) as observer:
                f.action()
                committed = delivery_snapshot(observer, f.ident)
                self.assertEqual(json.loads(committed[0][0])['state'], 'answered')
                self.idle(f)
                with f.h:
                    f.store.db.execute('BEGIN IMMEDIATE')
                    f.store.db.execute('INSERT INTO fictional_later_host_write VALUES (?)', ('pending',))
                    self.assertTrue(f.store.db.in_transaction)
                    f.store.db.rollback()
                self.assertEqual(f.store.db.execute('SELECT value FROM fictional_later_host_write').fetchall(), [])
                self.assertEqual(delivery_snapshot(observer, f.ident), committed,
                                 'A later H rollback discarded a completed D save.')
                self.idle(f)


if __name__ == '__main__':
    unittest.main()
