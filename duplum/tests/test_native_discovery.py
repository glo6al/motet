"""D1.1: discovery facts from the providers' own records, dormant. Fixture files only, in a throwaway home: no
provider folder of the owner is read and no provider program is started."""
from contextlib import closing
from datetime import datetime, timezone
import json
import os
from pathlib import Path
import sqlite3
import subprocess
import sys
import tempfile
import unittest
from unittest import mock
import uuid

PACKAGE = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(PACKAGE / 'src'))
from duplum import chat_directory, claude_delivery, native_discovery as nd  # noqa: E402

NOW = 1_800_000_000
TITLE = 'Fictional Orchard'


def stamp(seconds):
    return datetime.fromtimestamp(seconds, timezone.utc).isoformat()


def lines(*records):
    return b''.join(json.dumps(record).encode() + b'\n' for record in records)


class Native:
    """A throwaway home with a Codex index and rollouts, and Claude transcripts, on a fixed clock."""

    def __init__(self, case):
        self.dir = tempfile.TemporaryDirectory(prefix='d1-')
        case.addCleanup(self.dir.cleanup)
        self.home = Path(self.dir.name).resolve()
        patched = mock.patch.dict(os.environ, {k: str(self.home) for k in ('HOME', 'USERPROFILE')})
        patched.start()
        case.addCleanup(patched.stop)
        self.codex_root = self.home / '.codex'
        self.sessions = self.codex_root / 'sessions'
        self.claude_root = self.home / '.claude' / 'projects'
        self.project = self.home / 'fictional-project'
        for path in (self.sessions, self.claude_root, self.project):
            path.mkdir(parents=True)
        self.wall, self.mono = NOW, 100.0
        self.ready, self.desktop, self.receiving, self.probes = True, True, True, 0

    def facts(self, **kwargs):
        def desktop():
            self.probes += 1
            return self.desktop
        return nd.ProviderFacts(str(self.codex_root), str(self.sessions), str(self.claude_root),
                                transport_ready=lambda: self.ready, desktop_running=desktop,
                                antigravity_ready=lambda: self.receiving, now=lambda: self.wall,
                                monotonic=lambda: self.mono, **kwargs)

    def write(self, path, data, age):
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(data)
        os.utime(path, (self.wall - age,) * 2)

    def rollout(self, ident=None, *, file_age=60, record_age=60, child=False, archived=False, index=True,
                tail=b''):
        ident = ident or str(uuid.uuid4())
        path = self.sessions / '2027' / '01' / '15' / ('rollout-' + ident + '.jsonl')
        head = dict(id=ident, cwd=str(self.project), source='vscode')
        if child:
            head.update(parent_thread_id=str(uuid.uuid4()), is_subagent=True)
        self.write(path, lines(dict(type='session_meta', payload=head),
                               dict(timestamp=stamp(self.wall - record_age), type='event_msg',
                                    payload={'type': 'task_complete'})) + tail, file_age)
        title = self.codex_root / 'session_index.jsonl'
        prior = title.read_bytes() if title.exists() else b''
        self.write(title, prior + lines(dict(id=ident, thread_name=TITLE + ' ' + ident[:4])), 0)
        if index:
            with closing(sqlite3.connect(self.codex_root / 'state_5.sqlite')) as db, db:
                db.execute('CREATE TABLE IF NOT EXISTS threads (id TEXT, rollout_path TEXT, cwd TEXT, archived INTEGER, '
                           'source TEXT)')
                db.execute('INSERT INTO threads VALUES (?,?,?,?,?)',
                           (ident, str(path), str(self.project), int(archived), 'vscode'))
        return ident, path

    def transcript(self, ident=None, *records, folder='fictional', sub=False):
        ident = ident or str(uuid.uuid4())
        base = self.claude_root / folder
        if sub:
            base = base / str(uuid.uuid4()) / 'subagents'
        path = base / (ident + '.jsonl')
        self.write(path, lines(dict(type='custom-title', customTitle=TITLE, sessionId=ident, cwd=str(self.project),
                                    timestamp=stamp(self.wall)), *records), 0)
        return ident, path

    def folder(self, path, cwd):
        with path.open('ab') as target:
            target.write(lines(dict(type='user', cwd=str(cwd), timestamp=stamp(self.wall))))


