"""Discovery cut C1, round 1 corrections (ORDER-duplum-discovery-cut-c1-corrections.md, ruling cut-c-3).

The stage client here is the real ``HostStage`` with only its network step scripted, so served reads, the writer's
one answer, the per-call limit, the decision's source and boot, and the streak are the real ones.
"""
import ast
from contextlib import nullcontext
import copy
from pathlib import Path
import threading
import time
from types import SimpleNamespace
import unittest
import uuid

from duplum import host_stage as stage
from duplum.chat_directory import ChatDirectory
from duplum.claude_receipts import ModError
from duplum.stage_reads import HostDecision, HostNotAnswering, HostSwitched
import test_stage_sites as sites

# WORDING.md is outside the repository (archive is not tracked), so D11's sentence is pinned here, once, by its
# row, as written at build time; the product's own constant is compared with it.
D11 = ('Motet is not answering, so nothing was sent. Try once more in a minute. '
       'If that fails too, do not send again and tell the owner.')
ROOT = Path(__file__).resolve().parents[2]


class ScriptedStage(stage.HostStage):
    """The real client with its network step replaced by ``script(read, ids)``, which returns (source, boot, rows)
    or raises."""

    def __init__(self, script, clock=time.monotonic):
        super().__init__('/fictional/state', 1, presence=SimpleNamespace(clock=clock), log=lambda text: None)
        self.script, self.calls = script, []

    def _call(self, decision, read, ids, in_writer, asked):
        try:
            decision.own()
            start = decision.clock()
            decision.budget(in_writer, start)
            ids = list(dict.fromkeys(ids))
            if len(ids) > self.limit:
                raise HostNotAnswering()
            asked.append(True)
            self.calls.append((read, tuple(ids), in_writer))
            source, boot, rows = self.script(read, ids)
            answer = decision.record(source, boot, rows)
            if in_writer:
                decision.writer[read] = (frozenset(ids), source, boot, rows,
                                         self.presence.clock() if source == 'native' else None)
            return answer
        except HostNotAnswering:
            raise
        except Exception:
            raise HostNotAnswering() from None


def answering(rows, boot='fictional-boot', source='host'):
    return lambda read, ids: (source, None if source == 'native' else boot,
                              {i: rows[i] for i in ids if i in rows} if source == 'host' else {})


class Served(unittest.TestCase):
    """H3 and M4: a served read is inside the client's boundary and the decision's deadline."""

    def test_a_failing_id_iterator_or_presence_clock_on_a_served_read_is_not_answering(self):
        client, decision = ScriptedStage(answering({'c:a': {}})), HostDecision()
        client.stage_agents(decision, ['c:a'], in_writer=True)

        def ids():
            yield 'c:a'
            raise OSError('fictional failure reading the IDs')
        with self.assertRaises(HostNotAnswering) as caught:
            client.stage_agents(decision, ids(), in_writer=True)
        self.assertIs(type(caught.exception), HostNotAnswering)
        closed = ScriptedStage(answering({}, source='native'))
        decision = HostDecision()
        closed.stage_agents(decision, ['c:a'], in_writer=True)
        closed.presence.clock = lambda: (_ for _ in ()).throw(OSError('fictional clock failure'))
        with self.assertRaises(HostNotAnswering) as caught:
            closed.stage_agents(decision, ['c:a'], in_writer=True)
        self.assertIs(type(caught.exception), HostNotAnswering)

    def test_a_served_read_keeps_the_decision_s_deadline(self):
        clock = [0.0]
        client, decision = ScriptedStage(answering({'c:a': {}})), HostDecision(clock=lambda: clock[0])
        client.stage_agents(decision, ['c:a'], in_writer=True)
        clock[0] = stage.DECISION_SECONDS
        with self.assertRaises(HostNotAnswering):
            client.stage_agents(decision, ['c:a'], in_writer=True)
        self.assertEqual(len(client.calls), 1)

    def test_a_non_dict_row_in_a_signed_reply_is_not_answering(self):
        """Ruling cut-c-3, point 3: the client's own reply check refuses it (the real exchange, a fake Motet)."""
        import test_host_stage as client_tests
        case = client_tests.Classification('test_everything_else_is_not_answering')
        case.setUp()
        try:
            motet = case.motet('none_row')
            with self.assertRaises(HostNotAnswering):
                case.read(motet.server_address[1])
        finally:
            case.doCleanups()


