#!/usr/bin/env python3
"""Fictional Antigravity metadata and directory pins; no provider programs."""
from contextlib import closing
from datetime import datetime, timezone
import json
import os
from pathlib import Path
import sqlite3
import sys
import tempfile
import unittest
import uuid

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'src'))
import antigravity
import chat_directory as directory


class AntigravityDirectoryTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.home = Path(os.path.realpath(self.temp.name))
        self.project = self.home / 'fictional-project'
        self.project.mkdir()
        self.native_id = str(uuid.uuid4())
        self.modified = '2026-12-09 19:03:19.369739+00:00'
        self.path = self.chat()
        self.live = {'__antigravity_transport__': {'capability': 'reachable'}}
        self.directory = directory.ChatDirectory(self.home / '.codex', self.home / '.claude' / 'projects',
            antigravity_home=self.home, live_snapshot=lambda: self.live,
            policy={'providers': ['antigravity'], 'history_days': 'all'})

    def chat(self, root_name='antigravity', ident=None):
        ident = ident or self.native_id
        root = self.home / '.gemini' / root_name
        path = root / 'brain' / ident / Path(*antigravity.TRANSCRIPT)
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(dict(step_index=0, source='USER_EXPLICIT', type='USER_INPUT',
            created_at='2026-12-09T19:03:18Z', content='Inspect the fictional parser.')) + '\n', encoding='utf-8')
        with closing(sqlite3.connect(root / 'conversation_summaries.db')) as db, db:
            db.execute('''CREATE TABLE IF NOT EXISTS conversation_summaries (
                conversation_id TEXT PRIMARY KEY, title TEXT, workspace_uris TEXT, status TEXT,
                agent_name TEXT, parent_conversation_id TEXT, not_fully_idle INTEGER,
                project_id TEXT, nesting_depth INTEGER, last_modified_time TEXT)''')
            db.execute('INSERT INTO conversation_summaries VALUES (?,?,?,?,?,?,?,?,?,?)',
                (ident, 'Orbit', json.dumps([self.project.as_uri()]), 'CASCADE_RUN_STATUS_IDLE',
                 '', '', 0, 'outside-of-project', 0, self.modified))
        return path

    def change(self, column, value, root_name='antigravity'):
        allowed = {'title', 'workspace_uris', 'status', 'agent_name', 'parent_conversation_id',
                   'not_fully_idle', 'project_id', 'nesting_depth', 'last_modified_time'}
        self.assertIn(column, allowed)
        with closing(sqlite3.connect(self.home / '.gemini' / root_name / 'conversation_summaries.db')) as db, db:
            db.execute('UPDATE conversation_summaries SET ' + column + '=? WHERE conversation_id=?',
                       (value, self.native_id))

    def entries(self):
        for _ in range(30):
            status = self.directory.refresh(force=True)
            if status['complete']:
                break
        self.assertTrue(status['complete'], status)
        return self.directory.list_agents(provider='antigravity')['agents']

    def target(self):
        [entry] = self.entries()
        return self.directory.resolve(entry['agent_id'], entry['identity_revision'])

    def test_native_metadata_and_directory_support_the_third_provider(self):
        meta = antigravity.messaging_metadata(self.path, self.home)
        self.assertEqual(meta['reason'], '')
        self.assertEqual(meta['native_id'], self.native_id)
        self.assertEqual(meta['project'], str(self.project))
        self.assertIs(meta['idle'], True)
        self.assertEqual(meta['last_modified'], datetime.fromisoformat(self.modified).timestamp())
        self.assertEqual((meta['device'], meta['inode']), (self.path.stat().st_dev, self.path.stat().st_ino))
        target = self.target()
        self.assertEqual((target['provider'], target['agent_id']), ('antigravity', 'a:' + self.native_id))
        self.assertEqual(target['supported_transport'], 'antigravity_messages')
        self.assertEqual(target['identity']['project_id'], 'outside-of-project')
        [public] = self.entries()
        self.assertNotIn('identity', public)
        self.assertNotIn(str(self.path), json.dumps(public))
        self.assertEqual(directory.validate_policy({'providers': ['codex', 'claude', 'antigravity']})['providers'],
                         ['codex', 'claude', 'antigravity'])

    def test_renaming_keeps_the_pin_but_native_project_or_workspace_changes_do_not(self):
        target = self.target()
        self.change('title', 'Brook')
        renamed = self.directory.resolve(target['agent_id'], target['identity_revision'])
        self.assertEqual(renamed['name'], 'Brook')
        self.assertEqual(renamed['identity_revision'], target['identity_revision'])
        for column, value in (('project_id', str(uuid.uuid4())),
                ('workspace_uris', json.dumps([(self.home / 'different-project').as_uri()]))):
            with self.subTest(column=column):
                self.change(column, value)
                with self.assertRaises(directory.DirectoryError):
                    self.directory.resolve(target['agent_id'], target['identity_revision'])
                self.change(column, 'outside-of-project' if column == 'project_id' else json.dumps([self.project.as_uri()]))

    def test_parent_nested_worker_or_ambiguous_workspace_are_unavailable_and_cannot_resolve(self):
        for column, value, original, reason in (
                ('parent_conversation_id', str(uuid.uuid4()), '', 'parent'),
                ('nesting_depth', 1, 0, 'nested'),
                ('agent_name', 'Fictional worker', '', 'workers'),
                ('workspace_uris', json.dumps([self.project.as_uri(), self.home.as_uri()]),
                 json.dumps([self.project.as_uri()]), 'workspace')):
            with self.subTest(column=column):
                self.change(column, value)
                [entry] = self.entries()
                self.assertEqual(entry['capability'], 'unavailable')
                self.assertIn(reason, entry['reason'])
                with self.assertRaises(directory.DirectoryError):
                    self.directory.resolve(entry['agent_id'], entry['identity_revision'], require_reachable=False)
                self.change(column, original)

    def test_a_duplicate_added_after_selection_refuses_the_existing_pin(self):
        target = self.target()
        self.chat('antigravity-cli')
        with self.assertRaises(directory.DirectoryError) as refusal:
            self.directory.resolve(target['agent_id'], target['identity_revision'])
        self.assertIn('Multiple local', str(refusal.exception))
        [entry] = self.entries()
        self.assertEqual(entry['capability'], 'unavailable')
        self.assertIn('Multiple local', entry['reason'])

    def test_cli_and_ide_chats_are_listed_but_never_deliverable(self):
        for root in ('antigravity-cli', 'antigravity-ide'):
            with self.subTest(root=root):
                self.chat(root, str(uuid.uuid4()))
        entries = self.entries()
        self.assertEqual(len(entries), 3)
        excluded = [entry for entry in entries if entry['native_id'] != self.native_id]
        self.assertEqual(len(excluded), 2)
        for entry in excluded:
            self.assertEqual(entry['capability'], 'unavailable')
            self.assertIn('desktop', entry['reason'])
            with self.assertRaises(directory.DirectoryError):
                self.directory.resolve(entry['agent_id'], entry['identity_revision'], require_reachable=False)

    def test_replaced_native_file_or_missing_database_never_reuses_a_pin(self):
        target = self.target()
        old = self.path.with_name('old.jsonl')
        self.path.rename(old)
        self.path.write_bytes(old.read_bytes())
        with self.assertRaises(directory.DirectoryError):
            self.directory.resolve(target['agent_id'], target['identity_revision'])
        self.path.unlink(); old.rename(self.path)
        database = self.home / '.gemini' / 'antigravity' / 'conversation_summaries.db'
        database.unlink()
        with self.assertRaises(directory.DirectoryError):
            self.directory.resolve(target['agent_id'], target['identity_revision'])
        [entry] = self.entries()
        self.assertEqual(entry['capability'], 'unavailable')
        self.assertIn('metadata is unavailable', entry['reason'])

    def test_helper_readiness_and_native_activity_are_separate(self):
        target = self.target()
        self.live.clear()
        [entry] = self.entries()
        self.assertEqual(entry['reason'], 'Messaging is off in Antigravity')
        with self.assertRaises(directory.DirectoryError):
            self.directory.resolve(target['agent_id'], target['identity_revision'])
        self.assertEqual(self.directory.resolve(target['agent_id'], target['identity_revision'], False)['capability'], 'unavailable')
        self.change('status', 'CASCADE_RUN_STATUS_RUNNING'); self.change('not_fully_idle', 1)
        meta = antigravity.messaging_metadata(self.path, self.home)
        self.assertIs(meta['idle'], False)
        self.assertEqual(meta['reason'], '')
        self.change('last_modified_time', 'invalid')
        self.assertIn('activity metadata', antigravity.messaging_metadata(self.path, self.home)['reason'])

    def test_existing_metadata_api_is_unchanged_and_no_home_is_guessed(self):
        metadata = antigravity.metadata(self.path, self.home)
        metadata['cwd'] = os.path.normcase(os.path.normpath(metadata['cwd']))
        self.assertEqual(metadata,
                         dict(name='Orbit', cwd=os.path.normcase(os.path.normpath(str(self.project))), idle=True))
        other = directory.ChatDirectory(self.home / '.codex', self.home / '.claude' / 'projects',
            policy={'providers': ['antigravity'], 'history_days': 'all'})
        self.assertEqual(list(other._paths()), [])


if __name__ == '__main__':
    unittest.main()