class CodexFollowTests(unittest.TestCase):
    def setUp(self):
        self.n = Native(self)

    def followed(self, facts, ident):
        facts.refresh()
        return ident in facts.following()

    def test_a_follow_starts_only_with_both_clocks_inside_the_window_and_no_future_age(self):
        for file_age, record_age, expected in ((1199, 1199, True), (1200, 10, False), (10, 1200, False),
                                               (-5, 10, False), (10, -5, False), (0, 0, True)):
            with self.subTest(file=file_age, record=record_age):
                n = Native(self)
                ident, _ = n.rollout(file_age=file_age, record_age=record_age)
                self.assertEqual(self.followed(n.facts(), ident), expected)

    def test_a_followed_chat_stays_by_the_file_clock_to_120_minutes(self):
        ident, path = self.n.rollout(file_age=10, record_age=10)
        facts = self.n.facts()
        self.assertTrue(self.followed(facts, ident))
        os.utime(path, (self.n.wall - 7200,) * 2)
        self.assertTrue(self.followed(facts, ident), 'exactly 120 minutes: kept')
        os.utime(path, (self.n.wall - 7201,) * 2)
        self.assertFalse(self.followed(facts, ident), 'past it: let go')

    def test_a_cold_start_remembers_no_follow(self):
        ident, _ = self.n.rollout(file_age=3600, record_age=3600)
        self.assertFalse(self.followed(self.n.facts(), ident))

    def test_archived_child_removed_and_replaced_rollouts_are_not_followed(self):
        archived, _ = self.n.rollout(archived=True)
        child, _ = self.n.rollout(child=True)
        gone, gone_path = self.n.rollout()
        replaced, replaced_path = self.n.rollout()
        facts = self.n.facts()
        facts.refresh()
        self.assertEqual(facts.following(), {gone, replaced})
        gone_path.unlink()
        data = replaced_path.read_bytes()
        replaced_path.unlink()
        self.n.write(replaced_path, data, 3600)            # a new file in its place, quiet
        facts.refresh()
        self.assertEqual(facts.following(), set(), 'removed and replaced: let go')
        self.assertNotIn(archived, facts.following())
        self.assertNotIn(child, facts.following())

    def test_without_a_native_index_the_root_header_decides(self):
        root, _ = self.n.rollout(index=False)
        child, _ = self.n.rollout(child=True, index=False)
        facts = self.n.facts()
        facts.refresh()
        self.assertEqual(facts.following(), {root})

    def test_an_unreadable_index_starts_and_ends_nothing(self):
        ident, path = self.n.rollout()
        facts = self.n.facts()
        self.assertTrue(self.followed(facts, ident))
        (self.n.codex_root / 'state_5.sqlite').write_bytes(b'not a database')
        os.utime(path, (self.n.wall - 9000,) * 2)
        self.assertFalse(facts.refresh(), 'not read in full')
        self.assertEqual(facts.following(), {ident}, 'kept as it was')

    def test_the_follow_set_is_bounded_newest_first(self):
        idents = [self.n.rollout(file_age=age, record_age=age)[0] for age in (30, 10, 20)]
        with mock.patch.object(nd, 'FOLLOW_MAX', 2):
            facts = self.n.facts()
            facts.refresh()
        self.assertEqual(facts.following(), {idents[1], idents[2]})

    def test_the_last_record_is_found_through_long_records_and_never_past_the_bound(self):
        long = lines(dict(type='event_msg', text='x' * 3_000_000))     # a long last record, after the dated one
        ident, path = self.n.rollout(tail=long)
        value, read = nd.tail_value(str(self.n.sessions), str(path), 'timestamp')
        self.assertEqual(nd.record_time(value), self.n.wall - 60, 'the dated record before a 3 MB one')
        self.assertGreater(read, 3_000_000)
        with mock.patch.object(nd, 'TAIL_BYTES', 1_000_000):
            self.assertEqual(nd.tail_value(str(self.n.sessions), str(path), 'timestamp', nd.TAIL_BYTES)[0], None)
        nested = self.n.sessions / 'nested.jsonl'
        self.n.write(nested, lines(dict(timestamp=stamp(NOW - 50)), dict(payload={'timestamp': stamp(NOW)})) +
                     b'not json\n', 0)
        self.assertEqual(nd.record_time(nd.tail_value(str(self.n.sessions), str(nested), 'timestamp')[0]), NOW - 50,
                         'a nested time and a malformed line never count')

    def test_one_refresh_reads_within_its_budget_and_the_rest_next_time(self):
        first, _ = self.n.rollout(file_age=10, record_age=10)
        second, _ = self.n.rollout(file_age=20, record_age=20)
        facts = self.n.facts()
        with mock.patch.object(nd, 'READ_BUDGET', 1):
            self.assertFalse(facts.refresh(), 'stopped at its budget')
            self.assertEqual(len(facts.following()), 1)
            facts.refresh()
        self.assertEqual(facts.following(), {first, second}, 'resumed at the next refresh')


