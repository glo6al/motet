"""Discovery cut C1: the read sites of the directory, registration, capability and the poll (ruling cut-c-1).

Shipped sites are handed today's providers in the stage shape, a pass-through, so a failing provider passes out
exactly as before. A stage client is handed in only here, to show what each site does with "not answering": the
directory keeps its previous listing, registration answers D11's sentence with its maintenance kept, capability
passes it up after its maintenance, and a poll issues no claim. The D5 census records every decision's creating and
calling threads at every site.
"""
from contextlib import nullcontext
import copy
import json
import os
import sqlite3
import tempfile
import threading
import time
from types import SimpleNamespace
import unittest
from unittest.mock import patch
import uuid

from duplum import claude_delivery as adapter
from duplum import peer_bridge
from duplum import stage_reads
from duplum.chat_directory import ChatDirectory
from duplum.claude_receipts import ModError
from duplum.stage_reads import NOT_ANSWERING, DecisionThreadError, HostNotAnswering, HostSwitched


class FakeStage:
    """A stage client that answers from ``rows``, or raises ``fail`` from its ``fail_at``-th call on, and records
    each decision's site, creating thread and calling thread (the D5 census)."""

    def __init__(self, rows=None, fail=None, fail_at=0):
        self.rows, self.fail, self.fail_at = rows or {}, fail, fail_at
        self.calls, self.census = [], []

    def _read(self, read, decision, ids, in_writer):
        self.census.append((decision.site, decision.thread, threading.get_ident()))
        decision.own()
        ids = list(ids)
        self.calls.append((read, tuple(ids), in_writer))
        if self.fail is not None and len(self.calls) > self.fail_at:
            raise self.fail
        return {'source': 'host', 'boot': None, 'rows': {i: dict(self.rows[i]) for i in ids if i in self.rows}}

    def stage_agents(self, decision, ids, in_writer=False):
        return self._read('agents', decision, ids, in_writer)

    def stage_readiness(self, decision, ids, in_writer=False):
        return self._read('readiness', decision, ids, in_writer)


class Census:
    def assert_census(self, stage):
        self.assertTrue(stage.census)
        for site, creator, caller in stage.census:
            with self.subTest(site=site):
                self.assertEqual(creator, caller)       # a decision never crosses threads


class Requests:
    mode = 'shared'

    def __init__(self):
        self.items, self.writes = {}, []

    def rows(self):
        return [dict(row) for row in self.items.values()]

    def put(self, row):
        self.writes.append(dict(row))
        self.items[row['request_id']] = dict(row)


