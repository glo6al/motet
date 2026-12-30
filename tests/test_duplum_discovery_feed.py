#!/usr/bin/env python3
"""D1.2: every D0 row through the host's frame and the bridge's lease, against today's answers.

The host's real watcher builds the stage as in D0. The host side serializes it (src/discovery_observation.py), the
bridge takes the frame in under its lease and reads its one view (duplum/discovery_interest.py) over its own
provider facts (duplum/native_discovery.py); the directory and the Claude service read that view in place of the
stage. The four outcomes D0 pins (listing, strict resolution, admission, claim or dispatch) must be today's for
every row, except where a ruling names the difference: a host still warming up publishes no frame (ruled B1), so
the bridge's own rule answers there. The host publishes again whenever the stage is read here, as a host that
publishes about once a second does; how old the facts may grow when frames stop is the lease's (tested in the
package). Fixture records only: no provider program, socket or real folder.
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
    """D0's fixture with the stage reaching the bridge only through frames."""

    def __init__(self, case, stack):
        super().__init__(case, stack)
        self.issued, self.frames = 0.0, 0
        self.interest = discovery_interest.Interest(monotonic=lambda: self.issued, now=lambda: self.wall)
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
        self.view = discovery_interest.DiscoveryView(self.facts, self.interest, window_minutes=20)
        call = store.mods.call

        def through_the_view(method, data, token='', agents=None, port=None):
            return call(method, data, token=token, agents=None if agents is None else self.agents, port=port)
        stack.enter_context(patch.object(store.mods, 'call', through_the_view))

    def publish(self):
        frame = discovery_observation.frame(dict(self.stage), scan_ready=self.scan['ready'], window_minutes=20,
                                            reported_link=self.host.reported_link)
        if frame is not None:
            self.issued += 0.001                          # a newer challenge for every frame
            assert self.interest.accept(frame, self.issued, self.wall)
            self.frames += 1

    def agents(self):
        self.publish()
        return self.view.agents()

    def capture_now(self):
        self.publish()
        self.view.refresh(claude_ids=[NATIVE] if self.case.provider == 'claude' else ())
        snapshot = self.view.snapshot()
        store = self.store
        with store._worker_delivery_scope(), store.lock, store.db:
            with store._worker_maintenance_scope():
                store.mods.maintain()
            entries = [store.mods.get(row[0]) for row in
                       store.db.execute('SELECT id FROM claude_mod_enrollments WHERE active=1')]
            snapshot.update(native_discovery.claude_rows(store.mods.readiness_cause, entries, self.view.agents()))
        self.capture = snapshot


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
            f = FeedFixture(case, stack)
            f.path = f.rollout()                          # fresh on both clocks: the bridge starts following it
            f.stage.clear()                               # the host has not followed it
            f.view.refresh()
            f.capture = f.view.snapshot()                 # no frame yet: the bridge's own rule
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
