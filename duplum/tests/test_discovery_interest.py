"""D1.2: the host's frames taken in under a lease, and the one view the bridge reads, dormant. Fixture files only, in
a throwaway home, on injected clocks: no provider folder of the owner, no provider program, no socket."""
import copy
import json
import os
from pathlib import Path
import runpy
import subprocess
import sys
import tempfile
import unittest
from unittest import mock
import uuid

PACKAGE = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(PACKAGE / 'src'))
from duplum import claude_delivery, discovery_interest as di, native_discovery as nd  # noqa: E402
_fixture = runpy.run_path(str(Path(__file__).with_name('test_native_discovery.py')))
Native, stamp, lines = _fixture['Native'], _fixture['stamp'], _fixture['lines']

ONE, TWO, THREE = (str(uuid.UUID(int=i)) for i in (1, 2, 3))


def frame(codex=None, claude=None, window=20):
    return {'version': 1, 'window_minutes': window, 'codex': dict(codex or {}), 'claude': dict(claude or {})}


def wire(value):
    return json.dumps(value).encode('utf-8')


class Clocks:
    def __init__(self):
        self.mono, self.wall = 100.0, 1_800_000_000.0

    def interest(self):
        return di.Interest(monotonic=lambda: self.mono, now=lambda: self.wall)


def send(interest, value):
    return interest.accept(wire(value), interest.issue())


class ValidationTests(unittest.TestCase):
    def test_a_whole_frame_is_taken_as_it_is(self):
        good = frame({ONE: 'active', TWO: 'stale', THREE: 'excluded'},
                     {ONE: {'folder': '/fictional/project', 'excluded': False}, TWO: {'folder': None, 'excluded': True}})
        self.assertEqual(di.validate(copy.deepcopy(good)), good)

    def test_any_window_the_host_runs_with_is_taken(self):
        for window in (1441, 0, -5, 10 ** 9, -10 ** 9):
            with self.subTest(window=window):
                self.assertEqual(di.validate(frame(window=window))['window_minutes'], window)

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
            'a window past the parsing bound': changed(lambda f: f.update(window_minutes=10 ** 9 + 1)),
            'a window as text': changed(lambda f: f.update(window_minutes='20')),
            'a window as a fraction': changed(lambda f: f.update(window_minutes=20.0)),
            'chats not a mapping': changed(lambda f: f.update(codex=[ONE])),
            'a verdict for a state': changed(lambda f: f['codex'].update({ONE: 'reachable'})),
            'a state that is a list': changed(lambda f: f['codex'].update({ONE: []})),
            'a state that is a mapping': changed(lambda f: f['codex'].update({ONE: {}})),
            'an id in capitals': changed(lambda f: f['codex'].update({ONE.upper().replace('0', 'A'): 'active'})),
            'an id that is no UUID': changed(lambda f: f['codex'].update({'fictional': 'active'})),
            'an id with its provider prefix': changed(lambda f: f['codex'].update({'x:' + ONE: 'active'})),
            'a Claude fact missing': changed(lambda f: f['claude'][TWO].pop('excluded')),
            'a Claude fact added': changed(lambda f: f['claude'][TWO].update(project='/p')),
            'a Claude fact that is a list': changed(lambda f: f['claude'].update({TWO: []})),
            'an exclusion as a number': changed(lambda f: f['claude'][TWO].update(excluded=0)),
            'an empty folder': changed(lambda f: f['claude'][TWO].update(folder='')),
            'a folder past its cap': changed(lambda f: f['claude'][TWO].update(folder='/' + 'f' * di.FOLDER_MAX)),
            'a folder that is not text': changed(lambda f: f['claude'][TWO].update(folder=5)),
            'a folder with an unpaired surrogate': changed(lambda f: f['claude'][TWO].update(folder='/f\ud800')),
            'over a thousand chats': frame({str(uuid.UUID(int=i)): 'active' for i in range(di.MAX_CHATS + 1)}),
        }
        for why, bad in cases.items():
            with self.subTest(why):
                with self.assertRaises(di.Invalid):
                    di.validate(bad)
        di.validate(frame({str(uuid.UUID(int=i)): 'active' for i in range(di.MAX_CHATS)}))   # exactly the bound