class ModSites(Census, unittest.TestCase):
    """Registration, capability and the poll, in a real ClaudeMod over an in-memory store."""

    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.project = os.path.realpath(temp.name)
        self.db = sqlite3.connect(':memory:')
        self.addCleanup(self.db.close)
        peer_bridge.shared_schema(self.db)
        self.db.execute('CREATE TABLE fixture_upkeep (n INTEGER)')      # what the maintenance writes, to see it kept
        self.db.commit()
        mount = []
        attachments = SimpleNamespace(mount=lambda: mount[0] if mount else None, bind=mount.append,
                                      busy=lambda agent: False)
        self.store = SimpleNamespace(db=self.db, lock=threading.RLock(), requests=Requests(), worker_failed=False,
                                     attachments=attachments, reservation=SimpleNamespace(host_scope=nullcontext))
        self.mod = adapter.ClaudeMod(self.store)
        real, self.maintained = self.mod.maintain, [0]

        def maintain():
            real()
            self.maintained[0] += 1
            self.db.execute('INSERT INTO fixture_upkeep VALUES (1)')
        self.mod.maintain = maintain
        self.native = str(uuid.UUID(int=0xabc1))
        self.agent = 'c:' + self.native
        self.agents = {self.agent: dict(runtime='Claude', cwd=self.project, observed=False, sub=False, how='launched',
                                        via='desk', name='Fictional chat')}

    def upkeep(self):
        return self.db.execute('SELECT count(*) FROM fixture_upkeep').fetchone()[0]

    def register(self, agents=None):
        setup = self.mod.setup_code(1234, peer_receive=True)
        grant = self.mod.call('setup', dict(code=setup['pair_code']), port=1234)
        data = dict(native_id=self.native, project=self.project, client_id=str(uuid.uuid4()), connection_seq=1,
                    peer_protocol=1, lifecycle_protocol=2, peer_envelope_limit=100000, reply_notice_protocol=1,
                    release_protocol=1)
        return self.mod.call('register', data, grant['grant'], agents=agents or (lambda: self.agents)), data

    def poll_body(self, registered):
        entry = self.mod.get(registered['enrollment_id'])
        return dict(generation=entry['generation'], native_id=self.native, project=self.project, accept=True,
                    client_id=entry['client_id'], pending_receipts=[])

    def test_registration_not_answering_is_d11_with_the_maintenance_kept(self):
        for fault in (HostNotAnswering, HostSwitched):
          for fail_at, reads in ((0, 1), (1, 2)):       # the first read, then the final read inside the writer
            with self.subTest(fault=fault.__name__, fail_at=fail_at):
                self.mod.stage = FakeStage(self.agents, fault(), fail_at)
                before = self.upkeep()
                with self.assertRaises(ModError) as refusal:
                    self.register()
                self.assertEqual((refusal.exception.status, refusal.exception.code), (409, 'not_observed'))
                self.assertEqual(str(refusal.exception), NOT_ANSWERING)
                self.assertEqual(len(self.mod.stage.calls), reads)
                self.assertEqual(self.mod.stage.calls[-1][2], fail_at == 1)   # the final read is inside the writer
                self.assertGreater(self.upkeep(), before)
                self.assertEqual(self.upkeep(), self.maintained[0])   # every maintenance committed, the writer's too
                self.assertFalse(self.db.in_transaction)
                self.assertIsNone(self.db.execute('SELECT id FROM claude_mod_enrollments').fetchone())
                self.assert_census(self.mod.stage)

    def test_capability_passes_not_answering_up_after_its_maintenance(self):
        self.mod.room_snapshot = lambda: self.agents
        registered, _ = self.register()
        for read in (lambda: self.mod.capability(self.agent, self.agents[self.agent]),
                     lambda: self.mod.peer_capability(self.agent, self.agents[self.agent])):
            self.mod.stage = FakeStage(self.agents, HostNotAnswering())
            before = self.upkeep()
            with self.assertRaises(HostNotAnswering):
                read()
            self.assertEqual([call[2] for call in self.mod.stage.calls], [True])   # one call, inside the writer
            self.assertGreater(self.upkeep(), before)
            self.assertFalse(self.db.in_transaction)
            self.assert_census(self.mod.stage)

    def test_a_poll_that_cannot_hear_motet_issues_no_claim_and_keeps_its_upkeep(self):
        registered, _ = self.register()
        body = self.poll_body(registered)
        for fail_at in (0, 1):                          # the preparation read, then the final read
            with self.subTest(fail_at=fail_at):
                self.mod.stage = FakeStage(self.agents, HostNotAnswering(), fail_at)
                seen = []
                real = self.mod.poll
                before = self.upkeep()
                with patch.object(self.mod, 'poll', lambda entry, data, *args, **kwargs: seen.append(data['accept'])
                                  or real(entry, data, *args, **kwargs)):
                    result = self.mod.call('poll', body, registered['token'], agents=lambda: self.agents)
                self.assertIsNone(result['claim'])
                self.assertEqual(seen, [False])             # the poll runs as receipts-only
                self.assertGreater(self.upkeep(), before)
                self.assertEqual(len(self.mod.stage.calls), fail_at + 1)   # nothing asked after not answering
                self.assert_census(self.mod.stage)

    def test_the_poll_s_writer_asks_once_for_its_chat(self):
        registered, _ = self.register()
        self.mod.stage = FakeStage(self.agents)
        self.mod.call('poll', self.poll_body(registered), registered['token'], agents=lambda: self.agents)
        self.assertEqual(self.mod.stage.calls, [('agents', (self.agent,), False), ('agents', (self.agent,), True)])
        self.assert_census(self.mod.stage)

    def test_a_claim_or_pin_preparation_that_cannot_hear_motet_waits_for_a_later_poll(self):
        registered, _ = self.register()
        row = dict(request_id=str(uuid.uuid4()), mod_enrollment=registered['enrollment_id'], state='sending',
                   created=time.time())                # fresh, so the maintenance leaves it alone
        captured = []
        self.mod.peer_row = lambda candidate: candidate is row
        self.mod.rows = lambda: [row, dict(row, request_id=str(uuid.uuid4()), directory_revision='f' * 64)]
        with patch.object(self.store, 'owner_pin', SimpleNamespace(prepare=lambda r: (_ for _ in ()).throw(
                    HostNotAnswering())), create=True), \
                patch.object(self.mod, 'shared', SimpleNamespace(
                    prepare_mod_claim=lambda r: (_ for _ in ()).throw(HostNotAnswering()),
                    metadata_target=lambda *a: None, metadata_current=lambda proof: False)), \
                patch.object(self.mod, 'poll', lambda entry, data, agents, prepared, **kwargs: captured.append(prepared)
                             or {'claim': None}):
            self.mod.call('poll', self.poll_body(registered), registered['token'], agents=lambda: self.agents)
        self.assertEqual(captured, [{}])                # neither is marked failed; a later poll tries again

    def test_today_s_provider_failures_pass_out_unchanged(self):
        """Shipped use (no stage handed in): each site meets exactly today's exception (ruling cut-c-1, point 1)."""
        registered, _ = self.register()

        def failing():
            raise RuntimeError('fictional provider failure')
        self.mod.room_snapshot = failing
        for read in (lambda: self.mod.capability(self.agent, self.agents[self.agent]),
                     lambda: self.mod.peer_capability(self.agent, self.agents[self.agent])):
            with self.assertRaises(RuntimeError):
                read()
        with self.assertRaises(RuntimeError):
            self.mod.call('poll', self.poll_body(registered), registered['token'], agents=failing)

    def test_a_decision_used_from_another_thread_is_refused_and_logged(self):
        self.mod.room_snapshot = lambda: self.agents
        self.register()
        decision, errors = adapter.HostDecision(site='fictional site', log=lambda text: None), []
        thread = threading.Thread(target=lambda: errors.append(self._other(decision)))
        thread.start()
        thread.join(5)
        self.assertEqual(errors, [DecisionThreadError])

    def _other(self, decision):
        try:
            self.mod._stage_agents(lambda: self.agents, [self.agent], 'fictional site', decision=decision)
        except DecisionThreadError as error:
            return type(error)


