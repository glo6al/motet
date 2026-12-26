"""Pinned proof-window readiness uses only disposable native Codex records."""
from contextlib import closing
import json
import os
from pathlib import Path
import sqlite3
import tempfile
import time
from types import SimpleNamespace
import unittest
import uuid

from duplum import alone, peer_bridge, private_storage
from duplum.chat_directory import DirectoryError
from duplum.codex_readiness import PinnedDirectory, WORKER_STOPPED


class ReadinessTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name).resolve()
        self.project = self.root / 'fictional-project'
        self.project.mkdir()
        self.native = self.root / 'native'
        self.sessions = self.native / 'sessions'
        self.claude = self.root / 'other-provider'
        for folder in (self.native, self.sessions, self.claude):
            private_storage.make_private_folder(str(folder))
        self.now = time.time()
        self.pinned = str(uuid.uuid4())
        self.other = str(uuid.uuid4())
        self.titles = {}
        self.failed = False
        self.codex = SimpleNamespace(available=True, app_running=lambda: True)
        self.write_chat(self.pinned, 'Atlas')

    def private_bytes(self, path, data):
        fd = private_storage.open_private_rw(str(path), True)
        try:
            os.ftruncate(fd, 0)
            os.write(fd, data)
        finally:
            os.close(fd)

    def write_chat(self, ident, title, *, age=0, project=None, source='vscode', **metadata):
        path = self.sessions / ('rollout-' + ident + '.jsonl')
        payload = dict(id=ident, cwd=str(project or self.project), source=source,
                       originator='Codex Desktop', **metadata)
        self.private_bytes(path, (json.dumps(dict(type='session_meta', payload=payload)) + '\n').encode('utf-8'))
        os.utime(path, (self.now - age, self.now - age))
        self.titles[ident] = title
        self.private_bytes(self.native / 'session_index.jsonl', ''.join(
            json.dumps(dict(id=key, thread_name=value)) + '\n' for key, value in self.titles.items()).encode('utf-8'))
        return path

    def directory(self, **kwargs):
        return PinnedDirectory(str(self.native), str(self.claude), chat='x:' + self.pinned,
                               project=str(self.project), codex=self.codex,
                               worker_failed=lambda: self.failed, now=lambda: self.now,
                               cache_seconds=0, max_scan_seconds=1, **kwargs)

    def complete(self, directory):
        for _ in range(100):
            directory.refresh(force=True)
            if directory.status()['complete']:
                return
        self.fail('The fictional native directory did not complete: ' + repr(directory.status()))

    def entries(self, directory):
        result = directory.list_agents(provider='codex')
        self.assertIsNone(result['next_cursor'])
        return {entry['agent_id']: entry for entry in result['agents']}

    def assert_unavailable(self, directory, ident, revision):
        with self.assertRaises(DirectoryError):
            directory.resolve('x:' + ident, revision)
        try:
            relaxed = directory.resolve('x:' + ident, revision, require_reachable=False)
        except DirectoryError:
            return
        self.assertEqual(relaxed['capability'], 'unavailable')
        self.assertFalse(relaxed.get('outside_room'))

    def test_exact_pin_only_is_reachable_even_with_another_fresh_chat(self):
        self.write_chat(self.other, 'Brook')
        directory = self.directory()
        self.complete(directory)
        entries = self.entries(directory)
        self.assertEqual(set(entries), {'x:' + self.pinned, 'x:' + self.other})
        self.assertEqual(entries['x:' + self.pinned]['capability'], 'reachable')
        self.assertEqual(entries['x:' + self.other]['capability'], 'unavailable')
        selected = directory.resolve('x:' + self.pinned, entries['x:' + self.pinned]['identity_revision'])
        self.assertEqual(selected['native_id'], self.pinned)
        self.assertEqual(selected['project'], str(self.project))
        self.assert_unavailable(directory, self.other, entries['x:' + self.other]['identity_revision'])
        with self.assertRaises(DirectoryError):
            directory.resolve('x:' + self.other, entries['x:' + self.other]['identity_revision'], require_reachable=False)
        self.assertFalse(any(entry.get('outside_room') for entry in directory.live_snapshot().values()))

    def test_stale_pin_does_not_retarget_to_the_only_fresh_chat(self):
        self.write_chat(self.pinned, 'Atlas', age=7201)
        self.write_chat(self.other, 'Brook')
        directory = self.directory()
        self.complete(directory)
        entries = self.entries(directory)
        self.assertEqual({entry['capability'] for entry in entries.values()}, {'unavailable'})
        self.assert_unavailable(directory, self.pinned, entries['x:' + self.pinned]['identity_revision'])
        self.assert_unavailable(directory, self.other, entries['x:' + self.other]['identity_revision'])
        self.assertFalse(any(entry.get('outside_room') for entry in directory.live_snapshot().values()))

    def test_probe_desktop_and_worker_facts_each_close_the_gate(self):
        for fact in ('probe', 'desktop', 'worker'):
            with self.subTest(fact=fact):
                self.codex.available = fact != 'probe'
                self.codex.app_running = lambda: fact != 'desktop'
                self.failed = fact == 'worker'
                directory = self.directory()
                self.complete(directory)
                entry = self.entries(directory)['x:' + self.pinned]
                self.assertEqual(entry['capability'], 'unavailable')
                self.assert_unavailable(directory, self.pinned, entry['identity_revision'])
                self.assertFalse(any(item.get('outside_room') for item in directory.live_snapshot().values()))

    def test_pin_project_must_be_the_exact_canonical_project_not_a_child(self):
        nested = self.project / 'nested'
        nested.mkdir()
        self.write_chat(self.pinned, 'Atlas', project=nested)
        directory = self.directory()
        self.complete(directory)
        entry = self.entries(directory)['x:' + self.pinned]
        self.assertEqual(entry['capability'], 'unavailable')
        self.assert_unavailable(directory, self.pinned, entry['identity_revision'])
        with self.assertRaises(DirectoryError):
            directory.resolve('x:' + self.pinned, entry['identity_revision'], require_reachable=False)

    def test_noncanonical_pin_project_and_wrong_provider_pin_are_refused(self):
        for project, chat in ((str(self.project / '..' / self.project.name), 'x:' + self.pinned),
                              (str(self.project), 'c:' + self.pinned)):
            with self.subTest(project=project, chat=chat):
                with self.assertRaises(ValueError):
                    PinnedDirectory(str(self.native), str(self.claude), chat=chat,
                                    project=project, codex=self.codex, worker_failed=lambda: False)

    def test_worker_failure_callback_must_be_supplied(self):
        with self.assertRaises(TypeError):
            PinnedDirectory(str(self.native), str(self.claude), chat='x:' + self.pinned,
                            project=str(self.project), codex=self.codex)

    def test_worker_failure_has_its_own_readiness_reason(self):
        directory = self.directory()
        self.complete(directory)
        self.failed = True
        self.assertEqual(self.entries(directory)['x:' + self.pinned]['reason'], WORKER_STOPPED)

    def test_incomplete_discovery_never_exposes_a_reachable_pin(self):
        directory = self.directory(max_bytes=1)
        result = directory.list_agents(provider='codex')
        self.assertFalse(result['directory']['complete'])
        self.assertFalse(any(entry['capability'] == 'reachable' for entry in result['agents']))
        self.assertFalse(any(entry['capability'] == 'reachable' for entry in directory.live_snapshot().values()))
        with self.assertRaises(DirectoryError):
            directory.resolve('x:' + self.pinned, '0' * 64)

    def test_incomplete_title_index_downgrades_an_already_published_pin(self):
        directory = self.directory()
        self.complete(directory)
        revision = self.entries(directory)['x:' + self.pinned]['identity_revision']
        with open(self.native / 'session_index.jsonl', 'ab') as output:
            output.write(b'{')
        result = directory.list_agents(provider='codex')
        self.assertFalse(result['directory']['complete'])
        self.assertFalse(any(entry['capability'] == 'reachable' for entry in result['agents']))
        self.assertFalse(any(entry['capability'] == 'reachable' for entry in directory.live_snapshot().values()))
        self.assert_unavailable(directory, self.pinned, revision)

    def test_complete_native_index_keeps_the_exact_rollout_and_project_pin(self):
        path = self.sessions / ('rollout-' + self.pinned + '.jsonl')
        index = self.native / 'state_5.sqlite'
        self.private_bytes(index, b'')
        with closing(sqlite3.connect(str(index))) as db:
            db.execute('CREATE TABLE threads (id TEXT, rollout_path TEXT, cwd TEXT, archived INTEGER, source TEXT)')
            db.execute('INSERT INTO threads VALUES (?,?,?,?,?)',
                       (self.pinned, str(path), str(self.project), 0, 'vscode'))
            db.commit()
        directory = self.directory()
        self.complete(directory)
        entry = self.entries(directory)['x:' + self.pinned]
        self.assertEqual(entry['capability'], 'reachable')
        self.assertEqual(directory.resolve(entry['agent_id'], entry['identity_revision'])['identity']['path'], str(path))
        with closing(sqlite3.connect(str(index))) as db:
            db.execute('UPDATE threads SET cwd=?', (str(self.project.parent),))
            db.commit()
        self.assert_unavailable(directory, self.pinned, entry['identity_revision'])

    def test_subagent_rollouts_are_never_listed(self):
        for source, metadata in (({'subagent': 'review'}, {}), ('subagent', {}),
                                 ('vscode', {'parent_thread_id': self.pinned})):
            with self.subTest(source=source, metadata=metadata):
                self.write_chat(self.other, 'Brook', source=source, **metadata)
                directory = self.directory()
                self.complete(directory)
                entries = self.entries(directory)
                self.assertEqual(set(entries), {'x:' + self.pinned})

    def service(self):
        state = self.root / ('state-' + str(uuid.uuid4()))
        alone.initialize(str(state))
        store = alone.AloneStore(str(state), str(self.sessions))
        self.addCleanup(store.close)
        store.codex.available = True
        store.codex.app_running = lambda: True
        self.codex = store.codex
        directory = self.directory()
        store.shared.directory = directory
        self.complete(directory)
        credential = peer_bridge.initialize_service(store.db, dict(providers=['codex'], history_days='all',
                                                                   project_allow=[str(self.project)]))
        return store, directory, dict(id=credential['credential_id'], secret=credential['secret'])

    def test_real_shared_admission_refuses_an_unpinned_chat_without_a_row(self):
        self.write_chat(self.other, 'Brook')
        store, directory, credential = self.service()
        entry = self.entries(directory)['x:' + self.other]
        with self.assertRaises(peer_bridge.PeerError):
            store.shared.send(credential, entry['agent_id'], entry['identity_revision'],
                              'Fictional question.', str(uuid.uuid4()))
        self.assertEqual(store.db.execute('SELECT COUNT(*) FROM requests').fetchone()[0], 0)
        self.assertEqual(store.db.execute('SELECT COUNT(*) FROM shared_bridge_requests').fetchone()[0], 0)

    def test_real_shared_worker_rechecks_the_pin_before_any_launch_marker(self):
        for failure in ('stale', 'desktop', 'probe', 'worker'):
            with self.subTest(failure=failure):
                store, directory, credential = self.service()
                entry = self.entries(directory)['x:' + self.pinned]
                store.shared.send(credential, entry['agent_id'], entry['identity_revision'],
                                  'Fictional question.', str(uuid.uuid4()))
                row = store._rows()[0]
                if failure == 'stale':
                    self.now += 7201
                elif failure == 'desktop':
                    store.codex.app_running = lambda: False
                elif failure == 'probe':
                    store.codex.available = False
                else:
                    self.failed = True
                with self.assertRaises(peer_bridge.PeerError):
                    store.shared.authorize(row)
                self.assertFalse(store._rows()[0]['launched'])
                self.assertIsNone(store.db.execute('SELECT launched FROM shared_bridge_requests').fetchone()[0])
                self.now = time.time()
                self.failed = False
                os.utime(self.sessions / ('rollout-' + self.pinned + '.jsonl'), (self.now, self.now))

    def test_real_shared_authorization_accepts_the_unchanged_exact_pin(self):
        store, directory, credential = self.service()
        entry = self.entries(directory)['x:' + self.pinned]
        store.shared.send(credential, entry['agent_id'], entry['identity_revision'],
                          'Fictional question.', str(uuid.uuid4()))
        row = store._rows()[0]
        self.assertEqual(row['agent'], 'x:' + self.pinned)
        self.assertEqual(row['target_project'], str(self.project))
        self.assertTrue(store.shared.authorize(row))
        self.assertTrue(store._rows()[0]['launched'])
        self.assertIsNotNone(store.db.execute('SELECT launched FROM shared_bridge_requests').fetchone()[0])


if __name__ == '__main__':
    unittest.main()
