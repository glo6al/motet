"""D1.2: the host's frames taken in under a lease, and the one view the bridge reads, dormant. Fixture files only, in
a throwaway home, on injected clocks: no provider folder of the owner, no provider program, no socket."""
import copy
import os
from pathlib import Path
import runpy
import subprocess
import sys
import tempfile
import unittest
import uuid

PACKAGE = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(PACKAGE / 'src'))
from duplum import claude_delivery, discovery_interest as di, native_discovery as nd  # noqa: E402
Native = runpy.run_path(str(Path(__file__).with_name('test_native_discovery.py')))['Native']   # its fixture

ONE, TWO, THREE = (str(uuid.UUID(int=i)) for i in (1, 2, 3))
QUIET_6H = nd.quiet_reason(3600)


def frame(codex=None, claude=None, window=20):
    return {'version': 1, 'window_minutes': window, 'codex': dict(codex or {}), 'claude': dict(claude or {})}


class Clocks:
    def __init__(self):
        self.mono, self.wall = 100.0, 1_800_000_000.0

    def interest(self):
        return di.Interest(monotonic=lambda: self.mono, now=lambda: self.wall)


class ValidationTests(unittest.TestCase):
    def test_a_whole_frame_is_taken_as_it_is(self):
        good = frame({ONE: 'active', TWO: 'stale', THREE: 'excluded'},
                     {ONE: {'folder': '/fictional/project', 'excluded': False}, TWO: {'folder': None, 'excluded': True}})
        self.assertEqual(di.validate(copy.deepcopy(good)), good)

    def test_every_malformed_part_refuses_the_whole_frame(self):
        good = frame({ONE: 'active'}, {TWO: {'folder': '/fictional/project', 'excluded': False}})

        def changed(edit):
            bad = copy.deepcopy(good)
            edit(bad)
            return bad
        cases = {
            'a key missing': changed(lambda f: f.pop('claude')),
            'a key added': changed(lambda f: f.update(names=[])),
            'another version': changed(lambda f: f.update(version=2)),
            'a version that is a flag': changed(lambda f: f.update(version=True)),
            'a window that is a flag': changed(lambda f: f.update(window_minutes=True)),
            'a window of none': changed(lambda f: f.update(window_minutes=0)),
            'a window past a day': changed(lambda f: f.update(window_minutes=1441)),
            'a window as text': changed(lambda f: f.update(window_minutes='20')),
            'a window as a fraction': changed(lambda f: f.update(window_minutes=20.0)),
            'chats not a mapping': changed(lambda f: f.update(codex=[ONE])),
            'a verdict for a state': changed(lambda f: f['codex'].update({ONE: 'reachable'})),
            'an id in capitals': changed(lambda f: f['codex'].update({ONE.upper().replace('0', 'A'): 'active'})),
            'an id that is no UUID': changed(lambda f: f['codex'].update({'fictional': 'active'})),
            'an id with its provider prefix': changed(lambda f: f['codex'].update({'x:' + ONE: 'active'})),
            'a Claude fact missing': changed(lambda f: f['claude'][TWO].pop('excluded')),
            'a Claude fact added': changed(lambda f: f['claude'][TWO].update(project='/p')),
            'an exclusion as a number': changed(lambda f: f['claude'][TWO].update(excluded=0)),
            'an empty folder': changed(lambda f: f['claude'][TWO].update(folder='')),
            'a folder past its cap': changed(lambda f: f['claude'][TWO].update(folder='/' + 'f' * di.FOLDER_MAX)),
            'a folder that is not text': changed(lambda f: f['claude'][TWO].update(folder=5)),
            'over a thousand chats': frame({str(uuid.UUID(int=i)): 'active' for i in range(di.MAX_CHATS + 1)}),
            'over the byte limit': frame(claude={str(uuid.UUID(int=i)): {'folder': '/' + 'f' * 300, 'excluded': False}
                                                 for i in range(di.MAX_CHATS)}),
        }
        for why, bad in cases.items():
            with self.subTest(why):
                with self.assertRaises(di.Invalid):
                    di.validate(bad)
        self.assertEqual(len(frame({str(uuid.UUID(int=i)): 'active' for i in range(di.MAX_CHATS)})['codex']),
                         di.MAX_CHATS)
        di.validate(frame({str(uuid.UUID(int=i)): 'active' for i in range(di.MAX_CHATS)}))   # exactly the bound


