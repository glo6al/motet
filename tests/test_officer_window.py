#!/usr/bin/env python3
"""Disposable private conversation windows, independent of archive capture."""
import json
import os
from pathlib import Path
import sys
import tempfile
import unittest
import uuid
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'src'))
from deck_log import DeckLog
from officer_window import MAX_BYTES


class WindowTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = os.path.join(os.path.realpath(self.tmp.name), 'private')
        self.now = 1800000000.
        self.store = DeckLog(self.root, clock=lambda: self.now)
        self.scope = {'scope': 'room'}

    def tearDown(self):
        self.store.close()
        self.tmp.cleanup()

    def begin(self, question='Owner question.', scope=None, ident=None):
        return self.store.window_begin(ident or str(uuid.uuid4()), question, scope or self.scope)

    def record(self, answer='Motet answer.', **kwargs):
        token = self.begin(**kwargs)
        self.assertEqual(token['status'], 'recorded')
        self.assertTrue(self.store.window_finish(token, {'text': answer}))
        return token

    def read(self, scope=None, **kwargs):
        return self.store.window_read(scope or self.scope, **kwargs)

    def test_archive_off_paused_and_restart_keep_verbatim_conversation(self):
        prose = '- Atlas is idle.\n+ Brook has work.\n`sample()` lives at /fictional/project/source.py.'
        token = self.record(answer=prose)
        self.assertFalse(self.store.settings['enabled'])
        self.assertEqual(self.read()['entries'][0]['answer'], prose)
        self.store.configure(paused=True)
        self.assertEqual(self.read()['entries'][0]['answer'], prose)
        first = self.read()
        self.store.close()
        self.store = DeckLog(self.root, clock=lambda: self.now)
        self.assertEqual(self.read(), first)
        self.assertEqual(self.begin(ident=token['request_id'])['status'], 'duplicate')
        self.assertEqual(self.begin(ident=token['request_id'], question='Different question.')['status'], 'conflict')

    def test_original_text_fingerprint_never_collapses_redacted_same_id_requests(self):
        request_id = str(uuid.uuid4())
        first = self.store.officer_begin(request_id, '[private value omitted]', self.scope,
            fingerprint_text='First fictional private value.')
        self.assertEqual(first['window']['status'], 'recorded')
        other = self.store.officer_begin(request_id, '[private value omitted]', self.scope,
            fingerprint_text='Different fictional private value.')
        self.assertEqual(other['status'], 'conflict')
        payload = self.store.db.execute('SELECT payload FROM officer_window').fetchone()[0]
        self.assertNotIn('First fictional private value.', payload)
        self.assertNotIn('Different fictional private value.', payload)

    def test_older_schema_reader_refuses_word_for_word_window_without_writing(self):
        import deck_log
        self.record(answer='- Keep `words` and /fictional/path exactly.')
        path = Path(self.store.path)
        self.store.close()
        before = path.read_bytes()
        with patch.object(deck_log, 'SCHEMA_VERSION', 5):
            old = DeckLog(self.root, clock=lambda: self.now)
            try:
                self.assertFalse(old.available)
                self.assertEqual(path.read_bytes(), before)
            finally:
                old.close()
        self.store = DeckLog(self.root, clock=lambda: self.now)

    def test_exact_place_and_request_start_anchor(self):
        first = self.record()
        self.now += 1
        desk = {'scope': 'station', 'agent': 'x:fictional-atlas'}
        self.record(question='Station only.', scope=desk)
        current = self.begin(question='Current question.')
        self.record(question='Concurrent completed question.')
        rows = self.read(request_id=current['request_id'])['entries']
        self.assertEqual([row['request_id'] for row in rows], [first['request_id']])
        self.assertEqual([row['question'] for row in self.read(desk)['entries']], ['Station only.'])

    def test_twelve_and_day_bounds_physically_remove_old_rows(self):
        expired = self.record()
        self.now += 86401
        ids = []
        for index in range(15):
            ids.append(self.record(question='Question ' + str(index))['request_id'])
            self.now += 1
        self.assertEqual([row['request_id'] for row in self.read()['entries']], ids[-12:])
        self.assertEqual(self.store.db.execute('SELECT COUNT(*) FROM officer_window').fetchone()[0], 12)
        self.assertIsNone(self.store.db.execute('SELECT 1 FROM officer_window WHERE request_id=?', (expired['request_id'],)).fetchone())

    def test_utf8_fields_and_snapshot_size_are_bounded(self):
        for index in range(12):
            self.record(question=str(index) + 'é' * 5000, answer='é' * 9000)
            self.now += 1
        rows = self.read()['entries']
        self.assertTrue(rows)
        self.assertLess(len(rows), 12)
        self.assertLessEqual(len(json.dumps(rows, ensure_ascii=False).encode()), MAX_BYTES)
        self.assertTrue(all(len(row['question'].encode()) <= 4096 and len(row['answer'].encode()) <= 8192 for row in rows))

    def test_owner_erasure_prevents_late_finish_and_outcome_resurrection(self):
        token = self.record()
        pending = self.begin()
        first = self.read()
        self.store.delete(all=True)
        self.assertEqual(self.read()['entries'], [])
        self.assertNotEqual(self.read()['version'], first['version'])
        self.assertFalse(self.store.window_finish(pending, {'text': 'Must not return.'}))
        self.store.window_outcome({'request_id': token['request_id'], 'agent': 'x:fictional-atlas', 'question': 'Must not return.', 'state': 'queued'})
        self.assertEqual(self.read()['entries'], [])

    def test_excluded_desk_keeps_nothing_without_disabling_room(self):
        desk = {'scope': 'station', 'agent': 'x:fictional-atlas'}
        self.record(scope=desk)
        self.record()
        self.store.configure(excluded_chats=[desk['agent']])
        self.assertEqual(self.read(desk)['entries'], [])
        self.assertEqual(self.begin(scope=desk)['status'], 'not_recorded')
        self.assertEqual(len(self.read()['entries']), 1)
        self.assertEqual(self.store.db.execute('SELECT COUNT(*) FROM officer_window WHERE place=?', (json.dumps(desk, sort_keys=True, separators=(',', ':')),)).fetchone()[0], 0)

    def test_excluded_known_project_and_unknown_project_desk_fail_closed(self):
        self.record()
        project = 'a' * 64
        self.store.configure(excluded_projects=[project])
        desk = {'scope': 'station', 'agent': 'x:fictional-atlas'}
        self.assertEqual(self.begin(scope=desk)['status'], 'not_recorded')
        self.store.db.execute('INSERT INTO source_records VALUES (?,?,?,?,?,?,?)',
            ('source', 'stream', desk['agent'], project, self.now, self.now, self.now))
        self.store.db.commit()
        self.assertEqual(self.begin(scope=desk)['status'], 'not_recorded')
        self.assertEqual(len(self.read()['entries']), 1)

    def test_trusted_project_keeps_unrelated_desk_when_another_project_is_excluded(self):
        self.record()
        self.store.configure(excluded_projects=['a' * 64])
        desk = {'scope': 'station', 'agent': 'x:fictional-atlas'}
        token = self.store.window_begin(str(uuid.uuid4()), 'Desk question.', desk, project_id='b' * 64)
        self.assertEqual(token['status'], 'recorded')
        self.assertTrue(self.store.window_finish(token, {'text': 'Desk answer.'}))
        self.assertEqual(len(self.read(desk)['entries']), 1)
        self.store.configure(excluded_projects=['a' * 64, 'b' * 64])
        self.assertEqual(self.read(desk)['entries'], [])
        self.assertEqual(len(self.read()['entries']), 1)

    def test_immediate_action_then_answer_error_keeps_exact_receipt_text(self):
        token = self.begin()
        text = '- Keep this `example()` and /fictional/project exactly.'
        row = dict(request_id=token['request_id'], name='Atlas', agent='x:fictional-atlas', question=text, state='queued')
        self.store.window_outcome(row)
        self.assertTrue(self.store.window_finish(token, {'error': 'Answer failed.'}))
        entry = self.read()['entries'][0]
        self.assertEqual(entry['state'], 'failed')
        self.assertEqual(entry['actions'][0]['text'], text)
        self.assertEqual(entry['actions'][0]['agent'], row['agent'])
        row.pop('question'); row.pop('name'); row['state'] = 'awaiting_reply'
        self.store.window_outcome(row)
        self.assertEqual(self.read()['entries'][0]['actions'][0]['text'], text)
        self.store.close()
        self.store = DeckLog(self.root, clock=lambda: self.now)
        self.assertEqual(self.read()['entries'][0]['actions'][0]['text'], text)

    def test_pending_unreadable_and_malformed_never_fall_back(self):
        self.begin()
        self.assertEqual(self.read()['entries'], [])
        self.record()
        with patch.object(self.store, '_verify', side_effect=OSError('Fictional unavailable private file')):
            self.assertEqual(self.read(), {'entries': [], 'version': None, 'digest': None})
        self.store.db.execute("UPDATE officer_window SET payload='{}'")
        self.store.db.commit()
        self.assertEqual(self.read(), {'entries': [], 'version': None, 'digest': None})


if __name__ == '__main__':
    unittest.main()
