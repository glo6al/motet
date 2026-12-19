#!/usr/bin/env python3
"""A continued Claude chat is one chat. Fictional transcripts only."""
import copy
import hashlib
import json
import os
from pathlib import Path
import sys
import tempfile
import threading
import time
import unittest
import uuid
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'src'))
import chat_directory
import continued_chats as cc
import server
from officer_messaging import MessagingError, MessagingStore

OLD = '11111111-aaaa-4aaa-8aaa-111111111111'
NEW = '22222222-bbbb-4bbb-8bbb-222222222222'
NEWER = '33333333-cccc-4ccc-8ccc-333333333333'
OTHER = '44444444-dddd-4ddd-8ddd-444444444444'


# Keep the original test entry point while the pure cases live with Duplum.
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'duplum' / 'tests'))
from test_duplum_continued_heads import (line, state_records, boundary, summary, attachment, continuation, ordinary, opener, descriptor_stamp, HeadTests)

class DirectoryTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        root = os.path.realpath(temp.name)
        self.claude = os.path.join(root, 'claude')
        self.folder = os.path.join(self.claude, 'project-key')
        os.makedirs(self.folder)
        self.codex = os.path.join(root, 'codex')
        os.makedirs(os.path.join(self.codex, 'sessions'))
        self.project = os.path.join(root, 'project')
        os.mkdir(self.project)

    def write(self, ident, records, mode='wb'):
        path = os.path.join(self.folder, ident + '.jsonl')
        with open(path, mode) as f:
            for record in records:
                f.write(record if isinstance(record, bytes) else line(record))
        return path

    def chat(self, ident, records):
        for record in records:
            if record.get('cwd') == '/fictional/project':
                record['cwd'] = self.project
        return self.write(ident, records)

    def directory(self):
        d = chat_directory.ChatDirectory(self.codex, self.claude, policy={'history_days': 'all'},
                                         codex_sessions=os.path.join(self.codex, 'sessions'))
        for _ in range(50):
            if d.refresh(force=True)['complete']:
                break
        return d

    def listed(self, d):
        d.refresh(force=True)
        return sorted(row['agent_id'] for row in d.list_agents()['agents'])

    def test_the_directory_lists_one_chat_and_refuses_the_earlier_transcript(self):
        self.chat(OLD, ordinary(OLD))
        self.chat(NEW, continuation(NEW, self.folder, OLD))
        d = self.directory()
        self.assertEqual(self.listed(d), ['c:' + NEW])
        self.assertEqual(d.continued('c:' + OLD), 'c:' + NEW)
        self.assertEqual(d.continuations_published(), {'c:' + OLD: 'c:' + NEW})
        with self.assertRaises(chat_directory.DirectoryError) as caught:
            d.resolve('c:' + OLD, 'f' * 64)
        self.assertEqual(str(caught.exception.args[-1] if caught.exception.args else caught.exception), cc.CONTINUED)

    def test_nothing_is_hidden_until_the_successor_has_its_title(self):
        self.chat(OLD, ordinary(OLD))
        records = continuation(NEW, self.folder, OLD)
        records = [r for r in records if r['type'] not in ('custom-title', 'agent-name')]
        self.chat(NEW, records)
        d = self.directory()
        self.assertEqual(self.listed(d), ['c:' + OLD], 'the untitled successor is not a chat yet; the old one stays')
        self.assertEqual(d.continuations_published(), {})
        self.write(NEW, [{'type': 'custom-title', 'customTitle': 'Fennel', 'sessionId': NEW}], mode='ab')
        self.assertEqual(self.listed(d), ['c:' + NEW])

    def test_a_restored_predecessor_is_recognised_without_the_successor_changing(self):
        self.chat(NEW, continuation(NEW, self.folder, OLD))
        d = self.directory()
        self.assertEqual(self.listed(d), ['c:' + NEW])
        self.assertEqual(d.continuations_published(), {})
        self.chat(OLD, ordinary(OLD))
        for _ in range(5):
            d.refresh(force=True)
        self.assertEqual(self.listed(d), ['c:' + NEW])
        self.assertEqual(d.continuations_published(), {'c:' + OLD: 'c:' + NEW})

    def test_metadata_prefix_does_not_hide_new_successor_from_pinned_gate(self):
        self.chat(OLD, ordinary(OLD))
        examples = [attachment(NEW),
                    {'type': 'custom-title', 'customTitle': 'Fictional Spruce', 'sessionId': OTHER},
                    {'type': 'derived-from', 'v': 1, 'sessionId': NEW,
                     'sessions': [{'type': 'claude_code_session', 'id': OLD, 'via': 'launch'}]}]
        for record in examples:
            with self.subTest(record_type=record['type']):
                directory = self.directory()
                selected = next(row for row in directory.list_agents()['agents'] if row['agent_id'] == 'c:' + OLD)
                path = self.chat(NEW, [record, *continuation(NEW, self.folder, OLD)])
                self.assertEqual(directory.continuations_published(), {})
                with self.assertRaisesRegex(chat_directory.DirectoryError, 'continued'):
                    directory.resolve('c:' + OLD, selected['identity_revision'], False)
                os.unlink(path)

    def test_competing_successors_leave_every_file_listed(self):
        self.chat(OLD, ordinary(OLD))
        self.chat(NEW, continuation(NEW, self.folder, OLD))
        self.chat(NEWER, continuation(NEWER, self.folder, OLD))
        d = self.directory()
        self.assertEqual(self.listed(d), sorted(['c:' + OLD, 'c:' + NEW, 'c:' + NEWER]))


