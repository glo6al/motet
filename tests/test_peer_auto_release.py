"""Motet releases an open delivery by itself 30 minutes after it last saw progress (0.3.1 item 1)."""

import json
import os
import re
import time
import unittest
from unittest.mock import patch

import test_claude_mod as mod_fixtures
import test_peer_admin as fixtures
import peer_admin as admin
import peer_lifecycle as life


class ClockTests(unittest.TestCase):
    def test_the_deadline_is_set_once_and_moves_forward_on_progress_only(self):
        evidence = {'launched': True}
        self.assertTrue(life.advance_release(evidence, 'submitted', 1000.))
        self.assertEqual(evidence['release'], dict(version=1, seen_at=1000., deadline=2800.))
        # Motet's start-up move to uncertain, a restart and repeated reports never move it.
        for when in (1500., 2000., 2700.):
            self.assertFalse(life.advance_release(evidence, 'uncertain', when))
            self.assertFalse(life.advance_release(evidence, 'submitted', when))
        self.assertEqual(life.release_due(evidence), 2800.)
        # The first observed start moves it once.
        self.assertTrue(life.advance_release(evidence, 'running', 2100.))
        self.assertEqual((evidence['release']['start_seen_at'], life.release_due(evidence)), (2100., 3900.))
        self.assertFalse(life.advance_release(evidence, 'running', 2200.))
        self.assertEqual(life.release_due(evidence), 3900.)
        # A Codex turn's transcript writes move it: 30 minutes from the last write.
        self.assertTrue(life.advance_release(evidence, 'running', 2400., progress_at=2350.))
        self.assertEqual(life.release_due(evidence), 4150.)
        self.assertFalse(life.advance_release(evidence, 'running', 2500., progress_at=2350.))
        self.assertFalse(life.advance_release(evidence, 'running', 2500., progress_at=9999.))  # never from the future
        self.assertFalse(life.advance_release(evidence, 'uncertain', 2600.))
        self.assertEqual(life.release_due(evidence), 4150.)

    def test_the_receipt_wait_is_added_once(self):
        evidence = {'launched': True}
        life.advance_release(evidence, 'uncertain', 1000.)
        self.assertTrue(life.note_receipt_wait(evidence))
        self.assertEqual(life.release_due(evidence), 4600.)
        self.assertFalse(life.note_receipt_wait(evidence))
        self.assertEqual(life.release_due(evidence), 4600.)

    def test_earlier_dated_holds_keep_their_time_and_nothing_is_backdated(self):
        dated = {'launched': True, 'hold': {'since': 500.}}
        life.advance_release(dated, 'uncertain', 900.)
        self.assertEqual(life.release_due(dated), 2300.)
        undated = {'launched': True}
        life.advance_release(undated, 'uncertain', 900.)
        self.assertEqual(life.release_due(undated), 2700.)
        unlaunched = {}
        self.assertFalse(life.advance_release(unlaunched, 'submitted', 900.))
        self.assertNotIn('release', unlaunched)
        for terminal in life.TERMINAL:
            self.assertFalse(life.advance_release({'launched': True}, terminal, 900.))


