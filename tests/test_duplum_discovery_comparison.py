#!/usr/bin/env python3
"""Record the running host's discovery answers and the no-feed contract."""
from contextlib import ExitStack, closing
from dataclasses import dataclass, replace
import sqlite3
import sys
import unittest
from unittest.mock import patch

from discovery_comparison_fixtures import Fixture, NATIVE, OTHER, REQUEST, TITLE, prohibit_io


@dataclass(frozen=True)
class Case:
    id: str
    expected: str
    provider: str = 'codex'
    file_age: int = 120
    record_age: int = 120
    followed: bool = False
    cold: bool = False
    pin_age: int = None
    stage: str = ''
    native_mark: str = ''
    desktop: str = 'running'
    probe: bool = True
    worker_failed: bool = False
    scan: bool = True
    helper: bool = True
    activity: str = ''
    change: str = ''
    difference: str = ''
    renewed: str = ''

    @property
    def stage_flags(self):
        return {'stale': {'stale': True}, 'sub': {'sub': True},
                'observed': {'observed': True}}.get(self.stage, {})


ROWS = (
    Case('X01', 'R'),
    Case('X02', 'R', file_age=1080, record_age=1080, followed=True),
    Case('X03', 'R', file_age=3600, record_age=3600, followed=True),
    Case('X04', 'R', file_age=3600, record_age=3600, followed=True, cold=True, difference='Cold'),
    Case('X05', 'Q', file_age=7260, record_age=7260, followed=True),
    Case('X06', 'R', file_age=7260, record_age=7260, pin_age=899, difference='P'),
    Case('X07', 'Q', file_age=7260, record_age=7260, pin_age=900),
    Case('X08', 'S', stage='stale', difference='S-loss'),
    Case('X09', 'U', desktop='missing'),
    Case('X10', 'U', probe=False),
    Case('X11', 'W', file_age=7260, record_age=7260, scan=False, difference='Warm-up'),
    Case('X12', 'X', stage='sub', native_mark='sub'),
    Case('X13', 'R', change='archive', renewed='X'),
    Case('X14', 'Q', stage='sub', difference='synthetic'),
    Case('X15', 'Q', file_age=120, record_age=3600),
    Case('X16', 'R', file_age=7200, record_age=7260, followed=True),
    Case('X17', 'STOP', file_age=7260, record_age=7260, activity='task_aborted'),
    Case('X18', 'Q', file_age=7260, record_age=7260, change='append', difference='Fresh'),
    Case('X19', 'CHANGED', file_age=7260, record_age=7260, activity='proof_race'),
    Case('X20', 'R', change='another'),
    Case('C01', 'R', 'claude'),
    Case('C02', 'R', 'claude', stage='inside'),
    Case('C03', 'C', 'claude', stage='outside', difference='pending D1'),
    Case('C04', 'R', 'claude', change='outside', difference='pending D1', renewed='C'),
    Case('C05', 'C', 'claude', stage='sub', difference='synthetic'),
    Case('C06', 'L', 'claude', activity='lease_absent'),
    Case('A01', 'R', 'antigravity'),
    Case('A02', 'A', 'antigravity', helper=False),
    Case('A03', 'R', 'antigravity', activity='running'),
    Case('A04', 'AG_PARENT', 'antigravity', native_mark='sub'),
)