class ModCorrections(unittest.TestCase):
    """H1, M1, M3, M4 and the carried boot, in a real ClaudeMod over an in-memory store."""
    setUp = sites.ModSites.setUp
    register = sites.ModSites.register
    poll_body = sites.ModSites.poll_body
    upkeep = sites.ModSites.upkeep

    def test_a_present_row_that_is_not_a_dict_decides_as_at_the_base(self):
        self.register()
        for value in (None, 'fictional'):
            with self.subTest(value=value):
                self.mod.room_snapshot = lambda: {self.agent: value}
                self.assertTrue(self.mod.room_veto(self.agent, self.project))   # present, so vetoed as at the base
                ready, _, _ = self.mod.capability(self.agent, self.agents[self.agent])
                self.assertFalse(ready)

    def test_registration_with_a_present_non_dict_row_never_looks_for_metadata(self):
        looked = []
        self.mod.shared = SimpleNamespace(metadata_target=lambda *args: looked.append(args),
                                          metadata_current=lambda proof: False)
        with self.assertRaises(ModError) as refusal:
            self.register(agents=lambda: {self.agent: None})
        self.assertEqual((refusal.exception.code, looked), ('identity_rejected', []))

    def test_a_poll_with_a_present_non_dict_row_never_looks_for_metadata(self):
        registered, _ = self.register()
        looked = []
        row = dict(request_id=str(uuid.uuid4()), mod_enrollment=registered['enrollment_id'], state='sending',
                   created=time.time())
        self.mod.rows = lambda: [row]
        self.mod.peer_row = lambda candidate: False
        self.mod.shared = SimpleNamespace(metadata_target=lambda *args: looked.append(args),
                                          metadata_current=lambda proof: False)
        self.mod.call('poll', self.poll_body(registered), registered['token'], agents=lambda: {self.agent: None})
        self.assertEqual(looked, [])

    def test_setup_status_asks_once_for_every_enrollment_and_keeps_its_maintenance(self):
        self.mod.room_snapshot = lambda: self.agents
        other = 'c:' + str(uuid.UUID(int=0xabc5))
        self.agents[other] = dict(self.agents[self.agent])
        setup = self.mod.setup_code(1234, peer_receive=True)
        grant = self.mod.call('setup', dict(code=setup['pair_code']), port=1234)
        for agent in (self.agent, other):               # two enrollments under one grant
            self.mod.call('register', dict(native_id=agent[2:], project=self.project, client_id=str(uuid.uuid4()),
                                           connection_seq=1, peer_protocol=1, lifecycle_protocol=2,
                                           peer_envelope_limit=100000, reply_notice_protocol=1, release_protocol=1),
                          grant['grant'], agents=lambda: self.agents)
        client = ScriptedStage(answering(self.agents))
        self.mod.stage = client
        self.mod.setup_status()
        self.assertEqual([(read, set(ids), writer) for read, ids, writer in client.calls],
                         [('agents', set(self.agents), True)])
        self.mod.stage = ScriptedStage(lambda read, ids: (_ for _ in ()).throw(HostNotAnswering()))
        before = self.upkeep()
        with self.assertRaises(HostNotAnswering):
            self.mod.setup_status()
        self.assertGreater(self.upkeep(), before)

    def test_a_writer_s_answer_is_cleared_when_its_writer_ends(self):
        client, decision = ScriptedStage(answering(self.agents)), HostDecision()
        self.mod.stage = client
        with self.mod._stage_scope(decision, True, [self.agent]):
            self.mod._stage_agents(lambda: self.agents, [self.agent], 'fictional site')
        self.assertEqual(decision.writer, {})           # no decision carries a writer's answer past it

    def test_a_clean_closed_answer_uses_the_site_s_own_facts(self):
        self.mod.stage = ScriptedStage(answering({}, source='native'))
        self.assertEqual(self.mod._stage_agents(lambda: self.agents, [self.agent], 'fictional site'),
                         {self.agent: self.agents[self.agent]})

    def test_a_restart_between_registration_s_two_reads_is_switched_with_nothing_committed(self):
        boots = iter(['boot-a', 'boot-b'])
        self.mod.stage = ScriptedStage(lambda read, ids: ('host', next(boots), {i: self.agents[i] for i in ids}))
        with self.assertRaises(ModError) as refusal:
            self.register()
        self.assertEqual(str(refusal.exception), D11)
        self.assertIsNone(self.db.execute('SELECT id FROM claude_mod_enrollments').fetchone())

    def test_a_restart_between_the_poll_s_two_reads_issues_no_claim(self):
        registered, _ = self.register()
        boots = iter(['boot-a', 'boot-b'])
        self.mod.stage = ScriptedStage(lambda read, ids: ('host', next(boots), {i: self.agents[i] for i in ids}))
        seen = []
        real = self.mod.poll
        self.mod.poll = lambda entry, data, *args, **kwargs: seen.append(data['accept']) or real(entry, data, *args, **kwargs)
        result = self.mod.call('poll', self.poll_body(registered), registered['token'], agents=lambda: self.agents)
        self.assertEqual((result['claim'], seen), (None, [False]))

    def test_d11_is_the_row_s_sentence(self):
        from duplum.stage_reads import NOT_ANSWERING
        self.assertEqual(NOT_ANSWERING, D11)