@unittest.skipIf(os.name == 'nt', 'POSIX private state')
class ReleaseTests(unittest.TestCase):
    setUp = fixtures.AdminTests.setUp
    request = fixtures.AdminTests.request

    def due(self):
        return life.release_due(life.get(self.store.db, self.tid)['evidence'])

    def release(self, now):
        self.store._release_scanned_at = 0
        with patch.object(life, 'time', wraps=time) as clock:
            clock.time.return_value = now
            self.clock.return_value = now
            return admin.release_overdue(self.store, now=now)

    def test_an_overdue_hold_is_released_exactly_like_the_owner_clear(self):
        due = self.due()
        self.assertIsNotNone(due)
        ledger = self.store.db.execute('SELECT * FROM shared_bridge_requests').fetchall()
        self.assertEqual(self.release(due - 1), [])
        self.assertEqual(life.get(self.store.db, self.tid)['execution'], 'uncertain')
        with patch.object(self.store, '_send', side_effect=AssertionError('native dispatch')), \
                patch.object(self.store, '_poll', side_effect=AssertionError('native read')):
            self.assertEqual(self.release(due), [self.tid])
        record = life.get(self.store.db, self.tid)
        self.assertEqual((record['execution'], record['capture']), ('retired', 'withheld'))
        decision = record['evidence']['automatic_release']
        self.assertEqual((decision['reason'], decision['deadline'], decision['provider_outcome']),
                         (life.AUTO_RELEASE_REASON, due, 'unknown'))
        self.assertNotIn('owner_retirement', record['evidence'])
        self.assertEqual(ledger, self.store.db.execute('SELECT * FROM shared_bridge_requests').fetchall())
        self.assertEqual(life.blockers(self.store.db, self.agent), [])
        result = self.store.shared.result(self.cid)
        self.assertEqual((result['state'], result['reply'], result['error']), ('unknown', '', life.AUTO_RELEASE_MESSAGE))
        self.assertTrue(result['progress']['summary'].startswith('Motet released its reservation'))
        # The owner's Clear afterwards changes nothing.
        receipt = admin.retire(self.store, self.request())
        self.assertEqual(receipt['status'], 'already_retired')
        self.assertEqual(receipt['message'], life.AUTO_RELEASE_MESSAGE)  # never credited to the owner
        self.assertEqual(life.get(self.store.db, self.tid), record)
        # The release is listed for the box line, by name and time only.
        listed = admin.held(self.store, {})['released']
        self.assertEqual([(item['provider'], item['released_at']) for item in listed], [('codex', decision['decided_at'])])
        self.assertNotIn(self.tid, json.dumps(listed))

    def test_a_completion_recorded_first_wins(self):
        due = self.due()
        row = dict(self.row, state='answered', reply='Fictional answer', settled=True, execution_outcome='completed')
        self.store._save(row)
        self.assertEqual(life.get(self.store.db, self.tid)['execution'], 'completed')
        self.assertEqual(self.release(due + 1), [])
        self.assertEqual(life.get(self.store.db, self.tid)['execution'], 'completed')

    def test_a_reported_receipt_defers_the_release_once(self):
        due = self.due()
        record = life.get(self.store.db, self.tid)
        evidence = dict(record['evidence'])
        self.assertTrue(life.note_receipt_wait(evidence))
        with self.store.db:
            self.store.db.execute('UPDATE peer_execution SET evidence=? WHERE request_id=?', (json.dumps(evidence), self.tid))
        message = life.capacity_error(self.store.db, self.agent, due + 60, 900)
        self.assertRegex(message, r'^Busy: a reply to an earlier message is still being delivered\. Motet can free it '
                                  r'within 29 minutes\. The new request was not accepted\.$')
        self.assertEqual(self.release(due + 1), [])
        self.assertEqual(self.release(due + life.RELEASE_WAIT), [self.tid])

    def test_a_record_motet_cannot_match_is_never_released(self):
        due = self.due()
        with self.store.db:
            self.store.db.execute('DELETE FROM shared_bridge_requests WHERE transport_id=?', (self.tid,))
        self.assertEqual(self.release(due + 1), [])
        self.assertEqual(life.get(self.store.db, self.tid)['execution'], 'uncertain')
        self.assertEqual(life.capacity_error(self.store.db, self.agent, due + 1, 900),
                         "Busy: Motet can't match an earlier message to this chat, so it can't release it by itself. "
                         'The new request was not accepted.')

    def test_the_refusal_names_the_public_id_and_the_minutes_left(self):
        due = self.due()
        self.assertTrue(admin.release_eligible(self.store, self.tid))
        message = self.store.shared._recipient_capacity(self.tid, self.agent, 'uncertain')
        self.assertRegex(message, r'^Busy: an earlier message to this chat is unconfirmed \(request '
                         + re.escape(self.cid) + r'\)\. Motet can free it in about \d+ minutes?\. '
                         r'The new request was not accepted\.$')
        self.assertNotIn(self.tid, message)
        self.assertLessEqual(len(message), 200)
        self.assertGreater(due, 0)

    def test_a_codex_turn_that_keeps_writing_keeps_its_slot(self):
        start = time.time()
        self.store._save(dict(self.row, state='awaiting_reply'))
        self.assertEqual(life.get(self.store.db, self.tid)['execution'], 'running')
        first = self.due()
        later = start + 1500
        with patch.object(life, 'time', wraps=time) as clock:
            clock.time.return_value = later
            self.store._save(dict(self.row, state='awaiting_reply', codex_progress_at=later))
        self.assertEqual(self.due(), later + life.RELEASE_WAIT)
        self.assertGreater(self.due(), first)
        self.assertEqual(self.release(first + 1), [])
        self.assertEqual(life.get(self.store.db, self.tid)['execution'], 'running')
        self.assertEqual(self.release(later + life.RELEASE_WAIT), [self.tid])

    def selected_then(self, change):
        """Run the scan with a change committed after its candidates were selected."""
        real = admin._release_candidates
        def select(db):
            rows = real(db)
            change()
            return rows
        return patch.object(admin, '_release_candidates', side_effect=select)

    def test_a_completion_committed_after_selection_wins(self):
        due = self.due()
        done = dict(self.row, state='answered', reply='Fictional answer', settled=True, execution_outcome='completed')
        with self.selected_then(lambda: self.store._save(done)):
            self.assertEqual(self.release(due + 1), [])
        self.assertEqual(life.get(self.store.db, self.tid)['execution'], 'completed')

    def test_a_receipt_wait_committed_after_selection_wins(self):
        due = self.due()
        def wait():
            evidence = dict(life.get(self.store.db, self.tid)['evidence'])
            self.assertTrue(life.note_receipt_wait(evidence))
            with self.store.db:
                self.store.db.execute('UPDATE peer_execution SET evidence=? WHERE request_id=?',
                                      (json.dumps(evidence), self.tid))
        with self.selected_then(wait):
            self.assertEqual(self.release(due + 1), [])
        self.assertEqual(life.get(self.store.db, self.tid)['execution'], 'uncertain')
        self.assertEqual(self.release(due + life.RELEASE_WAIT), [self.tid])

    def test_a_hold_the_release_cannot_verify_gets_no_countdown(self):
        due = self.due()
        # The retained payload no longer agrees with the held record, so retirement would refuse it.
        disagreeing = dict(self.row, state='awaiting_reply')
        with self.store.db:
            self.store.db.execute('UPDATE requests SET data=? WHERE id=?', (json.dumps(disagreeing), self.tid))
        self.assertFalse(admin.release_eligible(self.store, self.tid))
        message = self.store.shared._recipient_capacity(self.tid, self.agent, 'uncertain')
        self.assertEqual(message, f"Busy: an earlier message to this chat is unconfirmed (request {self.cid}), and "
                                  "Motet can't release it by itself. The new request was not accepted.")
        self.assertEqual(self.release(due + 1), [])
        self.assertEqual(life.get(self.store.db, self.tid)['execution'], 'uncertain')

    def test_the_scan_runs_at_most_every_ten_seconds(self):
        due = self.due()
        self.store._release_scanned_at = 0
        with patch.object(life, 'time', wraps=time) as clock:
            clock.time.return_value = due - 5
            self.assertEqual(admin.release_overdue(self.store, now=due - 5), [])
            clock.time.return_value = due + 1
            self.assertEqual(admin.release_overdue(self.store, now=due + 1), [])
            clock.time.return_value = due + 6
            self.assertEqual(admin.release_overdue(self.store, now=due + 6), [self.tid])