# The sibling variants share the same native fixture and change one fact.
BY_ID = {row.id: row for row in ROWS}
VARIANTS = (
    replace(BY_ID['X01'], id='X01/start-inside', file_age=1199, record_age=1199),
    replace(BY_ID['X04'], id='X04/cold-control', expected='Q', followed=False, difference=''),
    replace(BY_ID['X06'], id='X06/unpinned-control', expected='Q', pin_age=None, difference=''),
    replace(BY_ID['X07'], id='X07/day', file_age=86400, pin_age=0),
    replace(BY_ID['X09'], id='X09/unreadable', desktop='unreadable'),
    replace(BY_ID['X10'], id='X10/worker', probe=True, worker_failed=True),
    replace(BY_ID['X11'], id='X11/directory', expected='W_DIR', scan=True, activity='directory_pending', difference=''),
    replace(BY_ID['X13'], id='X13/already-archived', expected='X', native_mark='archived', change='', renewed=''),
    replace(BY_ID['X15'], id='X15/file-clock', file_age=3600, record_age=120),
    replace(BY_ID['X15'], id='X15/file-boundary', file_age=1200, record_age=1199),
    replace(BY_ID['X15'], id='X15/record-boundary', file_age=1199, record_age=1200),
    replace(BY_ID['X16'], id='X16/after-boundary', expected='Q', file_age=7201),
    replace(BY_ID['X17'], id='X17/no-index', expected='CHANGED', activity='no_index'),
    replace(BY_ID['X18'], id='X18/rejoin', change='rejoin', renewed='R'),
    replace(BY_ID['X18'], id='X18/rejoin-stop', change='rejoin_stop', renewed='R'),
    replace(BY_ID['C01'], id='C01/no-stage', stage='absent'),
    replace(BY_ID['C01'], id='C01/legacy-no-stage', stage='absent', activity='legacy'),
    replace(BY_ID['C02'], id='C02/legacy-inside', activity='legacy'),
    replace(BY_ID['C04'], id='C04/parent-race', change='parent'),
    replace(BY_ID['C04'], id='C04/final-veto', change='final_veto', renewed='R'),
    replace(BY_ID['C04'], id='C04/final-folder-veto', change='final_folder_veto', renewed='R'),
    replace(BY_ID['C05'], id='C05/native-child', expected='I', stage='', native_mark='sub', difference=''),
    replace(BY_ID['C06'], id='C06/opted-out', expected='OPTED', activity='opted_out'),
    replace(BY_ID['A03'], id='A03/helper-loss', activity='', change='helper_off', renewed='A'),
)

GENERIC = 'The selected chat is unavailable or changed. List agents again.'
CONFIRM = f"Motet couldn't confirm {TITLE} is available. Nothing was sent."
QUIET = ('Motet has not seen this Codex chat active in the last 2 hours, or has not found it yet. '
         'It can be messaged once it is active again.')
WARMING = 'Motet has not finished finding active chats yet; this Codex chat is not verified until it does.'
MISMATCH = "The selected chat's current chat or project doesn't match its connection."
GONE = 'Selected chat identity changed; discover and select it again.'
AG_OFF = 'Messaging is off in Antigravity'
AG_PARENT = 'Antigravity chats with a parent cannot receive messages.'
CLAUDE_MISSING = "Motet couldn't find the selected chat, so nothing was sent."
CLAUDE_LEASE = f"{TITLE} isn't connected to Motet, so nothing was sent and you can retry the same selection later."
REFUSED = (False, '')
PENDING_PROVIDER_ANSWER = (None, None, None, REFUSED)
STOP_REFUSAL = f"{TITLE}'s last turn was stopped, so Motet didn't send this. Nothing was sent."
FINAL_VETO = 'Claude peer authorization changed before claim. Nothing was submitted.'
TERMINAL_CLAUDE_VETOES = ('final_veto', 'final_folder_veto')
CODEX_REJOINS = ('rejoin', 'rejoin_stop')

# Entries contain capability, cause, and reason. Admission has state, error,
# and eligibility for the quiet path. Claim records durable authorization and error.
def expectation(code, case):
    if code == 'R':
        launched = not (case.change in ('outside', 'parent', 'archive', 'helper_off', 'rejoin_stop', *TERMINAL_CLAUDE_VETOES)
                        or case.activity == 'running' or (case.stage == 'inside' and case.activity == 'legacy'))
        error = FINAL_VETO if case.change in TERMINAL_CLAUDE_VETOES else {
            'archive': GENERIC, 'rejoin_stop': STOP_REFUSAL,
        }.get(case.change, '')
        return ('reachable', '', ''), (200, ''), (200, 'sending', '', False), (launched, error)
    if code in ('Q', 'STOP', 'CHANGED', 'W_DIR'):
        errors = {'Q': '', 'STOP': STOP_REFUSAL,
                  'CHANGED': CONFIRM, 'W_DIR': f'Motet is still finding chats, so nothing was sent to {TITLE}.'}
        accepted = code == 'Q'
        if accepted and case.change == 'rejoin_stop':
            claim = (False, STOP_REFUSAL)
        else:
            claim = (True, '') if accepted else REFUSED
        return (('unverified', '', QUIET), (409, 'Selected chat is unverified: ' + QUIET),
                (200, 'sending', '', True) if accepted else (409, '', errors[code], False), claim)
    if code in ('X', 'I'):
        strict = GONE if code == 'X' else CLAUDE_MISSING
        return None, (409, strict), (409, '', GENERIC if code == 'X' else strict, False), REFUSED
    claude = {
        'C': (MISMATCH, 'room_mismatch'),
        'L': ("The selected chat isn't connected to Motet.", 'lease_absent'),
        'OPTED': ('The selected chat was disconnected by its owner.', 'owner_disconnected'),
    }
    if code in claude:
        reason, cause = claude[code]
        refusal = reason.rstrip('.') + ', so nothing was sent.'
        strict = CLAUDE_LEASE if code == 'L' else refusal.replace('The selected chat', TITLE)
        return ('unavailable', cause, reason), (409, strict), (409, '', strict if code == 'L' else refusal, False), REFUSED
    capability, reason = {
        'S': ('unverified', 'Motet cannot read the process list right now, so this Codex chat cannot be verified. '
              'It is checked again automatically.'),
        'W': ('unverified', WARMING),
        'U': ('unavailable', 'Codex desktop or queue transport is unavailable.'),
        'A': ('unavailable', AG_OFF),
        'AG_PARENT': ('unavailable', AG_PARENT),
    }[code]
    return ((capability, '', reason), (409, f'Selected chat is {capability}: {reason}'),
            (409, '', CONFIRM if code == 'U' else GENERIC, False), REFUSED)