class LeaseTests(unittest.TestCase):
    def setUp(self):
        self.c = Clocks()
        self.interest = self.c.interest()
        self.f = frame({ONE: 'active'})

    def live(self):
        return self.interest.current()[0]

    def test_no_frame_no_lease(self):
        self.assertEqual(self.interest.current(), (None, None))

    def test_a_frame_lasts_ten_seconds_from_its_challenge_on_both_clocks(self):
        issued_wall = self.c.wall
        self.c.mono += 2
        self.assertTrue(self.interest.accept(self.f, 100.0, issued_wall))   # its challenge was issued 2 s ago
        self.c.mono = 109.999
        self.assertIsNotNone(self.live())
        self.c.mono = 110.0
        self.assertIsNone(self.live(), 'gone at the first expired instant')
        self.c.mono, self.c.wall = 105.0, issued_wall + di.LEASE - 0.001
        self.assertIsNotNone(self.live(), 'both clocks inside again')
        self.c.wall = issued_wall + di.LEASE              # the monotonic clock stopped during sleep; the wall did not
        self.assertIsNone(self.live(), 'a sleep cannot stretch the lease')

    def test_a_late_frame_never_renews_or_replaces_a_newer_one(self):
        self.assertTrue(self.interest.accept(self.f, 100.0, self.c.wall))
        older = frame({TWO: 'active'})
        self.assertFalse(self.interest.accept(older, 100.0, self.c.wall), 'the same challenge again')
        self.assertFalse(self.interest.accept(older, 99.0, self.c.wall), 'an older challenge')
        self.assertEqual(self.live()['codex'], {ONE: 'active'})
        self.c.mono = 109.999
        self.assertFalse(self.interest.accept(frame({ONE: 'active'}), 99.5, self.c.wall))
        self.c.mono = 110.0
        self.assertIsNone(self.live(), 'nothing extended it')

    def test_a_frame_whose_lease_is_over_or_not_begun_is_refused(self):
        self.c.mono = 120.0
        self.assertFalse(self.interest.accept(self.f, 110.0, self.c.wall), 'over before it arrived')
        self.assertFalse(self.interest.accept(self.f, 121.0, self.c.wall), 'a challenge not yet issued')
        self.assertFalse(self.interest.accept(self.f, 119.0, self.c.wall - 10), 'over on the wall clock')
        self.assertEqual(self.interest.current(), (None, None))

    def test_a_refused_frame_changes_nothing(self):
        self.assertTrue(self.interest.accept(self.f, 100.0, self.c.wall))
        self.c.mono = 105.0
        self.assertFalse(self.interest.accept(dict(self.f, version=2), 105.0, self.c.wall))
        self.c.mono = 109.999
        self.assertEqual(self.live()['codex'], {ONE: 'active'})
        self.c.mono = 110.0
        self.assertIsNone(self.live(), 'a refused frame neither replaced nor extended the last one')

    def test_a_newer_frame_replaces_the_whole_frame(self):
        self.assertTrue(self.interest.accept(frame({ONE: 'active', TWO: 'stale'}), 100.0, self.c.wall))
        self.c.mono = 101.0
        self.assertTrue(self.interest.accept(frame({THREE: 'active'}), 101.0, self.c.wall))
        self.assertEqual(self.live()['codex'], {THREE: 'active'}, 'a chat left out is gone, not kept')

    def test_a_clean_close_ends_the_lease_and_no_older_frame_comes_back(self):
        self.assertTrue(self.interest.accept(self.f, 100.0, self.c.wall))
        self.interest.end()
        self.assertEqual(self.interest.current(), (None, None))
        self.assertFalse(self.interest.accept(self.f, 99.0, self.c.wall))

    def test_a_run_of_frames_is_counted_only_after_a_gap(self):
        self.assertTrue(self.interest.accept(self.f, 100.0, self.c.wall))
        first = self.interest.current()[1]
        self.c.mono = 101.0
        self.assertTrue(self.interest.accept(self.f, 101.0, self.c.wall))
        self.assertEqual(self.interest.current()[1], first, 'no gap: the same run')
        self.c.mono = 112.0
        self.assertTrue(self.interest.accept(self.f, 112.0, self.c.wall))
        self.assertEqual(self.interest.current()[1], first + 1)
        self.interest.end()
        self.c.mono = 113.0
        self.assertTrue(self.interest.accept(self.f, 113.0, self.c.wall))
        self.assertEqual(self.interest.current()[1], first + 2)