class FixtureDirectory:
    def __init__(self, targets, continued):
        self.targets, self._continued = targets, continued
        self.lock = threading.RLock()

    def list_agents(self, **kwargs):
        return {'agents': [copy.deepcopy(t) for t in self.targets.values()], 'next_cursor': None,
                'directory': {'complete': True, 'reasons': [], 'refreshed_at': time.time()}}

    def continuations_published(self):
        return dict(self._continued)

    def continued(self, aid):
        return self._continued.get(aid)

    def resolve(self, aid, revision, require_reachable=True):
        if aid in self._continued:
            raise chat_directory.DirectoryError(409, cc.CONTINUED)
        return copy.deepcopy(self.targets[aid])


class ServerTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.tmp = Path(os.path.realpath(temp.name))
        self.sessions = self.tmp / 'sessions'
        self.sessions.mkdir()
        mac = patch.object(sys, 'platform', 'darwin')
        mac.start()
        self.addCleanup(mac.stop)
        self.store = MessagingStore(str(self.tmp / 'state'), str(self.sessions))
        self.store.available = True
        self.addCleanup(self.store.close)
        patches = patch.multiple(server, AGENTS={}, LINKS={}, LINKS_PATH=str(self.tmp / 'links.json'),
                                 SEEN_SAVED={}, KNOWN_NAMES={}, LOG=[], HISTORY=None, MESSAGING=self.store)
        patches.start()
        self.addCleanup(patches.stop)
        self.directory = FixtureDirectory({}, {})
        self.store.shared.directory = self.directory

    def codex(self, name='Fennel'):
        ident = str(uuid.uuid4())
        (self.sessions / ('rollout-' + ident + '.jsonl')).write_text(
            json.dumps({'type': 'session_meta', 'payload': {'id': ident}}) + '\n')
        server.AGENTS['x:' + ident] = {'runtime': 'Codex', 'name': name}
        return 'x:' + ident

    def target(self, aid, name='Fennel', capability='reachable', provider='claude'):
        self.directory.targets[aid] = dict(
            agent_id=aid, native_id=aid[2:], name=name, provider=provider, project=str(self.tmp),
            project_label='Orchard', project_id='a' * 64, last_seen=1800000000, identity_revision='b' * 64,
            capability=capability, reason='' if capability == 'reachable' else 'No compatible live Claude channel is connected.')

    def test_the_earlier_transcripts_exact_id_gets_the_plain_sentence(self):
        self.directory._continued = {'c:' + OLD: 'c:' + NEW}
        server.AGENTS['c:' + OLD] = {'runtime': 'Claude', 'name': 'Fennel', 'cwd': str(self.tmp)}
        self.assertEqual(server.officer_message_target('c:' + OLD, cue=True), (None, None, cc.CONTINUED))

    def test_a_stage_row_of_an_earlier_transcript_is_not_a_choice(self):
        server.AGENTS['c:' + OLD] = {'runtime': 'Claude', 'name': 'Fennel', 'cwd': str(self.tmp)}
        server.AGENTS['c:' + NEW] = {'runtime': 'Claude', 'name': 'Fennel', 'cwd': str(self.tmp)}
        aid, _, text = server.officer_message_target('Fennel', cue=True)
        self.assertIsNone(aid, 'without the link, two chats share the name')
        self.directory._continued = {'c:' + OLD: 'c:' + NEW}
        self.assertEqual(server.officer_message_target('Fennel', cue=True), ('c:' + NEW, None, None))
        server.apply_continuations(server.continuation_snapshot())
        self.assertEqual(server.officer_find('Fennel'), 'c:' + NEW)

    def test_an_unavailable_continued_chat_beside_a_ready_same_name_chat_sends_nothing(self):
        self.target('c:' + NEW, capability='unavailable')
        self.target('x:' + OTHER, provider='codex')
        self.directory._continued = {'c:' + OLD: 'c:' + NEW}
        aid, _, text = server.officer_message_target('Fennel', cue=True)
        self.assertIsNone(aid)
        self.assertEqual(text, "The selected chat can't receive messages and another chat has the same name, so nothing was sent.")
        self.directory._continued = {}
        self.assertEqual(server.officer_message_target('Fennel', cue=True)[0], 'x:' + OTHER, 'an ordinary unavailable chat')

    def test_a_rollover_published_during_the_lookup_sends_nothing(self):
        # The listing publishes the link after the lookup began: it never mixes two snapshots.
        self.target('c:' + NEW, capability='unavailable')
        self.target('x:' + OTHER, provider='codex')
        directory = self.directory
        original = directory.list_agents
        def publishing(**kwargs):
            directory._continued = {'c:' + OLD: 'c:' + NEW}
            return original(**kwargs)
        with patch.object(directory, 'list_agents', side_effect=publishing):
            aid, _, text = server.officer_message_target('Fennel', cue=True)
        self.assertIsNone(aid)
        self.assertEqual(text, 'Motet is still finding chats, so nothing was sent.')

    def test_a_rollover_published_between_directory_pages_sends_nothing(self):
        # Page two's cursor goes stale when the link is published; the stage-only fallback must not run on the old snapshot.
        self.target('c:' + NEW, capability='unavailable')
        server.AGENTS['x:' + OTHER] = {'runtime': 'Codex', 'name': 'Fennel'}
        (self.sessions / ('rollout-' + OTHER + '.jsonl')).write_text(
            json.dumps({'type': 'session_meta', 'payload': {'id': OTHER}}) + '\n')
        directory = self.directory
        def paged(query=None, cursor=None, **kwargs):
            if cursor is None:
                return {'agents': [], 'next_cursor': 'page-two',
                        'directory': {'complete': True, 'reasons': [], 'refreshed_at': time.time()}}
            directory._continued = {'c:' + OLD: 'c:' + NEW}
            raise chat_directory.DirectoryError(409, 'Directory page changed; restart discovery.')
        with patch.object(directory, 'list_agents', side_effect=paged):
            aid, _, text = server.officer_message_target('Fennel', cue=True)
        self.assertIsNone(aid)
        self.assertEqual(text, 'Motet is still finding chats, so nothing was sent.')

    def test_a_fresh_submission_is_refused_after_the_receipt_lookup(self):
        aid = self.codex()
        agents = dict(server.AGENTS)
        request = str(uuid.uuid4())
        first = self.store.submit(aid, 'Fictional status?', request, agents, author='owner')
        self.directory._continued = {aid: 'x:' + OTHER}
        self.assertEqual(self.store.submit(aid, 'Fictional status?', request, agents, author='owner')['request_id'],
                         first['request_id'], 'an existing request still answers with its receipt')
        with self.assertRaises(MessagingError) as caught:
            self.store.submit(aid, 'Another fictional question?', str(uuid.uuid4()), agents, author='owner')
        self.assertEqual(str(caught.exception), cc.CONTINUED)

    def test_a_rollover_hides_only_the_row_and_loses_no_logged_records(self):
        path = self.tmp / (OLD + '.jsonl')
        stamp = '2026-12-02T10:00:00.000Z'
        path.write_bytes(line({'type': 'user', 'uuid': str(uuid.uuid4()), 'sessionId': OLD, 'cwd': str(self.tmp),
                               'timestamp': stamp, 'message': {'role': 'user', 'content': 'Fictional start.'}}))
        tail = server.ClaudeTail(str(path))
        tail.poll()
        self.directory._continued = {'c:' + OLD: 'c:' + NEW}
        server.apply_continuations(server.continuation_snapshot())
        self.assertEqual(server.AGENTS['c:' + OLD]['continued_by'], 'c:' + NEW)
        hidden_at = max(e['seq'] for e in server.LOG if e['agent'] == 'c:' + OLD and e['kind'] == 'agent'
                        and e.get('continued_by') == 'c:' + NEW)
        with open(path, 'ab') as f:
            f.write(line({'type': 'assistant', 'uuid': str(uuid.uuid4()), 'sessionId': OLD, 'timestamp': stamp,
                          'message': {'role': 'assistant', 'content': [{'type': 'text', 'text': 'Fictional final words.'}]}}))
        tail.poll()
        later = [e for e in server.LOG if e['agent'] == 'c:' + OLD and e['seq'] > hidden_at and e['kind'] != 'agent']
        self.assertTrue(later, 'the final write after the rollover is still captured')
        self.assertIn('c:' + OLD, server.AGENTS, 'the row is hidden, the agent is still followed')


if __name__ == '__main__':
    unittest.main()