class ViewTests(unittest.TestCase):
    def setUp(self):
        self.n = Native(self)

    def test_the_desktop_check_runs_at_most_once_a_second_and_never_in_a_reader(self):
        facts = self.n.facts()
        facts.refresh()
        self.n.mono += 0.5
        facts.refresh()
        self.assertEqual(self.n.probes, 1)
        self.n.mono += 0.5
        facts.refresh()
        self.assertEqual(self.n.probes, 2)
        with mock.patch.object(nd.codex_transcript, 'open_regular', side_effect=AssertionError('read')), \
                mock.patch.object(nd.os, 'scandir', side_effect=AssertionError('walked')), \
                mock.patch.object(nd.os, 'lstat', side_effect=AssertionError('stat')):
            facts.snapshot()
            facts.agents()
        self.assertEqual(self.n.probes, 2, 'a reader never runs the check')

    def test_the_snapshot_has_the_hosts_shape(self):
        ident, _ = self.n.rollout()
        facts = self.n.facts()
        facts.refresh()
        view = facts.snapshot()
        self.assertEqual(view['x:' + ident], {'capability': 'reachable', 'reason': ''})
        self.assertEqual(view['__codex_transport__'], {
            'capability': 'unverified', 'outside_room': True,
            'reason': 'Motet has not seen this Codex chat active in the last 2 hours, or has not found it yet. '
                      'It can be messaged once it is active again.'})
        self.assertEqual(view['__antigravity_transport__']['capability'], 'reachable')
        self.assertEqual(view['__claude_transport__']['readiness_cause'], 'unverified')
        self.n.desktop = False
        self.n.mono += 1
        facts.refresh()
        view = facts.snapshot()
        self.assertEqual(view['x:' + ident], {'capability': 'unavailable', 'reason': nd.TRANSPORT_DOWN})
        self.assertEqual(view['__codex_transport__'], {'capability': 'unavailable', 'reason': nd.TRANSPORT_REQUIRED})
        self.n.desktop, self.n.ready, self.n.receiving = True, False, False
        self.n.mono += 1
        facts.refresh()
        self.assertEqual(facts.snapshot()['__codex_transport__']['capability'], 'unavailable')
        self.assertEqual(facts.snapshot()['__antigravity_transport__']['reason'], nd.ANTIGRAVITY_OFF)
        self.assertIn('last 6 hours', nd.quiet_reason(3600), 'the span follows the window')

    def test_the_directory_answers_from_native_facts(self):
        fresh, _ = self.n.rollout()
        quiet, _ = self.n.rollout(file_age=3600, record_age=3600)
        facts = self.n.facts()
        facts.refresh()
        directory = chat_directory.ChatDirectory(
            str(self.n.codex_root), str(self.n.claude_root), policy={'providers': ['codex'], 'history_days': 'all'},
            now=lambda: self.n.wall, codex_sessions=str(self.n.sessions), live_snapshot=facts.snapshot,
            cache_seconds=0)
        for _ in range(32):
            if directory.refresh(force=True)['complete']:
                break
        listed = {item['agent_id']: item for item in directory.list_agents(provider='codex')['agents']}
        self.assertEqual(listed['x:' + fresh]['capability'], 'reachable', 'a root header with fresh records')
        self.assertEqual(listed['x:' + quiet]['capability'], 'unverified')
        self.assertEqual(listed['x:' + quiet]['reason'], nd.quiet_reason(1200))

    def test_claude_rows_follow_the_hosts_rule(self):
        entries = [dict(agent='c:a', id='e1', project='/p'), dict(agent='c:b', id='e2', project='/q')]
        seen = []

        def cause(aid, entry, item, peer):
            seen.append((aid, item, peer))
            return '' if aid == 'c:a' else 'room_mismatch'
        rows = nd.claude_rows(cause, entries, {'c:a': {'runtime': 'Claude', 'cwd': '/p'}})
        self.assertEqual(seen, [('c:a', {'runtime': 'Claude', 'cwd': '/p'}, True), ('c:b', None, True)])
        self.assertEqual(rows['c:a']['capability'], 'reachable')
        self.assertEqual((rows['c:b']['capability'], rows['c:b']['readiness_cause']), ('unavailable', 'room_mismatch'))
        self.assertEqual(rows['c:b']['reason'], "The selected chat's current chat or project doesn't match its connection.")