class ViewTests(unittest.TestCase):
    def setUp(self):
        self.n = Native(self)
        self.c = Clocks()
        self.interest = self.c.interest()
        self.facts = self.n.facts()
        self.view = di.DiscoveryView(self.facts, self.interest)

    def send(self, codex=None, claude=None, window=20):
        self.c.mono += 1
        self.assertTrue(self.interest.accept(frame(codex, claude, window), self.c.mono, self.c.wall))

    def lapse(self):
        self.c.mono += di.LEASE

    def rows(self):
        return {key: value for key, value in self.view.snapshot().items() if key.startswith('x:')}

    def test_with_no_frame_the_view_is_the_bridges_own_rule(self):
        ident, _ = self.n.rollout(file_age=10, record_age=10)
        self.view.refresh()
        self.assertEqual(self.view.snapshot(), self.facts.snapshot())
        self.assertEqual(self.view.agents(), self.facts.agents())
        self.assertIn('x:' + ident, self.view.snapshot())

    def test_a_live_frame_decides_with_the_bridges_own_transports(self):
        self.send({ONE: 'active', TWO: 'stale', THREE: 'excluded'})
        self.view.refresh()
        self.assertEqual(self.rows(), {'x:' + ONE: dict(capability='reachable', reason=''),
                                       'x:' + TWO: dict(capability='unverified', reason=di.CODEX_PROCESS_UNREADABLE)})
        self.assertTrue(self.view.snapshot()['__codex_transport__']['outside_room'])
        self.n.desktop = False
        self.facts._sampled = None                        # the next refresh samples the desktop again
        self.view.refresh()
        self.assertEqual(self.rows(), {'x:' + ONE: dict(capability='unavailable', reason=nd.TRANSPORT_DOWN)})
        self.assertEqual(self.view.snapshot()['__codex_transport__'],
                         dict(capability='unavailable', reason=nd.TRANSPORT_REQUIRED))

    def test_opening_the_host_keeps_what_the_bridge_already_followed(self):
        kept, _ = self.n.rollout(file_age=10, record_age=10)
        excluded, _ = self.n.rollout(file_age=10, record_age=10)
        stale, _ = self.n.rollout(file_age=10, record_age=10)
        self.view.refresh()
        self.assertEqual(self.facts.following(), {kept, excluded, stale})
        self.send({excluded: 'excluded', stale: 'stale'})  # a host just opened: its scan has not followed `kept`
        self.assertEqual(self.rows(), {'x:' + kept: dict(capability='reachable', reason=''),
                                       'x:' + stale: dict(capability='unverified', reason=di.CODEX_PROCESS_UNREADABLE)})
        later, _ = self.n.rollout(file_age=10, record_age=10)
        self.send({excluded: 'excluded', stale: 'stale'})
        self.view.refresh()
        self.assertIn(later, self.facts.following())
        self.assertNotIn('x:' + later, self.rows(), 'started while frames are live: the host offers it, not the bridge')
        self.send({excluded: 'excluded', stale: 'stale'})
        self.assertNotIn('x:' + later, self.rows(), 'nor after the next frame of the same run')
        os.utime(self.facts._follow[kept][0], (self.n.wall - 7201,) * 2)
        self.send({excluded: 'excluded', stale: 'stale'})
        self.view.refresh()
        self.assertNotIn('x:' + kept, self.rows(), 'kept only while its own clock keeps it')

    def test_closing_the_host_drops_nothing_it_followed_inside_the_clock(self):
        quiet, quiet_path = self.n.rollout(file_age=3600, record_age=3600)    # the host has followed it an hour
        pinned, _ = self.n.rollout(file_age=7300, record_age=7300)             # the host keeps it by a page pin
        self.view.refresh()
        self.assertEqual(self.facts.following(), set(), 'too quiet for the bridge to start')
        for _ in range(3):
            self.send({quiet: 'active', pinned: 'active'})
            self.view.refresh()
        self.assertEqual(self.facts.following(), {quiet}, 'taken in inside the 120-minute clock only')
        self.lapse()
        self.view.refresh()
        self.assertEqual(set(self.rows()), {'x:' + quiet}, 'the host closed: the quiet chat is still reachable')
        self.assertNotIn('x:' + pinned, self.view.snapshot(), 'a pinned chat past two hours is the accepted P limit')

    def test_the_frames_window_is_the_bridges_while_live(self):
        self.send(window=60)
        self.view.refresh()
        self.assertEqual(self.facts.window, 3600)
        self.assertEqual(self.view.snapshot()['__codex_transport__']['reason'], nd.quiet_reason(3600))
        self.assertIn('6 hours', self.view.snapshot()['__codex_transport__']['reason'])
        self.lapse()
        self.view.refresh()
        self.assertEqual(self.facts.window, 1200)
        self.assertEqual(self.view.snapshot()['__codex_transport__']['reason'], nd.quiet_reason(1200))

    def test_the_view_turns_at_the_first_expired_instant_both_ways(self):
        ident, _ = self.n.rollout(file_age=3600, record_age=3600)
        self.view.refresh()
        self.send({ident: 'active'})
        self.assertIn('x:' + ident, self.rows())
        self.c.mono += di.LEASE - 0.001
        self.assertIn('x:' + ident, self.rows())
        self.c.mono += 0.001
        self.assertNotIn('x:' + ident, self.rows(), 'no refresh needed: the bridge rule at once')
        self.send({ident: 'active'})
        self.assertIn('x:' + ident, self.rows(), 'and back with the next live frame')

    def test_claude_facts_come_from_the_frame_while_live(self):
        ident, path = self.n.transcript(str(uuid.UUID(int=9)))
        project = str(self.n.project)
        self.send(claude={ident: {'folder': project, 'excluded': False}, ONE: {'folder': None, 'excluded': False},
                          TWO: {'folder': project, 'excluded': True}})
        agents = self.view.agents()
        self.assertEqual(agents['c:' + ident], {'runtime': 'Claude', 'cwd': project})
        self.assertNotIn('c:' + THREE, agents, 'absent from the frame: no stage veto, as today')
        for aid, refused in (('c:' + ident, False), ('c:' + ONE, True), ('c:' + TWO, True)):
            item = agents[aid]
            self.assertEqual(not (claude_delivery.local_parent(aid, item)
                                  and claude_delivery.within_project(item.get('cwd'), project)), refused, aid)

    def test_a_claude_veto_is_at_most_one_lease_old(self):
        """The admitted difference at the final claim: through frames, the stage's veto is at most LEASE seconds
        old; from then on the bridge's own native folder decides."""
        ident, path = self.n.transcript(str(uuid.UUID(int=9)))
        self.n.folder(path, self.n.home / 'elsewhere')    # the chat is working outside its project now
        self.send(claude={ident: {'folder': str(self.n.project), 'excluded': False}})
        self.view.refresh(claude_ids=[ident])
        self.c.mono += di.LEASE - 0.001
        self.assertEqual(self.view.agents()['c:' + ident]['cwd'], str(self.n.project), 'the last frame, still live')
        self.c.mono += 0.001
        self.assertEqual(self.view.agents()['c:' + ident]['cwd'], str(self.n.home / 'elsewhere'),
                         'its lease over: the native folder decides')


