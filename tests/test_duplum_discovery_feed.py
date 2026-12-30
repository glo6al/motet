#!/usr/bin/env python3
"""D1.2: every D0 row through the host's frames and the bridge's lease, against today's answers, and every decision
when its frame lapses during it.

The host's real watcher builds the stage as in D0. For each frame the bridge issues a challenge, the host builds the
frame from its stage (src/discovery_observation.py) and answers it, and the bridge takes it in under its lease and
reads its one view (duplum/discovery_interest.py) over its own provider facts (duplum/native_discovery.py). The real
directory (FrameDirectory) and the Claude service read that view in place of the stage.

The matrix: the four outcomes D0 pins (listing, strict resolution, admission, claim or dispatch) must be today's for
every row, except where a ruling names the difference: a host still warming up sends no frame (ruled B1), so the
bridge's own rule answers there. In it the host answers again whenever the stage is read, as a host publishing about
once a second does. The handover: each decision run with its frame live throughout, with its frame lapsing during
it, and with no frame at all; a lapsing frame must give the no-frame answer (RULING-duplum-discovery-d1b-1, point
1). Fixture records only: no provider program, socket or real folder.
"""
from contextlib import ExitStack
from itertools import product
import sys
import unittest
from unittest.mock import patch
import uuid

from discovery_comparison_fixtures import Fixture, NATIVE, OTHER, prohibit_io
import test_duplum_discovery_comparison as d0

import discovery_observation
from duplum import claude_delivery, discovery_interest, native_discovery


class FeedFixture(Fixture):
    """D0's fixture with the stage reaching the bridge only through frames, and the real FrameDirectory."""

    def __init__(self, case, stack, republish=True):
        super().__init__(case, stack)
        self.clock, self.frames, self.republish, self.lapse_next = 1000.0, 0, republish, False
        self.interest = discovery_interest.Interest(monotonic=lambda: self.clock, now=lambda: self.wall)
        store = self.store
        receiver = store.antigravity
        self.facts = native_discovery.ProviderFacts(
            str(self.codex_root), str(self.sessions), str(self.claude_root),
            transport_ready=lambda: ((store.available if store.codex_available is None else store.codex_available)
                                     and not store.worker_failed),
            desktop_running=self.desktop_running,
            antigravity_ready=lambda: (receiver is not None and not store.worker_failed
                                       and receiver.status().get('ready') is True),
            now=lambda: self.wall, monotonic=lambda: self.mono)
        self.view = discovery_interest.DiscoveryView(self.facts, self.interest)
        self.rows = {None: {}, 'live': {}}
        self.directory = discovery_interest.FrameDirectory(
            str(self.codex_root), str(self.claude_root), policy=self.policy, now=lambda: self.wall,
            codex_sessions=str(self.sessions), antigravity_home=str(self.home), cache_seconds=0,
            view=self.view, live_snapshot=self.compose)
        store.shared.directory = self.directory
        call = store.mods.call

        def through_the_view(method, data, token='', agents=None, port=None):
            return call(method, data, token=token, agents=None if agents is None else self.agents, port=port)
        stack.enter_context(patch.object(store.mods, 'call', through_the_view))

    def publish(self):
        """The bridge issues a challenge; the host builds its frame from its stage then and answers it."""
        self.clock += 0.001
        token = self.interest.issue()
        raw = discovery_observation.wire(dict(self.stage), scan_ready=self.scan['ready'], window_minutes=20,
                                         reported_link=self.host.reported_link)
        if raw is not None:
            assert self.interest.accept(raw, token)
            self.frames += 1

    def lapse(self):
        self.clock += discovery_interest.LEASE

    def agents(self):
        if self.republish:
            self.publish()
        agents = self.view.agents()
        if self.lapse_next:
            self.lapse_next = False
            self.lapse()                                  # the frame lapses while this decision holds its answer
        return agents

    def claude_rows(self, agents):
        """The directory's Claude rows from the enrollments, as the host's sampler builds them: off any decision."""
        store = self.store
        with store._worker_delivery_scope(), store.lock, store.db:
            with store._worker_maintenance_scope():
                store.mods.maintain()
            entries = [store.mods.get(row[0]) for row in
                       store.db.execute('SELECT id FROM claude_mod_enrollments WHERE active=1')]
            return native_discovery.claude_rows(store.mods.readiness_cause, entries, agents)

    def capture_now(self):
        self.publish()
        self.view.refresh(claude_ids=[NATIVE] if self.case.provider == 'claude' else ())
        republish, self.republish = self.republish, False   # the sampler reads one frame for its rows
        try:
            live = self.view.agents()
            with self.view.no_feed():
                own = self.view.agents()
                rows = self.claude_rows(own)
            self.rows = {None: rows, 'live': self.claude_rows(live)}
        finally:
            self.republish = republish

    def compose(self):
        """The directory's live snapshot: the view's, with the Claude rows of the same source, and its frame."""
        snapshot = self.view.snapshot()
        result = discovery_interest.Facts(snapshot)
        result.frame = snapshot.frame
        result.update(self.rows[None] if snapshot.frame is None else self.rows['live'])
        if self.lapse_next:
            self.lapse_next = False
            self.lapse()                                  # the frame lapses while this decision holds its answer
        return result