class DecodingTests(unittest.TestCase):
    def test_the_decoding_is_the_owner_channels(self):
        from duplum import service_owner
        for raw in (wire(frame()), b'{"a": 1, "a": 2}', b'[' * 130_000 + b']' * 130_000, b'[NaN]', b'[Infinity]',
                    b'\xff', b'{'):
            with self.subTest(raw=raw[:20]):
                def answer(decoder):
                    try:
                        return 'ok', decoder(raw)
                    except ValueError:
                        return 'refused', None
                self.assertEqual(answer(di.decode), answer(service_owner._decode))


class ChallengeTests(unittest.TestCase):
    def setUp(self):
        self.c = Clocks()
        self.interest = self.c.interest()
        self.assertTrue(send(self.interest, frame({ONE: 'active'})))
        self.stored = self.interest.current()

    def unchanged(self):
        self.assertEqual(self.interest.current(), self.stored)

    def test_only_an_answer_to_the_newest_challenge_is_taken_and_only_once(self):
        a = self.interest.issue()
        b = self.interest.issue()
        self.assertFalse(self.interest.accept(wire(frame({TWO: 'active'})), a), 'issue A, issue B, deliver A')
        self.unchanged()
        self.assertFalse(self.interest.accept(wire(frame({TWO: 'active'})), None), 'no token')
        self.assertFalse(self.interest.accept(wire(frame({TWO: 'active'})), 'f' * 64), 'a token never issued')
        self.unchanged()
        self.assertTrue(self.interest.accept(wire(frame({TWO: 'active'})), b))
        self.assertFalse(self.interest.accept(wire(frame({THREE: 'active'})), b), 'a second answer to it')
        self.assertEqual(dict(self.interest.current()[0]['codex']), {TWO: 'active'})
        c = self.interest.issue()
        self.assertFalse(self.interest.accept(b'{"not": "a frame"}', c))
        self.assertFalse(self.interest.accept(wire(frame({THREE: 'active'})), c), 'a refused answer spends it too')

    def test_a_challenge_superseded_while_its_answer_is_read_is_refused(self):
        token = self.interest.issue()
        decode = di.decode

        def superseded(raw):
            self.interest.issue()                         # a newer challenge, issued while this answer is decoded
            return decode(raw)
        with mock.patch.object(di, 'decode', side_effect=superseded):
            self.assertFalse(self.interest.accept(wire(frame({TWO: 'active'})), token))
        self.unchanged()

    def test_an_answer_after_its_lease_is_refused(self):
        token = self.interest.issue()
        self.c.mono += di.LEASE
        self.assertFalse(self.interest.accept(wire(frame({TWO: 'active'})), token))

    def test_input_is_bounded_before_it_is_decoded_and_nothing_raises(self):
        with mock.patch.object(di, 'strict_json', side_effect=AssertionError('decoded')) as decode:
            self.assertFalse(self.interest.accept(b' ' * (di.MAX_BYTES + 1), self.interest.issue()))
            self.assertFalse(self.interest.accept(wire(frame()).decode(), self.interest.issue()), 'not bytes')
            decode.assert_not_called()
        bad = {
            'a state that is a list': wire(frame()).replace(b'"codex": {}', b'"codex": {"%s": []}' % ONE.encode()),
            'a state that is a mapping': wire(frame()).replace(b'"codex": {}', b'"codex": {"%s": {}}' % ONE.encode()),
            'an unpaired surrogate': wire(frame(claude={TWO: {'folder': '/f\ud800', 'excluded': False}})),
            'repeated keys': b'{"version": 1, "version": 1, "window_minutes": 20, "codex": {}, "claude": {}}',
            'deep nesting': b'[' * 130_000 + b']' * 130_000,
            'a number that is not finite': b'{"version": 1, "window_minutes": NaN, "codex": {}, "claude": {}}',
            'bytes that are not UTF-8': b'\xff\xfe',
            'not JSON': b'{',
        }
        for why, raw in bad.items():
            with self.subTest(why):
                self.assertLessEqual(len(raw), di.MAX_BYTES)
                self.assertFalse(self.interest.accept(raw, self.interest.issue()))
                self.unchanged()

    def test_no_holder_can_change_the_stored_frame(self):
        held, _, _ = self.interest.current()
        for change in (lambda: held['codex'].update({ONE: 'excluded'}), lambda: held.pop('codex'),
                       lambda: held.__setitem__('window_minutes', 1)):
            with self.assertRaises((TypeError, AttributeError)):
                change()
        self.assertTrue(send(self.interest, frame(claude={TWO: {'folder': '/p', 'excluded': True}})))
        with self.assertRaises(TypeError):
            self.interest.current()[0]['claude'][TWO]['excluded'] = False
        self.assertIs(self.interest.current()[0]['claude'][TWO]['excluded'], True)