class DormancyTests(unittest.TestCase):
    def test_no_other_bridge_module_imports_the_discovery_modules(self):
        """Every other bridge module is imported in a fresh child process; none brings in either dormant module."""
        dormant = ('native_discovery', 'discovery_interest')
        names = sorted(p.stem for p in (PACKAGE / 'src' / 'duplum').glob('*.py')
                       if p.stem not in dormant + ('__main__', '__init__'))
        code = ('import importlib, sys\n'
                'sys.path.insert(0, %r)\n'
                'for name in %r:\n'
                '    importlib.import_module("duplum." + name)\n'
                'print(len(%r), *sorted(m for m in %r if "duplum." + m in sys.modules))\n'
                % (str(PACKAGE / 'src'), names, names, dormant))
        with tempfile.TemporaryDirectory(prefix='d1-child-') as home:
            child = subprocess.run([sys.executable, '-I', '-S', '-c', code], capture_output=True, text=True,
                                   timeout=60, env=dict({'PATH': os.environ.get('PATH', ''), 'HOME': home},
                                   **{k: os.environ[k] for k in ('SYSTEMROOT',) if k in os.environ}))
        self.assertEqual(child.returncode, 0, child.stderr[-2000:])
        self.assertEqual(child.stdout.split(), [str(len(names))], 'every module imported; neither dormant one')


if __name__ == '__main__':
    unittest.main()
