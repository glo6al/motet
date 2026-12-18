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
        payload = self.store.window_db.execute('SELECT payload FROM officer_window').fetchone()[0]
        self.assertNotIn('First fictional private value.', payload)
        self.assertNotIn('Different fictional private value.', payload)

    def test_window_has_own_private_file_and_leaves_archive_at_release_schema_five(self):
        self.record(answer='- Keep `words` and /fictional/path exactly.')
        self.assertEqual(self.store._stored_version(), 5)
        self.assertIsNone(self.store.db.execute("SELECT 1 FROM sqlite_master WHERE name='officer_window'").fetchone())
        self.assertNotEqual(self.store.path, self.store.window_path)
        self.store._private(self.store.window_path)
        self.assertEqual(self.store.window_db.execute('PRAGMA secure_delete').fetchone()[0], 1)
        self.store.close()
        self.store = DeckLog(self.root, clock=lambda: self.now)
        self.assertTrue(self.store.available)
        self.assertEqual(self.store._stored_version(), 5)
        self.assertEqual(self.read()['entries'][0]['answer'], '- Keep `words` and /fictional/path exactly.')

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
        self.assertEqual(self.store.window_db.execute('SELECT COUNT(*) FROM officer_window').fetchone()[0], 12)
        self.assertIsNone(self.store.window_db.execute('SELECT 1 FROM officer_window WHERE request_id=?', (expired['request_id'],)).fetchone())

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
        self.assertEqual(self.store.window_db.execute('SELECT COUNT(*) FROM officer_window WHERE place=?', (json.dumps(desk, sort_keys=True, separators=(',', ':')),)).fetchone()[0], 0)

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
        self.store.window_db.execute("UPDATE officer_window SET payload='{}'")
        self.store.window_db.commit()
        self.assertEqual(self.read()['entries'], [])

    def test_a_held_boundary_keeps_its_exact_snapshot_for_days_then_finishes(self):
        prose = '- Atlas is idle.\n`sample()` is at /fictional/project/source.py.'
        self.record(answer=prose)
        self.now += 1
        token = self.begin(question='Tell him that when the plan returns.')
        captured = self.read(request_id=token['request_id'])
        self.assertTrue(self.store.window_hold(token, captured))
        self.assertTrue(self.store.window_finish(token, {'error': 'Plan allowance used.', 'engine_state': 'allowance'}))
        self.now += 3 * 86400
        self.assertEqual(self.read()['entries'], [])
        self.store.close(); self.store = DeckLog(self.root, clock=lambda: self.now, pending_window=token)
        self.assertEqual(self.read(request_id=token['request_id'])['entries'][0]['answer'], prose)
        self.assertTrue(self.store.officer_resume_available({'window': token}))
        self.assertTrue(self.store.window_finish(token, {'text': 'The resumed answer.'}))
        [finished] = self.read()['entries']
        self.assertEqual(finished['answer'], 'The resumed answer.')
        raw = json.loads(self.store.window_db.execute('SELECT payload FROM officer_window WHERE request_id=?', (token['request_id'],)).fetchone()[0])
        self.assertNotIn('held_snapshot', raw)
        self.assertNotIn('held', raw)

    def test_damaged_rows_are_skipped_without_disabling_archive_or_other_conversation(self):
        self.store.configure(enabled=True)
        self.record(answer='A sound answer.')
        for payload in ('{invalid', '{}', json.dumps(dict(scope=self.scope, state='answered', question='Q', answer='A', actions=['bad']))):
            token = self.record(question='Damaged question.')
            with self.store.window_db:
                self.store.window_db.execute('UPDATE officer_window SET payload=? WHERE request_id=?', (payload, token['request_id']))
        self.store.close(); self.store = DeckLog(self.root, clock=lambda: self.now)
        self.assertTrue(self.store.available)
        self.assertEqual([row['answer'] for row in self.read()['entries']], ['A sound answer.'])
        self.assertTrue(self.store.available)
        self.assertEqual(self.store.reason, '')
        self.assertEqual(self.store._stored_version(), 5)
        self.assertNotEqual(self.store.search()['search_mode'], 'unavailable')

    def test_unreadable_window_file_does_not_stop_archive_startup(self):
        self.record()
        path = Path(self.store.window_path)
        self.store.close(); path.write_bytes(b'Not a SQLite conversation file.')
        self.store = DeckLog(self.root, clock=lambda: self.now)
        self.assertTrue(self.store.available)
        self.assertEqual(self.read()['entries'], [])
        self.assertTrue(self.store.available)
        self.assertEqual(self.store.reason, '')

    def test_deeply_nested_damaged_row_cannot_escape_reopen_or_configure(self):
        self.record(answer='A sound answer.')
        damaged = self.record(question='Damaged nested row.')
        with self.store.window_db:
            self.store.window_db.execute('UPDATE officer_window SET payload=? WHERE request_id=?',
                ('[' * 2000 + '0' + ']' * 2000, damaged['request_id']))
        self.store.close(); self.store = DeckLog(self.root, clock=lambda: self.now)
        self.assertTrue(self.store.available)
        self.store.configure(paused=True)
        self.assertEqual([row['answer'] for row in self.read()['entries']], ['A sound answer.'])
        self.assertTrue(self.store.available)
        self.assertEqual(self.store.reason, '')

    def test_erasure_metadata_fences_a_window_left_behind_by_an_interrupted_clear(self):
        self.record(answer='Must not return after erasure.')
        pending = self.begin(); self.assertTrue(self.store.window_hold(pending))
        with patch.object(self.store, '_window_erase', return_value=None):
            self.assertTrue(self.store.delete(all=True)['ok'])
        self.assertTrue(self.store.window_db.execute('SELECT COUNT(*) FROM officer_window').fetchone()[0])
        self.store.close(); self.store = DeckLog(self.root, clock=lambda: self.now)
        self.assertEqual(self.read()['entries'], [])
        self.assertFalse(self.store.officer_resume_available({'window': pending}))
        self.assertEqual(self.store.window_db.execute('SELECT COUNT(*) FROM officer_window').fetchone()[0], 0)

    def test_known_exclusion_transition_after_restart_preserves_room_but_not_the_desk(self):
        desk = dict(scope='station', agent='x:fictional-atlas')
        self.record(answer='Room text stays exact.')
        self.record(answer='Desk text must be removed.', scope=desk)
        self.store.close(); self.store = DeckLog(self.root, clock=lambda: self.now)
        self.store.configure(excluded_chats=[desk['agent']])
        self.assertEqual([row['answer'] for row in self.read()['entries']], ['Room text stays exact.'])
        self.assertEqual(self.read(desk)['entries'], [])

    def test_interrupted_policy_acknowledgement_cannot_relabel_old_window_on_restart(self):
        self.record(answer='Old room text must not return after an unknown transition.')
        # Interrupt before both the acknowledgment and its later housekeeping.
        with patch.object(self.store, '_window_policy_changed', return_value=None), \
                patch.object(self.store, '_window_maintenance', return_value=None):
            self.store.configure(excluded_chats=['x:fictional-atlas'])
        self.assertTrue(self.store.window_db.execute('SELECT COUNT(*) FROM officer_window').fetchone()[0])
        self.store.close(); self.store = DeckLog(self.root, clock=lambda: self.now)
        self.assertEqual(self.read()['entries'], [])

    def test_full_pending_boundary_capacity_refuses_new_record_without_evicting_held(self):
        tokens = []
        for index in range(32):
            token = self.begin(question='Held question ' + str(index))
            self.assertTrue(self.store.window_hold(token))
            tokens.append(token)
        self.assertEqual(self.begin()['status'], 'not_recorded')
        self.now += 3 * 86400
        self.read()
        self.assertEqual(self.store.window_db.execute('SELECT COUNT(*) FROM officer_window').fetchone()[0], 32)
        self.assertTrue(all(self.store.officer_resume_available({'window': token}) for token in tokens))

    def test_unavailable_snapshots_have_independent_empty_lists(self):
        first = self.read(); first['entries'].append({'question': 'Not stored.'})
        self.assertEqual(self.read()['entries'], [])

    def test_normal_archive_maintenance_expires_idle_window_rows_but_keeps_held(self):
        self.record(answer='An idle completed answer.')
        held = self.begin(question='Held pending question.')
        self.assertTrue(self.store.window_hold(held))
        self.now += 86401
        with self.store.lock:
            self.store._purge()
        rows = self.store.window_db.execute('SELECT request_id FROM officer_window').fetchall()
        self.assertEqual([row[0] for row in rows], [held['request_id']])
        self.assertTrue(self.store.available)
        self.assertEqual(self.store.reason, '')

    def test_restart_maintenance_expires_existing_window_without_any_conversation_read(self):
        self.record(answer='An expired answer.')
        held = self.begin(); self.assertTrue(self.store.window_hold(held))
        self.store.close()
        self.now += 86401
        self.store = DeckLog(self.root, clock=lambda: self.now)
        self.assertTrue(self.store.available)
        rows = self.store.window_db.execute('SELECT request_id FROM officer_window').fetchall()
        self.assertEqual(rows, [])

    def test_restart_without_runtime_pending_proof_strips_snapshot_before_normal_expiry(self):
        self.record(answer='The earlier words belong only to this bounded window.')
        self.now += 1
        held = self.begin(); self.assertTrue(self.store.window_hold(held))
        self.store.close(); self.store = DeckLog(self.root, clock=lambda: self.now)
        raw = json.loads(self.store.window_db.execute('SELECT payload FROM officer_window WHERE request_id=?', (held['request_id'],)).fetchone()[0])
        self.assertNotIn('held', raw)
        self.assertNotIn('held_snapshot', raw)
        self.now += 86401
        with self.store.lock:
            self.store._purge()
        self.assertEqual(self.store.window_db.execute('SELECT COUNT(*) FROM officer_window').fetchone()[0], 0)
        self.assertFalse(self.store.officer_resume_available({'window': held}))

    def test_wrong_pending_request_or_generation_cannot_keep_an_old_held_snapshot(self):
        for field in ('request_id', 'generation'):
            with self.subTest(field=field):
                self.record(answer='Earlier bounded words.')
                self.now += 1
                held = self.begin(); self.assertTrue(self.store.window_hold(held))
                wrong = dict(held)
                wrong[field] = str(uuid.uuid4()) if field == 'request_id' else held['generation'] + 1
                if field == 'request_id':
                    wrong['id'] = wrong['request_id']
                self.store.close()
                self.now += 3 * 86400
                self.store = DeckLog(self.root, clock=lambda: self.now, pending_window=wrong)
                self.assertEqual(self.store.window_db.execute('SELECT COUNT(*) FROM officer_window').fetchone()[0], 0)
                self.assertFalse(self.store.officer_resume_available({'window': held}))


if __name__ == '__main__':
    unittest.main()
