"""D1.1: discovery facts from the providers' own records, dormant. Fixture files only, in a throwaway home: no
provider folder of the owner is read and no provider program is started."""
from contextlib import closing, nullcontext
from datetime import datetime, timezone
import ast
from importlib.util import resolve_name
import io
import json
import os
from pathlib import Path
import sqlite3
import subprocess
import sys
import tempfile
import threading
import time
from types import SimpleNamespace
import unittest
from unittest import mock
import uuid

PACKAGE = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(PACKAGE / 'src'))
from duplum import chat_directory, claude_delivery, native_discovery as nd, peer_bridge  # noqa: E402

NOW = 1_800_000_000
TITLE = 'Fictional Orchard'


def stamp(seconds):
    return datetime.fromtimestamp(seconds, timezone.utc).isoformat()


def lines(*records):
    return b''.join(json.dumps(record).encode() + b'\n' for record in records)


def one_chat_budget(*paths):
    """A byte budget that fits one of these small rollouts' header and tail, never two. A file under one header
    slice is read whole for its header, then whole again for its tail. Sized from the files themselves, since
    each carries its folder's path and a runner's temporary folder can be longer than this machine's."""
    sizes = [path.stat().st_size for path in paths]
    assert max(sizes) < nd.HEADER_CHUNK
    budget = 2 * max(sizes) + 8
    assert budget < 2 * (min(sizes) + max(sizes)), 'room for one chat, not two'
    return budget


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

    def replace(self, path, data, age):
        """A new file put in place of the old as a writer does: written beside it, then renamed over it. The old
        file exists until the rename, so the new one has a different inode number on every system."""
        beside = path.with_name(path.name + '.new')
        self.write(beside, data, age)
        os.replace(beside, path)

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
        self.n.wall += 7000                                # its last record is now nearly two hours old
        os.utime(path, (self.n.wall - 7200,) * 2)
        self.assertTrue(self.followed(facts, ident), 'exactly 120 minutes by the file clock: kept, the record clock '
                                                     'no longer fresh')
        os.utime(path, (self.n.wall - 7201,) * 2)
        self.assertFalse(self.followed(facts, ident), 'past it: let go')

    def test_a_followed_chat_is_kept_at_an_age_of_exactly_zero(self):
        ident, path = self.n.rollout(file_age=10, record_age=10)
        facts = self.n.facts()
        self.assertTrue(self.followed(facts, ident))
        self.n.wall += 5000                                # the record clock is stale; the file was just written
        os.utime(path, (self.n.wall,) * 2)
        self.assertTrue(self.followed(facts, ident), 'a file age of zero keeps it')

    def test_a_torn_line_appended_later_changes_nothing_and_an_unreadable_file_drops_it(self):
        ident, path = self.n.rollout(file_age=10, record_age=10)
        facts = self.n.facts()
        self.assertTrue(self.followed(facts, ident))
        with path.open('ab') as target:
            target.write(b'{"timestamp": "torn\n{"timestamp": "still being wri')
        os.utime(path, (self.n.wall - 5,) * 2)
        self.assertTrue(self.followed(facts, ident), 'skipped, as the host does: the complete answer stands')
        opened = nd.codex_transcript.open_regular

        def unreadable(root, target):
            if str(target) == str(path):
                raise PermissionError(13, 'fictional: not readable')
            return opened(root, target)
        with mock.patch.object(nd.codex_transcript, 'open_regular', side_effect=unreadable):
            self.assertFalse(self.followed(facts, ident), 'unreadable: dropped at once')

    def test_a_backward_clock_step_lets_a_followed_chat_go(self):
        ident, path = self.n.rollout(file_age=10, record_age=10)
        facts = self.n.facts()
        self.assertTrue(self.followed(facts, ident))
        self.n.wall -= 3600                                # the wall clock steps back: the file is dated ahead
        self.assertFalse(self.followed(facts, ident), 'a negative age vetoes retention')
        self.n.wall += 3600
        self.assertTrue(self.followed(facts, ident), 'back on time, its records are fresh again: started again')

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
        later, _ = self.n.rollout()
        facts.refresh()
        self.assertIn(later, facts.following())
        with closing(sqlite3.connect(self.n.codex_root / 'state_5.sqlite')) as db, db:
            db.execute('UPDATE threads SET archived=1 WHERE id=?', (later,))   # archived while followed
        gone_path.unlink()
        self.n.replace(replaced_path, replaced_path.read_bytes(), 3600)   # a new file in its place, quiet
        facts.refresh()
        self.assertEqual(facts.following(), set(), 'removed, replaced and archived: let go')
        self.assertNotIn(archived, facts.following())
        self.assertNotIn(child, facts.following())

    def test_without_a_native_index_the_root_header_decides(self):
        root, _ = self.n.rollout(index=False)
        child, _ = self.n.rollout(child=True, index=False)
        facts = self.n.facts()
        facts.refresh()
        self.assertEqual(facts.following(), {root})

    def test_a_failed_inventory_keeps_a_followed_chat_only_while_it_is_the_same_file(self):
        ident, path = self.n.rollout()
        aged, aged_path = self.n.rollout()
        facts = self.n.facts()
        facts.refresh()
        self.assertEqual(facts.following(), {ident, aged})
        never, _ = self.n.rollout()                       # never completely observed
        index = self.n.codex_root / 'state_5.sqlite'
        kept = index.read_bytes()
        index.write_bytes(b'not a database')
        self.assertFalse(facts.refresh(), 'not read in full')
        self.assertEqual(facts.following(), {ident, aged}, 'the last complete answer, the same files')
        self.assertEqual(facts.snapshot()['x:' + ident]['capability'], 'reachable')
        self.assertNotIn('x:' + never, facts.snapshot(), 'nothing uncertain creates reach')
        os.utime(aged_path, (self.n.wall - 7201,) * 2)    # past the keep-following clock
        self.n.replace(path, path.read_bytes(), 30)       # replaced in place
        self.assertFalse(facts.refresh())
        self.assertEqual(facts.following(), frozenset(), 'replaced, or past its clock: dropped at once')
        index.write_bytes(kept)
        facts.refresh()
        self.assertEqual(facts.following(), {ident, never}, 'read in full again: started afresh')

    def test_a_followed_file_cut_shorter_in_place_is_dropped(self):
        """As the host's tail does (server.py, Tail.poll: a file shorter than what was read is a different file),
        a carried follow needs the file no shorter than at its last complete read, the same inode or not."""
        ident, path = self.n.rollout()
        kept, _ = self.n.rollout()
        facts = self.n.facts()
        facts.refresh()
        self.assertEqual(facts.following(), {ident, kept})
        index = self.n.codex_root / 'state_5.sqlite'
        index.write_bytes(b'not a database')               # no inventory: only carried answers remain
        before = path.stat().st_ino
        with path.open('r+b') as cut:
            cut.truncate(path.stat().st_size - 1)
        os.utime(path, (self.n.wall - 30,) * 2)
        self.assertEqual(path.stat().st_ino, before, 'the same file, cut short in place')
        self.assertFalse(facts.refresh())
        self.assertEqual(facts.following(), {kept}, 'cut shorter: dropped; the other is kept')

    def test_a_reused_inode_number_keeps_a_codex_follow_while_its_clock_keeps_it(self):
        """The named limit for Codex, the same as the host's tail today (server.py, Tail.poll keeps a followed file
        by its inode and the size it read): a followed chat is not read again, so a file deleted and written again
        where the system hands it the old number, and at least as long, stays followed, whatever it now holds,
        while its file clock stays inside the 120-minute window; not just until a next read."""
        ident, path = self.n.rollout(file_age=10, record_age=10)
        facts = self.n.facts()
        self.assertTrue(self.followed(facts, ident))
        old = path.stat()
        data = path.read_bytes().replace(stamp(self.n.wall - 10).encode(), stamp(self.n.wall - 5000).encode()) + b'\n'
        # one more line, blank and skipped as malformed, so the file is longer than the original by construction
        path.unlink()
        self.n.write(path, data, 10)                      # its last record now far outside the start window
        if path.stat().st_ino != old.st_ino:
            self.skipTest('this system gave the new file a new inode number, so the limit does not arise here')
        self.assertGreaterEqual(path.stat().st_size, old.st_size)
        fresh = self.n.facts()
        self.assertFalse(self.followed(fresh, ident), 'read afresh, the replacement would not start a follow')
        self.assertTrue(self.followed(facts, ident), 'the limit: still followed, never read again')
        os.utime(path, (self.n.wall - 7201,) * 2)
        self.assertFalse(self.followed(facts, ident), 'until its file clock ends it')

    def test_a_file_replaced_while_it_is_read_is_not_followed(self):
        ident, path = self.n.rollout()
        opened = nd.codex_transcript.open_regular

        def replaced(root, target):
            source = opened(root, target)
            if str(target) == str(path):
                self.n.replace(path, path.read_bytes(), 30)   # a new file in its place, after the open
            return source
        with mock.patch.object(nd.codex_transcript, 'open_regular', side_effect=replaced):
            facts = self.n.facts()
            facts.refresh()
        self.assertEqual(facts.following(), frozenset())

    def test_one_tick_of_the_wall_clock_ahead_counts_as_now_and_more_vetoes(self):
        """A coarse wall clock can read something written in its current tick as slightly ahead. Up to the clock's
        stated resolution, injected here so both sides are proved on every system, that counts as now; further
        ahead still vetoes, on the file clock and the record clock alike."""
        for tick in (0.016, 0.5):
            with self.subTest(tick=tick):
                n = Native(self)
                kept, kept_path = n.rollout(file_age=10, record_age=10)
                facts = n.facts(clock_tick=tick)
                self.assertTrue(self.followed(facts, kept))
                os.utime(kept_path, (n.wall + 0.75 * tick,) * 2)
                self.assertTrue(self.followed(facts, kept), 'a followed file under one tick ahead: kept')
                fresh, _ = n.rollout(file_age=-0.75 * tick, record_age=-0.75 * tick)
                self.assertTrue(self.followed(facts, fresh), 'file and record under one tick ahead: started')
                os.utime(kept_path, (n.wall + 1.5 * tick,) * 2)
                late, _ = n.rollout(file_age=-1.5 * tick, record_age=10)
                early, _ = n.rollout(file_age=10, record_age=-1.5 * tick)
                facts.refresh()
                self.assertEqual(facts.following(), {fresh}, 'over one tick ahead on either clock: a veto')

    def test_the_clock_of_the_file_the_open_reads_decides(self):
        for age, why in ((3600, 'quiet an hour'), (-5, 'dated ahead')):
            with self.subTest(why):
                n = Native(self)
                ident, path = n.rollout(file_age=10, record_age=10)
                opened = nd.codex_transcript.open_regular

                def changed(root, target, n=n, path=path, age=age):
                    if str(target) == str(path):          # after the inventory's stat, before the open
                        n.replace(path, path.read_bytes(), age)
                    return opened(root, target)
                with mock.patch.object(nd.codex_transcript, 'open_regular', side_effect=changed):
                    facts = n.facts()
                    facts.refresh()
                self.assertEqual(facts.following(), frozenset(), 'the file it reads is ' + why)

    def test_a_file_appended_during_its_read_is_read_to_its_size_at_open_and_still_followed(self):
        ident, path = self.n.rollout(file_age=10, record_age=10)
        size, opened = path.stat().st_size, nd.codex_transcript.open_regular

        def appended(root, target):
            source = opened(root, target)
            if str(target) == str(path):
                with path.open('ab') as more:             # the app writes on: the file grows, its clock moves
                    more.write(lines(dict(timestamp=stamp(self.n.wall), text='y' * 50_000)))
            return source
        with mock.patch.object(nd.codex_transcript, 'open_regular', side_effect=appended):
            facts = self.n.facts()
            facts.refresh()
        self.assertEqual(facts.following(), {ident}, 'a file that grew is fine')
        self.assertLessEqual(facts.last_spent, 2 * size, 'its header and its tail, each within the size seen at open: '
                                                         'none of the 50 KB written after it')

    def test_a_record_still_being_written_never_makes_a_chat_fresher(self):
        busy, _ = self.n.rollout(file_age=5, record_age=30, tail=b'{"timestamp": "%s"}' % stamp(NOW).encode())
        stale, _ = self.n.rollout(file_age=5, record_age=5000, tail=b'{"timestamp": "%s"}' % stamp(NOW).encode())
        facts = self.n.facts()
        facts.refresh()
        self.assertEqual(facts.following(), {busy}, 'mid-write: its previous record counts; never the unfinished '
                                                    'one, which would have started the stale chat')

    def test_a_short_or_too_deep_header_is_not_known(self):
        head = lines(dict(type='session_meta', payload=dict(id='x'))) + lines(dict(timestamp=stamp(NOW)))

        class Short(io.BytesIO):
            def read(self, n=-1):
                return super().read(n)[:-1]               # one byte short: the whole first line is still there
        budget = nd.Budget(nd.SCAN_BUDGET, 60, lambda: 0)
        self.assertIsNone(nd._first_line(Short(head), len(head), budget), 'a short read is never the end')
        self.assertEqual(nd._first_line(io.BytesIO(head), len(head), budget), head.split(b'\n')[0] + b'\n')
        ident, _ = self.n.rollout()
        loads = json.loads

        def deep(raw, *args, **kwargs):
            if b'session_meta' in (raw if isinstance(raw, bytes) else raw.encode()):
                raise RecursionError('fictional depth')
            return loads(raw, *args, **kwargs)
        facts = self.n.facts()
        with mock.patch.object(nd.codex_transcript.json, 'loads', side_effect=deep):
            facts.refresh()                               # never raised out of the refresh
        self.assertEqual(facts.following(), frozenset(), 'not known: not followed')
        self.assertIn('__codex_transport__', facts.snapshot(), 'and the refresh still published')

    def test_the_follow_set_is_bounded_newest_first(self):
        idents = [self.n.rollout(file_age=age, record_age=age)[0] for age in (30, 10, 20)]
        with mock.patch.object(nd, 'FOLLOW_MAX', 2):
            facts = self.n.facts()
            facts.refresh()
        self.assertEqual(facts.following(), {idents[1], idents[2]})

    def tail(self, data, key='timestamp', limit=nd.TAIL_BYTES, budget=None):
        path = self.n.sessions / 'tail.jsonl'
        self.n.write(path, data, 0)
        budget = budget or nd.Budget(nd.SCAN_BUDGET, 60, lambda: 0)
        with open(path, 'rb', buffering=0) as source:
            value, why = nd.tail_value(source, len(data), key, budget, limit=limit)
        return value, why, budget.spent

    def test_the_last_record_is_found_through_long_records_and_never_past_the_bound(self):
        dated = lines(dict(timestamp=stamp(NOW - 60)))
        value, why, spent = self.tail(dated + lines(dict(type='event_msg', text='x' * 3_000_000)))
        self.assertEqual(nd.record_time(value), NOW - 60, 'the dated record before a 3 MB one')
        self.assertLessEqual(spent, len(dated) + 3_000_100, 'each byte read once: slices never overlap')
        value, why, spent = self.tail(dated + lines(dict(text='x' * 1_100_000)), limit=1_000_000)
        self.assertEqual((value, why), (None, nd.ABSENT))
        self.assertLessEqual(spent, 1_000_000, 'never past the bound')

    def test_a_record_being_written_and_a_malformed_line_are_skipped_as_the_host_does(self):
        dated = lines(dict(timestamp=stamp(NOW - 60)))
        self.assertEqual(self.tail(dated + b'{"timestamp": "%s"}' % stamp(NOW).encode())[:2],
                         (stamp(NOW - 60), None), 'an unterminated last piece, even one that parses, is skipped')
        self.assertEqual(self.tail(dated + b'{"timest\n' + b'\xff\xfe\n')[:2], (stamp(NOW - 60), None),
                         'torn and undecodable terminated lines are skipped')
        self.assertEqual(self.tail(b'{"timest\n')[:2], (None, nd.ABSENT), 'nothing complete: no record')

    def test_a_tail_that_cannot_be_read_is_not_known(self):
        dated = lines(dict(timestamp=stamp(NOW - 60)))
        with mock.patch.object(nd.json, 'loads', side_effect=RecursionError('fictional depth')):
            self.assertEqual(self.tail(dated + lines(dict(nested=[[1]])))[:2], (None, nd.UNKNOWN),
                             'JSON too deep to decode')

        older = lines(dict(note='an older record'))

        class Short(io.BytesIO):
            def read(self, n=-1):
                return super().read(n)[len(older):]       # short by one whole record: what is left still parses
        budget = nd.Budget(nd.SCAN_BUDGET, 60, lambda: 0)
        self.assertEqual(nd.tail_value(Short(older + dated), len(older + dated), 'timestamp', budget),
                         (None, nd.UNKNOWN), 'a short read')

        class Failing(io.BytesIO):
            def read(self, n=-1):
                raise OSError(5, 'fictional read error')
        self.assertEqual(nd.tail_value(Failing(dated), len(dated), 'timestamp', budget), (None, nd.UNKNOWN))

    def test_one_refresh_never_reads_past_its_budget_and_resumes_where_it_stopped(self):
        first, first_path = self.n.rollout(file_age=10, record_age=10)
        second, second_path = self.n.rollout(file_age=20, record_age=20)
        budget = one_chat_budget(first_path, second_path)
        facts = self.n.facts()
        one = None
        with mock.patch.object(nd, 'SCAN_BUDGET', budget):
            self.assertFalse(facts.refresh(), 'stopped at its budget')
            self.assertLessEqual(facts.last_spent, budget)
            one = set(facts.following())
            self.assertEqual(len(one), 1)
            self.assertTrue(facts.refresh(), 'the followed one is kept without reading: the other now fits')
            self.assertLessEqual(facts.last_spent, budget)
        self.assertEqual(set(facts.following()), {first, second}, 'the second refresh began where the first stopped')
        with mock.patch.object(nd, 'SCAN_SECONDS', 0):
            self.assertFalse(self.n.facts().refresh(), 'no time: nothing read, read next time')


    def test_the_providers_take_turns_so_neither_starves_the_other(self):
        for name in (str(uuid.UUID(int=1)), str(uuid.UUID(int=2))):
            self.n.rollout(name, file_age=10, record_age=5000)    # read every refresh, never started
        ident, path = self.n.transcript(NATIVE_ID)
        rollout = max(p.stat().st_size for p in self.n.sessions.rglob('rollout-*.jsonl'))
        budget = max(rollout, path.stat().st_size) + 8    # one chat's reads per refresh, never two
        self.assertLess(budget, rollout + path.stat().st_size)
        facts = self.n.facts()
        found = []
        with mock.patch.object(nd, 'SCAN_BUDGET', budget):
            for _ in range(4):
                facts.refresh(claude_ids=[ident])
                found.append('cwd' in facts.agents()['c:' + ident])
        self.assertTrue(any(found), 'sustained Codex work never keeps Claude unread')

    def test_a_chat_read_but_not_started_never_starves_a_later_one(self):
        stale = str(uuid.UUID(int=1))                      # first in sorted order: read, its record too old
        fresh = str(uuid.UUID(int=2))
        _, stale_path = self.n.rollout(stale, file_age=10, record_age=5000)
        _, fresh_path = self.n.rollout(fresh, file_age=10, record_age=10)
        facts = self.n.facts()
        with mock.patch.object(nd, 'SCAN_BUDGET', one_chat_budget(stale_path, fresh_path)):
            facts.refresh()
            facts.refresh()
        self.assertEqual(facts.following(), {fresh}, 'the second refresh began after the first one read')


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

    def listing(self, ident, facts, agents=None):
        """The directory's real Claude rows: the delivery service's own readiness rule, an active connection that
        receives, and the native facts (or `agents`, the host's stage rows, for the same call the host makes)."""
        db = sqlite3.connect(':memory:')
        self.addCleanup(db.close)
        peer_bridge.schema(db)
        peer_bridge.shared_schema(db)
        attachments = SimpleNamespace(busy=lambda agent: False, bind=lambda value: None, mount=lambda: None)
        host = SimpleNamespace(db=db, lock=threading.RLock(), worker_failed=False, attachments=attachments,
                               requests=SimpleNamespace(rows=lambda: [], put=lambda row: None),
                               owner_pin=SimpleNamespace(prepare=lambda row: True, check=lambda agent, revision: None),
                               reservation=SimpleNamespace(reserved=lambda request_id: False, host_scope=nullcontext),
                               _peer_progress_clock=None)
        mod = claude_delivery.ClaudeMod(host)
        db.execute('INSERT INTO claude_mod_grants (id,token_hash,created,active,peer_receive) VALUES (?,?,?,1,1)',
                   ('fictional-grant', 'a' * 64, time.time()))
        entry = dict(agent='c:' + ident, id='fictional-enrollment', project=str(self.n.project), active=True,
                     grant_id='fictional-grant', receipt_only=0, peer_protocol=1, generation='fictional-generation',
                     last_seen=time.time())
        return nd.claude_rows(mod.readiness_cause, [entry], facts.agents() if agents is None else agents)['c:' + ident]

    def test_an_enrolled_chat_with_no_transcript_reads_as_the_host_reads_one_with_no_stage_row(self):
        """Parity, not a promotion. Today the host lists an enrolled chat it has no stage row for by calling the
        same readiness rule with no item (src/server.py:8194-8195, `active.get(aid)` is None), so no folder check
        applies (claude_delivery.py:782, :801), and D0 pins that answer as reachable (row C01/no-stage). The host
        has no stage row exactly when it has found no transcript; D1.1 has none in the same case."""
        ident = NATIVE_ID                                 # enrolled, but no transcript written anywhere
        facts = self.n.facts()
        self.assertTrue(facts.refresh(claude_ids=[ident]))
        self.assertNotIn('c:' + ident, facts.agents(), 'a complete inventory with no transcript: absent')
        bridge, host = self.listing(ident, facts), self.listing(ident, facts, agents={})
        self.assertEqual(bridge, host)
        self.assertEqual(bridge['capability'], 'reachable', "today's answer, as D0 pins it")

    def test_the_latest_native_folder_decides_the_real_listing_and_a_return_clears_it(self):
        ident, path = self.n.transcript(NATIVE_ID)
        facts = self.n.facts()
        facts.refresh(claude_ids=[ident])
        self.assertEqual(facts.agents()['c:' + ident], {'runtime': 'Claude', 'cwd': str(self.n.project)})
        self.assertEqual(self.listing(ident, facts)['capability'], 'reachable')
        self.n.folder(path, self.n.home / 'elsewhere')
        facts.refresh(claude_ids=[ident])
        row = self.listing(ident, facts)
        self.assertEqual((row['capability'], row['readiness_cause']), ('unavailable', 'room_mismatch'),
                         'outside its project: refused at listing (C03)')
        self.n.folder(path, self.n.project)
        facts.refresh(claude_ids=[ident])
        self.assertEqual(self.listing(ident, facts)['capability'], 'reachable', 'back in its project: cleared (B3)')

    def test_an_older_plugin_may_claim_only_at_the_project_root(self):
        """The poll's own claim gate for a plugin that reports no folder (claude_delivery.py, poll)."""
        ident, path = self.n.transcript(NATIVE_ID)
        entry = dict(project=str(self.n.project))
        facts = self.n.facts()

        def claims():
            facts.refresh(claude_ids=[ident])
            item = facts.agents()['c:' + ident]
            return bool(claude_delivery.local_parent('c:' + ident, item)
                        and claude_delivery.ClaudeMod._claim_folder(entry, item, None, None))
        self.assertTrue(claims())
        self.n.folder(path, self.n.project / 'notes')
        self.assertFalse(claims(), 'inside, not at the root: no claim, as today')

    def test_no_folder_a_sub_agent_a_duplicate_and_an_unenrolled_chat(self):
        bare, bare_path = self.n.transcript()
        bare_path.write_bytes(lines(dict(type='custom-title', customTitle=TITLE, sessionId=bare)))
        sub, _ = self.n.transcript(sub=True)
        twice, _ = self.n.transcript()
        self.n.transcript(twice, folder='other')
        other, other_path = self.n.transcript()
        opened, open_regular = [], nd.codex_transcript.open_regular

        def watched(root, path):
            opened.append(Path(path).name)
            return open_regular(root, path)
        with mock.patch.object(nd.codex_transcript, 'open_regular', side_effect=watched):
            agents = self.agents(bare, sub, twice)
        self.assertEqual(agents['c:' + bare], {'runtime': 'Claude'}, 'present without a folder: refused')
        self.assertTrue(self.veto(agents['c:' + bare]))
        self.assertNotIn('c:' + sub, agents, 'a sub-agent transcript is never a root')
        self.assertEqual(agents['c:' + twice], {'runtime': 'Claude'}, 'two files claim it: no folder')
        self.assertNotIn('c:' + other, agents, 'only enrolled chats are read')
        self.assertEqual(sorted(opened), [bare + '.jsonl'], 'only an enrolled root with one transcript is opened')

    def test_a_failed_inventory_keeps_a_folder_only_for_the_same_file(self):
        ident, path = self.n.transcript(NATIVE_ID)
        never, _ = self.n.transcript()
        facts = self.n.facts()
        facts.refresh(claude_ids=[ident])
        unreadable = mock.patch.object(nd.os, 'scandir', side_effect=OSError('fictional unreadable folder'))
        with unreadable:
            self.assertFalse(facts.refresh(claude_ids=[ident, never]))
        self.assertEqual(facts.agents()['c:' + ident]['cwd'], str(self.n.project), 'its last complete answer')
        self.assertEqual(facts.agents()['c:' + never], {'runtime': 'Claude'}, 'never observed: refused')
        self.n.replace(path, path.read_bytes(), 0)        # replaced in place
        with unreadable:
            facts.refresh(claude_ids=[ident, never])
        self.assertEqual(facts.agents()['c:' + ident], {'runtime': 'Claude'}, 'replaced: dropped at once')

    def test_a_transcript_cut_shorter_in_place_drops_its_folder(self):
        ident, path = self.n.transcript(NATIVE_ID)
        facts = self.n.facts()
        facts.refresh(claude_ids=[ident])
        self.assertEqual(facts.agents()['c:' + ident]['cwd'], str(self.n.project))
        with path.open('r+b') as cut:
            cut.truncate(path.stat().st_size - 1)
        with mock.patch.object(nd.os, 'scandir', side_effect=OSError('fictional unreadable folder')):
            facts.refresh(claude_ids=[ident])
        self.assertEqual(facts.agents()['c:' + ident], {'runtime': 'Claude'}, 'cut shorter: dropped at once')

    def test_a_reused_inode_number_keeps_the_old_folder_until_the_next_complete_read(self):
        """The named limit, the same as the host's today (server.py, Tail.poll compares the inode and the size
        read): a file deleted and written again where the system hands it the old number, and at least as long,
        is not seen as replaced. A Claude chat's carried folder lasts until the next complete read of that chat;
        for Codex, where a followed chat is not read again, see the Codex limit test."""
        ident, path = self.n.transcript(NATIVE_ID)
        facts = self.n.facts()
        facts.refresh(claude_ids=[ident])
        old = path.stat()
        moved = str(self.n.project) + '-moved'          # longer than the original by construction
        data = path.read_bytes().replace(str(self.n.project).encode(), moved.encode())
        path.unlink()
        self.n.write(path, data, 0)
        if path.stat().st_ino != old.st_ino:
            self.skipTest('this system gave the new file a new inode number, so the limit does not arise here')
        self.assertGreaterEqual(path.stat().st_size, old.st_size)
        with mock.patch.object(nd.os, 'scandir', side_effect=OSError('fictional unreadable folder')):
            facts.refresh(claude_ids=[ident])
        self.assertEqual(facts.agents()['c:' + ident]['cwd'], str(self.n.project), 'the limit: the old answer')
        facts.refresh(claude_ids=[ident])
        self.assertEqual(facts.agents()['c:' + ident]['cwd'], moved,
                         'the next complete read replaces it')

    def test_a_chat_the_budget_did_not_reach_keeps_its_last_complete_folder(self):
        first, first_path = self.n.transcript(str(uuid.UUID(int=1)))
        second, _ = self.n.transcript(str(uuid.UUID(int=2)))
        facts = self.n.facts()
        facts.refresh(claude_ids=[first])
        with mock.patch.object(nd, 'SCAN_BUDGET', first_path.stat().st_size + 8):   # one chat a refresh
            for _ in range(3):
                self.assertFalse(facts.refresh(claude_ids=[first, second]))
                agents = facts.agents()
                self.assertEqual(agents['c:' + first].get('cwd'), str(self.n.project), 'never dropped in turn')
            self.assertEqual(agents['c:' + second].get('cwd'), str(self.n.project), 'reached in its turn')
        third, _ = self.n.transcript(str(uuid.UUID(int=3)))
        with mock.patch.object(nd, 'SCAN_SECONDS', 0):
            facts.refresh(claude_ids=[first, second, third])
        agents = facts.agents()
        self.assertEqual(agents['c:' + third], {'runtime': 'Claude'}, 'never observed: refused')
        self.assertEqual(agents['c:' + first]['cwd'], str(self.n.project), 'unreached, the same file: carried')

    def test_a_transcript_appended_or_replaced_during_its_read(self):
        ident, path = self.n.transcript(NATIVE_ID)
        opened, change = nd.codex_transcript.open_regular, []

        def during(root, target):
            source = opened(root, target)
            if change and str(target) == str(path):
                change.pop()()
            return source
        facts = self.n.facts()
        with mock.patch.object(nd.codex_transcript, 'open_regular', side_effect=during):
            change.append(lambda: self.n.folder(path, self.n.home / 'elsewhere'))
            facts.refresh(claude_ids=[ident])
            self.assertEqual(facts.agents()['c:' + ident]['cwd'], str(self.n.project),
                             'grew while read: the size seen at open; never refused')
            facts.refresh(claude_ids=[ident])
            self.assertEqual(facts.agents()['c:' + ident]['cwd'], str(self.n.home / 'elsewhere'), 'read next time')

            def replace():
                self.n.replace(path, path.read_bytes(), 0)
            change.append(replace)
            facts.refresh(claude_ids=[ident])
        self.assertEqual(facts.agents()['c:' + ident], {'runtime': 'Claude'}, 'replaced while read: not known')

    def test_the_hosts_folder_filter_skips_a_launch_link_and_an_empty_folder(self):
        ident, path = self.n.transcript(NATIVE_ID)
        with path.open('ab') as target:
            target.write(lines(dict(type='user', cwd=''), dict(type='user', cwd=7),
                               dict(type='derived-from', cwd=str(self.n.home / 'elsewhere'))))
        self.assertEqual(self.agents(ident)['c:' + ident]['cwd'], str(self.n.project))

    def test_a_record_too_long_for_the_tail_refuses_until_the_next_one(self):
        ident, path = self.n.transcript(NATIVE_ID)
        with path.open('ab') as target:
            target.write(lines(dict(type='assistant', text='x' * (nd.TAIL_BYTES + 100))))
        facts = self.n.facts()
        facts.refresh(claude_ids=[ident])
        self.assertEqual(facts.agents()['c:' + ident], {'runtime': 'Claude'}, 'no folder within the bound: refused')
        self.assertLessEqual(facts.last_spent, nd.TAIL_BYTES)
        facts.refresh(claude_ids=[ident])
        self.assertEqual(facts.agents()['c:' + ident], {'runtime': 'Claude'}, 'the same bytes again: still refused')
        self.n.folder(path, self.n.project)                # the chat's next record that states a folder
        facts.refresh(claude_ids=[ident])
        self.assertEqual(facts.agents()['c:' + ident]['cwd'], str(self.n.project), 'cleared once one is in the window')