def provider_answer(case):
    """No-feed reference, decided by the native records alone (rulings on D1, choices 5 and 6). A root header or
    transcript proves the parent; the latest native cwd record proves the folder. A stage-only mark with no native
    producer ('synthetic', as X14 and C05) is not native evidence."""
    if case.difference == 'pending D1':
        return None
    if case.provider == 'antigravity':
        return 'AG_PARENT' if case.native_mark else 'R' if case.helper else 'A'
    if case.provider == 'claude':
        if case.native_mark == 'sub':
            return 'I'
        return {'lease_absent': 'L', 'opted_out': 'OPTED'}.get(case.activity, 'R')
    if case.native_mark:
        return 'X'
    if case.desktop != 'running' or not case.probe or case.worker_failed:
        return 'U'
    if case.activity == 'directory_pending':
        return 'W_DIR'
    file_age, record_age = (0, 0) if case.change in ('append', *CODEX_REJOINS) else (case.file_age, case.record_age)
    follow = ((case.followed and not case.cold and file_age <= 7200)
              or (0 <= file_age < 1200 and 0 <= record_age < 1200))
    if follow:
        return 'R'
    return {'task_aborted': 'STOP', 'proof_race': 'CHANGED', 'no_index': 'CHANGED'}.get(case.activity, 'Q')


def with_interest(case, now, observed, captured):
    if observed is not None and 0 <= now - observed < 10:
        return captured
    prediction = provider_answer(case)
    return PENDING_PROVIDER_ANSWER if prediction is None else expectation(prediction, case)


def result(call, refusal):
    try:
        return 200, call()
    except refusal as error:
        return error.status, str(error)