class DirectoryCorrections(unittest.TestCase):
    """H1, M4 and ruling cut-c-3, point 1 at the directory."""
    setUp = sites.DirectorySites.setUp

    def entry(self):
        return [a for a in self.directory.list_agents()['agents'] if a['agent_id'] == self.aid][0]

    def test_a_present_non_dict_row_keeps_the_fallback_away_as_at_the_base(self):
        self.live = {self.aid: None, '__codex_transport__': {'capability': 'reachable', 'reason': ''}}
        self.directory.live_snapshot = lambda: self.live
        self.directory.refresh(force=True)
        self.assertNotEqual(self.entry()['capability'], 'reachable')

    def test_a_clean_closed_answer_uses_the_directory_s_own_facts(self):
        self.directory.stage = ScriptedStage(answering({}, source='native'))
        self.directory.refresh(force=True)
        self.assertEqual(self.entry()['capability'], 'reachable')   # the local provider's facts, not none

    def test_more_ids_than_one_call_carries_are_asked_in_calls_under_one_decision(self):
        for n in range(4094):
            self.directory._files['fictional-%d' % n] = dict(provider='codex', ident=str(uuid.UUID(int=n + 7)))
        client = ScriptedStage(answering(self.live))
        self.directory.stage = client
        live = self.directory._live()
        self.assertEqual([len(ids) for _, ids, _ in client.calls], [4096, 2])
        self.assertLessEqual({'__codex_transport__', '__claude_transport__', '__antigravity_transport__'},
                             set(client.calls[0][1]))                   # the transport rows in the first call
        self.assertIn(self.aid, live)
        boots = iter(['boot-a', 'boot-b'])
        self.directory.stage = ScriptedStage(lambda read, ids: ('host', next(boots), {}))
        entries = copy.deepcopy(self.directory._entries)
        with self.assertRaises(HostSwitched):           # a restart between the two calls
            self.directory._live()
        self.assertEqual(self.directory._entries, entries)
        clock = [0.0]
        original = stage.HostDecision.__init__

        def late(decision, **kwargs):
            original(decision, clock=lambda: clock[0], **{k: v for k, v in kwargs.items() if k != 'clock'})
        passed = iter([stage.DECISION_SECONDS])          # the first call answers as the deadline passes

        def script(read, ids):
            clock[0] = next(passed)
            return 'host', 'boot-a', {}
        self.directory.stage = ScriptedStage(script)
        from unittest.mock import patch
        import duplum.chat_directory as directory_module
        with patch.object(directory_module.HostDecision, '__init__', late):
            with self.assertRaises(HostNotAnswering):   # the deadline passing between the calls
                self.directory._live()
        self.assertEqual(self.directory._entries, entries)

    def test_duplicate_ids_are_asked_once(self):
        path = next(iter(self.directory._files))
        self.directory._files[path + '-copy'] = dict(self.directory._files[path])
        client, handed = ScriptedStage(answering(self.live)), []
        real = client.stage_readiness
        client.stage_readiness = lambda decision, ids, in_writer=False: handed.append(list(ids)) or real(
            decision, ids, in_writer)                   # what the directory hands the client, before its own step
        self.directory.stage = client
        self.directory._live()
        self.assertEqual(len(handed[0]), len(set(handed[0])))


