#!/usr/bin/env python3
"""Bounded server-owned conversation snapshots from disposable history records."""
import json
import os
from pathlib import Path
import sys
import unittest
import uuid
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'src'))
from deck_log import DeckLog
from officer_history import CONVERSATION_BYTES
import test_officer_history as fixtures


class ConversationTests(unittest.TestCase):
    setUp = fixtures.HistoryTests.setUp
    tearDown = fixtures.HistoryTests.tearDown
    arm = fixtures.HistoryTests.arm
    begin = fixtures.HistoryTests.begin
    record = fixtures.HistoryTests.record

    def read(self, scope=None, **kwargs):
        return self.store.officer_conversation(scope or {'scope': 'room'}, **kwargs)

    def test_exact_place_and_start_order_ignore_completion_order(self):
        first = self.begin(question='First room question.')
        self.now += 1
        station = {'scope': 'station', 'agent': 'x:fictional-atlas'}
        self.record(question='Station question.', scope=station)
        self.now += 1
        second = self.record(question='Second room question.')
        self.now += 1
        self.store.officer_finish(first, dict(text='First room answer completed later.'))
        self.assertEqual([row['request_id'] for row in self.read()['entries']], [first['request_id'], second['request_id']])
        self.assertEqual([row['question'] for row in self.read(station)['entries']], ['Station question.'])
        self.assertEqual(self.read({'scope': 'station', 'agent': 'x:fictional-brook'})['entries'], [])

    def test_twelve_exchange_and_twenty_four_hour_bounds(self):
        self.record(question='An expired conversation question.')
        self.now += 86401
        recent = []
        for index in range(15):
            recent.append(self.record(question='Recent question ' + str(index) + '.'))
            self.now += 1
        rows = self.read()['entries']
        self.assertEqual([row['request_id'] for row in rows], [row['request_id'] for row in recent[-12:]])

    def test_size_bound_drops_old_whole_exchanges(self):
        for index in range(12):
            self.record(question='Question ' + str(index) + ': ' + 'q' * 3000, answer='Answer ' + str(index) + ': ' + 'a' * 7000)
            self.now += 1
        rows = self.read()['entries']
        self.assertGreater(len(rows), 0)
        self.assertLess(len(rows), 12)
        self.assertLessEqual(len(json.dumps(rows, ensure_ascii=False).encode('utf-8')), CONVERSATION_BYTES)
        self.assertTrue(rows[-1]['question'].startswith('Question 11:'))
        self.assertTrue(all(len(row['answer']) > 7000 for row in rows))

    def test_request_anchor_excludes_itself_concurrent_and_later_questions(self):
        earlier = self.record()
        self.now += 1
        current = self.begin(question='Current owner question.')
        self.record(question='Concurrent completed question.')
        self.now += 1
        self.record(question='Later completed question.')
        rows = self.read(request_id=current['request_id'])['entries']
        self.assertEqual([row['request_id'] for row in rows], [earlier['request_id']])
        self.assertEqual(self.read(request_id=str(uuid.uuid4()))['entries'], [])

    def test_restart_keeps_finished_exchanges_and_drops_unfinished_unknown_rows(self):
        completed = self.record()
        self.now += 1
        self.begin(question='Unfinished private question.')
        self.store.close()
        self.store = DeckLog(self.root, clock=lambda: self.now)
        rows = self.read()['entries']
        self.assertEqual([row['request_id'] for row in rows], [completed['request_id']])
        self.assertNotIn('Unfinished', json.dumps(rows))

    def test_off_paused_excluded_and_unreadable_storage_return_empty_without_fallback(self):
        for setting in ({'enabled': False}, {'paused': True}, {'excluded_chats': ['x:fictional-atlas']},
                        {'excluded_projects': ['a' * 64]}):
            with self.subTest(setting=setting):
                self.arm(paused=False, excluded_chats=[], excluded_projects=[])
                self.record()
                self.store.configure(**setting)
                self.assertEqual(self.read(), dict(entries=[], version=None, digest=None))
        self.arm(paused=False, excluded_chats=[], excluded_projects=[])
        self.record()
        with patch.object(self.store, '_verify', side_effect=OSError('Fictional unreadable store')):
            self.assertEqual(self.read(), dict(entries=[], version=None, digest=None))

    def test_erasure_changes_version_and_digest_and_never_restores_deleted_text(self):
        self.record(question='Fictional erased question.')
        first = self.read()
        self.assertTrue(first['entries'])
        self.assertEqual(self.read(), first)
        self.store.delete(all=True)
        self.arm()
        second = self.read()
        self.assertEqual(second['entries'], [])
        self.assertNotEqual(second['version'], first['version'])
        self.assertNotEqual(second['digest'], first['digest'])

    def test_redaction_and_server_action_metadata_are_historical_not_executable(self):
        token = self.begin(question='Inspect /fictional/private/input.txt')
        self.store.officer_finish(token, dict(text='Saved /fictional/private/output.txt', messages=[
            dict(request_id=str(uuid.uuid4()), agent='x:fictional-atlas', state='queued',
                 question='Do not expose /fictional/private/sent.txt', secret='not retained')]))
        [row] = self.read()['entries']
        self.assertTrue(row['historical']); self.assertTrue(row['redacted'])
        self.assertNotIn('/fictional/private', json.dumps(row))
        self.assertNotIn('secret', json.dumps(row))
        self.assertEqual(row['actions'][0]['agent'], 'x:fictional-atlas')
        self.assertEqual(row['actions'][0]['outcome'], 'queued')
        self.assertNotIn('question', row['actions'][0], 'Exact action prose is not yet retained by the existing writer')

    def test_removed_source_skips_the_entire_exchange(self):
        token = self.record()
        with self.store.lock, self.store.db:
            row = self.store.db.execute('SELECT payload FROM officer_entries WHERE id=?', (token['id'],)).fetchone()
            data = json.loads(row[0]); data['sources'] = [dict(ref='deck:' + 'a' * 64)]
            self.store.db.execute('UPDATE officer_entries SET payload=? WHERE id=?', (json.dumps(data), token['id']))
        with patch.object(self.store, 'evidence_current', return_value={'available': True, 'records': {}}):
            self.assertEqual(self.read()['entries'], [])

    def test_malformed_completed_payload_fails_closed(self):
        token = self.record()
        with self.store.lock, self.store.db:
            self.store.db.execute('UPDATE officer_entries SET payload=? WHERE id=?', ('{invalid', token['id']))
        self.assertEqual(self.read(), dict(entries=[], version=None, digest=None))


if __name__ == '__main__':
    unittest.main()