class DiscoveryComparison(unittest.TestCase):
    def observe_directory(self, f, pin=None):
        entry = next((item for item in f.directory.list_agents(provider=f.case.provider)['agents']
                      if item['agent_id'] == f.aid), None)
        if pin is None:
            pin = entry['identity_revision'] if entry else '0' * 64
        listed = (entry['capability'], entry.get('readiness_cause', ''), entry['reason']) if entry else None
        status, strict = result(lambda: f.directory.resolve(f.aid, pin), f.directory_api.DirectoryError)
        return listed, (status, '' if status == 200 else strict), pin

    def baseline(self, case, f):
        if case.provider == 'codex':
            f.path = f.rollout()
            f.follow()
            if case.activity == 'task_aborted':
                f.append('task_aborted', age=case.record_age)
            if case.activity == 'no_index':
                (f.codex_root / 'state_5.sqlite').unlink()
        elif case.provider == 'claude':
            f.claude_record()
            if case.stage == 'absent':
                f.stage.clear()
            elif case.stage == 'outside':
                f.stage[f.aid]['cwd'] = str(f.outside)
            elif case.stage == 'inside':
                f.stage[f.aid]['cwd'] = str(f.inside)
                with f.mod.RESOLVER.changed:
                    f.mod.RESOLVER._keep((str(f.inside), str(f.project)), True, f.mod.RESOLVER.clock(), 0)
                f.stack.enter_context(patch.object(f.mod.RESOLVER, 'revalidate', f.mod.folder_inside))
            else:
                f.stage[f.aid].update(case.stage_flags)
            if case.activity == 'lease_absent':
                f.wall += 12
            if case.activity == 'opted_out':
                with f.store.db:
                    f.store.mods._store_decision(f.aid, 1, True, 1)
        else:
            f.antigravity_record()

        f.capture_now()
        f.refresh()
        listed, resolved, pin = self.observe_directory(f)
        if case.activity == 'directory_pending':
            f.directory._published_status = {'complete': False, 'reasons': ['Metadata discovery is still in progress; retry later without polling.']}
        if case.activity == 'proof_race':
            resumed = f.store.shared._wake_resumed
            def write_once(record):
                if not getattr(write_once, 'done', False):
                    write_once.done = True
                    f.append('task_complete')
                return resumed(record)
            f.stack.enter_context(patch.object(f.store.shared, '_wake_resumed', side_effect=write_once))

        status, sent = result(lambda: f.store.shared.send(f.credential, f.aid, pin, 'Fictional question.', REQUEST),
                              f.peer.PeerError)
        rows = f.store._rows()
        if status != 200:
            self.assertEqual(rows, [])
            self.assertEqual(f.store.db.execute('SELECT count(*) FROM shared_bridge_requests').fetchone(), (0,))
            return pin, (listed, resolved, (status, '', sent, False), REFUSED)
        [row] = rows
        quiet = bool(row.get('codex_quiet'))
        admitted = (200, sent['state'], sent['error'], quiet)
        claim = self.claim(case, f, row)
        [current] = f.store._rows()
        self.assertEqual(current['agent'], f.aid)
        self.assertEqual(current['target_identity'], row['target_identity'])
        self.assertEqual(bool(current.get('launched')), claim[0])
        if case.provider == 'claude':
            self.assertEqual(bool(current.get('mod_attempt_id')), claim[0])
        if quiet and claim[0]:
            self.assert_open_eligible(f, current)
        return pin, (listed, resolved, admitted, claim)

    def claim(self, case, f, row):
        if case.provider == 'claude':
            cwd = f.inside if case.stage == 'inside' else f.project
            if case.change in ('parent', 'outside'):
                prepare = f.store.shared.prepare_mod_claim
                def change_after_prepare(request):
                    prepared = prepare(request)
                    f.stage[f.aid].update({'cwd': str(f.outside)} if case.change == 'outside' else {'sub': True})
                    if case.change == 'outside':
                        f.claude_folder(f.outside)        # and in the native file
                    return prepared
                f.stack.enter_context(patch.object(f.store.shared, 'prepare_mod_claim', side_effect=change_after_prepare))
                if case.change == 'outside':
                    cwd = f.outside
            if case.change in TERMINAL_CLAUDE_VETOES:
                authorize = f.store.shared.authorize_mod_claim_in_transaction

                def veto_after_poll_snapshot(*args):
                    flags = {'sub': True} if case.change == 'final_veto' else {'cwd': str(f.outside)}
                    f.stage[f.aid].update(flags)
                    if case.change == 'final_folder_veto':
                        f.claude_folder(f.outside)        # and in the native file
                    return authorize(*args)

                with patch.object(f.store.shared, 'authorize_mod_claim_in_transaction', side_effect=veto_after_poll_snapshot):
                    response = f.poll(cwd)
            else:
                response = f.poll(None if case.activity == 'legacy' else cwd)
            return response['claim'] is not None, f.store.shared.result(REQUEST)['error']
        if case.provider == 'antigravity':
            if case.change == 'helper_off':
                f.receiver.seen -= 30
            return f.receiver.poll() is not None, f.store.shared.result(REQUEST)['error']
        if case.change in ('append', *CODEX_REJOINS):
            f.append('task_aborted' if case.change == 'rejoin_stop' else 'task_complete')
            if case.change in CODEX_REJOINS:
                f.stage[f.aid] = dict(f.item)
                f.capture_now()
        elif case.change == 'archive':
            with closing(sqlite3.connect(f.codex_root / 'state_5.sqlite')) as db, db:
                db.execute('UPDATE threads SET archived=1')
        elif case.change == 'another':
            f.rollout(OTHER)
            f.refresh()
        status, authorized = result(lambda: f.store.shared.authorize(row), f.peer.PeerError)
        return status == 200 and authorized is True, '' if status == 200 else authorized

    def assert_open_eligible(self, f, row):
        from duplum import owner_api, peer_lifecycle
        row.update(state='queued', codex_accepted_at=f.wall)
        f.store._save(row, observations=('accepted',))
        with f.store.lock:
            items, _ = owner_api._waiting(f.store, f.wall + peer_lifecycle.WAIT_GRACE)
        self.assertEqual([(item['agent'], item['can_open']) for item in items], [(f.aid, True)])

    def test_matrix(self):
        for case in (*ROWS, *VARIANTS):
            with self.subTest(row=case.id), ExitStack() as stack:
                f = Fixture(case, stack)
                pin, actual = self.baseline(case, f)
                baseline = expectation(case.expected, case)
                self.assertEqual(actual, baseline)
                self.assertEqual(with_interest(case, 109.999, 100, actual), baseline)
                no_feed = with_interest(case, 110, None, actual)
                self.assertEqual(with_interest(case, 110, 100, actual), no_feed)
                if case.difference == 'pending D1':
                    # D1 has no pinned listing or admission answer here. A fallback
                    # through the ordinary R profile must not fill in those columns.
                    self.assertEqual(no_feed[:3], (None, None, None))
                    self.assertEqual(no_feed[3], REFUSED)
                elif case.difference:
                    expected = {'P': 'Q', 'S-loss': 'R', 'Cold': 'Q', 'Warm-up': 'Q', 'Fresh': 'R', 'synthetic': 'R'}
                    self.assertEqual(no_feed, expectation(expected[case.difference], case))
                    self.assertNotEqual(actual, no_feed)
                else:
                    self.assertEqual(actual, no_feed)
                self.assertEqual(with_interest(case, 115, 100, actual), no_feed)

                if case.change in TERMINAL_CLAUDE_VETOES:
                    f.stage[f.aid] = dict(f.item)
                f.capture_now()
                f.refresh()
                listed, resolved, _ = self.observe_directory(f, pin)
                # Renew discovery without changing the original send or claim.
                renewed = (listed, resolved, *actual[2:])
                expected_renewal = (*expectation(case.renewed or case.expected, case)[:2], *baseline[2:])
                self.assertEqual(with_interest(case, 115, 115, renewed), expected_renewal)
                if case.change in TERMINAL_CLAUDE_VETOES:
                    self.assertIsNone(f.poll(f.project)['claim'])
                    [current] = f.store._rows()
                    self.assertFalse(current['launched'])
                    self.assertFalse(current.get('mod_attempt_id'))
                    self.assertEqual(f.store.shared.result(REQUEST)['error'], FINAL_VETO)

    def test_the_native_files_hold_the_facts_that_decide_the_no_feed_column(self):
        """The amended rows are decided by what the provider's own files say, not by the stage or a label."""
        import json
        def records(path):
            return [json.loads(line) for line in path.read_bytes().splitlines()]

        def latest_cwd(path):
            return [r['cwd'] for r in records(path) if 'cwd' in r][-1]
        for row, folder in (('C01/legacy-no-stage', 'project'), ('C02/legacy-inside', 'inside'), ('C03', 'outside'),
                            ('C05', 'project')):
            case = next(c for c in (*ROWS, *VARIANTS) if c.id == row)
            with self.subTest(row=row), ExitStack() as stack:
                f = Fixture(case, stack)
                f.claude_record()
                self.assertEqual(latest_cwd(f.path), str(getattr(f, folder)), 'the latest native folder')
                self.assertNotIn('subagents', f.path.parts, 'a root transcript, not a sub-agent')
        for row in ('X14', 'C05'):
            self.assertEqual(BY_ID[row].native_mark, '', row + ': its parent mark is the stage\'s alone')
        with ExitStack() as stack:
            f = Fixture(BY_ID['X14'], stack)
            [head, *_] = records(f.rollout())
            self.assertFalse({'parent_thread_id', 'is_subagent'} & set(head['payload']), 'a root rollout header')

    def test_p01_isolated_proof_contract(self):
        case = BY_ID['X03']
        with ExitStack() as stack:
            f = Fixture(case, stack)
            f.rollout()
            f.rollout(OTHER)
            from duplum.codex_readiness import PinnedDirectory
            f.directory = PinnedDirectory(str(f.codex_root), str(f.claude_root), chat=f.aid, project=str(f.project),
                                          codex=f.store.codex, worker_failed=lambda: False, now=lambda: f.wall)
            f.refresh()
            entries = {item['agent_id']: item for item in f.directory.list_agents()['agents']}
            pin = entries[f.aid]['identity_revision']
            self.assertEqual(f.directory.resolve(f.aid, pin)['capability'], 'reachable')
            self.assertEqual(result(lambda: f.directory.resolve('x:' + OTHER, entries['x:' + OTHER]['identity_revision']),
                                    f.directory_api.DirectoryError),
                             (409, 'This chat is not the pinned Codex chat for this Duplum proof.'))
            f.wall += 3601
            self.assertEqual(result(lambda: f.directory.resolve(f.aid, pin), f.directory_api.DirectoryError),
                             (409, 'Selected chat is unavailable: The pinned Codex chat has not been written within the last two hours.'))


if __name__ == '__main__':
    sys.addaudithook(prohibit_io)
    unittest.main()