class BusyChatTests(unittest.TestCase):
    def test_a_busy_chat_never_drops_out_of_reach_and_never_shows_an_incomplete_record(self):
        """Bound: two threads (one writer, one refresher), no child process; 1,000 refreshes and 1,000 appends of
        three writes each, sleeps of 1 ms at most, both joined within a hard 30-second limit."""
        n = Native(self)
        n.wall = time.time()
        ident, rollout = n.rollout(file_age=0, record_age=0)
        native, transcript = n.transcript(NATIVE_ID)
        facts = nd.ProviderFacts(str(n.codex_root), str(n.sessions), str(n.claude_root),
                                 transport_ready=lambda: True, desktop_running=lambda: True,
                                 antigravity_ready=lambda: True)
        facts.refresh(claude_ids=[native])
        self.assertEqual(facts.following(), {ident})
        poison, good = str(n.home / 'never-complete'), str(n.project)
        deadline, stop, seen, failures = time.monotonic() + 30, threading.Event(), set(), []

        def write():
            try:
                with rollout.open('ab', buffering=0) as codex, transcript.open('ab', buffering=0) as claude:
                    for _ in range(1000):
                        if stop.is_set() or time.monotonic() > deadline:
                            return
                        codex.write(b'{"timestamp": "%s"}' % stamp(time.time() + 86400).encode())
                        claude.write(json.dumps(dict(type='user', cwd=poison)).encode())   # parses, unterminated
                        time.sleep(0.001)
                        codex.write(b', "torn": 1}\n')                                    # now a malformed line
                        claude.write(b', "torn": 1}\n')
                        codex.write(lines(dict(timestamp=stamp(time.time()), type='event_msg')))
                        claude.write(lines(dict(type='user', cwd=good)))
            except BaseException as error:
                failures.append(error)

        def refresh():
            try:
                for _ in range(1000):
                    if stop.is_set() or time.monotonic() > deadline:
                        return
                    facts.refresh(claude_ids=[native])
                    if ident not in facts.following():
                        failures.append('the busy Codex chat dropped out of reach')
                    seen.add(facts.agents()['c:' + native].get('cwd'))
            except BaseException as error:
                failures.append(error)
        threads = [threading.Thread(target=write), threading.Thread(target=refresh)]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join(max(0.0, deadline - time.monotonic()))
        stop.set()
        for thread in threads:
            thread.join(1)
        self.assertFalse(any(thread.is_alive() for thread in threads), 'both finished within 30 seconds')
        self.assertLess(time.monotonic(), deadline + 2)
        self.assertEqual(failures, [])
        self.assertEqual(seen, {good}, 'never a folder from an incomplete record, never none')