@unittest.skipIf(os.name == 'nt', 'POSIX private state')
class ClaudeReleaseProtocolTests(unittest.TestCase):
    setUp = mod_fixtures.ClaudeModTests.setUp
    tearDown = mod_fixtures.ClaudeModTests.tearDown
    http = mod_fixtures.ClaudeModTests.http
    shared_progress_request = mod_fixtures.ClaudeModTests.shared_progress_request
    progress_event = mod_fixtures.ClaudeModTests.progress_event

    def register_global(self, grant, client=None, seq=0, **overrides):
        status, value, body = mod_fixtures.ClaudeModTests.register_global(self, grant, client, seq, release_protocol=1,
                                                                          **overrides)
        self.registration = value
        return status, value, body

    def poll(self, client, pending=()):
        return self.http('/claude-mod/poll', dict(generation=self.generation, native_id=self.sid, project=self.project,
                                                  accept=True, client_id=client, pending_receipts=list(pending)),
                         token=self.token)

    def test_release_protocol_reports_receipts_and_reopens_the_released_attempt(self):
        tid, request_id, client = self.shared_progress_request()
        self.assertEqual((self.registration['supported_release_protocol'], self.registration['release_protocol']), (1, 1))
        status, missing = self.http('/claude-mod/poll', dict(generation=self.generation, native_id=self.sid,
                                    project=self.project, accept=True, client_id=client), token=self.token)
        self.assertEqual(status, 400, missing)
        status, answer = self.poll(client)
        self.assertEqual(status, 200, answer)
        claim = answer['claim']
        self.assertEqual(answer['released'], [])
        self.assertEqual(self.progress_event(claim, client, 'started', turn_id='fictional-turn')[0], 200)
        record = life.get(self.store.db, tid)
        self.assertEqual(record['execution'], 'running')
        clock = record['evidence']['release']
        self.assertIn('start_seen_at', clock)
        # A saved receipt reported by the plugin adds one more period, once, and survives a later poll.
        self.assertEqual(self.poll(client, [tid])[0], 200)
        due = life.release_due(life.get(self.store.db, tid)['evidence'])
        self.assertEqual(due, clock['deadline'] + life.RELEASE_WAIT)
        self.assertEqual(self.poll(client, [tid])[0], 200)
        self.assertEqual(life.release_due(life.get(self.store.db, tid)['evidence']), due)
        self.store._release_scanned_at = 0
        with patch.object(life, 'time', wraps=time) as lclock, patch.object(admin, 'time', wraps=time) as aclock:
            lclock.time.return_value = aclock.time.return_value = due
            self.assertEqual(admin.release_overdue(self.store, now=due), [tid])
        status, answer = self.poll(client)
        self.assertEqual(status, 200, answer)
        self.assertEqual(answer['released'], [dict(request_id=tid, attempt_id=claim['attempt_id'])])
        status, late = self.progress_event(claim, client, 'completed', turn_id='fictional-turn', outcome='answered',
                                           answer='WATCH_REPLY ' + tid + '\nFictional late reply.', event_id=fixtures.uid(),
                                           occurred_at=1)
        self.assertEqual(status, 200, late)
        self.assertEqual((late['retired'], late['message']), (True, life.AUTO_RELEASE_MESSAGE))
        result = self.store.shared.result(request_id)
        self.assertEqual((result['state'], result['reply']), ('unknown', ''))


    def test_a_poll_that_cannot_hear_motet_keeps_its_heartbeat_and_receipt_note_and_claims_nothing(self):
        """C1 correction (comparison review, MEDIUM 2): a running claim holding a saved receipt, and an owner request
        waiting behind it. While Motet is not answering, each poll writes the heartbeat and the receipt note and
        issues no claim, and the records are otherwise unchanged; once Motet answers, a later poll claims."""
        from duplum.stage_reads import HostNotAnswering
        tid, request_id, client = self.shared_progress_request()
        claim = self.poll(client)[1]['claim']
        self.assertEqual(self.progress_event(claim, client, 'started', turn_id='fictional-turn')[0], 200)
        owner, _ = mod_fixtures.ClaudeModTests.request(self, 'A waiting fictional owner question.')
        db, calls = self.store.db, []

        class Silent:
            def stage_agents(self, decision, ids, in_writer=False):
                calls.append(tuple(ids)); raise HostNotAnswering()
        self.store.mods.stage = Silent()

        def records():
            return (db.execute('SELECT id, data FROM requests ORDER BY id').fetchall(),
                    db.execute('SELECT * FROM shared_bridge_requests ORDER BY rowid').fetchall(),
                    db.execute('SELECT * FROM peer_execution_events ORDER BY rowid').fetchall(),
                    db.execute('SELECT id, agent, generation, active, grant_id, client_id FROM claude_mod_enrollments '
                               'ORDER BY id').fetchall())

        def seen():
            return db.execute('SELECT last_seen FROM claude_mod_enrollments WHERE agent=? AND active=1',
                              (self.aid,)).fetchone()[0]
        with self.store.lock, db:
            db.execute('UPDATE claude_mod_enrollments SET last_seen=last_seen-5 WHERE agent=?', (self.aid,))
        before, beat, clock = records(), seen(), life.get(db, tid)['evidence']['release']
        status, answer = self.poll(client, [tid])
        self.assertEqual(status, 200, answer)
        self.assertIsNone(answer['claim'])
        self.assertTrue(calls)                                          # the poll asked, and was not heard
        self.assertGreater(seen(), beat)                                # the heartbeat is written
        self.assertEqual(life.release_due(life.get(db, tid)['evidence']), clock['deadline'] + life.RELEASE_WAIT)
        self.assertEqual(records(), before)                             # nothing else changed
        status, late = self.progress_event(claim, client, 'completed', turn_id='fictional-turn', outcome='answered',
                                           answer='WATCH_REPLY ' + tid + '\nFictional reply.', event_id=fixtures.uid(),
                                           occurred_at=1)
        self.assertEqual(status, 200, late)
        before = records()
        status, answer = self.poll(client)                              # the owner request is free, still unheard
        self.assertEqual((status, answer['claim']), (200, None))
        self.assertEqual(records(), before)
        self.store.mods.stage = None
        status, answer = self.poll(client)
        self.assertEqual(status, 200, answer)
        self.assertEqual(answer['claim']['request_id'], owner['request_id'])

if __name__ == '__main__':
    unittest.main()