class ClaudeFolderTests(unittest.TestCase):
    def setUp(self):
        self.n = Native(self)

    def agents(self, *idents):
        facts = self.n.facts()
        facts.refresh(claude_ids=idents)
        return facts.agents()

    def veto(self, item):
        """claude_delivery's own room veto, on the native item."""
        return not claude_delivery.local_parent('c:' + NATIVE_ID, item) or not claude_delivery.within_project(
            item.get('cwd'), str(self.n.project))

    def test_the_latest_native_folder_decides_and_a_return_clears_it(self):
        ident, path = self.n.transcript(NATIVE_ID)
        self.assertEqual(self.agents(ident)['c:' + ident], {'runtime': 'Claude', 'cwd': str(self.n.project)})
        self.assertFalse(self.veto(self.agents(ident)['c:' + ident]))
        elsewhere = self.n.home / 'elsewhere'
        self.n.folder(path, elsewhere)
        item = self.agents(ident)['c:' + ident]
        self.assertEqual(item['cwd'], str(elsewhere))
        self.assertTrue(self.veto(item), 'outside its project: refused at listing (C03)')
        self.n.folder(path, self.n.project)
        self.assertFalse(self.veto(self.agents(ident)['c:' + ident]), 'back in its project: cleared (B3)')

    def test_an_older_plugin_may_claim_only_at_the_project_root(self):
        ident, path = self.n.transcript(NATIVE_ID)
        root = lambda: self.agents(ident)['c:' + ident].get('cwd') == str(self.n.project)
        self.assertTrue(root())
        self.n.folder(path, self.n.project / 'notes')
        self.assertFalse(root(), 'inside, not at the root: no claim, as today')

    def test_no_folder_a_sub_agent_a_duplicate_and_an_unenrolled_chat(self):
        bare, bare_path = self.n.transcript()
        bare_path.write_bytes(lines(dict(type='custom-title', customTitle=TITLE, sessionId=bare)))
        sub, _ = self.n.transcript(sub=True)
        twice, _ = self.n.transcript()
        self.n.transcript(twice, folder='other')
        other, _ = self.n.transcript()
        agents = self.agents(bare, sub, twice)
        self.assertEqual(agents['c:' + bare], {'runtime': 'Claude'}, 'present without a folder: refused')
        self.assertTrue(self.veto(agents['c:' + bare]))
        self.assertNotIn('c:' + sub, agents, 'a sub-agent transcript is never a root')
        self.assertEqual(agents['c:' + twice], {'runtime': 'Claude'}, 'two files claim it: no folder')
        self.assertNotIn('c:' + other, agents, 'only enrolled chats are read')


NATIVE_ID = str(uuid.UUID(int=1))


class DormancyTests(unittest.TestCase):
    def test_no_other_bridge_module_imports_it(self):
        """Every other bridge module is imported in a fresh child process; none of them may bring this one in."""
        names = sorted(p.stem for p in (PACKAGE / 'src' / 'duplum').glob('*.py')
                       if p.stem not in ('native_discovery', '__main__', '__init__'))
        self.assertGreater(len(names), 40)
        code = ('import importlib, sys\n'
                'sys.path.insert(0, %r)\n'
                'for name in %r:\n'
                '    importlib.import_module("duplum." + name)\n'
                'print(len(%r), "duplum.native_discovery" in sys.modules)\n' % (str(PACKAGE / 'src'), names, names))
        with tempfile.TemporaryDirectory(prefix='d1-child-') as home:
            child = subprocess.run([sys.executable, '-I', '-S', '-c', code], capture_output=True, text=True,
                                   timeout=60, env={'PATH': os.environ.get('PATH', ''), 'HOME': home})
        self.assertEqual(child.returncode, 0, child.stderr[-2000:])
        self.assertEqual(child.stdout.split(), [str(len(names)), 'False'], 'every module imported; this one not')


if __name__ == '__main__':
    unittest.main()
