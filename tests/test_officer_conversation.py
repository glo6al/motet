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
import officer_conversation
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

    def test_rotation_and_expiry_after_read_do_not_invalidate_an_unchanged_conversation(self):
        for index in range(12):
            self.record(question='Question ' + str(index) + '.')
            self.now += 1
        captured = self.read()
        self.assertEqual(len(captured['entries']), 12)
        self.record(question='New window question.')
        self.assertTrue(officer_conversation.current(self.store.officer_conversation(
            {'scope': 'room'}, captured=captured), captured))
        self.now += 86401
        expired = self.store.officer_conversation({'scope': 'room'}, captured=captured)
        self.assertEqual(expired['entries'], [])
        self.assertTrue(officer_conversation.current(expired, captured))
        self.store.delete(all=True)
        self.assertFalse(officer_conversation.current(self.read(), captured))

    def test_byte_displaced_live_captured_rows_are_rechecked_for_text_changes(self):
        for index in range(4):
            self.record(question='Question ' + str(index) + ': ' + 'q' * 2000, answer='a' * 5000)
            self.now += 1
        captured = self.read()
        self.assertEqual(len(captured['entries']), 4)
        oldest = captured['entries'][0]['request_id']
        self.record(question='New question: ' + 'q' * 2000, answer='a' * 5000)
        self.assertNotIn(oldest, [entry['request_id'] for entry in self.read()['entries']])
        checked = self.store.officer_conversation({'scope': 'room'}, captured=captured)
        self.assertTrue(officer_conversation.current(checked, captured))
        with self.store.lock, self.store.window_db:
            raw = self.store.window_db.execute('SELECT payload FROM officer_window WHERE request_id=?', (oldest,)).fetchone()[0]
            data = json.loads(raw); data['answer'] = 'Altered earlier answer.'
            self.store.window_db.execute('UPDATE officer_window SET payload=? WHERE request_id=?', (json.dumps(data), oldest))
        self.assertFalse(officer_conversation.current(self.store.officer_conversation(
            {'scope': 'room'}, captured=captured), captured))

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

    def test_room_memory_survives_archive_off_paused_and_unrelated_exclusions_but_not_unreadable_storage(self):
        for setting in ({'enabled': False}, {'paused': True}, {'excluded_chats': ['x:fictional-atlas']},
                        {'excluded_projects': ['a' * 64]}):
            with self.subTest(setting=setting):
                self.arm(paused=False, excluded_chats=[], excluded_projects=[])
                self.record()
                self.store.configure(**setting)
                self.assertTrue(self.read()['entries'])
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

    def test_excluded_chat_desk_keeps_no_conversation(self):
        station = dict(scope='station', agent='x:fictional-atlas')
        self.record(question='A private desk question.', scope=station)
        self.store.configure(excluded_chats=[station['agent']])
        self.assertEqual(self.read(station)['entries'], [])
        token = self.begin(question='Another private desk question.', scope=station)
        self.assertEqual(token['status'], 'not_recorded')
        self.assertEqual(self.read(station)['entries'], [])

    def test_exact_words_and_server_action_metadata_are_historical_not_executable(self):
        token = self.begin(question='Inspect /fictional/private/input.txt')
        self.store.officer_finish(token, dict(text='Saved /fictional/private/output.txt', messages=[
            dict(request_id=str(uuid.uuid4()), agent='x:fictional-atlas', state='queued',
                 question='Do not expose /fictional/private/sent.txt', secret='not retained')]))
        [row] = self.read()['entries']
        self.assertTrue(row['historical']); self.assertFalse(row['redacted'])
        self.assertEqual(row['question'], 'Inspect /fictional/private/input.txt')
        self.assertEqual(row['answer'], 'Saved /fictional/private/output.txt')
        self.assertNotIn('secret', json.dumps(row))
        self.assertEqual(row['actions'][0]['agent'], 'x:fictional-atlas')
        self.assertEqual(row['actions'][0]['outcome'], 'queued')
        self.assertEqual(row['actions'][0]['text'], 'Do not expose /fictional/private/sent.txt')

    def test_owner_erasure_removes_the_entire_window_without_archive_reconstruction(self):
        self.record()
        self.assertTrue(self.read()['entries'])
        self.store.delete(all=True)
        self.assertEqual(self.read()['entries'], [])
        self.assertEqual(self.store.window_db.execute('SELECT COUNT(*) FROM officer_window').fetchone()[0], 0)

    def test_malformed_completed_payload_fails_closed(self):
        token = self.record()
        with self.store.lock, self.store.window_db:
            self.store.window_db.execute('UPDATE officer_window SET payload=? WHERE request_id=?', ('{invalid', token['request_id']))
        self.assertEqual(self.read()['entries'], [])

    def test_action_record_survives_a_later_answer_failure_and_cannot_be_replaced_by_model_text(self):
        token = self.begin(question='Tell Atlas to check the parser.')
        sent = dict(request_id=token['request_id'], agent='x:fictional-atlas', name='Atlas', state='queued',
                    question='Motet: Check the fictional parser and report the result.')
        self.store.officer_outcome(sent)
        self.assertEqual(self.read()['entries'], [], 'An action alone does not make an unfinished answer a completed exchange')
        self.store.officer_finish(token, dict(error='The fictional model timed out.',
            messages=[dict(sent, name='Wrong name', question='Wrong model-authored replacement.')]))
        [entry] = self.read()['entries']
        self.assertEqual(entry['state'], 'failed')
        self.assertEqual(entry['actions'][0]['name'], 'Atlas')
        self.assertEqual(entry['actions'][0]['text'], sent['question'])
        self.assertEqual(entry['actions'][0]['agent'], sent['agent'])
        self.assertEqual(entry['actions'][0]['outcome'], 'queued')

    def test_restart_and_late_outcome_preserve_the_recorded_recipient_and_sent_text(self):
        token = self.begin()
        sent = dict(request_id=token['request_id'], agent='x:fictional-atlas', name='Atlas', state='queued',
                    question='Motet: Check the fictional parser.')
        self.store.officer_outcome(sent)
        self.store.officer_finish(token, dict(text='The message is queued.'))
        self.store.close(); self.store = DeckLog(self.root, clock=lambda: self.now)
        [entry] = self.read()['entries']
        self.assertEqual(entry['actions'][0]['name'], 'Atlas')
        self.assertEqual(entry['actions'][0]['text'], sent['question'])
        self.assertEqual(entry['actions'][0]['observation_status'], 'before_restart')
        self.assertTrue(entry['historical'])
        self.arm()
        self.now += 1
        self.store.officer_outcome(dict(request_id=token['request_id'], state='answered'))
        [updated] = self.read()['entries']
        self.assertEqual(updated['actions'][0]['outcome'], 'answered')
        self.assertEqual(updated['actions'][0]['name'], 'Atlas')
        self.assertEqual(updated['actions'][0]['text'], sent['question'])
        self.assertEqual(updated['actions'][0]['agent'], sent['agent'])

    def test_control_instructions_and_names_are_bounded_and_kept_word_for_word(self):
        token = self.begin()
        self.store.officer_outcome(dict(request_id=token['request_id'], agent='x:fictional-atlas',
            name='Atlas /fictional/private/name.txt', action='steer', state='acknowledged',
            instruction='Focus on /fictional/private/input.txt', question='Never use this alternate text.'), 'control')
        self.store.officer_finish(token, dict(text='The steering acknowledgement was recorded.'))
        [entry] = self.read()['entries']
        action = entry['actions'][0]
        self.assertEqual(action['action'], 'steer')
        self.assertEqual(action['text'], 'Focus on /fictional/private/input.txt')
        self.assertEqual(action['name'], 'Atlas /fictional/private/name.txt')
        bounded = self.store._window_actions({'messages': [dict(name='n' * 500, question='😀' * 2000)]})[0]
        self.assertLessEqual(len(bounded['name'].encode('utf-8')), 120)
        self.assertLessEqual(len(bounded['text'].encode('utf-8')), 4096)
        # The separate long-term archive keeps its original scrubber.
        omitted = self.store._officer_actions({'messages': [dict(question='password=fictional-private-value')]})[0]
        self.assertEqual(omitted['text'], '[content omitted]')

    def test_late_action_observation_cannot_recreate_an_erased_exchange(self):
        token = self.record()
        self.store.delete(all=True); self.arm()
        self.store.officer_outcome(dict(request_id=token['request_id'], name='Atlas', agent='x:fictional-atlas',
            state='queued', question='Motet: A late fictional message.'))
        self.assertEqual(self.read()['entries'], [])
        self.assertEqual(self.store.db.execute('SELECT COUNT(*) FROM officer_entries').fetchone()[0], 0)


if __name__ == '__main__':
    unittest.main()