class FeedComparison(unittest.TestCase):
    observe_directory = d0.DiscoveryComparison.observe_directory
    baseline = d0.DiscoveryComparison.baseline
    claim = d0.DiscoveryComparison.claim
    assert_open_eligible = d0.DiscoveryComparison.assert_open_eligible

    def test_every_row_gives_todays_four_outcomes_through_the_frame(self):
        for case in (*d0.ROWS, *d0.VARIANTS):
            with self.subTest(row=case.id), ExitStack() as stack:
                f = FeedFixture(case, stack)
                pin, actual = self.baseline(case, f)
                if not case.scan:                         # warming up: no frame, the bridge's own rule (B1)
                    self.assertEqual(f.frames, 0)
                    self.assertEqual(actual, d0.expectation(d0.provider_answer(case), case))
                    continue
                self.assertGreater(f.frames, 0)
                self.assertEqual(actual, d0.expectation(case.expected, case))
                if case.change in d0.TERMINAL_CLAUDE_VETOES:
                    f.stage[f.aid] = dict(f.item)
                f.capture_now()
                f.refresh()
                listed, resolved, _ = self.observe_directory(f, pin)
                self.assertEqual((listed, resolved), d0.expectation(case.renewed or case.expected, case)[:2],
                                 'renewed discovery through a newer frame')

    def test_a_row_reserved_before_the_host_opens_is_dispatched_after_it(self):
        """The check's first missing fixture, Duplum warm and Motet cold: a chat the bridge follows is listed and
        a message reserved for it as directly reachable, with no frame yet; the host then opens cold (its scan has
        not followed the chat) and the reserved row is still dispatched (ruled B1)."""
        case = d0.replace(d0.BY_ID['X02'], id='warm-bridge-cold-host')
        with ExitStack() as stack:
            f = FeedFixture(case, stack, republish=False)
            f.path = f.rollout()                          # fresh on both clocks: the bridge starts following it
            f.stage.clear()                               # the host has not followed it
            f.view.refresh()                              # no frame yet: the bridge's own rule
            f.refresh()
            listed, resolved, pin = self.observe_directory(f)
            self.assertEqual((listed, resolved), (('reachable', '', ''), (200, '')))
            status, sent = d0.result(lambda: f.store.shared.send(f.credential, f.aid, pin, 'Fictional question.',
                                                                   d0.REQUEST), f.peer.PeerError)
            self.assertEqual(status, 200, sent)
            [row] = f.store._rows()
            self.assertFalse(row.get('codex_quiet'), 'reserved as directly reachable')
            f.capture_now()                               # the host opens cold: its first frame lacks the chat
            self.assertEqual(f.frames, 1)
            self.assertNotIn(NATIVE, f.interest.current()[0]['codex'])
            status, authorized = d0.result(lambda: f.store.shared.authorize(row), f.peer.PeerError)
            self.assertEqual((status, authorized), (200, True), 'opening the host did not fail an accepted message')