class LeaseTests(unittest.TestCase):
    def setUp(self):
        self.c = Clocks()
        self.interest = self.c.interest()
        self.f = frame({ONE: 'active'})

    def live(self):
        return self.interest.current()[0]

    def test_no_frame_no_lease(self):
        self.assertEqual(self.interest.current(), (None, None, None))

    def test_a_frame_lasts_ten_seconds_from_its_challenge_on_both_clocks(self):
        token = self.interest.issue()
        self.c.mono += 2
        self.assertTrue(self.interest.accept(wire(self.f), token))   # its challenge was issued 2 s ago
        self.c.mono = 109.999
        self.assertIsNotNone(self.live())
        self.c.mono = 110.0
        self.assertIsNone(self.live(), 'gone at the first expired instant')

    def test_expiry_on_either_clock_is_final_once_seen(self):
        for clock in ('mono', 'wall'):
            with self.subTest(clock=clock):
                c = Clocks()
                interest = c.interest()
                self.assertTrue(send(interest, self.f))
                setattr(c, clock, getattr(c, clock) + di.LEASE)
                self.assertEqual(interest.current(), (None, None, None))
                c.mono, c.wall = 100.0, 1_800_000_000.0           # both clocks set back inside the lease
                self.assertEqual(interest.current(), (None, None, None), 'a clock set back never revives it')

    def test_a_wall_clock_set_back_before_the_challenge_ends_the_lease(self):
        self.assertTrue(send(self.interest, self.f))
        self.c.wall -= 1
        self.assertEqual(self.interest.current(), (None, None, None))
        self.c.wall += 1
        self.assertEqual(self.interest.current(), (None, None, None))

    def test_a_newer_frame_replaces_the_whole_frame(self):
        self.assertTrue(send(self.interest, frame({ONE: 'active', TWO: 'stale'})))
        first = self.interest.current()[1]
        self.c.mono += 1
        self.assertTrue(send(self.interest, frame({THREE: 'active'})))
        self.assertEqual(dict(self.live()['codex']), {THREE: 'active'}, 'a chat left out is gone, not kept')
        self.assertFalse(self.interest.is_current(first))

    def test_a_clean_close_ends_the_lease(self):
        self.assertTrue(send(self.interest, self.f))
        self.interest.end()
        self.assertEqual(self.interest.current(), (None, None, None))

    def test_a_run_of_frames_is_counted_only_after_a_gap(self):
        self.assertTrue(send(self.interest, self.f))
        first = self.interest.current()[2]
        self.c.mono += 1
        self.assertTrue(send(self.interest, self.f))
        self.assertEqual(self.interest.current()[2], first, 'no gap: the same run')
        self.c.mono += di.LEASE                           # lapsed, and not yet read
        self.assertTrue(send(self.interest, self.f))
        self.assertEqual(self.interest.current()[2], first + 1)
        self.interest.end()
        self.assertTrue(send(self.interest, self.f))
        self.assertEqual(self.interest.current()[2], first + 2)