class BridgeResolutions(unittest.TestCase):
    """H2 through the real wrapper: ``SharedBridge._resolve`` over a real directory holding a fictional Codex, Claude
    and Antigravity chat. Not answering at each strict resolution, and at the quiet retry, passes up unchanged."""

    def setUp(self):
        import json
        import os
        import sqlite3
        import tempfile
        from contextlib import closing
        from duplum import antigravity, peer_bridge
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        root = Path(os.path.realpath(temp.name))
        self.project = root / 'fictional-project'
        self.project.mkdir()
        (root / 'codex').mkdir()
        self.codex = sites.codex_chat(str(root), str(root / 'codex' / 'session_index.jsonl'))
        sid = str(uuid.uuid4())
        folder = root / 'claude-projects' / 'fictional'
        folder.mkdir(parents=True)
        (folder / (sid + '.jsonl')).write_text(json.dumps(dict(type='custom-title', customTitle='Vega', sessionId=sid,
                                                               cwd=str(self.project))) + '\n', encoding='utf-8')
        self.claude = 'c:' + sid
        ident = str(uuid.uuid4())
        brain = root / '.gemini' / 'antigravity'
        path = brain / 'brain' / ident / Path(*antigravity.TRANSCRIPT)
        path.parent.mkdir(parents=True)
        path.write_text(json.dumps(dict(step_index=0, source='USER_EXPLICIT', type='USER_INPUT',
                                        created_at='2026-12-09T19:03:18Z', content='Inspect the fictional parser.')) + '\n',
                        encoding='utf-8')
        with closing(sqlite3.connect(brain / 'conversation_summaries.db')) as db, db:
            db.execute('''CREATE TABLE conversation_summaries (conversation_id TEXT PRIMARY KEY, title TEXT,
                workspace_uris TEXT, status TEXT, agent_name TEXT, parent_conversation_id TEXT, not_fully_idle INTEGER,
                project_id TEXT, nesting_depth INTEGER, last_modified_time TEXT)''')
            db.execute('INSERT INTO conversation_summaries VALUES (?,?,?,?,?,?,?,?,?,?)',
                       (ident, 'Orbit', json.dumps([self.project.as_uri()]), 'CASCADE_RUN_STATUS_IDLE', '', '', 0,
                        'outside-of-project', 0, '2026-12-09 19:03:19.369739+00:00'))
        self.antigravity = 'a:' + ident
        ready = {'capability': 'reachable', 'reason': '', 'readiness_cause': 'ready'}
        self.live = {key: dict(ready) for key in (self.codex, self.claude, self.antigravity, '__codex_transport__',
                                                  '__claude_transport__', '__antigravity_transport__')}
        self.directory = ChatDirectory(str(root / 'codex'), str(root / 'claude-projects'), antigravity_home=str(root),
                                       policy={'history_days': 'all', 'providers': ['codex', 'claude', 'antigravity']},
                                       live_snapshot=lambda: self.live)
        for _ in range(200):
            if self.directory.refresh(force=True)['complete']:
                break
        self.listed = {a['agent_id']: a for a in self.directory.list_agents()['agents']}
        self.bridge = peer_bridge.SharedBridge(SimpleNamespace(db=None, state_dir=str(root)), self.directory)

    def test_each_strict_resolution_passes_not_answering_up_through_the_bridge(self):
        for agent, site in ((self.codex, 'Codex resolution'), (self.claude, 'Claude resolution'),
                            (self.antigravity, 'Antigravity resolution')):
            with self.subTest(agent=agent[:2]):
                self.assertIn(agent, self.listed)
                self.directory.stage = sites.FakeStage(fail=HostNotAnswering())
                try:
                    with self.assertRaises(HostNotAnswering) as caught:
                        self.bridge._resolve(agent, self.listed[agent]['identity_revision'])
                    self.assertIs(type(caught.exception), HostNotAnswering)     # never a refusal
                    self.assertEqual([c[:2] for c in self.directory.stage.calls],   # asked at this resolution
                                     [('readiness', (agent, '__%s_transport__' % self.listed[agent]['provider']))])
                    self.assertEqual(self.directory.stage.census[0][0], site)
                finally:
                    del self.directory.stage
                    self.directory.stage = sites.stage_reads.InProcessStage(None, lambda: self.directory.live_snapshot())

    def test_the_quiet_retry_passes_not_answering_up(self):
        self.live[self.codex] = {'capability': 'unverified', 'reason': 'Fictional reason.'}
        self.directory.stage = sites.FakeStage(rows=self.live, fail=HostNotAnswering(), fail_at=1)
        with self.assertRaises(HostNotAnswering) as caught:
            self.bridge._resolve(self.codex, self.listed[self.codex]['identity_revision'], quiet=True)
        self.assertIs(type(caught.exception), HostNotAnswering)
        self.assertEqual(len(self.directory.stage.calls), 2)   # strict refused, then the quiet retry was asked