class HandoverTests(unittest.TestCase):
    """Each decision with its frame live throughout, lapsing during it, and absent, on the real directory: the
    lapsing frame gives exactly the no-frame answer, and the live frame a different one, so each is told apart."""
    observe_directory = d0.DiscoveryComparison.observe_directory

    def run_modes(self, decision):
        answers = {mode: decision(mode) for mode in ('live', 'lapsing', 'no frame')}
        self.assertEqual(answers['lapsing'], answers['no frame'])
        self.assertNotEqual(answers['live'], answers['no frame'], 'the case must tell the frame from no frame')
        return answers

    def codex(self, mode, decide):
        """X06's chat: the host keeps it by its page pin, so a live frame offers it; the bridge's own rule does not
        (its file is past 120 minutes)."""
        with ExitStack() as stack:
            f = FeedFixture(d0.BY_ID['X06'], stack, republish=False)
            f.path = f.rollout()
            f.follow()
            f.capture_now()
            f.refresh()
            _, _, pin = self.observe_directory(f)
            prepared = decide(f, pin, None)               # anything a decision needs before it, under the live frame
            f.lapse_next = mode == 'lapsing'
            with f.view.no_feed() if mode == 'no frame' else ExitStack():
                return decide(f, pin, prepared or True)

    def test_a_listing(self):
        def decide(f, pin, ready):
            return ready and self.observe_directory(f, pin)[0]
        answers = self.run_modes(lambda mode: self.codex(mode, decide))
        self.assertEqual(answers['live'][0], 'reachable')

    def test_a_strict_resolution(self):
        def decide(f, pin, ready):
            return ready and d0.result(lambda: f.directory.resolve(f.aid, pin), f.directory_api.DirectoryError)[0]
        self.assertEqual(self.run_modes(lambda mode: self.codex(mode, decide))['live'], 200)

    def test_an_admission(self):
        def decide(f, pin, ready):
            if not ready:
                return None
            status, sent = d0.result(lambda: f.store.shared.send(f.credential, f.aid, pin, 'Fictional question.',
                                                                   d0.REQUEST), f.peer.PeerError)
            rows = f.store._rows()
            return status, rows and bool(rows[0].get('codex_quiet'))
        answers = self.run_modes(lambda mode: self.codex(mode, decide))
        self.assertEqual(answers['live'], (200, False), 'directly reachable through the frame')

    def test_a_dispatch_authorization(self):
        def decide(f, pin, ready):
            if ready is None:                             # admitted under the live frame
                status, sent = d0.result(lambda: f.store.shared.send(f.credential, f.aid, pin, 'Fictional question.',
                                                                       d0.REQUEST), f.peer.PeerError)
                assert status == 200, sent
                return f.store._rows()[0]
            return d0.result(lambda: f.store.shared.authorize(ready), f.peer.PeerError)
        answers = self.run_modes(lambda mode: self.codex(mode, decide))
        self.assertEqual(answers['live'], (200, True))

    def claude_claim(self, mode, change, again=False):
        """C01's chat, admitted under a live frame; then `change`, a new frame, and the claim is decided."""
        with ExitStack() as stack:
            f = FeedFixture(d0.BY_ID['C01'], stack)
            f.claude_record()                             # registering reads the stage through a frame
            f.republish = False
            f.capture_now()
            f.refresh()
            _, _, pin = self.observe_directory(f)
            status, sent = d0.result(lambda: f.store.shared.send(f.credential, f.aid, pin, 'Fictional question.',
                                                                   d0.REQUEST), f.peer.PeerError)
            assert status == 200, sent
            change(f)
            f.capture_now()
            busy = f.store.mods.attachment_busy

            def lapsing(agent):                           # after the poll took its facts, before it decides by them
                f.lapse()
                return busy(agent)
            with f.view.no_feed() if mode == 'no frame' else \
                    patch.object(f.store.mods, 'attachment_busy', side_effect=lapsing) if mode == 'lapsing' else \
                    ExitStack():
                response = f.poll(f.project)
            first = response['claim'] is not None, f.store.shared.result(d0.REQUEST)['error']
            if not again:
                return first
            return first, f.poll(f.project)['claim'] is not None   # the next poll, the frame gone


    def test_a_final_claude_claim_whose_frame_lapses_gives_the_no_frame_answer(self):
        """The frame allows the claim; the bridge's own facts refuse it (the chat now works outside its project, in
        its native records only). A frame lapsing during the poll gives exactly the no-frame answer: refused at the
        final check, which reads the facts afresh in its transaction."""
        answers = self.run_modes(lambda mode: self.claude_claim(
            mode, lambda f: (f.claude_folder(f.outside), f.view.refresh([NATIVE]))))
        self.assertEqual(answers['live'], (True, ''))
        self.assertEqual(answers['no frame'], (False, d0.FINAL_VETO))

    def test_a_frame_veto_that_lapses_during_the_poll_only_defers_the_claim(self):
        """The other direction: the frame refuses, the bridge's own facts allow. The poll prepared and copied its
        facts under the live frame (claude_delivery.py, poll_call) and makes no claim, and nothing is recorded; the
        next poll, with the frame gone, claims. Not the no-frame answer within the one poll: making the poll prepare
        again is claude_delivery's, for switch-on (RULING NEEDED in the D1.2 note)."""
        answers = {mode: self.claude_claim(mode, lambda f: f.stage[f.aid].update(sub=True), again=True)
                   for mode in ('live', 'lapsing', 'no frame')}
        self.assertEqual(answers['lapsing'], ((False, ''), True), 'deferred, nothing recorded, then claimed')
        self.assertEqual(answers['no frame'][0], (True, ''))
        self.assertEqual(answers['live'][0], (False, ''))