NATIVE_ID = str(uuid.UUID(int=1))


class DormancyTests(unittest.TestCase):
    @staticmethod
    def module_sources():
        root = PACKAGE / 'src' / 'duplum'
        sources = {}
        for path in root.rglob('*.py'):
            parts = path.relative_to(root).with_suffix('').parts
            if parts[-1] == '__init__':
                parts = parts[:-1]
            sources['.'.join(parts)] = path
        return sources

    def test_no_other_bridge_module_imports_it(self):
        """Every other bridge module is imported in a fresh child process; none of them may bring this one in."""
        names = sorted(self.module_sources().keys() - {'', 'native_discovery'})
        self.assertGreater(len(names), 40)
        code = ('import importlib, json, sys\n'
                'sys.path.insert(0, %r)\n'
                'imported = []\n'
                'for name in %r:\n'
                '    module = importlib.import_module("duplum." + name)\n'
                '    imported.append(module.__name__)\n'
                'print(json.dumps([imported, "duplum.native_discovery" in sys.modules]))\n'
                % (str(PACKAGE / 'src'), names))
        with tempfile.TemporaryDirectory(prefix='d1-child-') as home:
            env = {key: os.environ[key] for key in ('PATH', 'SYSTEMROOT', 'TERM') if key in os.environ}
            env.update(HOME=home, USERPROFILE=home)
            child = subprocess.run([sys.executable, '-I', '-S', '-B', '-c', code], cwd=home, env=env,
                                   capture_output=True, text=True, timeout=30)
        self.assertEqual(child.returncode, 0, child.stderr[-2000:])
        self.assertEqual(child.stderr, '')
        imported, discovery_loaded = json.loads(child.stdout)
        self.assertEqual(imported, ['duplum.' + name for name in names])
        self.assertFalse(discovery_loaded)

    def test_every_deferred_import_names_a_module_the_child_imports(self):
        """A deferred import inside a function only reaches a module the child above already imports, so calling it
        could import nothing new. A name built at run time from variables is outside what either test can see."""
        sources = self.module_sources()
        packages = {name for name, path in sources.items() if path.name == '__init__.py'}
        deferred = set()
        for source_name, path in sources.items():
            package = source_name if source_name in packages else source_name.rpartition('.')[0]
            package = 'duplum.' + package if package else 'duplum'
            for function in ast.walk(ast.parse(path.read_text(encoding='utf-8'))):
                if not isinstance(function, (ast.FunctionDef, ast.AsyncFunctionDef)):
                    continue
                for node in ast.walk(function):
                    if isinstance(node, ast.ImportFrom):
                        module = node.module or ''
                        if node.level:
                            module = resolve_name('.' * node.level + module, package)
                        if module == 'duplum' or module.startswith('duplum.'):
                            name = module.partition('.')[2]
                            if name in packages:
                                prefix = name + '.' if name else ''
                                deferred.update(prefix + alias.name for alias in node.names)
                            else:
                                deferred.add(name)
                    elif isinstance(node, ast.Import):
                        deferred.update(alias.name.removeprefix('duplum.') for alias in node.names
                                        if alias.name.startswith('duplum.'))
        self.assertGreater(len(deferred), 10)
        modules = sources.keys() - {'', 'native_discovery'}
        self.assertLessEqual(deferred, modules, sorted(deferred - modules))


if __name__ == '__main__':
    unittest.main()