class CensusStage(ScriptedStage):
    """The real client, recording each call's site, creating thread, calling thread and ID count (the D5 census)."""

    def __init__(self, rows, mode):
        def script(read, ids):
            if mode == 'not answering':
                raise HostNotAnswering()
            if mode == 'switched':
                raise HostSwitched()
            return 'host', 'fictional-boot', {i: rows[i] for i in ids if i in rows}
        super().__init__(script)
        self.census = []

    def _call(self, decision, read, ids, in_writer, asked):
        ids = list(ids)
        self.census.append((decision.site, decision.thread, threading.get_ident(), len(set(ids))))
        return super()._call(decision, read, ids, in_writer, asked)


class SiteCensus(unittest.TestCase):
    """MEDIUM 5: every C1 read site, through the real client, answered, not answering and with a switched Motet.
    Each decision is used only on the thread that made it, and each site's largest ID set is pinned."""
    register = sites.ModSites.register
    poll_body = sites.ModSites.poll_body
    upkeep = sites.ModSites.upkeep
    SITES = {'directory refresh': 6, 'Codex resolution': 2, 'Claude resolution': 2, 'Antigravity resolution': 2,
             'room veto': 1, 'capability': 1, 'peer capability': 1,
             'setup status': 2,                         # both enrollments in one call, once the second registers
             'Claude poll preparation': 1, 'Claude poll': 1, 'registration': 1}

    def setUp(self):
        BridgeResolutions.setUp(self)
        sites.ModSites.setUp(self)
        self.mod.room_snapshot = lambda: self.agents
        setup = self.mod.setup_code(1234, peer_receive=True)
        self.grant = self.mod.call('setup', dict(code=setup['pair_code']), port=1234)['grant']
        self.registered = self.enroll()
        self.other = str(uuid.UUID(int=0xabc9))          # the registration site's own chat, so the poll's stays
        self.agents['c:' + self.other] = dict(self.agents[self.agent])

    def enroll(self, native=None):
        """A registration under the one kept grant: a new setup would retire the grant the poll is using."""
        data = dict(native_id=native or self.native, project=self.project, client_id=str(uuid.uuid4()), connection_seq=1,
                    peer_protocol=1, lifecycle_protocol=2, peer_envelope_limit=100000, reply_notice_protocol=1,
                    release_protocol=1)
        return self.mod.call('register', data, self.grant, agents=lambda: self.agents)

    def run_sites(self):
        revision = lambda agent: self.listed[agent]['identity_revision']   # noqa: E731
        poll = lambda: self.mod.call('poll', self.poll_body(self.registered), self.registered['token'],  # noqa: E731
                                     agents=lambda: self.agents)
        directory = [('directory refresh', lambda: self.directory.refresh(force=True)),
                     ('Codex resolution', lambda: self.directory.resolve(self.codex, revision(self.codex))),
                     ('Claude resolution', lambda: self.directory.resolve(self.claude, revision(self.claude))),
                     ('Antigravity resolution', lambda: self.directory.resolve(self.antigravity,
                                                                               revision(self.antigravity)))]
        mod = [('room veto', lambda: self.mod.room_veto(self.agent, self.project)),
               ('capability', lambda: self.mod.capability(self.agent, self.agents[self.agent])),
               ('peer capability', lambda: self.mod.peer_capability(self.agent, self.agents[self.agent])),
               ('setup status', lambda: self.mod.setup_status()),
               ('Claude poll', poll),
               ('registration', lambda: self.enroll(self.other))]
        return directory, mod

    def test_every_site_in_every_mode_on_its_own_thread(self):
        largest = {}
        for mode in ('answered', 'not answering', 'switched'):
            directory, mod = self.run_sites()
            for name, run in directory + mod:
                with self.subTest(mode=mode, site=name):
                    client = CensusStage(dict(self.live, **self.agents), mode)
                    self.directory.stage = self.mod.stage = client
                    try:
                        result = run()
                    except (HostNotAnswering, ModError) as error:
                        result = error
                    except Exception as error:                  # a refusal the base gives with rows present
                        result = error
                        self.assertEqual(mode, 'answered', repr(error))
                    if mode != 'answered':
                        if name == 'registration':
                            self.assertEqual(str(result), D11)
                        elif name == 'Claude poll':
                            self.assertIsNone(result['claim'])
                        else:
                            self.assertIsInstance(result, HostSwitched if mode == 'switched' else HostNotAnswering)
                    else:
                        self.assertNotIsInstance(result, HostNotAnswering)
                    self.assertTrue(client.census)
                    for site, creator, caller, count in client.census:
                        self.assertEqual(creator, caller)
                        largest[site] = max(largest.get(site, 0), count)
        self.assertEqual(largest, self.SITES)

    def test_a_decision_handed_to_another_thread_at_a_real_site_is_refused_and_logged_once(self):
        logged, client = [], CensusStage(self.agents, 'answered')
        self.mod.stage = client
        decision = HostDecision(site='Claude poll', log=logged.append)
        outcome = []

        def elsewhere():
            for _ in range(2):
                try:
                    self.mod._stage_agents(lambda: self.agents, [self.agent], 'Claude poll', decision=decision)
                except HostNotAnswering as error:
                    outcome.append(type(error))
        worker = threading.Thread(target=elsewhere)
        worker.start()
        worker.join(5)
        self.assertFalse(worker.is_alive())
        from duplum.stage_reads import THREAD_ERROR, DecisionThreadError
        self.assertEqual(outcome, [DecisionThreadError, DecisionThreadError])
        self.assertEqual(logged, [THREAD_ERROR % 'Claude poll'])
        self.assertFalse(client.lasting())                              # a programming error is not an outage