def codex_chat(root, index, name='Atlas'):
    ident = str(uuid.uuid4())
    sessions = os.path.join(root, 'codex', 'sessions')
    os.makedirs(sessions, exist_ok=True)
    with open(os.path.join(sessions, 'rollout-' + ident + '.jsonl'), 'a', encoding='utf-8') as rollout:
        rollout.write(json.dumps({'type': 'session_meta', 'payload': {'id': ident, 'cwd': root,
                                                                       'source': 'vscode'}}) + '\n')
    with open(index, 'a', encoding='utf-8') as names:
        names.write(json.dumps({'id': ident, 'thread_name': name}) + '\n')
    return 'x:' + ident


class DirectorySites(Census, unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = os.path.realpath(temp.name)
        os.makedirs(os.path.join(self.root, 'claude-projects'))
        self.index = os.path.join(self.root, 'codex', 'session_index.jsonl')
        self.aid = codex_chat(self.root, self.index)
        self.live = {self.aid: {'capability': 'reachable', 'reason': ''}}
        self.directory = ChatDirectory(os.path.join(self.root, 'codex'), os.path.join(self.root, 'claude-projects'),
                                       policy={'history_days': 'all'}, live_snapshot=lambda: self.live,
                                       cache_seconds=100)
        for _ in range(200):
            if self.directory.refresh(force=True)['complete']:
                break
        self.listed = self.directory.list_agents()

    def test_a_refresh_that_cannot_hear_motet_keeps_the_previous_listing(self):
        entries = copy.deepcopy(self.directory._entries)
        self.directory.stage = FakeStage(fail=HostSwitched())
        with self.assertRaises(HostSwitched):
            self.directory.refresh(force=True)
        self.assertEqual(self.directory._entries, entries)
        self.directory.stage = FakeStage(fail=HostNotAnswering())
        with self.assertRaises(HostNotAnswering):
            self.directory.refresh(force=True)
        self.assertEqual(self.directory._entries, entries)      # nothing published
        self.assertIsNone(self.directory._last_attempt)         # so the next call refreshes
        asked = set(self.directory.stage.calls[0][1])
        self.assertIn(self.aid, asked)
        self.assertLessEqual({'__codex_transport__', '__claude_transport__', '__antigravity_transport__'}, asked)
        self.assert_census(self.directory.stage)

    def test_a_resolution_passes_not_answering_up_with_nothing_written(self):
        selected = [agent for agent in self.listed['agents'] if agent['agent_id'] == self.aid][0]
        entries, attempt = copy.deepcopy(self.directory._entries), self.directory._last_attempt
        self.directory.stage = FakeStage(fail=HostNotAnswering())
        with self.assertRaises(HostNotAnswering):
            self.directory.resolve(self.aid, selected['identity_revision'])
        self.assertEqual((self.directory._entries, self.directory._last_attempt), (entries, attempt))
        self.assertEqual(self.directory.stage.calls, [('readiness', (self.aid, '__codex_transport__'), False)])
        self.assert_census(self.directory.stage)

    def test_today_s_provider_failure_still_reads_as_no_readiness(self):
        def failing():
            raise RuntimeError('fictional provider failure')
        self.directory.live_snapshot = failing
        self.assertEqual(self.directory._live(), {})            # exactly today's
        self.directory.refresh(force=True)
        agent = [agent for agent in self.directory.list_agents()['agents'] if agent['agent_id'] == self.aid][0]
        self.assertNotEqual(agent['capability'], 'reachable')


if __name__ == '__main__':
    unittest.main()