class ViewTests(unittest.TestCase):
    def setUp(self):
        self.n = Native(self)
        self.c = Clocks()
        self.interest = self.c.interest()
        self.facts = self.n.facts()
        self.view = di.DiscoveryView(self.facts, self.interest)

    def send(self, codex=None, claude=None, window=20):
        self.c.mono += 1
        self.assertTrue(send(self.interest, frame(codex, claude, window)))

    def lapse(self):
        self.c.mono += di.LEASE

    def rows(self):
        return {key: value for key, value in self.view.snapshot().items() if key.startswith('x:')}

    def test_with_no_frame_the_view_is_the_bridges_own_rule(self):
        ident, _ = self.n.rollout(file_age=10, record_age=10)
        self.view.refresh()
        self.assertEqual(self.view.snapshot(), self.facts.snapshot())
        self.assertIsNone(self.view.snapshot().frame)
        self.assertEqual(self.view.agents(), self.facts.agents())
        self.assertIn('x:' + ident, self.view.snapshot())

    def test_a_live_frame_decides_with_the_bridges_own_transports(self):
        self.send({ONE: 'active', TWO: 'stale', THREE: 'excluded'})
        self.view.refresh()
        self.assertEqual(self.rows(), {'x:' + ONE: dict(capability='reachable', reason=''),
                                       'x:' + TWO: dict(capability='unverified', reason=di.CODEX_PROCESS_UNREADABLE)})
        self.assertEqual(self.view.snapshot().frame, self.interest.current()[1])
        self.assertTrue(self.view.snapshot()['__codex_transport__']['outside_room'])
        self.n.desktop = False
        self.facts._sampled = None                        # the next refresh samples the desktop again
        self.view.refresh()
        self.assertEqual(self.rows(), {'x:' + ONE: dict(capability='unavailable', reason=nd.TRANSPORT_DOWN)})
        self.assertEqual(self.view.snapshot()['__codex_transport__'],
                         dict(capability='unavailable', reason=nd.TRANSPORT_REQUIRED))

    def test_opening_the_host_keeps_what_the_bridge_already_followed(self):
        kept, kept_path = self.n.rollout(file_age=10, record_age=10)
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
        self.n.wall += 7200 - 10 + 1                      # its own 120-minute clock ends, with no refresh between
        self.send({excluded: 'excluded', stale: 'stale'})
        self.assertNotIn('x:' + kept, self.rows(), 'kept only while its own clock keeps it, read at read time')

    def test_a_carried_id_with_another_rollout_inherits_nothing(self):
        """The resumed or replaced rollout (ruling 3): carried as (id, rollout), never as an id alone."""
        ident, path = self.n.rollout(file_age=10, record_age=10)
        self.view.refresh()
        self.send()
        self.assertIn('x:' + ident, self.rows(), 'carried')
        self.n.replace(path, path.read_bytes() + lines(dict(timestamp=stamp(self.n.wall), type='event_msg')), 0)
        for _ in range(2):                                # let go, then started anew by the bridge's own rule
            self.send()
            self.view.refresh()
        self.assertIn(ident, self.facts.following(), 'the bridge follows the new rollout on its own')
        self.assertNotIn('x:' + ident, self.rows(), 'a later start under the same id with another rollout')

    def test_closing_the_host_drops_nothing_it_followed_inside_the_clock(self):
        quiet, _ = self.n.rollout(file_age=3600, record_age=3600)              # the host has followed it an hour
        pinned, _ = self.n.rollout(file_age=7300, record_age=7300)             # the host keeps it by a page pin
        self.view.refresh()
        self.assertEqual(self.facts.following(), set(), 'too quiet for the bridge to start')
        for _ in range(3):
            self.send({quiet: 'active', pinned: 'active'})
            self.view.refresh()
        self.assertEqual(self.facts.following(), {quiet}, 'adopted inside the 120-minute clock only')
        self.lapse()
        self.assertEqual(set(self.rows()), {'x:' + quiet}, 'the host closed: the quiet chat is still reachable')
        self.assertNotIn('x:' + pinned, self.view.snapshot(), 'a pinned chat past two hours is the accepted P limit')
        self.n.wall += 3601                               # its own clock ends, with no refresh between
        self.assertEqual(self.rows(), {}, "after the lease, the bridge's own clocks at read time")

    def test_a_file_the_bridges_rule_refused_is_not_adopted_until_it_starts_anew(self):
        """A followed rollout shortened under the frame's word 'active' (ruling 3 and the resumed-rollout fixture)."""
        ident, path = self.n.rollout(file_age=10, record_age=10)
        self.view.refresh()
        self.assertIn(ident, self.facts.following())
        with path.open('r+b') as cut:
            cut.truncate(path.stat().st_size - 1)
        os.utime(path, (self.n.wall - 10,) * 2)           # cut short, and otherwise as fresh as before
        for _ in range(3):
            self.send({ident: 'active'})
            self.view.refresh()
            self.assertNotIn(ident, self.facts.following(), "refused: not adopted on the frame's word")
        self.n.replace(path, path.read_bytes() + b'\n' + lines(dict(timestamp=stamp(self.n.wall), type='event_msg')), 0)
        self.view.refresh()
        self.assertIn(ident, self.facts.following(), 'its own rule started it anew')
        os.utime(path, (self.n.wall - 7300,) * 2)
        self.view.refresh()
        self.assertNotIn(ident, self.facts.following(), 'let go by its clock, not refused')
        os.utime(path, (self.n.wall - 3600,) * 2)
        self.send({ident: 'active'})
        self.view.refresh()
        self.assertIn(ident, self.facts.following(), 'accepted anew, it can be adopted again')

    def test_a_file_without_the_root_header_proof_is_never_adopted(self):
        child, _ = self.n.rollout(file_age=3600, record_age=3600, child=True, index=False)
        root, _ = self.n.rollout(file_age=3600, record_age=3600, index=False)
        for _ in range(2):
            self.send({child: 'active', root: 'active'})
            self.view.refresh()
        self.assertEqual(self.facts.following(), {root}, 'no index: adopted only with the root-header proof')

    def test_adoption_reads_within_the_refresh_budget_and_resumes(self):
        ident, path = self.n.rollout(file_age=3600, record_age=3600)
        self.send({ident: 'active'})
        with mock.patch.object(nd, 'SCAN_SECONDS', 0):
            self.assertFalse(self.view.refresh(), 'no time: checked before the open, nothing adopted')
        self.assertNotIn(ident, self.facts.following())
        self.view.refresh()
        self.assertIn(ident, self.facts.following())

    def test_an_adoption_begun_under_a_frame_that_lapses_during_it_is_discarded(self):
        ident, _ = self.n.rollout(file_age=3600, record_age=3600)
        self.send({ident: 'active'})
        opened = nd.codex_transcript.open_regular

        def lapsing(root, target):
            self.lapse()                                  # the frame lapses while the adoption reads
            return opened(root, target)
        with mock.patch.object(nd.codex_transcript, 'open_regular', side_effect=lapsing):
            self.view.refresh()
        self.assertNotIn(ident, self.facts.following())

    def test_a_read_that_straddles_expiry_gives_the_bridges_own_answer(self):
        ident, _ = self.n.rollout(file_age=10, record_age=10)
        self.view.refresh()
        self.send({ident: 'excluded'}, {ONE: {'folder': '/fictional', 'excluded': True}})
        self.assertNotIn('x:' + ident, self.rows())
        for name, read, expected in (('live_snapshot', self.view.snapshot, self.facts.snapshot()),
                                     ('live_agents', self.view.agents, self.facts.agents())):
            with self.subTest(name):
                built = getattr(di, name)

                def lapsing(*args):
                    result = built(*args)
                    self.lapse()                          # the frame lapses between its read and the return
                    return result
                with mock.patch.object(di, name, side_effect=lapsing):
                    answer = read()
                self.assertIsNone(answer.frame)
                self.assertEqual(dict(answer), expected)
                self.send({ident: 'excluded'}, {ONE: {'folder': '/fictional', 'excluded': True}})

    def test_claude_facts_held_past_the_lapse_read_the_bridges_own(self):
        """The Claude service holds its facts through a poll (claude_delivery.py, poll: evaluated once, read when
        it decides the claim); read after the frame lapsed, they are the bridge's own."""
        ident, path = self.n.transcript(str(uuid.UUID(int=9)))
        self.send(claude={ident: {'folder': str(self.n.project), 'excluded': True}})
        self.view.refresh(claude_ids=[ident])
        held = self.view.agents()
        self.assertEqual(held['c:' + ident], {'runtime': 'Claude', 'cwd': str(self.n.project), 'sub': True})
        self.lapse()
        own = self.facts.agents()
        self.assertEqual((held.get('c:' + ident), held['c:' + ident], 'c:' + ident in held, dict(held), len(held)),
                         (own['c:' + ident], own['c:' + ident], True, own, len(own)))
        self.assertIsNone(held.frame)

    def test_the_frames_window_governs_only_its_own_answers(self):
        self.send(window=60)
        self.view.refresh()
        self.assertEqual(self.facts.window, 1200, "the bridge's own clocks are never the frame's")
        self.assertEqual(self.view.snapshot()['__codex_transport__']['reason'], nd.quiet_reason(3600))
        self.lapse()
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