class TypedAnswerCensus(unittest.TestCase):
    """H2's census: on the path from a stage read to its site, no ``except`` that could catch ``HostNotAnswering``
    swallows it or turns it into another type; a broad handler comes only after one that re-raises it."""
    PATH = {
        'duplum/src/duplum/peer_bridge.py': ('SharedBridge._resolve', 'SharedBridge.prepare_mod_claim'),
        'duplum/src/duplum/chat_directory.py': ('ChatDirectory._live', 'ChatDirectory._resolve_claude',
                                                'ChatDirectory.resolve', 'ChatDirectory.refresh'),
        'duplum/src/duplum/claude_delivery.py': ('ClaudeMod.poll_call', 'ClaudeMod.capability',
                                                 'ClaudeMod.peer_capability', 'ClaudeMod.setup_status'),
    }
    BROAD = {'Exception', 'BaseException', 'PeerError', 'DirectoryError', 'OSError'}
    # Calls that reach a stage read; a try whose body makes none of them is not on the path.
    READS = {'stage_readiness', 'stage_agents', '_stage_agents', '_live', 'resolve', '_resolve', '_resolve_claude',
             'prepare_mod_claim', 'readiness_cause', 'room_veto', 'peer_ready', 'peer_capability', 'capability',
             '_preflight', 'refresh', 'prepare'}

    def functions(self, path, names):
        tree = ast.parse((ROOT / path).read_text(encoding='utf-8'))
        for cls in [n for n in tree.body if isinstance(n, ast.ClassDef)]:
            for fn in cls.body:
                if isinstance(fn, ast.FunctionDef) and cls.name + '.' + fn.name in names:
                    yield cls.name + '.' + fn.name, fn

    def test_no_handler_on_the_path_swallows_or_converts_the_typed_answer(self):
        found = set()
        for path, names in self.PATH.items():
            for name, fn in self.functions(path, names):
                found.add(name)
                for node in ast.walk(fn):
                    if not isinstance(node, ast.Try):
                        continue
                    calls = {getattr(c.func, 'attr', getattr(c.func, 'id', '')) for part in node.body
                             for c in ast.walk(part) if isinstance(c, ast.Call)}
                    if not calls & self.READS:
                        continue
                    passed = False
                    for handler in node.handlers:
                        caught = ({getattr(e, 'id', getattr(e, 'attr', '')) for e in handler.type.elts}
                                  if isinstance(handler.type, ast.Tuple) else
                                  {getattr(handler.type, 'id', getattr(handler.type, 'attr', ''))} if handler.type
                                  else {'BaseException'})
                        if 'HostNotAnswering' in caught:
                            passed = True                  # named: raised again, or the site's own table row
                        elif caught & self.BROAD and not passed:
                            with self.subTest(function=name, line=handler.lineno):
                                self.fail('a broad handler could catch the typed answer before it is passed')
        self.assertEqual(found, {n for names in self.PATH.values() for n in names})


if __name__ == '__main__':
    unittest.main()
