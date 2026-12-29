#!/usr/bin/env python3
"""Synthetic private archive tests; never opens native conversations or user state."""
import importlib.util
import collections
import itertools
import json
import math
import os
import pathlib
import shutil
import sqlite3
import sys
import tempfile
import threading
import time
import types
import unittest
import uuid
from unittest.mock import patch

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parents[1] / 'src'))
import deck_log as d
import deck_log_settle

# The published Motet 0.1.0 archive code (main 24c1861, src/deck_log.py), kept verbatim so cross-version tests run the
# real released writer without needing git history. Its git blob ID proves the copy is unchanged.
RELEASED_0_1_0 = pathlib.Path(__file__).resolve().parent / 'fixtures' / 'deck_log_0_1_0' / 'deck_log.py'
RELEASED_0_1_0_BLOB = '1f0499f3c2a01bff9130b16af15c639fffaeccf1'


def released_0_1_0():
    import hashlib
    data = RELEASED_0_1_0.read_bytes()
    assert hashlib.sha1(b'blob %d\0' % len(data) + data).hexdigest() == RELEASED_0_1_0_BLOB, 'Motet 0.1.0 fixture changed'
    spec = importlib.util.spec_from_file_location('deck_log_released_0_1_0', RELEASED_0_1_0)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


class DeckTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.root = os.path.join(os.path.realpath(self.temp.name), 'state')
        self.now = 1800000000.0
        self.store = d.DeckLog(self.root, clock=lambda: self.now)
        self.assertTrue(self.store.available, self.store.reason)
        self.epoch = self.store.configure(enabled=True)['capture_epoch']
        self.store.activate(self.epoch)
        self.number = 0

    def tearDown(self):
        deck_log_settle.close_and_clean(self.store, self.temp.cleanup)

    def record(self, *, chat='x:chat-one', provider='codex', project=None, ts=None, key=None):
        self.number += 1
        return dict(key=key or self.store.opaque_identity('record', self.number),
                    stream=self.store.opaque_identity('stream', 'fictional-log'), provider=provider,
                    chat_id=chat, project_id=project or self.store.opaque_identity('project', 'Orchard'),
                    source_ts=self.now if ts is None else ts, time_basis='source')

    def prose(self, text='A useful update', slot='0', **extra):
        return dict(kind='message', role='assistant', text=text, chat_name='Harbor', project_name='Orchard', source={'slot': slot}, **extra)

    def offer(self, record=None, candidates=None):
        result = self.store.offer_record(record or self.record(), [self.prose()] if candidates is None else candidates, capture_epoch=self.epoch)
        self.assertEqual(result['status'], 'queued', result)
        self.assertTrue(self.store.flush(timeout=30), (self.store.status(), getattr(self.store, 'last_error', None)))
        return result

    def saved_conversation(self):
        token = self.store.officer_begin(str(uuid.uuid4()), 'What did Harbor report?', {'scope': 'room'})
        self.assertEqual(token['status'], 'recorded')
        self.assertTrue(self.store.officer_finish(token, {'text': 'Harbor reported a useful update.'}))
        return token

    def test_default_missing_archive_is_read_only_and_lazy(self):
        root = os.path.join(os.path.realpath(self.temp.name), 'never-enabled')
        fresh = d.DeckLog(root)
        try:
            self.assertTrue(fresh.status()['available'])
            self.assertFalse(fresh.status()['enabled'])
            self.assertFalse(fresh.search()['events'])
            fresh.opaque_identity('project', 'Fictional')
            self.assertFalse(os.path.exists(root), 'viewing disabled status must not create archive state')
            fresh.configure(retention_days=14)
            self.assertTrue(os.path.isfile(fresh.path), 'explicit owner settings action may initialize state')
            self.assertFalse(fresh.status()['recording'])
        finally:
            fresh.close()

    def test_offers_queue_while_writer_is_busy(self):
        original = self.store._write
        entered, release, timed_out = threading.Event(), threading.Event(), threading.Event()
        def delayed(*args):
            entered.set()
            if not release.wait(30):
                timed_out.set()
            return original(*args)
        with patch.object(self.store, '_write', delayed):
            results = []
            try:
                results.append(self.store.offer_record(self.record(), [self.prose('burst 0')], capture_epoch=self.epoch))
                self.assertTrue(entered.wait(30), 'writer did not reach the barrier')
                for n in range(1, 60):
                    results.append(self.store.offer_record(self.record(), [self.prose('burst %d' % n)], capture_epoch=self.epoch))
                self.assertEqual([r['status'] for r in results], ['queued'] * 60)
                self.assertFalse(release.is_set(), 'offers must finish before releasing the writer')
                self.assertFalse(timed_out.is_set(), 'offers waited for the busy writer')
            finally:
                release.set()
            # Disk and ACL checks may be slow; queueing above must not depend
            # on them completing. Still verify every real write is persisted.
            problem = deck_log_settle.settle(self.store, 'Burst archive')
            if problem:
                self.fail(problem)
        self.assertEqual(len(self.store.search(limit=100)['events']), 60)
        self.assertEqual(self.store.status()['dropped'], 0)

    def test_inflight_stale_generation_cannot_cross_control_barrier(self):
        with self.store.lock:
            self.store.offer_record(self.record(), [self.prose('stale inflight')], capture_epoch=self.epoch)
            deadline = time.monotonic() + 30
            while not self.store.inflight and time.monotonic() < deadline:
                time.sleep(0.001)
            self.assertEqual(self.store.inflight, 1)
            self.epoch = self.store.configure(enabled=True)['capture_epoch']
            self.store.activate(self.epoch)
        self.assertTrue(self.store.flush(timeout=30), (self.store.status(), getattr(self.store, 'last_error', None)))
        self.assertFalse(self.store.search()['events'])

    def test_default_close_drains_a_pending_record_before_reopening(self):
        entered, release = threading.Event(), threading.Event()
        write, flush = self.store._write, self.store.flush

        def held_write(*args, **kwargs):
            entered.set()
            if not release.wait(30):
                raise AssertionError('The test did not release the Deck Log writer.')
            return write(*args, **kwargs)

        def drain(timeout):
            self.assertGreaterEqual(timeout, 30)
            release.set()
            return flush(timeout)

        with patch.object(self.store, '_write', held_write), patch.object(self.store, 'flush', drain):
            try:
                result = self.store.offer_record(self.record(), [self.prose('shutdown evidence')],
                                                 capture_epoch=self.epoch)
                self.assertEqual(result['status'], 'queued')
                self.assertTrue(entered.wait(30))
                self.store.close()
            finally:
                release.set()
        self.assertIsNone(self.store.db)
        self.store = d.DeckLog(self.root, clock=lambda: self.now)
        self.assertEqual([row['text'] for row in self.store.search()['events']], ['shutdown evidence'])

    def test_close_gives_writer_only_the_remaining_flush_budget(self):
        start, elapsed = 100.0, 0.0

        def flush(timeout):
            nonlocal elapsed
            self.assertEqual(timeout, 30)
            elapsed = 24.0
            return False

        with (patch.object(d.time, 'monotonic', side_effect=lambda: start + elapsed),
              patch.object(self.store, 'flush', side_effect=flush),
              patch.object(self.store, 'thread') as writer):
            writer.is_alive.return_value = True
            self.store.close(timeout=30)
            writer.join.assert_called_once_with(6.0)
            self.assertIsNotNone(self.store.db)

    def test_fts_cleanup_also_runs_when_search_falls_back(self):
        self.offer(candidates=[self.prose('fallbackeraseword')])
        self.store.fts = False
        self.assertTrue(self.store.delete(all=True)['ok'])
        self.assertNotIn(b'fallbackeraseword', pathlib.Path(self.store.path).read_bytes())

    def test_delete_cannot_claim_cleanup_success_on_compaction_failure(self):
        self.offer()
        with patch.object(self.store, '_cleanup', side_effect=sqlite3.OperationalError('synthetic')):
            result = self.store.delete(all=True)
        self.assertFalse(result['ok'])
        self.assertEqual(result['reason'], 'deletion_cleanup_failed')
        self.assertFalse(self.store.status()['recording'])

    def test_default_off_arming_restart_and_durable_identity(self):
        self.offer()
        event = self.store.search()['events'][0]
        identity = self.store.opaque_identity('project', 'Orchard')
        self.store.close()
        self.store = d.DeckLog(self.root, clock=lambda: self.now)
        state = self.store.status()
        self.assertFalse(state['recording'])
        self.assertEqual(state['state'], 'arming')
        self.assertEqual(self.store.get_event(event['id'])['citation'], event['citation'])
        self.assertEqual(self.store.opaque_identity('project', 'Orchard'), identity)
        self.assertEqual(self.store.offer_record(self.record(), [self.prose()], capture_epoch=self.epoch)['status'], 'ignored')
        other_root = os.path.join(os.path.realpath(self.temp.name), 'other')
        other = d.DeckLog(other_root)
        self.assertFalse(other.status()['enabled'])
        other.close()

    def test_f1_whole_record_dedupe_and_empty_receipt(self):
        raw = self.record()
        self.offer(raw, [self.prose('first', '0'), self.prose('owner question', '1')])
        # Recreated Tail suppresses prior metadata; the same user moves to slot zero.
        self.offer(raw, [self.prose('owner question', '0')])
        self.assertEqual(len(self.store.search()['events']), 2)
        self.assertEqual(len(self.store.search(query='question')['events']), 1)
        empty = self.record()
        self.offer(empty, [])
        self.offer(empty, [self.prose('must not appear')])
        self.assertFalse(self.store.search(query='must not appear')['events'])
        self.offer(self.record(), [self.prose('owner question')])
        self.assertEqual(len(self.store.search(query='question')['events']), 2, 'same text from another raw record survives')

    def test_source_identity_typed_not_concatenated_or_epoch(self):
        self.assertNotEqual(self.store.opaque_identity('record', 'ab', 'c'), self.store.opaque_identity('record', 'a', 'bc'))
        self.assertNotEqual(self.store.opaque_identity('record', 1), self.store.opaque_identity('record', '1'))
        first = self.store.opaque_identity('record', 'stream', 2, 4, b'digest')
        self.store.configure(paused=True)
        self.assertEqual(first, self.store.opaque_identity('record', 'stream', 2, 4, b'digest'))

    def test_privacy_projection_and_strict_whole_batch_validation(self):
        token = 'sk' + '-ant-' + 'a' * 32
        self.offer(candidates=[self.prose('credential ' + token)])
        self.offer(candidates=[self.prose('{\"access_token\": \"' + token + '\"}')])
        self.offer(candidates=[self.prose('open https://private-user@example.test/path')])
        self.offer(candidates=[self.prose('Before `secret code` after\n```python\nprivate_code()\n```\n/home/person/private/file /etc/private-config')])
        operation = dict(kind='run', operation='run', phase='started', outcome='pending', text=token, file_ref='../private', source={'slot': '0'})
        self.offer(candidates=[operation])
        events = self.store.search()['events']
        serialized = json.dumps(events)
        for forbidden in (token, 'private-user', 'private_code()', 'secret code', '/home/person', '/etc/private-config', '../private'):
            self.assertNotIn(forbidden, serialized)
        self.assertTrue(any(e['redacted'] for e in events))
        self.assertEqual(next(e for e in events if e['kind'] == 'run')['text'], '')
        valid, invalid = self.prose('valid'), dict(self.prose('bad', '1'), cmd='private command')
        result = self.store.offer_record(self.record(), [valid, invalid], capture_epoch=self.epoch)
        self.assertEqual(result['status'], 'dropped')
        self.assertFalse(self.store.search(query='valid')['events'])
        self.store.close()
        self.store = d.DeckLog(self.root, clock=lambda: self.now)
        data = pathlib.Path(self.store.path).read_bytes()
        self.assertNotIn(token.encode(), data)
        self.assertNotIn(b'private_code()', data)

    def test_preview_capabilities_do_not_survive_prose_metadata_or_fts(self):
        capability = 'fixturePreview' + 'Capability123'
        links = [
            'http://127.0.0.1:8793/fs/' + capability + '/fictional.html',
            'http://localhost:8793/fs/' + capability + '/fictional.html',
            'http://[::1]:8793/fs/' + capability + '/fictional.html',
            '/fs/' + capability + '/fictional.html',
            'fs/' + capability + '/fictional.html',
        ]
        for link in links:
            self.offer(candidates=[dict(self.prose('Open ' + link), chat_name=link, project_name=link, file_ref=link)])
        events = self.store.search()['events']
        self.assertEqual(len(events), len(links))
        self.assertNotIn(capability, json.dumps(events))
        self.assertFalse(self.store.search(query=capability)['events'])
        day = time.strftime('%Y-%m-%d', time.localtime(self.now))
        self.assertNotIn(capability, json.dumps(self.store.session_day_summary(day)))
        if self.store.fts:
            self.assertNotIn(capability, json.dumps([tuple(r) for r in self.store.db.execute('SELECT * FROM event_fts')]))
        self.store.close()
        self.assertNotIn(capability.encode(), pathlib.Path(self.store.path).read_bytes())
        self.store = d.DeckLog(self.root, clock=lambda: self.now)
        self.assertNotIn(capability, json.dumps(self.store.search()['events']))

    def test_malformed_unicode_and_oversized_projection_cannot_kill_writer(self):
        self.offer(candidates=[dict(self.prose('Visible ' + chr(0xD800)), chat_name=chr(0xD800))])
        self.assertEqual(len(self.store.search()['events']), 1)
        bad = self.prose('x' * 20000)
        self.assertEqual(self.store.offer_record(self.record(), [bad], capture_epoch=self.epoch)['status'], 'dropped')
        self.offer(candidates=[self.prose('still running')])
        self.assertEqual(len(self.store.search(query='still running')['events']), 1)

    def test_atomic_size_and_event_quota(self):
        self.store.limits['projections'] = 1
        result = self.store.offer_record(self.record(), [self.prose('one'), self.prose('two', '1')], capture_epoch=self.epoch)
        self.assertEqual(result['status'], 'dropped')
        self.assertFalse(self.store.search()['events'])
        self.store.limits['events'] = 1
        self.offer()
        result = self.store.offer_record(self.record(), [self.prose('quota')], capture_epoch=self.epoch)
        self.assertEqual(result['status'], 'queued')
        self.assertTrue(self.store.flush(timeout=30), (self.store.status(), self.store.last_error))
        # At the event limit the oldest record makes room: still exactly one event, the newest, and recording goes on.
        self.assertTrue(self.store.status()['recording'])
        self.assertEqual([e['text'] for e in self.store.search()['events']], ['quota'])
        self.assertEqual(self.store.status()['reason'], '')

    def test_a_stopped_writer_says_why_without_content_or_paths(self):
        self.store.limits['events'] = 0
        result = self.store.offer_record(self.record(), [self.prose('private words')], capture_epoch=self.epoch)
        self.assertEqual(result['status'], 'queued')
        self.assertFalse(self.store.flush(timeout=30))
        self.assertEqual(self.store.last_error, 'OverflowError in commit: storage_full')
        error = PermissionError(13, 'Access is denied', os.path.join(self.root, 'deck-log.sqlite3-journal'))
        summary = d._error_summary(error, 'verify')
        self.assertEqual(summary, 'PermissionError errno 13 in verify')       # the code, never the path
        self.assertEqual(d._error_summary(OSError('storage replaced'), 'verify'), 'OSError in verify: storage replaced')
        failed = sqlite3.OperationalError('disk I/O\nerror ' + 'x' * 400)
        summary = d._error_summary(failed, 'commit')
        self.assertTrue(summary.startswith('OperationalError'), summary)
        self.assertIn(' in commit: disk I/O error', summary)
        self.assertNotIn('\n', summary)
        self.assertLessEqual(len(summary), 300)
        self.assertNotIn('last_error', json.dumps(self.store.status()))      # internal: not in the status

    def test_queue_bound_and_policy_generation(self):
        self.store.limits['queue'] = 1
        with self.store.wake:
            first = self.store.offer_record(self.record(), [self.prose('old queued')], capture_epoch=self.epoch)
            second = self.store.offer_record(self.record(), [self.prose('overflow')], capture_epoch=self.epoch)
            self.assertEqual(first['status'], 'queued')
            self.assertEqual(second['status'], 'dropped')
            configured = self.store.configure(paused=True)
        self.assertTrue(self.store.flush(timeout=30), (self.store.status(), getattr(self.store, 'last_error', None)))
        self.assertFalse(self.store.search()['events'])
        self.assertNotEqual(configured['capture_epoch'], self.epoch)
        self.assertFalse(self.store.activate(configured['capture_epoch'])['recording'])
        self.epoch = self.store.configure(paused=False)['capture_epoch']
        self.assertFalse(self.store.status()['recording'])
        self.store.activate(self.epoch)
        self.offer()

    def test_delete_barrier_scope_fts_cleanup_and_no_resurrection(self):
        original = self.record(ts=self.now + 99999999)
        self.offer(original, [self.prose('uniqueeraseword')])
        self.offer(self.record(chat='x:other'), [self.prose('other retained')])
        with self.store.lock:
            self.store.offer_record(self.record(), [self.prose('queued erased')], capture_epoch=self.epoch)
            result = self.store.delete(chat_id='x:chat-one')
        self.assertTrue(result['ok'])
        self.assertFalse(self.store.search(query='uniqueeraseword')['events'])
        self.assertEqual(len(self.store.search()['events']), 1)
        self.epoch = result['capture_epoch']
        self.store.activate(self.epoch)
        self.now += 1
        self.offer(original, [self.prose('uniqueeraseword')])
        self.assertFalse(self.store.search(query='uniqueeraseword')['events'])
        self.assertNotIn(b'uniqueeraseword', pathlib.Path(self.store.path).read_bytes(), 'compaction clears FTS shadow/free-page copies')
        self.now += 1
        self.offer(candidates=[self.prose('after deletion')])
        self.assertEqual(len(self.store.search()['events']), 2)
        self.store.delete(all=True)
        self.assertFalse(self.store.search()['events'])
        self.assertFalse(self.store.chats()['chats'])
        self.assertFalse(self.store.projects()['projects'])

    def test_retention_source_age_future_clock_cannot_extend(self):
        self.offer(self.record(ts=self.now - 31 * 86400), [self.prose('already expired')])
        self.assertFalse(self.store.search()['events'])
        future = self.record(ts=self.now + 99999999)
        self.offer(future, [self.prose('future source clock')])
        self.assertEqual(len(self.store.search()['events']), 1)
        self.now += 31 * 86400
        self.assertFalse(self.store.search()['events'])
        self.assertFalse(self.store.db.execute('SELECT * FROM source_records').fetchall())
        self.epoch = self.store.configure(retention_days=365)['capture_epoch']
        self.store.activate(self.epoch)
        self.offer(future, [self.prose('future source clock')])
        self.assertFalse(self.store.search()['events'], 'future-clock erased record cannot resurrect')
        # Original source timestamp is in the future, but its receipt expired by observation age.
        # Recording integration fences prevent recapture; store also preserves a retention floor.
        expired = self.record(ts=self.now - 31 * 86400, key=self.store.opaque_identity('record', 'expired'))
        self.offer(expired, [self.prose('expired replay')])
        self.assertFalse(self.store.search()['events'])
        with self.assertRaises(ValueError):
            self.store.configure(retention_days=366)

    def test_exclusions_do_not_erase_existing_and_resume_requires_arm(self):
        self.offer()
        self.epoch = self.store.configure(excluded_chats=['x:chat-one'])['capture_epoch']
        self.store.activate(self.epoch)
        self.offer(candidates=[self.prose('excluded')])
        self.assertEqual(len(self.store.search()['events']), 1)
        self.assertFalse(self.store.search(query='excluded')['events'])
        self.epoch = self.store.configure(excluded_chats=[])['capture_epoch']
        self.store.activate(self.epoch)
        self.offer(candidates=[self.prose('included')])
        self.assertEqual(len(self.store.search()['events']), 2)

    def test_name_ambiguity_provider_project_and_bounded_fallback(self):
        self.offer()
        self.offer(self.record(chat='c:second', provider='claude'), [self.prose('second')])
        self.assertEqual(self.store.resolve_chat('Harbor')['error'], 'ambiguous')
        self.assertEqual(self.store.resolve_chat('Harbor', provider='claude')['chat_id'], 'c:second')
        self.assertEqual(self.store.resolve_chat('x:chat-one')['chat_id'], 'x:chat-one')
        self.assertEqual(len(self.store.chats()['chats']), 2)
        self.store.fts = False
        self.assertEqual(self.store.search(query='second')['search_mode'], 'bounded_plain')
        self.assertEqual(len(self.store.search(query='second')['events']), 1)
        self.assertFalse(self.store.search(query="' OR 1=1 --")['events'])
        page = self.store.search(limit=1)
        self.assertIsNotNone(page['cursor'])
        self.assertNotEqual(page['events'][0]['id'], self.store.search(limit=1, cursor=page['cursor'])['events'][0]['id'])

    def test_daily_summary_preserves_unknown_and_citations(self):
        operation = self.store.opaque_identity('operation', 'operation-one')
        self.offer(candidates=[dict(kind='operation', operation='edit', operation_id=operation, phase='started', outcome='pending', source={'slot': '0'}, file_ref='src/example.py')])
        self.now += 1
        self.offer(candidates=[dict(kind='result', operation_id=operation, phase='result', outcome='unknown', source={'slot': '0'})])
        day = time.strftime('%Y-%m-%d', time.localtime(self.now))
        summary = self.store.session_day_summary(day, chat_id='x:chat-one')
        self.assertEqual(summary['outcomes'][operation], 'unknown')
        self.assertEqual(len(summary['events']), 2)
        self.assertEqual(len(self.store.search(query='example')['events']), 1)
        self.assertEqual(len(self.store.search(query='edit')['events']), 1)
        self.assertFalse(summary['complete'])
        self.assertTrue(all(self.store.get_event(e['id'])['citation'] == e['citation'] for e in summary['events']))
        self.assertEqual(self.store.session_day_summary('2000-01-01')['events'], [])

    def test_v1_archive_certainty_column_migrates_without_losing_evidence(self):
        self.offer(candidates=[self.prose('legacy evidence')])
        event = self.store.search()['events'][0]
        self.store.close()
        database = sqlite3.connect(self.store.path)
        try:
            sql = database.execute("SELECT sql FROM sqlite_master WHERE name='events'").fetchone()[0]
            legacy_sql = sql.replace(",certainty TEXT NOT NULL DEFAULT 'recorded'", '')
            database.execute('ALTER TABLE events RENAME TO old_events')
            database.execute(legacy_sql)
            columns = [r[1] for r in database.execute('PRAGMA table_info(events)')]
            database.execute('INSERT INTO events SELECT ' + ','.join(columns) + ' FROM old_events')
            database.execute('DROP TABLE old_events')
            database.execute("UPDATE settings SET value='1' WHERE key='schema_version'")
            database.commit()
        finally:
            database.close()
        self.store = d.DeckLog(self.root, clock=lambda: self.now)
        self.assertTrue(self.store.available)
        restored = self.store.get_event(event['id'])
        self.assertEqual(restored['text'], 'legacy evidence')
        self.assertEqual(restored['certainty'], 'recorded')

    def cross_record(self, store, label, *, role='assistant', **extra):
        """Offer one synthetic entry through whichever build `store` is, and say whether it was saved."""
        status = store.status()
        epoch = status['capture_epoch'] if status.get('recording') else store.configure(enabled=True)['capture_epoch']
        if not store.status().get('recording'):
            store.activate(epoch)
        record = dict(key=store.opaque_identity('record', label), stream=store.opaque_identity('stream', 'fictional-log'),
                      provider='codex', chat_id='x:chat-one', project_id=store.opaque_identity('project', 'Orchard'),
                      source_ts=self.now, time_basis='source')
        offered = store.offer_record(record, [dict(kind='message', role=role, text='entry ' + label, chat_name='Harbor',
                                                   project_name='Orchard', source={'slot': '0'}, **extra)], capture_epoch=epoch)
        return offered.get('status') == 'queued' and store.flush(timeout=30)

    def stored_version(self, path):
        database = sqlite3.connect(path)
        try:
            return json.loads(database.execute("SELECT value FROM settings WHERE key='schema_version'").fetchone()[0])
        finally:
            database.close()

    def test_released_0_1_0_archive_upgrades_and_0_1_0_then_refuses_it_untouched(self):
        old = released_0_1_0()
        root = os.path.join(os.path.realpath(self.temp.name), 'cross-version')
        store = old.DeckLog(root, clock=lambda: self.now)
        try:
            self.assertTrue(store.available, store.reason)
            excluded = store.opaque_identity('project', 'Fictional excluded')
            store.configure(enabled=True, retention_days=14, excluded_projects=[excluded])
            self.assertTrue(self.cross_record(store, 'from 0.1.0'), store.status())
        finally:
            store.close(timeout=30)
        self.assertEqual(self.stored_version(os.path.join(root, 'deck-log.sqlite3')), 4)
        store = d.DeckLog(root, clock=lambda: self.now)
        try:
            self.assertTrue(store.available, store.reason)
            self.assertEqual(self.stored_version(store.path), d.SCHEMA_VERSION)
            self.assertEqual(store.status()['settings']['retention_days'], 14)
            self.assertEqual(store.status()['settings']['excluded_projects'], [excluded])
            self.assertEqual([e['text'] for e in store.search()['events']], ['entry from 0.1.0'])
            self.assertNotIn('attribution', store.search()['events'][0])
            self.assertTrue(self.cross_record(store, 'from this build', role='user', attribution='voice'), store.status())
        finally:
            store.close(timeout=30)
        before = pathlib.Path(root, 'deck-log.sqlite3').read_bytes()
        store = old.DeckLog(root, clock=lambda: self.now)
        try:
            # 0.1.0 accepts only schemas 1 to 4, so it refuses the whole archive at open instead of failing each write.
            self.assertFalse(store.available)
            self.assertEqual(store.reason, 'private_storage_unavailable')
            self.assertFalse(store.status()['recording'])
            self.assertEqual(store.search()['search_mode'], 'unavailable')
            store.configure(enabled=True)
            self.assertEqual(store.delete(all=True), dict(ok=False, reason='private_storage_unavailable'))
        finally:
            store.close(timeout=30)
        self.assertEqual(pathlib.Path(root, 'deck-log.sqlite3').read_bytes(), before)
        store = d.DeckLog(root, clock=lambda: self.now)
        try:
            self.assertTrue(store.available, store.reason)
            self.assertEqual(sorted(e['text'] for e in store.search()['events']), ['entry from 0.1.0', 'entry from this build'])
            self.assertEqual(store.status()['settings']['retention_days'], 14)
        finally:
            store.close(timeout=30)

    def test_unreleased_22_column_schema_4_archive_is_relabelled_so_0_1_0_stops_cleanly(self):
        """Builds before this fix added events.attribution but kept the schema-4 label; 0.1.0 then lost every write."""
        old = released_0_1_0()
        root = os.path.join(os.path.realpath(self.temp.name), 'unreleased')
        store = old.DeckLog(root, clock=lambda: self.now)
        try:
            self.assertTrue(self.cross_record(store, 'first'))
        finally:
            store.close(timeout=30)
        database = sqlite3.connect(os.path.join(root, 'deck-log.sqlite3'))
        try:
            database.execute("ALTER TABLE events ADD COLUMN attribution TEXT NOT NULL DEFAULT ''")
            database.commit()
        finally:
            database.close()
        store = old.DeckLog(root, clock=lambda: self.now)
        try:
            self.assertTrue(store.available)
            self.assertFalse(self.cross_record(store, 'lost'), 'the reported hazard: 0.1.0 opens but cannot write')
            self.assertEqual(store.status()['reason'], 'storage_full_or_unavailable')
        finally:
            store.close(timeout=30)
        store = d.DeckLog(root, clock=lambda: self.now)
        try:
            self.assertTrue(store.available, store.reason)
            self.assertEqual(self.stored_version(store.path), d.SCHEMA_VERSION)
            self.assertEqual([e['text'] for e in store.search()['events']], ['entry first'])
            self.assertTrue(self.cross_record(store, 'second'), store.status())
        finally:
            store.close(timeout=30)
        store = old.DeckLog(root, clock=lambda: self.now)
        try:
            self.assertFalse(store.available)
        finally:
            store.close(timeout=30)

    def test_upgrade_stopped_after_the_column_is_added_still_shuts_out_0_1_0(self):
        """The ALTER commits at once; an error before the rest of the upgrade commits must not leave label 4."""
        old = released_0_1_0()
        root = os.path.join(os.path.realpath(self.temp.name), 'stopped-upgrade')
        store = old.DeckLog(root, clock=lambda: self.now)
        try:
            self.assertTrue(self.cross_record(store, 'before'))
        finally:
            store.close(timeout=30)
        path = os.path.join(root, 'deck-log.sqlite3')
        with patch.object(d.DeckLog, '_officer_schema', side_effect=sqlite3.OperationalError('fictional disk error')):
            store = d.DeckLog(root, clock=lambda: self.now)
            try:
                self.assertFalse(store.available)
            finally:
                store.close(timeout=30)
        database = sqlite3.connect(path)
        try:
            self.assertIn('attribution', [r[1] for r in database.execute('PRAGMA table_info(events)')])
        finally:
            database.close()
        self.assertEqual(self.stored_version(path), d.SCHEMA_VERSION)
        store = old.DeckLog(root, clock=lambda: self.now)
        try:
            self.assertFalse(store.available, 'the reported hazard: 0.1.0 would open it and lose every write')
        finally:
            store.close(timeout=30)
        store = d.DeckLog(root, clock=lambda: self.now)
        try:
            self.assertTrue(store.available, store.reason)
            self.assertEqual([e['text'] for e in store.search()['events']], ['entry before'])
            self.assertTrue(self.cross_record(store, 'after'), store.status())
        finally:
            store.close(timeout=30)

    def test_newer_archive_is_refused_before_anything_is_written(self):
        self.offer(candidates=[self.prose('kept as it is')])
        self.store.close()
        database = sqlite3.connect(self.store.path)
        try:
            database.execute("UPDATE settings SET value=? WHERE key='schema_version'", (str(d.SCHEMA_VERSION + 1),))
            database.execute('DROP TABLE erase_floors')   # a newer layout this build would otherwise "repair"
            database.commit()
        finally:
            database.close()
        before = pathlib.Path(self.store.path).read_bytes()
        self.store = d.DeckLog(self.root, clock=lambda: self.now)
        self.assertFalse(self.store.available)
        self.assertEqual(self.store.reason, 'archive_from_newer_motet')
        self.assertFalse(self.store.status()['recording'])
        self.assertFalse(self.store.configure(enabled=True)['available'])
        self.assertEqual(self.store.delete(all=True), dict(ok=False, reason='archive_from_newer_motet'))
        self.assertEqual(self.store.offer_record(self.record(), [self.prose()], capture_epoch=self.epoch)['status'], 'ignored')
        self.store.close()
        self.assertEqual(pathlib.Path(self.store.path).read_bytes(), before)
        for suffix in ('-journal', '-wal', '-shm'):
            self.assertFalse(os.path.exists(self.store.path + suffix))

    SIDECARS = ('', '-journal', '-wal', '-shm')

    def archive_files(self):
        """Every byte of the archive and of each SQLite sidecar next to it, by suffix."""
        return {s: pathlib.Path(self.store.path + s).read_bytes() for s in self.SIDECARS if os.path.exists(self.store.path + s)}

    def closed_archive(self, version, *, wal=False):
        """This build's archive with one entry, then relabelled and closed cleanly by plain SQLite."""
        self.offer(candidates=[self.prose('kept as it is')])
        self.store.close()
        database = sqlite3.connect(self.store.path)
        try:
            database.execute("UPDATE settings SET value=? WHERE key='schema_version'", (str(version),))
            database.execute('CREATE TABLE fixture_spill(x BLOB)')
            database.commit()
            if wal:
                self.assertEqual(database.execute('PRAGMA journal_mode=WAL').fetchone()[0], 'wal')
        finally:
            database.close()
        self.assertEqual(sorted(self.archive_files()), [''])

    def keep_as_left(self, during):
        """Hold the archive open in plain SQLite, run `during`, copy the files as they are on disk at that moment,
        let SQLite finish and close, then put the copies back: the archive as a stopped program would leave it."""
        database = sqlite3.connect(self.store.path, isolation_level=None)
        try:
            during(database)
            saved = {s: self.store.path + s + '.fixture' for s in self.SIDECARS if os.path.exists(self.store.path + s)}
            for suffix, copy in saved.items():
                shutil.copy2(self.store.path + suffix, copy)
            if database.in_transaction:
                database.execute('ROLLBACK')
        finally:
            database.close()
        for suffix, copy in saved.items():
            os.replace(copy, self.store.path + suffix)
        return sorted(saved)

    def spill(self, database):
        """An unfinished transaction big enough that SQLite writes pages to the main file: a hot rollback journal."""
        database.execute('PRAGMA cache_size=2')
        database.execute('PRAGMA cache_spill=2')    # macOS's own SQLite keeps a large spill threshold otherwise
        database.execute('BEGIN')
        for _ in range(100):
            database.execute('INSERT INTO fixture_spill VALUES (?)', (os.urandom(3000),))

    def refused_untouched(self, reason):
        before = self.archive_files()
        self.store = d.DeckLog(self.root, clock=lambda: self.now)
        self.assertFalse(self.store.available)
        self.assertEqual(self.store.reason, reason)
        self.assertFalse(self.store.configure(enabled=True)['available'])
        self.assertEqual(self.store.delete(all=True), dict(ok=False, reason=reason))
        self.store.close()
        self.assertEqual(self.archive_files(), before, 'every byte of the archive and its sidecars is kept')

    def test_newer_wal_archive_is_refused_untouched(self):
        self.closed_archive(d.SCHEMA_VERSION + 1, wal=True)
        self.assertEqual(pathlib.Path(self.store.path).read_bytes()[18:20], b'\2\2')
        self.refused_untouched('archive_from_newer_motet')
        self.assertEqual(pathlib.Path(self.store.path).read_bytes()[18:20], b'\2\2', 'still in WAL mode')

    @unittest.skipIf(os.name == 'nt', 'the fixture copies files SQLite holds open, with POSIX modes')
    def test_newer_wal_archive_with_its_sidecars_is_refused_untouched(self):
        self.closed_archive(d.SCHEMA_VERSION + 1, wal=True)
        left = self.keep_as_left(lambda database: database.execute('PRAGMA wal_checkpoint(TRUNCATE)').fetchall())
        self.assertEqual(left, ['', '-shm', '-wal'])
        self.assertEqual(os.path.getsize(self.store.path + '-wal'), 0)
        self.refused_untouched('archive_from_newer_motet')

    @unittest.skipIf(os.name == 'nt', 'the fixture copies files SQLite holds open, with POSIX modes')
    def test_changes_waiting_in_a_wal_file_are_left_untouched(self):
        """This build never writes in WAL mode; changes waiting in a -wal file belong to whatever wrote them."""
        self.closed_archive(d.SCHEMA_VERSION, wal=True)
        def write(database):
            database.execute('PRAGMA wal_autocheckpoint=0')
            database.execute('INSERT INTO fixture_spill VALUES (x\'00\')')
        self.assertEqual(self.keep_as_left(write), ['', '-shm', '-wal'])
        self.assertGreater(os.path.getsize(self.store.path + '-wal'), 0)
        self.refused_untouched('archive_recovery_pending')

    @unittest.skipIf(os.name == 'nt', 'the fixture copies files SQLite holds open, with POSIX modes')
    def test_newer_archive_with_a_hot_journal_is_refused_untouched(self):
        self.closed_archive(d.SCHEMA_VERSION + 1)
        self.assertEqual(self.keep_as_left(self.spill), ['', '-journal'])
        self.refused_untouched('archive_from_newer_motet')

    @unittest.skipIf(os.name == 'nt', 'the fixture copies files SQLite holds open, with POSIX modes')
    def test_a_hot_journal_is_rolled_back_then_the_archive_opens(self):
        """The rule for a crash: SQLite rolls the unfinished write back, as any reader would, then the version is checked."""
        self.closed_archive(d.SCHEMA_VERSION)
        self.assertEqual(self.keep_as_left(self.spill), ['', '-journal'])
        self.store = d.DeckLog(self.root, clock=lambda: self.now)
        self.assertTrue(self.store.available, self.store.reason)
        self.assertEqual([e['text'] for e in self.store.search()['events']], ['kept as it is'])
        self.assertEqual(self.store.db.execute('SELECT COUNT(*) FROM fixture_spill').fetchone()[0], 0)
        self.assertFalse(os.path.exists(self.store.path + '-journal'))

    def test_the_schema_check_still_refuses_when_the_probe_cannot_read(self):
        """Behind the read-only probe, the writable open checks the version before setting the journal mode."""
        self.closed_archive(d.SCHEMA_VERSION + 1, wal=True)
        before = pathlib.Path(self.store.path).read_bytes()
        with patch.object(d.DeckLog, '_probe_version', lambda store: None):
            self.store = d.DeckLog(self.root, clock=lambda: self.now)
        self.assertEqual(self.store.reason, 'archive_from_newer_motet')
        self.store.close()
        after = pathlib.Path(self.store.path).read_bytes()
        self.assertEqual(after[18:20], b'\2\2', 'the journal mode was not changed')
        self.assertEqual(after, before)

    def test_a_private_storage_refusal_keeps_the_general_reason(self):
        """A Windows access-list refusal carries its own reason word; the page is still told storage is unavailable."""
        import private_storage
        self.store.close()
        refusal = private_storage.PrivateStorageError('private storage unavailable', 'access')
        with patch.object(d.DeckLog, '_private', side_effect=refusal):
            self.store = d.DeckLog(self.root, clock=lambda: self.now)
        self.assertFalse(self.store.available)
        self.assertEqual(self.store.reason, 'private_storage_unavailable')

    def test_a_file_swapped_in_after_the_probe_is_refused(self):
        """The writable open must reach the very file whose privacy was checked and whose version was probed."""
        self.offer(candidates=[self.prose('kept as it is')])
        self.store.close()
        probe = d.DeckLog._probe_version
        def probe_then_swap(store):
            probe(store)
            copy = store.path + '.swap'
            shutil.copyfile(store.path, copy)
            os.chmod(copy, 0o644)
            os.replace(copy, store.path)
        with patch.object(d.DeckLog, '_probe_version', probe_then_swap):
            self.store = d.DeckLog(self.root, clock=lambda: self.now)
        self.assertFalse(self.store.available)
        self.assertEqual(self.store.reason, 'private_storage_unavailable')

    def test_the_probe_itself_refuses_a_newer_archive(self):
        """Runs on every system, Windows included: the read-only probe reads the version and refuses on its own."""
        self.closed_archive(d.SCHEMA_VERSION + 1)
        bare = d.DeckLog.__new__(d.DeckLog)
        bare.path = self.store.path
        with self.assertRaises(d.UnsupportedArchiveVersion):
            bare._probe_version()
        database = sqlite3.connect(self.store.path)
        try:
            database.execute("UPDATE settings SET value=? WHERE key='schema_version'", (str(d.SCHEMA_VERSION),))
            database.commit()
        finally:
            database.close()
        self.assertIsNone(bare._probe_version())
        self.assertEqual(sorted(self.archive_files()), [''])

    @unittest.skipIf(os.name == 'nt', 'the fixture copies files SQLite holds open, with POSIX modes')
    def test_a_torn_version_seen_by_the_probe_is_left_to_recovery(self):
        """Mid-commit, the main file can hold a half-written settings page; rolling the journal back repairs it."""
        self.closed_archive(d.SCHEMA_VERSION)
        def torn(database):
            # Both, because some SQLite builds (macOS's own) keep a large spill threshold apart from the cache size.
            database.execute('PRAGMA cache_size=2')
            database.execute('PRAGMA cache_spill=2')
            database.execute('BEGIN')
            database.execute("UPDATE settings SET value='{torn' WHERE key='schema_version'")
            for _ in range(100):
                database.execute('INSERT INTO fixture_spill VALUES (?)', (os.urandom(3000),))
        self.assertEqual(self.keep_as_left(torn), ['', '-journal'])
        seen = sqlite3.connect(pathlib.Path(self.store.path).as_uri() + '?mode=ro&immutable=1', uri=True)
        try:
            self.assertEqual(seen.execute("SELECT value FROM settings WHERE key='schema_version'").fetchone()[0], '{torn')
        finally:
            seen.close()
        self.store = d.DeckLog(self.root, clock=lambda: self.now)
        self.assertTrue(self.store.available, self.store.reason)
        self.assertEqual(self.stored_version(self.store.path), d.SCHEMA_VERSION)
        self.assertEqual([e['text'] for e in self.store.search()['events']], ['kept as it is'])

    def test_certainty_persists_independently_of_outcome(self):
        operation = self.store.opaque_identity('operation', 'qualified-operation')
        self.offer(candidates=[dict(kind='run', operation='run', operation_id=operation, phase='result', outcome='success', certainty='probably', source={'slot': '0'})])
        event = self.store.search(query='probably')['events'][0]
        self.assertEqual(event['outcome'], 'success')
        self.assertEqual(event['certainty'], 'probably')
        day = time.strftime('%Y-%m-%d', time.localtime(self.now))
        summary = self.store.session_day_summary(day)
        self.assertEqual(summary['outcome_certainty'][operation], 'probably')
        self.assertEqual(summary['certainty_counts'], {'probably': 1})
        self.store.close()
        self.store = d.DeckLog(self.root, clock=lambda: self.now)
        self.assertEqual(self.store.get_event(event['id'])['certainty'], 'probably')
        self.epoch = self.store.configure(enabled=True)['capture_epoch']
        self.store.activate(self.epoch)
        self.assertEqual(self.store.offer_record(self.record(), [self.prose(certainty='confirmed')], capture_epoch=self.epoch)['status'], 'dropped')
        self.offer(candidates=[self.prose('inferred evidence', certainty='inferred')])
        self.assertEqual(self.store.search(query='inferred')['events'][0]['certainty'], 'inferred')

    @unittest.skipIf(os.name == 'nt', 'POSIX ownership and modes')
    def test_posix_private_modes_and_symlink_refusal(self):
        self.assertEqual(os.stat(self.root).st_mode & 0o777, 0o700)
        self.assertEqual(os.stat(self.store.path).st_mode & 0o777, 0o600)
        linked = os.path.join(os.path.realpath(self.temp.name), 'link')
        os.symlink(self.root, linked)
        denied = d.DeckLog(linked)
        self.assertFalse(denied.available)
        denied.close()
        os.chmod(self.root, 0o755)
        denied = d.DeckLog(self.root)
        self.assertFalse(denied.available)
        denied.close()
        os.chmod(self.root, 0o700)

    @unittest.skipUnless(os.name == 'nt', 'requires real Windows DACL APIs')
    def test_windows_actual_private_acl(self):
        d._windows_security(self.root, True)
        d._windows_security(self.store.path)
        self.offer()
        self.assertEqual(len(self.store.search()['events']), 1)

    @unittest.skipUnless(os.name == 'nt', 'requires real Windows inherited ACLs')
    def test_windows_existing_state_directory_matches_server_creation(self):
        existing = os.path.join(os.path.realpath(self.temp.name), 'existing-state')
        # The server uses this exact mode. Recent Python uses an OWNER RIGHTS
        # ACE; older Python inherits the parent ACL.
        os.mkdir(existing, 0o700)
        os.chmod(existing, 0o700)
        # Elevated Windows tokens can create a directory owned by the
        # Administrators group. Determine the owner independently of the
        # validator so refusal remains a tested requirement in that case.
        user_owned = self.windows_owned_by_current_user(existing)
        if user_owned:
            d._windows_security(existing, True)
        else:
            with self.assertRaisesRegex(OSError, '^nonprivate storage owner$'):
                d._windows_security(existing, True)
        archive = d.DeckLog(existing)
        try:
            if not user_owned:
                self.assertFalse(archive.available)
                self.assertEqual(archive.reason, 'private_storage_unavailable')
                self.assertFalse(os.path.exists(archive.path))
                return
            self.assertTrue(archive.available, archive.reason)
            epoch = archive.configure(enabled=True)['capture_epoch']
            self.assertTrue(archive.activate(epoch)['recording'])
            d._windows_security(archive.path)
            record = self.record(ts=time.time())
            result = archive.offer_record(record, [self.prose('existing directory evidence')], capture_epoch=epoch)
            self.assertEqual(result['status'], 'queued', result)
            self.assertTrue(archive.flush(timeout=30), (archive.status(), getattr(archive, 'last_error', None)))
            self.assertEqual(archive.search()['events'][0]['text'], 'existing directory evidence')
        finally:
            archive.close()

    def windows_owned_by_current_user(self, path):
        """Independent native ownership probe; never emit paths or SID values."""
        import ctypes
        from ctypes import wintypes as w
        adv = ctypes.WinDLL('advapi32', use_last_error=True)
        kernel = ctypes.WinDLL('kernel32', use_last_error=True)
        adv.OpenProcessToken.argtypes = [w.HANDLE, w.DWORD, ctypes.POINTER(w.HANDLE)]
        adv.OpenProcessToken.restype = w.BOOL
        adv.GetTokenInformation.argtypes = [w.HANDLE, ctypes.c_int, w.LPVOID, w.DWORD, ctypes.POINTER(w.DWORD)]
        adv.GetTokenInformation.restype = w.BOOL
        adv.GetNamedSecurityInfoW.argtypes = [w.LPWSTR, ctypes.c_int, w.DWORD, ctypes.POINTER(w.LPVOID), ctypes.POINTER(w.LPVOID), ctypes.POINTER(w.LPVOID), ctypes.POINTER(w.LPVOID), ctypes.POINTER(w.LPVOID)]
        adv.GetNamedSecurityInfoW.restype = w.DWORD
        adv.EqualSid.argtypes = [w.LPVOID, w.LPVOID]
        adv.EqualSid.restype = w.BOOL
        kernel.GetCurrentProcess.restype = w.HANDLE
        kernel.CloseHandle.argtypes = [w.HANDLE]
        kernel.CloseHandle.restype = w.BOOL
        kernel.LocalFree.argtypes = [w.LPVOID]
        kernel.LocalFree.restype = w.LPVOID
        token, needed = w.HANDLE(), w.DWORD()
        owner, descriptor = w.LPVOID(), w.LPVOID()
        self.assertTrue(adv.OpenProcessToken(kernel.GetCurrentProcess(), 8, ctypes.byref(token)))
        self.assertTrue(token)
        try:
            self.assertFalse(adv.GetTokenInformation(token, 1, None, 0, ctypes.byref(needed)))
            self.assertEqual(ctypes.get_last_error(), 122)  # ERROR_INSUFFICIENT_BUFFER
            self.assertGreater(needed.value, 0)
            buffer = ctypes.create_string_buffer(needed.value)
            self.assertTrue(adv.GetTokenInformation(token, 1, buffer, needed, ctypes.byref(needed)))
            user_sid = ctypes.cast(buffer, ctypes.POINTER(w.LPVOID))[0]
            self.assertTrue(user_sid)
            self.assertEqual(adv.GetNamedSecurityInfoW(path, 1, 1, ctypes.byref(owner), None, None, None, ctypes.byref(descriptor)), 0)
            self.assertTrue(owner)
            self.assertTrue(descriptor)
            return bool(adv.EqualSid(owner, user_sid))
        finally:
            if descriptor:
                kernel.LocalFree(descriptor)
            kernel.CloseHandle(token)

    def set_windows_dacl(self, path, sddl):
        import ctypes
        from ctypes import wintypes as w
        adv = ctypes.WinDLL('advapi32', use_last_error=True)
        kernel = ctypes.WinDLL('kernel32', use_last_error=True)
        descriptor, dacl = w.LPVOID(), w.LPVOID()
        present, defaulted = w.BOOL(), w.BOOL()
        adv.ConvertStringSecurityDescriptorToSecurityDescriptorW.argtypes = [w.LPCWSTR, w.DWORD, ctypes.POINTER(w.LPVOID), ctypes.POINTER(w.DWORD)]
        adv.GetSecurityDescriptorDacl.argtypes = [w.LPVOID, ctypes.POINTER(w.BOOL), ctypes.POINTER(w.LPVOID), ctypes.POINTER(w.BOOL)]
        adv.SetNamedSecurityInfoW.argtypes = [w.LPWSTR, ctypes.c_int, w.DWORD, w.LPVOID, w.LPVOID, w.LPVOID, w.LPVOID]
        kernel.LocalFree.argtypes = [w.LPVOID]
        self.assertTrue(adv.ConvertStringSecurityDescriptorToSecurityDescriptorW(sddl, 1, ctypes.byref(descriptor), None))
        try:
            self.assertTrue(adv.GetSecurityDescriptorDacl(descriptor, ctypes.byref(present), ctypes.byref(dacl), ctypes.byref(defaulted)))
            self.assertEqual(adv.SetNamedSecurityInfoW(path, 1, 0x80000004, None, None, dacl, None), 0)
        finally:
            kernel.LocalFree(descriptor)

    @unittest.skipUnless(os.name == 'nt', 'requires real Windows OWNER RIGHTS ACLs')
    def test_windows_owner_rights_directory_is_private(self):
        existing = os.path.join(os.path.realpath(self.temp.name), 'owner-rights-state')
        # Explicit user ownership makes this independent of an elevated
        # process token's default owner, which can be Administrators.
        d._windows_security(existing, True, True)
        self.set_windows_dacl(existing, 'D:P(A;OICI;FA;;;SY)(A;OICI;FA;;;BA)(A;OICI;FA;;;OW)')
        self.assertTrue(self.windows_owned_by_current_user(existing))
        archive = d.DeckLog(existing)
        try:
            self.assertTrue(archive.available, archive.reason)
            epoch = archive.configure(enabled=True)['capture_epoch']
            self.assertTrue(archive.activate(epoch)['recording'])
            d._windows_security(archive.path)
            record = self.record(ts=time.time())
            result = archive.offer_record(record, [self.prose('owner rights evidence')], capture_epoch=epoch)
            self.assertEqual(result['status'], 'queued', result)
            self.assertTrue(archive.flush(timeout=30), (archive.status(), getattr(archive, 'last_error', None)))
            self.assertEqual(archive.search()['events'][0]['text'], 'owner rights evidence')
        finally:
            archive.close()

    @unittest.skipUnless(os.name == 'nt', 'requires real Windows unsafe DACL rejection')
    def test_windows_broad_directory_trustees_are_rejected(self):
        for trustee in ('WD', 'BU', 'AU'):
            with self.subTest(trustee=trustee):
                existing = os.path.join(os.path.realpath(self.temp.name), 'unsafe-state-' + trustee)
                d._windows_security(existing, True, True)
                self.set_windows_dacl(existing, 'D:P(A;OICI;FA;;;SY)(A;OICI;FA;;;OW)(A;OICI;FA;;;%s)' % trustee)
                archive = d.DeckLog(existing)
                try:
                    self.assertFalse(archive.available)
                    self.assertEqual(archive.reason, 'private_storage_unavailable')
                    self.assertFalse(os.path.exists(archive.path))
                finally:
                    archive.close()

    @unittest.skipUnless(os.name == 'nt', 'requires real Windows unsafe DACL rejection')
    def test_windows_owner_rights_archive_is_rejected(self):
        self.store.close()
        self.set_windows_dacl(self.store.path, 'D:P(A;;FA;;;SY)(A;;FA;;;OW)')
        denied = d.DeckLog(self.root)
        try:
            self.assertFalse(denied.available)
            self.assertEqual(denied.reason, 'private_storage_unavailable')
        finally:
            denied.close()

    @unittest.skipUnless(os.name == 'nt', 'requires real Windows unsafe DACL rejection')
    def test_windows_world_readable_archive_is_rejected(self):
        self.store.close()
        self.set_windows_dacl(self.store.path, 'D:P(A;;FA;;;WD)')
        denied = d.DeckLog(self.root)
        self.assertFalse(denied.available)
        self.assertEqual(denied.reason, 'private_storage_unavailable')
        denied.close()

    def test_sqlite_page_cap_makes_room_and_corrupt_store_fails_visibly(self):
        root = os.path.join(os.path.realpath(self.temp.name), 'small-store')
        archive = d.DeckLog(root, clock=lambda: self.now, limits={'bytes': 128 * 1024})
        try:
            epoch = archive.configure(enabled=True)['capture_epoch']
            archive.activate(epoch)
            for n in range(200):
                record = self.record(key=archive.opaque_identity('record', n))
                result = archive.offer_record(record, [self.prose(('prose %d ' % n) * 230)], capture_epoch=epoch)
                self.assertEqual(result['status'], 'queued')
                self.assertTrue(archive.flush(timeout=30), (archive.status()['reason'], archive.last_error))
            # The page cap still holds; reaching it drops the oldest history with a coverage gap instead of stopping.
            self.assertEqual(archive.status()['reason'], '')
            self.assertLessEqual(os.path.getsize(archive.path), 128 * 1024)
            self.assertTrue(archive.status()['recording'])
            self.assertTrue(any(c['reason'] == d.ROOM_GAP for c in archive.status()['coverage']))
            self.assertEqual(len(archive.search(query='prose 199')['events']), 1)
        finally:
            archive.close()
        corrupt = os.path.join(os.path.realpath(self.temp.name), 'corrupt')
        os.mkdir(corrupt, 0o700)
        path = os.path.join(corrupt, 'deck-log.sqlite3')
        descriptor = os.open(path, os.O_CREAT | os.O_WRONLY, 0o600)
        os.write(descriptor, b'not a SQLite archive')
        os.close(descriptor)
        if os.name == 'nt':
            # This fixture's inherited private directory is permitted, but its
            # invalid/unprotected file remains safely unavailable either way.
            pass
        broken = d.DeckLog(corrupt)
        self.assertFalse(broken.status()['available'])
        self.assertEqual(broken.status()['reason'], 'private_storage_unavailable')
        broken.close()

    # A full archive. Fictional archives only, with small limits: 64 pages of 4096 bytes.
    SMALL = {'bytes': 256 * 1024}

    def pad_until_full(self, path, pages=64):
        """Fill the last free room with coverage rows, as restarts at the limit did, until SQLite refuses a write."""
        database = sqlite3.connect(path)
        try:
            database.execute('PRAGMA max_page_count=%d' % pages)
            while True:
                try:
                    database.execute("INSERT INTO coverage(reason,started,ended,count) VALUES ('offline_or_not_recording',?,?,1)", (self.now, self.now))
                    database.commit()
                except sqlite3.OperationalError as error:
                    self.assertIn('database or disk is full', str(error))
                    database.rollback()
                    break
            count, free = (database.execute('PRAGMA ' + name).fetchone()[0] for name in ('page_count', 'freelist_count'))
            self.assertEqual(free, 0)
            self.assertGreaterEqual(count, pages - 1)
            return count
        finally:
            database.close()

    def fill_and_close(self, store, epoch, *, label, start, count, words=40):
        """Offer `count` fictional records, one event each and one minute apart from `start`, until the writer stops."""
        records = []
        for n in range(count):
            record = dict(key=store.opaque_identity('record', '%s %d' % (label, n)), stream=store.opaque_identity('stream', 'fictional-log'),
                          provider='codex', chat_id='x:chat-one', project_id=store.opaque_identity('project', 'Orchard'),
                          source_ts=start + 60 * n, time_basis='source')
            text = '%sword%03d ' % (label, n) + 'filler ' * words
            if store.offer_record(record, [self.prose(text)], capture_epoch=epoch)['status'] != 'queued' or not store.flush(timeout=30) or store.reason:
                break
            records.append(record)
        store.close(timeout=30)
        return records

    def test_a_full_archive_from_0_1_0_makes_room_then_upgrades_and_records(self):
        """The reported fault: an archive at its size limit, written by 0.1.0 (schema 4), turned Memory off for good."""
        old = released_0_1_0()
        root = os.path.join(os.path.realpath(self.temp.name), 'full-0-1-0')
        path = os.path.join(root, 'deck-log.sqlite3')
        clock = [self.now - 31 * 86400]
        store = old.DeckLog(root, clock=lambda: clock[0], limits=self.SMALL)
        epoch = store.configure(enabled=True)['capture_epoch']
        store.activate(epoch)
        store.last_purge = float('inf')     # the fixture's own hourly purge would expire the oldest three at once
        expired = []
        for n in range(3):
            record = dict(key=store.opaque_identity('record', 'expired %d' % n), stream=store.opaque_identity('stream', 'fictional-log'),
                          provider='codex', chat_id='x:chat-one', project_id=store.opaque_identity('project', 'Orchard'),
                          source_ts=clock[0] + n, time_basis='source')
            self.assertEqual(store.offer_record(record, [self.prose('expiredword%d' % n)], capture_epoch=epoch)['status'], 'queued')
            self.assertTrue(store.flush(timeout=30))
            expired.append(record)
        clock[0] = self.now
        kept = self.fill_and_close(store, epoch, label='full', start=self.now - 86400, count=400)
        self.assertEqual(store.reason, 'storage_full_or_unavailable', '0.1.0 stops at the limit')
        self.assertLess(len(kept), 400)
        self.assertEqual(self.stored_version(path), 4)
        database = sqlite3.connect(path)
        self.assertEqual(database.execute('PRAGMA user_version').fetchone()[0], 0)
        database.close()
        pages = self.pad_until_full(path)
        stuck = old.DeckLog(root, clock=lambda: self.now, limits=self.SMALL)
        self.assertFalse(stuck.available, 'the stuck state: 0.1.0 cannot open its own full archive either')
        stuck.close(timeout=30)
        self.pad_until_full(path)

        # Freeing pages works inside the page limit: the freelist is reused, and the rollback journal is its own file.
        proof = path + '-proof'
        shutil.copyfile(path, proof)
        database = sqlite3.connect(proof, isolation_level=None)
        try:
            database.execute('PRAGMA journal_mode=DELETE')
            database.execute('PRAGMA secure_delete=ON')
            database.execute('PRAGMA max_page_count=64')
            pragma = lambda name: database.execute('PRAGMA ' + name).fetchone()[0]
            large = ("INSERT INTO coverage(reason,started,ended,count) VALUES (?,0,0,1)", ('x' * 3000,))
            with self.assertRaisesRegex(sqlite3.OperationalError, 'database or disk is full'):
                database.execute(*large)
            database.execute('BEGIN IMMEDIATE')
            database.execute('DELETE FROM events WHERE rowid IN (SELECT rowid FROM events ORDER BY rowid LIMIT 30)')
            freed = pragma('freelist_count')
            self.assertGreater(freed, 1)
            self.assertTrue(os.path.exists(proof + '-journal'))
            self.assertEqual(pragma('page_count'), pages, 'the journal is not counted in the page limit')
            database.execute(*large)
            self.assertLess(pragma('freelist_count'), freed, 'the write reused a freed page')
            self.assertEqual(pragma('page_count'), pages, 'and the file did not grow')
            database.execute('ROLLBACK')
        finally:
            database.close()
        os.unlink(proof)

        with patch.object(d.DeckLog, '_archive_full', autospec=True, side_effect=d.DeckLog._archive_full) as ran_short:
            store = d.DeckLog(root, clock=lambda: self.now, limits=self.SMALL)
        try:
            self.assertTrue(store.available, store.reason)
            self.assertEqual(store.reason, '')
            ran_short.assert_not_called()   # room came first, so no step of the upgrade ever ran out of it
            self.assertEqual(self.stored_version(path), d.SCHEMA_VERSION)
            self.assertIn('attribution', [r[1] for r in store.db.execute('PRAGMA table_info(events)')])
            saved = {r[0] for r in store.db.execute('SELECT key FROM source_records')}
            self.assertFalse(saved & {r['key'] for r in expired}, 'expired history goes first')
            self.assertIn(kept[-1]['key'], saved)
            dropped = [r for r in kept if r['key'] not in saved]
            self.assertTrue(dropped, 'the oldest history made room')
            self.assertEqual([r['key'] for r in kept if r['key'] in saved], [r['key'] for r in kept[len(dropped):]], 'only from the oldest end')
            # One gap counts what was dropped for room. On a file this full even expiry can run short, and then the
            # expired records are the first ones the room batch drops (still under the retention floor below).
            gaps = [c for c in store.status()['coverage'] if c['reason'] == d.ROOM_GAP]
            self.assertEqual(len(gaps), 1)
            self.assertGreaterEqual(gaps[0]['count'], len(dropped))
            self.assertLessEqual(gaps[0]['count'], len(dropped) + len(expired))
            # Expiry shuts expired history out with the retention floor; dropping for room is not an erasure.
            floor = store.db.execute("SELECT cutoff FROM erase_floors WHERE scope='all'").fetchone()[0]
            self.assertEqual(floor, self.now - 30 * 86400)
            used, maximum = store._pages()
            self.assertLessEqual(maximum, 64)
            self.assertLess(used, maximum)
            self.assertEqual(len(store.search(query='fullword%03d' % (len(kept) - 1))['events']), 1)
            self.assertTrue(self.cross_record(store, 'after the room was made'), store.status())
        finally:
            store.close(timeout=30)
        data = pathlib.Path(path).read_bytes()
        for record in expired:
            self.assertNotIn(('expiredword%d' % expired.index(record)).encode(), data)
        self.assertNotIn(b'fullword000', data, 'dropped text leaves the file and its free pages')

    def test_room_is_made_from_the_oldest_end_with_a_gap(self):
        self.store.limits['events'] = 10
        records = []
        for n in range(10):
            self.now += 60
            records.append(self.record())
            self.offer(records[-1], [self.prose('roomword%02d' % n)])
        self.now += 60
        self.offer(candidates=[self.prose('roomword10')])
        status = self.store.status()
        self.assertTrue(status['recording'])
        self.assertEqual(status['reason'], '')
        # A tenth of the limit is free again for the new event: the two oldest made room, nothing newer did.
        self.assertEqual(sorted(e['text'] for e in self.store.search(limit=100)['events']), ['roomword%02d' % n for n in range(2, 11)])
        self.assertEqual([(c['reason'], c['count']) for c in status['coverage'] if c['reason'] == d.ROOM_GAP], [(d.ROOM_GAP, 2)])
        count = lambda sql: self.store.db.execute(sql).fetchone()[0]
        self.assertEqual((count('SELECT COUNT(*) FROM source_records'), count('SELECT COUNT(*) FROM event_ingest'),
                          count('SELECT COUNT(*) FROM event_fts')), (9, 9, 9), 'search and ingest rows went with their events')
        self.assertFalse(self.store.search(query='roomword01')['events'])
        self.assertEqual(count('SELECT COUNT(*) FROM erase_floors'), 0, 'dropping for room is not an erasure')
        self.assertEqual(count('SELECT COUNT(*) FROM erased_records'), 0)
        self.assertEqual(self.store.evidence_state()['erasure'], 0)
        # A record as old as the ones dropped is still saved. The next room is made from the oldest end by age, so it
        # goes first, though it arrived last.
        self.now += 60
        self.offer(self.record(ts=records[0]['source_ts']), [self.prose('roomword11')])
        self.assertEqual(len(self.store.search(query='roomword11')['events']), 1)
        self.now += 60
        self.offer(candidates=[self.prose('roomword12')])
        self.assertEqual(sorted(e['text'] for e in self.store.search(limit=100)['events']),
                         ['roomword%02d' % n for n in (3, 4, 5, 6, 7, 8, 9, 10, 12)])
        self.assertTrue(self.store.status()['recording'])

    def test_owner_policy_restrictions_advance_erasure_but_normal_settings_do_not(self):
        self.offer(self.record(ts=self.now-10*86400))
        seen = []
        self.store.erasure_observer = seen.append
        self.store.configure(retention_days=5)
        self.assertEqual(self.store.evidence_state()['erasure'], 1)
        self.assertEqual(self.store.event_count(), 0)
        self.store.configure(retention_days=30)
        self.assertEqual(self.store.evidence_state()['erasure'], 1)
        self.store.configure(excluded_chats=['x:chat-one'])
        self.assertEqual(self.store.evidence_state()['erasure'], 2)
        self.store.configure(excluded_chats=['x:chat-one'])
        self.assertEqual(seen, [1, 2])

    def test_routine_source_expiry_preserves_recent_saved_conversation(self):
        self.offer()
        old = self.saved_conversation()
        self.now += 29 * 86400
        recent = self.saved_conversation()
        self.now += 2 * 86400
        with self.store.lock:
            self.store._expire()
        self.assertEqual(self.store.event_count(), 0)
        entries = self.store.db.execute('SELECT id,payload FROM officer_entries').fetchall()
        self.assertEqual([row['id'] for row in entries], [recent['id']])
        self.assertNotEqual(old['id'], recent['id'])
        self.assertEqual(json.loads(entries[0]['payload'])['answer'], 'Harbor reported a useful update.')
        self.assertEqual(self.store.evidence_state()['erasure'], 0)

    def test_room_making_preserves_saved_conversation(self):
        self.store.limits['events'] = 1
        self.offer(candidates=[self.prose('old source')])
        token = self.saved_conversation()
        self.now += 1
        self.offer(candidates=[self.prose('new source')])
        self.assertEqual([row['text'] for row in self.store.search()['events']], ['new source'])
        row = self.store.db.execute('SELECT id,payload FROM officer_entries').fetchone()
        self.assertIsNotNone(row)
        self.assertEqual(row['id'], token['id'])
        self.assertEqual(json.loads(row['payload'])['answer'], 'Harbor reported a useful update.')
        self.assertEqual(self.store.evidence_state()['erasure'], 0)

    def test_owner_erase_still_removes_saved_conversation(self):
        self.offer()
        self.saved_conversation()
        self.assertTrue(self.store.delete(chat_id='x:chat-one')['ok'])
        self.assertEqual(self.store.db.execute('SELECT COUNT(*) FROM officer_entries').fetchone()[0], 0)
        self.assertEqual(self.store.evidence_state()['erasure'], 1)

    def test_tighter_retention_still_removes_saved_conversation(self):
        self.offer(self.record(ts=self.now - 10 * 86400))
        self.saved_conversation()
        self.store.configure(retention_days=5)
        self.assertEqual(self.store.event_count(), 0)
        self.assertEqual(self.store.db.execute('SELECT COUNT(*) FROM officer_entries').fetchone()[0], 0)
        self.assertEqual(self.store.evidence_state()['erasure'], 1)

    def test_old_erasure_counter_survives_reopening_and_routine_expiry(self):
        self.offer()
        self.store.db.execute("UPDATE settings SET value='17' WHERE key='erasure_generation'")
        self.store.db.commit()
        self.store.close()
        self.now += 31*86400
        self.store = d.DeckLog(self.root, clock=lambda: self.now)
        self.assertTrue(self.store.available)
        self.assertEqual(self.store.evidence_state()['erasure'], 17)
        self.assertEqual(self.store.event_count(), 0)

    def test_room_among_equal_ages_drops_only_the_batch(self):
        self.store.limits['events'] = 10
        records = []
        for n in range(10):
            records.append(self.record())       # all ten share one timestamp
            self.offer(records[-1], [self.prose('tieword%02d' % n)])
        self.now += 1
        self.offer(candidates=[self.prose('tienewest')])
        saved = {r[0] for r in self.store.db.execute('SELECT key FROM source_records')}
        self.assertEqual(self.store.db.execute('SELECT COUNT(*) FROM events').fetchone()[0], 9)
        self.assertEqual(len(saved), 9)
        self.assertEqual(len(saved - {r['key'] for r in records}), 1, 'the newest record is saved')
        self.assertEqual(sorted(r['key'] for r in records if r['key'] not in saved), sorted(r['key'] for r in records)[:2],
                         'exactly the two first in (age, key) order made room')
        self.assertEqual([c['count'] for c in self.store.status()['coverage'] if c['reason'] == d.ROOM_GAP], [2])
        self.assertTrue(self.store.status()['recording'])

    def test_room_uses_targeted_fts_deletes_without_vacuum_or_rebuild(self):
        self.store.limits['events'] = 10
        for n in range(10):
            self.now += 1
            self.offer(candidates=[self.prose('targetword%02d' % n)])
        statements = []
        self.store.db.set_trace_callback(statements.append)
        try:
            with patch.object(self.store, '_cleanup', side_effect=AssertionError('room must not rebuild')), patch.object(d, 'ROOM_RECORDS', 1):
                self.offer(candidates=[self.prose('targetword10')])
        finally:
            self.store.db.set_trace_callback(None)
        sql = '\n'.join(statements).upper()
        self.assertNotIn('VACUUM', sql)
        self.assertNotIn('DROP TABLE EVENT_FTS', sql)
        self.assertNotIn('CREATE VIRTUAL TABLE', sql)
        self.assertIn('DELETE FROM EVENT_FTS WHERE ROWID IN', sql)
        for n in range(11):
            self.assertEqual(len(self.store.search(query='targetword%02d' % n)['events']), int(n >= 2))
        self.assertEqual(self.store.db.execute('PRAGMA foreign_key_check').fetchall(), [])
        data = pathlib.Path(self.store.path).read_bytes()
        self.assertNotIn(b'targetword00', data)
        self.assertNotIn(b'targetword01', data)

    def test_oldest_batch_matches_original_counter_for_empty_multislot_and_tied_records(self):
        for n, slots in enumerate((0, 3, 1, 0, 2, 1, 4, 0)):
            self.offer(self.record(ts=self.now - (n % 3)), [self.prose('batchword', str(i)) for i in range(slots)])
        records = list(self.store.db.execute('SELECT key FROM source_records ORDER BY age_ts,key'))
        counts = collections.Counter(dict(self.store.db.execute('SELECT record_key,COUNT(*) FROM events GROUP BY record_key')))
        total = sum(counts.values())
        for event_limit, record_limit, added, margin, pages in itertools.product((3, 20), (4, 20), (0, 2), (0, .1, .5), (10, 95)):
            self.store.limits.update(events=event_limit, records=record_limit)
            share = max(0, (pages - 100 * (1-margin)) / pages) * 1.25
            nr = len(records) + added - math.floor(record_limit * (1-margin))
            ne = total + added - math.floor(event_limit * (1-margin))
            expected = 0
            if nr > 0 or ne > 0 or share > 0:
                ne = max(ne, math.ceil(total * share))
                seen = 0
                for expected, (key,) in enumerate(records, 1):
                    seen += counts[key]
                    if expected >= nr and seen >= ne:
                        break
            with self.subTest(events=event_limit, records=record_limit, added=added, margin=margin, pages=pages), patch.object(self.store, '_pages', return_value=(pages, 100)):
                self.assertEqual(self.store._oldest_batch(added, added, margin), expected)

    def test_cleanup_uses_file_temporary_storage_and_erases_fts_bytes(self):
        self.offer(candidates=[self.prose('physicalerasetoken')])
        self.offer(self.record(chat='x:keep'), [self.prose('survivingtoken')])
        self.assertEqual(self.store.db.execute('PRAGMA temp_store').fetchone()[0], 1)
        result = self.store.delete(chat_id='x:chat-one')
        self.assertTrue(result['ok'])
        self.assertNotIn(b'physicalerasetoken', pathlib.Path(self.store.path).read_bytes())
        self.assertEqual(len(self.store.search(query='survivingtoken')['events']), 1)

    def test_small_archive_deletion_uses_actual_size_reserve(self):
        for scope in ({'chat_id': 'x:chat-one'}, {'all': True}):
            with self.subTest(scope=scope):
                self.now += 1
                self.epoch = self.store.configure(enabled=True)['capture_epoch']
                self.store.activate(self.epoch)
                self.offer(candidates=[self.prose('smallarchiveerasetoken')])
                size = self.store.db.execute('PRAGMA page_count').fetchone()[0] * self.store.db.execute('PRAGMA page_size').fetchone()[0]
                free = 2 * 1024 ** 3
                self.assertLess(size * 3, free)
                self.assertLess(free, self.store.limits['bytes'] * 3)
                with patch.object(d.shutil, 'disk_usage', return_value=types.SimpleNamespace(free=free)):
                    result = self.store.delete(**scope)
                self.assertTrue(result['ok'], result)
                self.assertFalse(self.store.db.in_transaction)
                self.assertEqual(self.store.event_count(), 0)
                self.assertNotIn(b'smallarchiveerasetoken', pathlib.Path(self.store.path).read_bytes())

    def test_small_archive_exclusion_uses_actual_size_reserve(self):
        self.offer()
        with patch.object(d.shutil, 'disk_usage', return_value=types.SimpleNamespace(free=2 * 1024 ** 3)):
            status = self.store.configure(excluded_chats=['x:chat-one'])
        self.assertEqual(status['reason'], '')
        self.assertEqual(status['settings']['excluded_chats'], ['x:chat-one'])
        self.assertFalse(self.store.db.in_transaction)
        self.store.activate(status['capture_epoch'])
        self.epoch = status['capture_epoch']
        self.offer(candidates=[self.prose('excludedtoken')])
        self.assertFalse(self.store.search(query='excludedtoken')['events'])

    def test_low_disk_deletion_rolls_back_and_can_retry(self):
        self.offer(candidates=[self.prose('refuseddeletiontoken')])
        before = list(self.store.db.iterdump())
        size = self.store.db.execute('PRAGMA page_count').fetchone()[0] * self.store.db.execute('PRAGMA page_size').fetchone()[0]
        notifications = []
        self.store.erasure_observer = notifications.append
        for free in ((size * 3 - 1,), (size * 3, size * 2 - 1)):
            with self.subTest(free=free), patch.object(d.shutil, 'disk_usage', side_effect=[types.SimpleNamespace(free=n) for n in free]):
                result = self.store.delete(all=True)
            self.assertFalse(result['ok'])
            self.assertEqual(result['reason'], 'storage_full_or_unavailable')
            self.assertFalse(self.store.db.in_transaction)
            self.assertIsNone(self.store._erasure_pending)
            self.assertEqual(list(self.store.db.iterdump()), before)
            self.assertEqual(notifications, [])
        with patch.object(d.shutil, 'disk_usage', return_value=types.SimpleNamespace(free=2 * 1024 ** 3)):
            result = self.store.delete(all=True)
        self.assertTrue(result['ok'], result)
        self.assertEqual(len(notifications), 1)
        self.assertEqual(self.store.event_count(), 0)
        self.assertNotIn(b'refuseddeletiontoken', pathlib.Path(self.store.path).read_bytes())

    def test_low_disk_exclusion_leaves_settings_and_history_unchanged(self):
        self.offer()
        before = list(self.store.db.iterdump())
        settings = dict(self.store.settings)
        for patch_settings in ({'excluded_chats': ['x:chat-one']},
                               {'excluded_projects': [self.store.opaque_identity('project', 'Orchard')]}):
            with self.subTest(settings=patch_settings), patch.object(d.shutil, 'disk_usage', return_value=types.SimpleNamespace(free=0)):
                status = self.store.configure(**patch_settings)
            self.assertEqual(status['reason'], 'storage_full_or_unavailable')
            self.assertEqual(status['settings'], settings)
            self.assertFalse(self.store.db.in_transaction)
            self.assertEqual(list(self.store.db.iterdump()), before)
        with patch.object(d.shutil, 'disk_usage', return_value=types.SimpleNamespace(free=2 * 1024 ** 3)):
            self.assertEqual(self.store.configure(excluded_chats=['x:chat-one'])['reason'], '')

    def test_small_archive_room_drop_still_requires_limit_reserve(self):
        self.offer()
        before = list(self.store.db.iterdump())
        self.store.limits['events'] = 1
        with patch.object(d.shutil, 'disk_usage', return_value=types.SimpleNamespace(free=2 * 1024 ** 3)):
            self.store._cleanup()  # Enough for this archive, but not a limit-based room drop.
            with self.assertRaises(d.StorageReserveShort):
                self.store._make_room()
        self.assertFalse(self.store.db.in_transaction)
        self.assertEqual(list(self.store.db.iterdump()), before)

    def test_evidence_stream_keeps_newest_bounded_rows_and_deadline_prefix(self):
        for n in range(10):
            self.now += 1
            self.offer(candidates=[self.prose('streamword%02d' % n)])
        fence = self.store.evidence_state()
        result = self.store.evidence_rows(fence, {}, max_work=3)
        self.assertEqual([r['text'] for r in result['rows']], ['streamword09', 'streamword08', 'streamword07'])
        self.assertEqual(result['work'], 3)
        self.assertFalse(result['complete'])
        self.assertEqual(result['reason'], 'query_work_exhausted')
        canonical = self.store.evidence_current([result['rows'][0]['id']], fence['store'])
        self.assertEqual(result['rows'][0], canonical['records'][result['rows'][0]['id']], 'signed receipt input stays canonical')
        metadata = self.store.evidence_rows(fence, {}, max_work=3, metadata_only=True)
        self.assertNotIn('text', metadata['rows'][0])
        self.assertNotIn('record_key', metadata['rows'][0])
        times = itertools.chain([0, 0, 3], itertools.repeat(3))
        with patch.object(d.time, 'monotonic', side_effect=lambda: next(times)):
            partial = self.store.evidence_rows(fence, {}, max_work=10)
        self.assertGreater(len(partial['rows']), 0)
        self.assertLess(len(partial['rows']), 10)
        self.assertFalse(partial['complete'])
        self.assertEqual(partial['reason'], 'query_deadline')
        self.assertEqual(partial['work'], len(partial['rows']))
        self.assertTrue(self.store.evidence_rows(fence, {}, max_work=10)['complete'], 'deadline handler was removed')

    def test_room_checks_reserve_between_committed_chunks(self):
        for n in range(10):
            self.now += 1
            self.offer(candidates=[self.prose('reserveword%02d' % n)])
        self.store.limits['events'] = 10
        original = self.store._remove_sources
        deleted = []
        def remove(*args, **kwargs):
            result = original(*args, **kwargs)
            deleted.append(result)
            return result
        with patch.object(d, 'ROOM_RECORDS', 1), patch.object(self.store, '_remove_sources', side_effect=remove), \
                patch.object(self.store, '_disk_reserve', side_effect=lambda size: not deleted):
            self.store.offer_record(self.record(), [self.prose('not saved')], capture_epoch=self.epoch)
            self.assertFalse(self.store.flush(timeout=30))
        self.assertEqual(deleted, [1], 'a newly low disk stops before the next deletion transaction')
        self.assertEqual(self.store.event_count(), 9)
        self.assertEqual(self.store.db.execute('SELECT COUNT(*) FROM event_fts').fetchone()[0], 9)
        self.assertFalse(self.store.db.in_transaction)

    def test_reserve_accounts_for_archive_and_temporary_volumes(self):
        cap = self.store.limits['bytes']
        with patch.object(d.shutil, 'disk_usage', return_value=types.SimpleNamespace(free=cap*3-1)):
            self.assertFalse(self.store._disk_reserve(cap))
        with patch.object(d.shutil, 'disk_usage', side_effect=[types.SimpleNamespace(free=cap*3), types.SimpleNamespace(free=cap*2-1)]):
            self.assertFalse(self.store._disk_reserve(cap))
        with patch.object(d.shutil, 'disk_usage', return_value=types.SimpleNamespace(free=cap*3)):
            self.assertTrue(self.store._disk_reserve(cap))

    def test_room_releases_lock_for_consistent_reads_between_chunks(self):
        self.store.limits['events'] = 10
        for n in range(10):
            self.now += 1
            self.offer(candidates=[self.prose('concurrentword%02d' % n)])
        ready, observed = threading.Event(), threading.Event()
        readings = []
        def read():
            if ready.wait(30):
                with self.store.lock:
                    readings.append((self.store._making_room, self.store.event_count(),
                                     self.store.db.execute('SELECT COUNT(*) FROM event_fts').fetchone()[0],
                                     self.store.db.in_transaction, self.store.status()['available']))
                observed.set()
        reader = threading.Thread(target=read)
        reader.start()
        original = self.store._room_pause
        def pause():
            if self.store.event_count() == 9 and not observed.is_set():
                ready.set()
                end = time.monotonic() + 30
                while not observed.is_set() and time.monotonic() < end:
                    original()
            else:
                original()
        try:
            with patch.object(d, 'ROOM_RECORDS', 1), patch.object(self.store, '_room_pause', side_effect=pause):
                self.offer(candidates=[self.prose('concurrentword10')])
        finally:
            ready.set()
            reader.join(30)
        self.assertEqual(readings, [(True, 9, 9, False, True)])

    def test_room_expiry_uses_targeted_cleanup_and_keeps_retention_floor(self):
        self.offer(candidates=[self.prose('expiredroomtoken')])
        self.now += 31 * 86400
        with self.store.lock, patch.object(self.store, '_cleanup', side_effect=AssertionError('no room VACUUM')):
            self.store._make_room()
        self.assertEqual(self.store.event_count(), 0)
        self.assertEqual(self.store.evidence_state()['erasure'], 0)
        self.assertEqual(self.store.db.execute("SELECT cutoff FROM erase_floors WHERE scope='all'").fetchone()[0],
                         self.now - 30 * 86400)
        self.assertNotIn(b'expiredroomtoken', pathlib.Path(self.store.path).read_bytes())

    def test_erased_records_stay_erased_when_room_is_made(self):
        self.store.limits['events'] = 6
        deleted = self.record(chat='x:erased-chat')
        self.offer(deleted, [self.prose('deletedword')])
        future = self.record(ts=self.now + 99999999)        # expires by the time it was seen, not its source clock
        self.offer(future, [self.prose('futureword')])
        result = self.store.delete(chat_id='x:erased-chat')
        self.assertTrue(result['ok'])
        self.epoch = result['capture_epoch']
        self.store.activate(self.epoch)
        self.now += 31 * 86400
        self.assertFalse(self.store.search(query='futureword')['events'])
        self.epoch = self.store.configure(retention_days=365)['capture_epoch']
        self.store.activate(self.epoch)
        markers = {r[0] for r in self.store.db.execute('SELECT key FROM erased_records')}
        floors = dict(self.store.db.execute('SELECT scope,cutoff FROM erase_floors').fetchall())
        self.assertLessEqual({deleted['key'], future['key']}, markers)
        for n in range(20):
            self.now += 60
            self.offer(candidates=[self.prose('fillword%02d' % n)])
        status = self.store.status()
        self.assertTrue(status['recording'])
        self.assertTrue(any(c['reason'] == d.ROOM_GAP for c in status['coverage']))
        self.assertLessEqual(markers, {r[0] for r in self.store.db.execute('SELECT key FROM erased_records')}, 'no marker is ever removed')
        after = dict(self.store.db.execute('SELECT scope,cutoff FROM erase_floors').fetchall())
        for scope, cutoff in floors.items():
            self.assertGreaterEqual(after[scope], cutoff, 'no floor moves back')
        self.now += 60
        self.offer(deleted, [self.prose('deletedword')])
        self.offer(future, [self.prose('futureword')])
        self.assertFalse(self.store.search(query='deletedword')['events'])
        self.assertFalse(self.store.search(query='futureword')['events'])
        self.assertEqual(len(self.store.search(query='fillword19')['events']), 1)
        data = pathlib.Path(self.store.path).read_bytes()
        for word in (b'deletedword', b'futureword', b'fillword00'):
            self.assertNotIn(word, data)

    def test_a_running_writer_at_the_size_limit_keeps_recording(self):
        root = os.path.join(os.path.realpath(self.temp.name), 'size-limit')
        archive = d.DeckLog(root, clock=lambda: self.now, limits=self.SMALL)
        try:
            epoch = archive.configure(enabled=True)['capture_epoch']
            archive.activate(epoch)
            for n in range(300):
                self.now += 60
                record = self.record(key=archive.opaque_identity('record', n))
                result = archive.offer_record(record, [self.prose('sizeword%03d ' % n + 'filler ' * 200)], capture_epoch=epoch)
                self.assertEqual(result['status'], 'queued')
                self.assertTrue(archive.flush(timeout=30), (archive.status()['reason'], archive.last_error))
                self.assertTrue(archive.status()['recording'], n)
            status = archive.status()
            self.assertEqual(status['reason'], '')
            self.assertLessEqual(os.path.getsize(archive.path), self.SMALL['bytes'])
            kept = archive.db.execute('SELECT COUNT(*) FROM source_records').fetchone()[0]
            self.assertEqual(sum(c['count'] for c in status['coverage'] if c['reason'] == d.ROOM_GAP) + kept, 300)
            self.assertEqual(len(archive.search(query='sizeword299')['events']), 1)
            self.assertFalse(archive.search(query='sizeword000')['events'])
        finally:
            archive.close()

    @unittest.skipIf(os.name == 'nt', 'POSIX permission bits')
    def test_a_full_archive_behind_a_real_refusal_keeps_its_reason_and_is_left_alone(self):
        root = os.path.join(os.path.realpath(self.temp.name), 'full-refused')
        path = os.path.join(root, 'deck-log.sqlite3')
        store = d.DeckLog(root, clock=lambda: self.now, limits=self.SMALL)
        epoch = store.configure(enabled=True)['capture_epoch']
        store.activate(epoch)
        self.fill_and_close(store, epoch, label='refused', start=self.now - 3600, count=12)
        self.pad_until_full(path)
        os.chmod(path, 0o644)
        before = pathlib.Path(path).read_bytes()
        denied = d.DeckLog(root, clock=lambda: self.now, limits=self.SMALL)
        self.assertFalse(denied.available)
        self.assertEqual(denied.reason, 'private_storage_unavailable')
        denied.close()
        self.assertEqual(pathlib.Path(path).read_bytes(), before, 'a refused archive is never made room in')
        os.chmod(path, 0o600)
        newer = os.path.join(os.path.realpath(self.temp.name), 'full-newer')
        os.mkdir(newer, 0o700)
        shutil.copyfile(path, os.path.join(newer, 'deck-log.sqlite3'))
        os.chmod(os.path.join(newer, 'deck-log.sqlite3'), 0o600)
        database = sqlite3.connect(os.path.join(newer, 'deck-log.sqlite3'))
        database.execute("UPDATE settings SET value=? WHERE key='schema_version'", (str(d.SCHEMA_VERSION + 1),))
        database.commit()
        database.close()
        untouched = pathlib.Path(newer, 'deck-log.sqlite3').read_bytes()
        refused = d.DeckLog(newer, clock=lambda: self.now, limits=self.SMALL)
        self.assertEqual(refused.reason, 'archive_from_newer_motet')
        refused.close()
        self.assertEqual(pathlib.Path(newer, 'deck-log.sqlite3').read_bytes(), untouched)
        opened = d.DeckLog(root, clock=lambda: self.now, limits=self.SMALL)
        try:
            self.assertTrue(opened.available, opened.reason)
            self.assertEqual(opened.reason, '')
            self.assertTrue(any(c['reason'] == d.ROOM_GAP for c in opened.status()['coverage']))
        finally:
            opened.close()

    def test_a_full_disk_never_drops_history_near_the_limit(self):
        root = os.path.join(os.path.realpath(self.temp.name), 'full-disk')
        archive = d.DeckLog(root, clock=lambda: self.now, limits=self.SMALL)
        try:
            epoch = archive.configure(enabled=True)['capture_epoch']
            archive.activate(epoch)
            for n in range(200):
                self.now += 60
                record = self.record(key=archive.opaque_identity('record', n))
                self.assertEqual(archive.offer_record(record, [self.prose('diskword%03d ' % n + 'filler ' * 100)], capture_epoch=epoch)['status'], 'queued')
                self.assertTrue(archive.flush(timeout=30), (archive.reason, archive.last_error))
                with archive.lock:
                    used, maximum = archive._pages()
                if used > maximum * (1 - d.ROOM_MARGIN):
                    break
            self.assertGreater(used, maximum * (1 - d.ROOM_MARGIN), 'the archive is nearly full')
            self.assertFalse(any(c['reason'] == d.ROOM_GAP for c in archive.status()['coverage']))
            before = archive.db.execute('SELECT COUNT(*) FROM source_records').fetchone()[0]
            full = sqlite3.OperationalError('database or disk is full')
            with patch.object(d.shutil, 'disk_usage', return_value=types.SimpleNamespace(total=1, used=1, free=0)), \
                    patch.object(archive, '_save', side_effect=full), \
                    patch.object(archive, '_make_room', wraps=archive._make_room) as room:
                self.assertEqual(archive.offer_record(self.record(key=archive.opaque_identity('record', 'last')), [self.prose('not saved')], capture_epoch=epoch)['status'], 'queued')
                self.assertFalse(archive.flush(timeout=30))
            room.assert_not_called()    # the disk reports no free space: nothing is dropped, however full the archive is
            self.assertEqual(archive.reason, 'storage_full_or_unavailable')
            self.assertEqual(archive.db.execute('SELECT COUNT(*) FROM source_records').fetchone()[0], before)
            self.assertFalse(any(c['reason'] == d.ROOM_GAP for c in archive.status()['coverage']))
        finally:
            archive.close()

    def low_disk(self, limit):
        """A disk reporting half an archive's limit free: less than the reserve room-making needs."""
        return patch.object(d.shutil, 'disk_usage', return_value=types.SimpleNamespace(total=limit, used=limit, free=limit // 2))

    def test_a_low_disk_at_the_event_limit_drops_nothing_and_stops(self):
        self.store.limits['events'] = 10
        for n in range(10):
            self.now += 60
            self.offer(candidates=[self.prose('lowdiskword%02d' % n)])
        before = {r[0] for r in self.store.db.execute('SELECT key FROM source_records')}
        with self.low_disk(self.store.limits['bytes']), patch.object(self.store, '_expire', wraps=self.store._expire) as expiry:
            self.assertEqual(self.store.offer_record(self.record(), [self.prose('not saved')], capture_epoch=self.epoch)['status'], 'queued')
            self.assertFalse(self.store.flush(timeout=30))
            expiry.assert_not_called()
        self.assertEqual({r[0] for r in self.store.db.execute('SELECT key FROM source_records')}, before)
        status = self.store.status()
        self.assertEqual(status['reason'], 'storage_full_or_unavailable')
        self.assertFalse(status['recording'])
        self.assertFalse(any(c['reason'] == d.ROOM_GAP for c in status['coverage']))
        self.assertEqual(self.store.last_error, 'StorageReserveShort in room: too little free disk to make room')

    def test_a_low_disk_at_startup_leaves_a_full_archive_closed_and_unupgraded(self):
        old = released_0_1_0()
        root = os.path.join(os.path.realpath(self.temp.name), 'low-disk-start')
        path = os.path.join(root, 'deck-log.sqlite3')
        store = old.DeckLog(root, clock=lambda: self.now, limits=self.SMALL)
        epoch = store.configure(enabled=True)['capture_epoch']
        store.activate(epoch)
        kept = self.fill_and_close(store, epoch, label='lowstart', start=self.now - 86400, count=400)
        self.pad_until_full(path)
        before = pathlib.Path(path).read_bytes()
        with self.low_disk(self.SMALL['bytes']), patch.object(d.DeckLog, '_expire', autospec=True) as expiry:
            waiting = d.DeckLog(root, clock=lambda: self.now, limits=self.SMALL)
            try:
                self.assertFalse(waiting.available)
                self.assertEqual(waiting.reason, 'storage_full_or_unavailable')
                expiry.assert_not_called()
            finally:
                waiting.close()
        self.assertEqual(pathlib.Path(path).read_bytes(), before, 'nothing dropped, and the upgrade waits')
        self.assertEqual(self.stored_version(path), 4)
        opened = d.DeckLog(root, clock=lambda: self.now, limits=self.SMALL)     # the disk has room again
        try:
            self.assertTrue(opened.available, opened.reason)
            self.assertEqual(self.stored_version(path), d.SCHEMA_VERSION)
            self.assertIn(kept[-1]['key'], {r[0] for r in opened.db.execute('SELECT key FROM source_records')})
        finally:
            opened.close()

    def test_a_full_disk_never_drops_history(self):
        self.offer(candidates=[self.prose('kept on a full disk')])
        full = sqlite3.OperationalError('database or disk is full')
        with patch.object(d.shutil, 'disk_usage', return_value=types.SimpleNamespace(total=1, used=1, free=0)), \
                patch.object(self.store, '_save', side_effect=full), \
                patch.object(self.store, '_make_room', wraps=self.store._make_room) as room:
            self.assertEqual(self.store.offer_record(self.record(), [self.prose('not saved')], capture_epoch=self.epoch)['status'], 'queued')
            self.assertFalse(self.store.flush(timeout=30))
        room.assert_not_called()    # an archive far below its limit on a full disk is not a full archive
        self.assertEqual(self.store.reason, 'storage_full_or_unavailable')
        self.assertEqual([e['text'] for e in self.store.search()['events']], ['kept on a full disk'])
        self.assertFalse(any(c['reason'] == d.ROOM_GAP for c in self.store.status()['coverage']))

    def test_busy_database_stops_capture_without_affecting_caller(self):
        other = sqlite3.connect(self.store.path)
        other.execute('BEGIN IMMEDIATE')
        try:
            started = time.monotonic()
            self.assertEqual(self.store.offer_record(self.record(), [self.prose()], capture_epoch=self.epoch)['status'], 'queued')
            self.assertLess(time.monotonic() - started, 0.1)
            self.store.flush(timeout=30)
            self.assertFalse(self.store.status()['recording'])
        finally:
            other.rollback()
            other.close()


class MutationTests(unittest.TestCase):
    def test_critical_guards_are_exercised(self):
        import types
        source = pathlib.Path(d.__file__).read_text(encoding='utf-8')
        cases = [
            ('local preview capability', "clean = LOCAL_CAPABILITY.sub('[local link omitted]', value)", 'clean = value', 'test_preview_capabilities_do_not_survive_prose_metadata_or_fts'),
            ('record receipt', 'if cursor.rowcount == 0:', 'if False:', 'test_f1_whole_record_dedupe_and_empty_receipt'),
            ('capture generation', 'if epoch != self.epoch or not self.active:', 'if not self.active:', 'test_inflight_stale_generation_cannot_cross_control_barrier'),
            ('erased record ledger', "if self.db.execute('SELECT 1 FROM erased_records WHERE key=?', (record['key'],)).fetchone():", 'if False:', 'test_delete_barrier_scope_fts_cleanup_and_no_resurrection'),
            ('future-clock age', "age = min(record['source_ts'], observed)", "age = record['source_ts']", 'test_retention_source_age_future_clock_cannot_extend'),
            ('certainty preservation', "int(redacted), c.get('certainty', 'recorded')", "int(redacted), 'recorded'", 'test_certainty_persists_independently_of_outcome'),
            ('schema version bump', 'SCHEMA_VERSION = 5', 'SCHEMA_VERSION = 4', 'test_released_0_1_0_archive_upgrades_and_0_1_0_then_refuses_it_untouched'),
            ('relabel unreleased layout', 'SCHEMA_VERSION = 5', 'SCHEMA_VERSION = 4', 'test_unreleased_22_column_schema_4_archive_is_relabelled_so_0_1_0_stops_cleanly'),
            ('label before the column', "self._save_setting('schema_version', SCHEMA_VERSION)\n            self.db.commit()", 'pass', 'test_upgrade_stopped_after_the_column_is_added_still_shuts_out_0_1_0'),
            ('newer version gate', "        self._stored_version()\n        self.db.execute('PRAGMA journal_mode=DELETE')", "        self.db.execute('PRAGMA journal_mode=DELETE')", 'test_the_schema_check_still_refuses_when_the_probe_cannot_read'),
            ('newer version reason', "    reason = 'archive_from_newer_motet'", "    reason = 'private_storage_unavailable'", 'test_newer_archive_is_refused_before_anything_is_written'),
            ('only archive refusals name a reason', "(error.reason if isinstance(error, (UnsupportedArchiveVersion, ArchiveRecoveryPending))\n                           else 'private_storage_unavailable')", "(getattr(error, 'reason', None) or 'private_storage_unavailable')", 'test_a_private_storage_refusal_keeps_the_general_reason'),
            ('swap check after the writable open', "        self._verify()      # the file opened for writing is still the one checked and probed\n", "", 'test_a_file_swapped_in_after_the_probe_is_refused'),
            ('room before the upgrade', "        self._room_before_upgrade()\n        self.db.executescript", "        self.db.executescript", 'test_a_full_archive_from_0_1_0_makes_room_then_upgrades_and_records'),
            ('room while recording', "        self._make_room(len(rows), 1)\n", "", 'test_room_is_made_from_the_oldest_end_with_a_gap'),
            ('room at the size limit', "            if not self._archive_full(error):\n                raise\n        # At a limit.", "            raise\n        # At a limit.", 'test_a_running_writer_at_the_size_limit_keeps_recording'),
            ('markers the floor does not cover', "        if floor is not None:\n            db.execute('INSERT INTO room_uncovered", "        if False:\n            db.execute('INSERT INTO room_uncovered", 'test_erased_records_stay_erased_when_room_is_made'),
            ('a full disk is not a full archive', "        try:\n            if shutil.disk_usage(self.root).free < size * DISK_RESERVE_FACTOR:", "        try:\n            return True\n            if shutil.disk_usage(self.root).free < size * DISK_RESERVE_FACTOR:", 'test_a_full_disk_never_drops_history'),
            ('a full disk beats a nearly full archive', "            if shutil.disk_usage(self.root).free < size * DISK_RESERVE_FACTOR:\n                return False", "            if shutil.disk_usage(self.root).free < size * DISK_RESERVE_FACTOR:\n                return None", 'test_a_full_disk_never_drops_history_near_the_limit'),
            ('one disk check before any room is made', "        if self._disk_reserve(self.limits['bytes']) is False:\n            raise StorageReserveShort('too little free disk to make room')\n", "", 'test_a_low_disk_at_the_event_limit_drops_nothing_and_stops'),
            ('a low disk at startup waits', "        if self._disk_reserve(self.limits['bytes']) is False:\n            raise StorageReserveShort('too little free disk to make room')\n", "", 'test_a_low_disk_at_startup_leaves_a_full_archive_closed_and_unupgraded'),
            ('exactly the batch among equal ages', "'(age_ts<? OR (age_ts=? AND key<=?))', (age, age, key), floor, ROOM_GAP", "'age_ts<=?', (age,), floor, ROOM_GAP", 'test_room_among_equal_ages_drops_only_the_batch'),
        ]
        if os.name != 'nt':     # the sidecar fixtures are POSIX-only; without the probe, closing deletes the sidecars
            cases.append(('read-only probe', "        self._probe_version()\n", "", 'test_newer_wal_archive_with_its_sidecars_is_refused_untouched'))
            cases.append(('torn probe read falls through', "        except (sqlite3.Error, ValueError, TypeError):\n            pass", "        except sqlite3.Error:\n            pass", 'test_a_torn_version_seen_by_the_probe_is_left_to_recovery'))
            cases.append(('waiting -wal refusal', "        if waiting:\n", "        if False:\n", 'test_changes_waiting_in_a_wal_file_are_left_untouched'))
        original = globals()['d']
        try:
            for label, before, after, method in cases:
                self.assertIn(before, source, label)
                module = types.ModuleType('deck_log_mutant')
                exec(compile(source.replace(before, after, 1), '<isolated deck-log mutant>', 'exec'), module.__dict__)
                globals()['d'] = module
                result = unittest.TestResult()
                DeckTests(method).run(result)
                self.assertTrue(result.failures or result.errors, label + ' mutation must be detected')
        finally:
            globals()['d'] = original


if __name__ == '__main__':
    unittest.main()