def links(host, prefix):
    parent = prefix + OTHER
    return {'none': {}, 'hard': {'parent': parent}, 'soft': {'parent': parent, 'soft': True},
            'reported': {'parent': parent, 'how': 'reported'}, 'launched': {'parent': parent, 'via': host.REPORTED_LINK_VIA}}


class HostFrameTests(unittest.TestCase):
    """The frame carries exactly the stage facts today's answers use, and nothing is ever left out of it."""

    def test_each_codex_stage_row_reads_through_the_frame_as_the_host_reads_it(self):
        for row in ('X01', 'X09'):                        # the desktop app running, and missing
            with self.subTest(transports=row), ExitStack() as stack:
                f = FeedFixture(d0.BY_ID[row], stack)
                kinds = links(f.host, 'x:')
                stage = {}
                for number, (runtime, sub, observed, stale, link) in enumerate(product(
                        ('Codex', 'Claude'), (False, True), (False, True), (False, True), kinds)):
                    stage['x:' + str(uuid.UUID(int=1000 + number))] = dict(
                        runtime=runtime, name='Fictional', **({'sub': True} if sub else {}),
                        **({'observed': True} if observed else {}), **({'stale': True} if stale else {}), **kinds[link])
                f.stage.clear()
                f.stage.update(stage)
                today = f.host.shared_directory_snapshot(f.store)
                f.publish()
                f.view.refresh()
                bridge = f.view.snapshot()
                pick = lambda view: {k: v for k, v in view.items() if k.startswith('x:') or k == '__codex_transport__'}
                self.assertEqual(pick(bridge), pick(today))
                self.assertEqual(len(stage), 80)

    def test_each_claude_stage_row_gives_the_same_veto_through_the_frame(self):
        import server
        project = '/fictional/project'
        kinds = links(server, 'c:')
        folders = {'project': project, 'inside': project + '/notes', 'outside': '/fictional/elsewhere',
                   'none': None, 'empty': '', 'not text': 5}
        checked = 0
        for runtime, sub, observed, link, folder in product(('Claude', 'Codex'), (False, True), (False, True), kinds,
                                                            folders):
            aid = 'c:' + NATIVE
            item = dict(runtime=runtime, name='Fictional', **({'sub': True} if sub else {}),
                        **({'observed': True} if observed else {}), **kinds[link])
            if folders[folder] is not None:
                item['cwd'] = folders[folder]
            sent = discovery_observation.frame({aid: item}, scan_ready=True, window_minutes=20,
                                               reported_link=server.reported_link)
            [(read_aid, read)] = discovery_interest.live_agents(discovery_interest.validate(sent)).items()
            self.assertEqual(read_aid, aid)

            def answers(row):
                return (claude_delivery.local_parent(aid, row), claude_delivery.eligible(aid, row),
                        claude_delivery.within_project(row.get('cwd'), project))
            self.assertEqual(answers(read), answers(item), (runtime, sub, observed, link, folder))
            checked += 1
        self.assertEqual(checked, 240)

    def test_no_frame_before_the_first_scan_or_beyond_its_bounds(self):
        import server
        build = lambda stage, ready=True: discovery_observation.frame(stage, scan_ready=ready, window_minutes=20,
                                                                      reported_link=server.reported_link)
        codex = {'x:' + str(uuid.UUID(int=i)): {'runtime': 'Codex'} for i in range(discovery_observation.MAX_CHATS)}
        self.assertIsNone(build(codex, ready=False), 'a host warming up takes no authority (B1)')
        self.assertEqual(len(build(codex)['codex']), discovery_observation.MAX_CHATS)
        self.assertIsNone(build(dict(codex, **{'c:' + str(uuid.UUID(int=10**6)): {'runtime': 'Claude'}})),
                          'one chat over the bound: no frame, never a shorter one')
        self.assertIsNone(build({'x:fictional-not-a-uuid': {'runtime': 'Codex'}}), 'a row it cannot carry: no frame')
        self.assertIsNone(build({'c:' + NATIVE: 'not a row'}), 'a malformed row: no frame, never its veto dropped')
        self.assertIsNone(build({'c:' + NATIVE: {'runtime': 'Claude', 'cwd': '/fictional\ud800'}}),
                          'a folder the wire cannot carry: no frame, and no exception')
        self.assertIsNone(discovery_observation.wire({'c:' + NATIVE: 'not a row'}, scan_ready=True, window_minutes=20,
                                                     reported_link=server.reported_link))
        self.assertIsNone(build({'c:' + NATIVE: {'runtime': 'Claude', 'cwd': '/' + 'f' * 2000}}))
        wide = {'c:' + str(uuid.UUID(int=i)): {'runtime': 'Claude', 'cwd': '/' + 'f' * 300} for i in range(900)}
        self.assertIsNone(build(wide), 'over the byte limit: no frame')
        self.assertEqual(build({'a:' + NATIVE: {}, 'e:' + NATIVE: {}}), {'version': 1, 'window_minutes': 20,
                                                                          'codex': {}, 'claude': {}})
        sample = build({'x:' + NATIVE: {'runtime': 'Codex', 'name': 'Fictional Orchard', 'cwd': '/fictional/project'},
                        'c:' + OTHER: {'runtime': 'Claude', 'name': 'Fictional Orchard', 'cwd': '/fictional/project'}})
        self.assertNotIn('Fictional Orchard', repr(sample), 'no names or text on the wire')
        self.assertEqual(discovery_interest.validate(sample), sample)


if __name__ == '__main__':
    sys.addaudithook(prohibit_io)
    unittest.main()
