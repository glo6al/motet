#!/usr/bin/env python3
"""The host's side of the Claude file relay (C2b.1), against the stand-in bridge, over real temporary owner and
attachment stores, the real file proof and Git. Dormant: no product module imports the relay.

Checked: a handout is recorded from the bridge's facts with the bridge's handout time, after the handout, and only then
are the files let go; the callback writes nothing and keeps the lease; no bridge call is made under the host's lock,
writer or claim scope; the 2-second proof window on driven clocks, just inside and just over, and the immediate next
poll; the lease bound when the bridge stops answering; a refusal for good only on two agreeing reads; the drain closes
admission before it waits; start-up after a stop mid-ask records the handout and the fence holds until then; an exact
claim already written is confirmed, not written twice; the check before copying; the client's closed shapes.

Run: python3 tests/test_claude_relay_host.py
"""
import ast
import contextlib
import dataclasses
import hashlib
import json
import os
import re
import sqlite3
from pathlib import Path
import sys
import threading
import time
import unittest
from unittest import mock
import uuid

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE.parent / 'src'))
sys.path.insert(0, str(HERE))
import attachments_bridge_namespace
from attachments_claude_service import EARLIER_DELIVERY_UNRESOLVED
from attachments_types import AttachmentError
import claude_relay_bridge_standin as standin
from claude_relay_bridge_client import BridgeClient, BridgeConflict, BridgeFailure
from claude_relay_callback import REFUSED, handle_claim, parse_claim
import claude_relay_host as relay
import test_claude_attachment_adapter as base

CREDENTIAL = 'fictional-callback-credential'
ROOT = HERE.parent
RELAY_MODULES = ('claude_relay_host', 'claude_relay_bridge_client', 'claude_relay_callback')


def wait_for(condition, seconds=10, message='condition'):
    deadline = time.monotonic() + seconds
    while not condition():
        if time.monotonic() > deadline:
            raise AssertionError(message + ' not reached within %s s' % seconds)
        time.sleep(.02)


class Clock:
    """One driven wall clock for the host, the proof and the bridge (time.time patched)."""
    def __init__(self):
        self.t = time.time()

    def __call__(self):
        return self.t


class DormancyTests(unittest.TestCase):
    def test_no_product_module_imports_the_relay(self):
        for folder in (ROOT / 'src', ROOT / 'duplum' / 'src'):
            for path in folder.rglob('*.py'):
                if path.stem in RELAY_MODULES:
                    continue
                tree = ast.parse(path.read_text(encoding='utf-8'))
                names = {alias.name for node in ast.walk(tree) if isinstance(node, (ast.Import, ast.ImportFrom))
                         for alias in node.names} | {node.module for node in ast.walk(tree)
                                                     if isinstance(node, ast.ImportFrom) and node.module}
                self.assertFalse(names & set(RELAY_MODULES), path)
        composition = (ROOT / 'src' / 'attachments_native_composition.py').read_text(encoding='utf-8')
        self.assertIn('ClaudeAttachmentAdapter(', composition)
        self.assertNotIn('Relay', composition)


def _uuid():
    return str(uuid.uuid4())


def contract_hold(state='handed_out', recording='awaiting', code=None):
    """A hold in the shape of contract v1, section 1 (a compact hold omits offer and entry)."""
    chat, enrollment, digest = 'c:' + _uuid(), _uuid(), 'a' * 64
    value = dict(state=state, call_id=_uuid(), attempt_id=_uuid(), admission_digest=digest, chat=chat,
                 enrollment=enrollment, handed_out_at=1000.5, released_at=None, recorded_at=None,
                 host_recording=recording, recording_code=code,
                 offer=dict(request_id=_uuid(), start=_uuid(), chat=chat, enrollment=enrollment, grant=_uuid(),
                            project='/work/orchard', admission_digest=digest, envelope_digest='b' * 64,
                            created_at=1000.0, expires_at=1900.0),
                 entry=dict(id=enrollment, agent=chat, project='/work/orchard', grant_id=_uuid(), generation=_uuid(),
                            client_id=_uuid(), last_seen=1000.25, active=1, lifecycle_protocol=2, receipt_only=False))
    if state == 'compact':
        del value['offer'], value['entry']
    return value


class ContractCaseTests(unittest.TestCase):
    """The client against contract v1's cases: the exact arguments it builds, every valid answer accepted, malformed
    ones refused. A stand-in for the shared fixture relay_contract_v1.json until its bytes exist (contract
    questions, in the answer)."""

    def client(self, answer, seen=None):
        def transport(operation, arguments, timeout):
            if seen is not None:
                seen.append((operation, arguments, timeout))
            if isinstance(answer, Exception):
                raise answer
            return answer
        return BridgeClient(transport, START)

    def test_offers_check_every_answer_of_the_table(self):
        seen = []
        for state, reason in (('ready', None), ('busy', 'hold'), ('busy', 'offer'), ('busy', 'unchecked'),
                              ('uncertain', None), ('blocked', None), ('refused', 'scope_changed')):
            self.assertEqual(self.client(dict(state=state, reason=reason), seen).offers_check('c:x', 'e', 'g', '/p'),
                             (state, reason))
        self.assertEqual(seen[0][:2], ('offers.check', dict(chat='c:x', enrollment='e', grant='g', project='/p')))
        for answer in ({'state': 'busy', 'reason': None}, {'state': 'ready'}, {'state': 'later', 'reason': None},
                       {'state': 'refused', 'reason': 'expired'}, [], None, {'state': 'ready', 'reason': None, 'x': 1}):
            with self.subTest(answer=answer), self.assertRaises(BridgeFailure):
                self.client(answer).offers_check('c:x', 'e', 'g', '/p')

    def test_offers_put_arguments_results_and_refusals(self):
        seen, args = [], dict(request_id=_uuid(), chat='c:' + _uuid(), enrollment=_uuid(), grant=_uuid(),
                              project='/p', admission_digest='a' * 64, envelope_digest='b' * 64,
                              created_at=1000.0, expires_at=1900.0)
        self.assertEqual(self.client({'state': 'accepted'}, seen).offers_put(**args), ('accepted', None))
        self.assertEqual(seen[0][:2], ('offers.put', dict(args, start=START)))
        self.assertEqual(self.client({'state': 'replayed'}).offers_put(**args), ('replayed', None))
        hold = contract_hold()
        hold['offer']['request_id'] = args['request_id']
        self.assertEqual(self.client({'state': 'handed_out', 'hold': hold}).offers_put(**args)[0], 'handed_out')
        for reason in ('retired_start', 'expired', 'changed', 'not_protected'):
            self.assertEqual(self.client({'state': 'refused', 'reason': reason}).offers_put(**args), ('refused', reason))
        self.assertEqual(self.client({'state': 'refused', 'reason': 'not_ready',
                                      'check': {'state': 'busy', 'reason': 'offer'}}).offers_put(**args),
                         ('refused', 'not_ready'))
        for answer in ('accepted', {'state': 'refused', 'reason': 'other'}, {'state': 'refused', 'reason': 'not_ready'},
                       {'state': 'handed_out'}, {'state': 'accepted', 'x': 1}):
            with self.subTest(answer=answer), self.assertRaises(BridgeFailure):
                self.client(answer).offers_put(**args)

    def test_clear_register_and_recorded(self):
        seen = []
        counts = dict(state='cleared', offers=1, asks=0, retired=1)
        self.assertEqual(self.client(counts, seen).offers_clear([START]), counts)
        self.assertEqual(seen[0][:2], ('offers.clear', dict(starts=[START])))
        self.assertEqual(self.client({'state': 'registered'}, seen).starts_register(4242, 'f' * 64), 'registered')
        self.assertEqual(seen[1][:2], ('starts.register', dict(start=START, port=4242, key='f' * 64)))
        self.assertEqual(self.client({'state': 'refused', 'reason': 'retired_start'}).starts_register(1, 'f' * 64),
                         'refused')
        ids = dict(request_id=_uuid(), call_id=_uuid(), attempt_id=_uuid(), admission_digest='a' * 64)
        self.assertEqual(self.client({'state': 'recorded'}, seen).holds_recorded(**ids), 'recorded')
        self.assertEqual(seen[2][:2], ('holds.recorded', dict(ids, outcome='recorded', code=None)))
        self.assertEqual(self.client({'state': 'refused', 'code': 'protected_claude_conflict'}).holds_recorded(
            **ids, outcome='refused', code='protected_claude_conflict'), 'refused')
        for answer in ({'state': 'cleared'}, {'state': 'cleared', 'offers': -1, 'asks': 0, 'retired': 0}):
            with self.subTest(answer=answer), self.assertRaises(BridgeFailure):
                self.client(answer).offers_clear([START])
        with self.assertRaises(BridgeFailure):
            self.client({'state': 'refused', 'code': 'mirror_conflict'}).holds_recorded(
                **ids, outcome='refused', code='protected_claude_conflict')

    def test_lookup_and_unrecorded_every_state(self):
        seen = []
        rid = _uuid()
        self.assertEqual(self.client({'state': 'pending'}, seen).holds_lookup(rid), ('pending', None))
        call = _uuid()
        self.assertEqual(self.client({'state': 'none'}, seen).holds_lookup(rid, call), ('none', None))
        self.assertEqual([c[1] for c in seen], [dict(request_id=rid), dict(request_id=rid, call_id=call)])
        for state in ('handed_out', 'released', 'compact'):
            hold = contract_hold(state)
            if state != 'compact':
                hold['offer']['request_id'] = rid
            self.assertEqual(self.client(hold).holds_lookup(rid)[0], state)
        refused = contract_hold(recording='refused', code='mirror_conflict')
        refused['offer']['request_id'] = rid
        self.assertEqual(self.client(refused).holds_lookup(rid)[0], 'handed_out')
        bad = contract_hold()
        for broken in (dict(bad, state='later'), dict(bad, host_recording='refused'), dict(bad, extra=1),
                       {k: v for k, v in bad.items() if k != 'entry'},
                       dict(bad, entry=dict(bad['entry'], receipt_only=True)),
                       dict(bad, offer=dict(bad['offer'], admission_digest='c' * 64))):
            with self.subTest(broken=sorted(broken)), self.assertRaises(BridgeFailure):
                self.client(broken).holds_lookup(bad['offer']['request_id'])
        page = dict(holds=[contract_hold(recording='awaiting')], next=7)
        holds, after = self.client(page, seen).holds_unrecorded(0)
        self.assertEqual((len(holds), after, seen[-1][1]), (1, 7, dict(after=0, limit=50)))
        for answer in (dict(holds=[], next=0), dict(holds=[contract_hold()] * 51, next=None), dict(holds=[])):
            with self.subTest(answer=str(answer)[:40]), self.assertRaises(BridgeFailure):
                self.client(answer).holds_unrecorded(0)

    def test_errors_timeouts_and_deadlines(self):
        seen = []
        for error in (TimeoutError('fictional'), ConnectionError('fictional'), ValueError('conflict')):
            with self.assertRaises(BridgeFailure):
                self.client(error, seen).holds_lookup(_uuid(), timeout=60)
        with self.assertRaises(BridgeFailure):
            self.client(TimeoutError('fictional'), seen).offers_clear([START])
        self.assertEqual([call[2] for call in seen], [5.0, 5.0, 5.0, 5.0], 'every call has a deadline of at most 5 s')


START = str(uuid.uuid4())


@unittest.skipUnless(os.name == 'posix' and base.GIT, 'Requires private POSIX SQLite fixtures and Git.')
class RelayHostTests(unittest.TestCase):
    setUp_base = base.ClaudeAttachmentAdapterTests.setUp
    staged = base.ClaudeAttachmentAdapterTests.staged
    reconcile = base.ClaudeAttachmentAdapterTests.reconcile

    def setUp(self):
        self.bridge = standin.StandInBridge(clock=lambda: time.time())
        self.start_id = str(uuid.uuid4())
        self.setUp_base()
        f, permission = self.f, self.permission
        self.bridge.probe = lambda: ('owner lock' if f.messaging.lock._is_owned() else
                                     'writer' if f.owner._writer_active and f.owner._writer_thread == threading.get_ident()
                                     else 'claim scope' if getattr(permission.thread, 'scope', None) else None)
        self.adapters = [self.adapter]
        self.addCleanup(self.let_go)
        self.adapter.recover([])

    def let_go(self):
        """The test process's leases end with it; here each adapter's open asks let go before the locks close."""
        for adapter in self.adapters:
            adapter._enabled = False
            for ask in list(adapter._asks.values()):
                adapter._close(ask)

    def mount(self, *, install=False, reconcile=True, start=None):
        f = self.f
        client = BridgeClient(self.bridge.transport, start or self.start_id)
        adapter = relay.RelayClaudeAdapter(f.requests, f.owner, f.mirror, f.resources, f.materializer,
            owner_scope=self.permission.operation, reconcile=self.reconcile if reconcile else None,
            allow_install=install, enabled=True, clock=lambda: time.time(), bridge=client)
        getattr(self, 'adapters', []).append(adapter)
        return adapter

    def intent(self):
        """A prepared request, still before any copy (the stage the check before copying sees)."""
        f = self.f
        draft = f.store.create_draft(f.binding, f.key())
        draft['revision'] = f.store.edit_text(draft['id'], draft['capability'], base.fence(draft), 'Check it.')['revision']
        upload = f.store.reserve_upload(draft['id'], draft['capability'], base.fence(draft),
            base.metadata(base.PDF, 'application/pdf', 'orchard.pdf'), f.key(), preparation_kind='original_relay')
        draft['revision'] = upload['draftRevision']
        draft['revision'] = f.store.receive_upload(draft['id'], draft['capability'], base.fence(draft), upload['id'],
                                                    upload['fingerprint'], base.io.BytesIO(base.PDF))['draftRevision']
        return f.prepare(draft=draft)

    # Helpers -------------------------------------------------------------------------------------------------
    def offered(self):
        request, saved, _ = self.staged()
        self.entry['last_seen'] = time.time()
        self.assertTrue(self.adapter.offer(request['id'], saved, self.binding, enrollment=self.entry))
        return self.f.mirror._expected(request['id']).admission.owner_request_id, request

    def poll(self, adapter=None, **kwargs):
        self.entry['last_seen'] = time.time()
        return self.bridge.poll(adapter or self.adapter, CREDENTIAL, dict(self.entry), **kwargs)

    def keys(self, request):
        """Read once per request: reading them takes the request store's gate, which a stuck check holds."""
        cache = self.__dict__.setdefault('_keys', {})
        if request['id'] not in cache:
            cache[request['id']] = self.f.requests.resource_keys(request['id'])
        return cache[request['id']]

    def lease_free(self, request):
        try:
            with self.f.resources.hold(self.keys(request), timeout=0):
                return True
        except AttachmentError as error:
            if error.code == 'resource_busy':
                return False
            raise

    def owner_rows(self):
        db = self.f.owner.db
        with self.f.owner.lock:
            return [tuple(db.execute('SELECT * FROM ' + table + ' ORDER BY 1').fetchall()) for table in
                    ('owner_attachment_links', 'owner_attachment_outcomes', base.CLAUDE_CLAIMS)]

    def recorded(self, owner_id):
        wait_for(lambda: self.bridge.holds.get(owner_id, {}).get('hold', {}).get('host_recording') == 'recorded',
                 message='recorded')

    def block(self, operation, *, only='relay-record'):
        """Hold every matching call from the recording thread until released (each bounded by its own deadline)."""
        gate = threading.Event()

        def hook(payload, timeout):
            if threading.current_thread().name == only and not gate.wait(timeout):
                raise TimeoutError('fictional bridge stall')
        self.bridge.before[operation] = hook
        self.addCleanup(gate.set)
        return gate

    # The handout ---------------------------------------------------------------------------------------------
    def test_a_handout_is_recorded_from_the_bridges_facts_then_the_files_are_let_go(self):
        owner_id, request = self.offered()
        claim = self.poll()
        self.assertIsNotNone(claim)
        self.assertEqual((claim['request_id'], claim['lifecycle_protocol']), (owner_id, 2))
        self.recorded(owner_id)
        facts = self.bridge.holds[owner_id]['hold']
        with self.f.owner.lock:
            link, outcome, _, record, _ = self.adapter._linked(owner_id)
        self.assertEqual((link['claim'], record['attempt_id']), ('claimed', claim['attempt_id']))
        self.assertEqual(outcome['updated_ms'], round(facts['handed_out_at'] * 1000),
                         "the claim takes the bridge's handout time")
        wait_for(lambda: self.lease_free(request), message='lease released')
        self.assertEqual(self.bridge.violations, [], 'no bridge call under a host lock, writer or claim scope')
        self.assertNotIn(self.entry['agent'], self.adapter._offers, 'the handed-out offer is gone')
        self.assertTrue(self.adapter.busy(self.entry['agent']))

    def test_the_callback_writes_nothing_and_keeps_the_lease_until_recorded(self):
        _, request = self.offered()
        before = self.owner_rows()
        seen = {}
        self.block('holds.lookup')

        def after_answer(answer):
            seen.update(rows=self.owner_rows(), free=self.lease_free(request), answer=answer)
        self.assertIsNotNone(self.poll(after_answer=after_answer))
        self.assertEqual(seen['rows'], before, 'the callback commits no host record')
        self.assertFalse(seen['free'], 'the lease is held after the answer')
        self.assertIn('proof_expires_at', seen['answer'])
        self.assertFalse(self.lease_free(request), 'and still held while the handout is unrecorded')

    def test_the_callback_refuses_what_it_cannot_serve_and_leaves_freshness_to_the_bridge(self):
        owner_id, request = self.offered()
        entry = dict(self.entry)
        cutoff = time.time() + 28
        self.assertIsNone(self.adapter.claim(str(uuid.uuid4()), str(uuid.uuid4()), entry, cutoff), 'another request')
        self.assertIsNone(self.adapter.claim(str(uuid.uuid4()), owner_id, dict(entry, id=str(uuid.uuid4())), cutoff),
                          'another enrollment')
        stale = dict(entry, last_seen=time.time() - 60)
        answer = self.adapter.claim(str(uuid.uuid4()), owner_id, stale, cutoff)
        self.assertIsNotNone(answer, "a 60 s old heartbeat is the bridge's to refuse, not the host's")
        wait_for(lambda: self.lease_free(request), message='the bridge never asked: let go after its lookup')
        self.assertEqual(self.owner_rows()[2], (), 'and no claim was written')

    # The proof window ------------------------------------------------------------------------------------------
    def driven(self, clock):
        """Every clock the window depends on: the host's, the proof's, the request store's and the bridge's."""
        stack = contextlib.ExitStack()
        stack.enter_context(mock.patch('time.time', clock))
        stack.enter_context(mock.patch.object(self.f.requests.store, 'clock', clock))
        return stack

    def window(self, offset):
        clock = Clock()
        with self.driven(clock):
            owner_id, request = self.offered()
            return owner_id, request, self.poll(after_answer=lambda a: setattr(clock, 't', a['proof_expires_at']
                                                                               + offset)), clock

    def test_a_handout_just_inside_the_proof_window_is_given_in_the_same_poll(self):
        owner_id, _, claim, _ = self.window(-.001)
        self.assertIsNotNone(claim)
        self.recorded(owner_id)

    def test_a_handout_just_over_the_window_fails_and_the_very_next_poll_is_served(self):
        gate = self.block('holds.lookup')               # the first ask's recording has not run yet
        clock = Clock()
        with self.driven(clock):
            owner_id, request = self.offered()
            self.assertIsNone(self.poll(after_answer=lambda a: setattr(clock, 't', a['proof_expires_at'] + .001)))
            self.assertNotIn(owner_id, self.bridge.holds)
            clock.t += 1
            claim = self.poll()                           # at once: the earlier ask is settled by one lookup
        self.assertIsNotNone(claim, 'claimable at the next poll, as in 0.6.8')
        gate.set()
        self.recorded(owner_id)
        wait_for(lambda: self.lease_free(request), message='lease released')

    def test_a_handout_transaction_that_rolls_back_keeps_the_offer_for_the_next_poll(self):
        owner_id, _ = self.offered()
        self.bridge.fail_after_delete = True              # the offer is deleted, then the transaction rolls back
        self.assertIsNone(self.poll())
        self.bridge.fail_after_delete = False
        self.assertIn(owner_id, self.bridge.offers, "the bridge's offer row survives (0.6.8 lost it on this branch)")
        wait_for(lambda: owner_id not in self.adapter._asks, message='the host learned "none" and let go')
        self.assertIn(self.entry['agent'], self.adapter._offers, "and keeps its own offer")
        self.assertIsNotNone(self.poll())
        self.recorded(owner_id)

    # Bounds and refusals ---------------------------------------------------------------------------------------
    def test_the_lease_is_released_at_its_bound_with_the_request_fenced_first(self):
        gate = self.block('holds.lookup')
        with mock.patch.object(relay, 'LEASE_GRACE', .3), mock.patch.object(standin, 'CUTOFF', 1.0):
            owner_id, request = self.offered()
            self.assertIsNotNone(self.poll())
            wait_for(lambda: self.lease_free(request), 5, 'lease released at the bound')
            self.assertTrue(self.adapter.fenced(owner_id), 'fenced before the lease went')
        gate.set()
        self.recorded(owner_id)
        wait_for(lambda: not self.adapter.fenced(owner_id), message='fence lifted at a definite lookup')

    def test_a_refusal_counts_for_good_only_on_two_agreeing_reads(self):
        owner_id, request = self.offered()
        failures = iter([relay.LedgerError('claude_attachment_unavailable')])
        write = self.adapter._write_claim

        def once(*args):
            error = next(failures, None)
            if error is not None:
                raise error                               # unavailable: not for good, nothing sent
            return write(*args)
        with mock.patch.object(self.adapter, '_write_claim', side_effect=once):
            self.assertIsNotNone(self.poll())
            self.recorded(owner_id)
        self.assertEqual(self.bridge.calls.count('holds.recorded'), 1)
        # A handout whose facts can never match H: refused for good, sent once as such.
        other_id, _ = self.second_chat_offer()
        def unmatched(arguments, timeout):                # a handout whose facts can never match H
            hold = self.bridge.holds.get(arguments['request_id'], {}).get('hold')
            if hold is not None:
                hold['admission_digest'] = hold['offer']['admission_digest'] = '0' * 64
        self.bridge.before['holds.lookup'] = unmatched
        self.assertIsNotNone(self.poll_second())
        wait_for(lambda: self.bridge.holds.get(other_id, {}).get('hold', {}).get('host_recording') == 'refused',
                 message='refused')

    def second_chat_offer(self):
        f = self.f
        f.binding = dict(f.binding, id='c:' + str(uuid.uuid4()))
        self.binding = base.ClaudeAttachmentBinding(base.canonical(f.binding), f.profile, f.context)
        self.entry = dict(self.entry, id=str(uuid.uuid4()), agent=f.binding['id'])
        return self.offered()

    def poll_second(self):
        return self.poll()

    def test_an_outstanding_ask_keeps_its_offer_even_once_expired(self):
        self.block('holds.lookup')
        later = self.staged()                             # staged first: the ask's lease covers the workspace
        owner_id, _ = self.offered()
        self.assertIsNotNone(self.poll())
        agent = self.entry['agent']
        self.bridge.holds.pop(owner_id)                   # as if never handed out: only the ask holds the offer
        with self.adapter._lock:
            if agent in self.adapter._offers:
                self.adapter._offers[agent] = dataclasses.replace(self.adapter._offers[agent], expires_ms=1)
        request, saved, _ = later
        self.entry['last_seen'] = time.time()
        self.assertFalse(self.adapter.offer(request['id'], saved, self.binding, enrollment=self.entry),
                         'an expired offer with its ask outstanding is not replaced')

    def test_a_refused_put_drops_the_offer_and_leaves_the_request_unknown(self):
        self.bridge.retired.add(self.start_id)
        request, saved, _ = self.staged()
        self.entry['last_seen'] = time.time()
        self.assertFalse(self.adapter.offer(request['id'], saved, self.binding, enrollment=self.entry))
        self.assertNotIn(self.entry['agent'], self.adapter._offers)
        owner_id = self.f.mirror._expected(request['id']).admission.owner_request_id
        with self.f.owner.lock:
            self.assertEqual(self.adapter._linked(owner_id)[0]['claim'], 'unclaimed')

    def test_the_reservation_is_rechecked_under_the_hosts_lock_on_the_relay_path(self):
        seen = []
        reserve = attachments_bridge_namespace.reserve

        def watched(ledger, owner_id):
            seen.append(ledger.lock._is_owned())
            return reserve(ledger, owner_id)
        with mock.patch.object(attachments_bridge_namespace, 'reserve', watched):
            self.offered()
        self.assertEqual(seen, [False, True], 'reserved off the host lock first, then re-checked under it')

    # Shutdown and start-up -------------------------------------------------------------------------------------
    def test_the_drain_closes_admission_before_it_waits(self):
        owner_id, request = self.offered()
        entered, go = threading.Event(), threading.Event()
        claim = self.adapter._claim

        def paused(*args):
            entered.set()
            go.wait(10)
            return claim(*args)
        results = {}
        with mock.patch.object(self.adapter, '_claim', side_effect=paused):
            poller = threading.Thread(target=lambda: results.update(claim=self.poll()))
            poller.start()
            self.assertTrue(entered.wait(10))
            drainer = threading.Thread(target=lambda: results.update(drained=self.adapter.drain(30)))
            drainer.start()
            time.sleep(.3)
            self.assertTrue(drainer.is_alive(), 'the drain waits for the admitted callback')
            self.assertNotIn('offers.clear', self.bridge.calls[-1:])
            go.set()
            poller.join(30)
            drainer.join(60)
        self.assertTrue(results['drained'])
        self.assertEqual(self.bridge.calls[-1], 'offers.clear', 'cleared last')
        self.assertIsNone(self.adapter.claim(str(uuid.uuid4()), owner_id, dict(self.entry), time.time() + 28))
        wait_for(lambda: self.lease_free(request), message='lease released')

    def test_a_stop_mid_ask_is_recovered_at_start_up_and_fenced_until_then(self):
        gate = self.block('holds.lookup')
        owner_id, request = self.offered()
        self.assertIsNotNone(self.poll())
        old = self.adapter
        for ask in list(old._asks.values()):              # the process ends: its lease goes with it
            old._close(ask)
        old._enabled = False
        restarted = self.mount(start=str(uuid.uuid4()))
        self.assertTrue(restarted.fenced(owner_id), 'fenced before recovery has run')
        self.assertTrue(restarted.fenced(str(uuid.uuid4())), 'and so is everything else')
        fence = restarted.recover([self.start_id])
        gate.set()
        self.assertEqual(fence, set())
        self.assertFalse(restarted.fenced(owner_id))
        self.assertEqual(self.bridge.holds[owner_id]['hold']['host_recording'], 'recorded', 'nothing lost')
        with self.f.owner.lock:
            self.assertEqual(restarted._linked(owner_id)[0]['claim'], 'claimed')
        self.assertTrue(self.lease_free(request))
        restarted.stop()

    def test_an_exact_claim_already_written_is_confirmed_not_written_again(self):
        self.bridge.lose.add('holds.recorded')
        owner_id, _ = self.offered()
        self.assertIsNotNone(self.poll())
        wait_for(lambda: self.bridge.calls.count('holds.recorded') >= 1, message='first recorded attempt')
        self.adapter.stop()
        self.bridge.lose.clear()
        self.bridge.holds[owner_id]['hold']['host_recording'] = 'awaiting'   # lost before the bridge kept it
        restarted = self.mount(start=str(uuid.uuid4()))
        with mock.patch.object(restarted, '_write_claim', side_effect=AssertionError('written twice')):
            self.assertEqual(restarted.recover([self.start_id]), set())
        self.assertEqual(self.bridge.holds[owner_id]['hold']['host_recording'], 'recorded')
        restarted.stop()

    def test_the_callback_key_is_registered_and_a_cleared_start_never_comes_back(self):
        self.assertEqual(self.adapter.register_callback(4242, 'f' * 64), 'registered')
        self.assertTrue(self.adapter.drain(5))
        self.assertEqual(self.adapter.register_callback(4242, 'f' * 64), 'refused')

    # Before copying --------------------------------------------------------------------------------------------
    def test_the_check_before_copying_refuses_with_todays_words(self):
        f = self.f
        service = relay.RelayClaudeService.__new__(relay.RelayClaudeService)
        service.store, service.requests, service.messaging, service.adapter = f.store, f.requests, f.messaging, \
            self.adapter
        service._current = lambda destination: ('scope', None, dict(self.entry))
        for answer, refused in (({'state': 'ready', 'reason': None}, False),
                                ({'state': 'busy', 'reason': 'offer'}, True),
                                ({'state': 'refused', 'reason': 'scope_changed'}, True), (None, True)):
            with self.subTest(answer=answer):
                self.bridge.before['offers.check'] = (lambda payload, timeout: (_ for _ in ()).throw(
                    ConnectionError('fictional'))) if answer is None else None
                if answer is not None:
                    self.bridge.offers_check = lambda answer=answer, **_: answer
                r = self.intent()
                self.assertEqual(service._refuse_blocked_send(r['id'], r['capability'], dict(
                    revision=r['revision'], fingerprint=r['fingerprint']), self.entry['agent']), refused)
                with f.store._gate():
                    row = f.store.db.execute('SELECT error,stage FROM attachment_requests WHERE id=?',
                                             (r['id'],)).fetchone()
                self.assertEqual(row['error'].strip() == EARLIER_DELIVERY_UNRESOLVED, refused)
                self.assertEqual(row['stage'], 'intent', 'nothing was copied')

    # The review's cases (cdbf700) -----------------------------------------------------------------------------
    def test_the_recorder_reading_none_late_never_settles_the_next_call(self):
        gates, asks, threads = {}, [], []
        original = self.adapter._recording

        def gated(owner, ask=None):                       # each recorder waits for its own call's gate
            gates[ask.call] = threading.Event()
            asks.append(ask)
            threads.append(original(owner, ask))
            return threads[-1]

        def per_call(arguments, timeout):
            gate = gates.get(arguments.get('call_id'))
            if threading.current_thread().name == 'relay-record' and gate is not None and not gate.wait(timeout):
                raise TimeoutError('fictional bridge stall')
        self.addCleanup(lambda: [gate.set() for gate in gates.values()])
        clock = Clock()
        with self.driven(clock), mock.patch.object(self.adapter, '_recording', side_effect=gated):
            owner_id, request = self.offered()
            self.bridge.before['holds.lookup'] = per_call
            self.assertIsNone(self.poll(after_answer=lambda a: setattr(clock, 't', a['proof_expires_at'] + .001)))
            clock.t += 1
            self.assertIsNotNone(self.poll(), 'poll 2 settles call 1 by its own ID and is handed out')
        first, second = asks
        gates[first.call].set()                           # call 1's recorder now reads its "none", after poll 2
        threads[0].join(10)
        self.assertFalse(threads[0].is_alive(), 'call 1 recorder ended')
        self.assertEqual(second.state, 'answered')
        self.assertFalse(self.lease_free(request), "call 1's late none never lets call 2's lease go")
        gates[second.call].set()
        self.recorded(owner_id)
        wait_for(lambda: self.lease_free(request), message='lease released by its own recording')

    def test_a_call_settled_by_its_recorder_during_the_next_poll_does_not_refuse_it(self):
        gate = self.block('holds.lookup')
        clock = Clock()
        settle = self.adapter._settle_earlier

        def after_recorder(earlier, call):                # poll 2 has read the earlier ask; its recorder now acts
            gate.set()
            wait_for(lambda: earlier.state == 'done', message='recorder settled call 1')
            return settle(earlier, call)
        with self.driven(clock):
            owner_id, _ = self.offered()
            self.assertIsNone(self.poll(after_answer=lambda a: setattr(clock, 't', a['proof_expires_at'] + .001)))
            clock.t += 1
            with mock.patch.object(self.adapter, '_settle_earlier', side_effect=after_recorder):
                self.assertIsNotNone(self.poll(), 'not refused')
        self.recorded(owner_id)

    def test_the_watchdog_is_armed_when_the_lease_is_taken(self):
        stuck, go = threading.Event(), threading.Event()
        check = self.adapter._check_work

        def stuck_check(*args):
            stuck.set()
            go.wait(10)
            return check(*args)
        owner_id, request = self.offered()                # the inherited offer runs the same check: not stuck
        self.keys(request)
        with mock.patch.object(relay, 'LEASE_GRACE', .3), mock.patch.object(standin, 'CUTOFF', 1.0), \
                mock.patch.object(self.adapter, '_check_work', side_effect=stuck_check):
            results = {}
            poller = threading.Thread(target=lambda: results.update(claim=self.poll()))
            poller.start()
            self.assertTrue(stuck.wait(10))
            self.assertFalse(self.lease_free(request), 'the stuck call holds the lease')
            wait_for(lambda: self.lease_free(request), 5, 'a stuck check holds the lease no longer than its bound')
            go.set()
            poller.join(30)
        self.assertIsNone(results['claim'], 'a call whose lease was closed is not answered')
        self.assertFalse(self.adapter._live)

    def test_a_backward_clock_step_does_not_keep_the_lease(self):
        self.block('holds.lookup')
        clock = Clock()
        with mock.patch.object(relay, 'LEASE_GRACE', .3), mock.patch.object(standin, 'CUTOFF', 1.0):
            owner_id, request = self.offered()
            with self.driven(clock):
                self.assertIsNotNone(self.poll())
                clock.t -= 3600                           # the wall clock steps back an hour
                wait_for(lambda: self.lease_free(request), 5, 'released on the monotonic bound')
        self.assertTrue(self.adapter.fenced(owner_id))

    def test_a_drain_cut_short_closes_every_lease_it_did_not_see_settled(self):
        self.block('holds.lookup')
        owner_id, request = self.offered()
        self.assertIsNotNone(self.poll())
        self.assertFalse(self.adapter.drain(.3), 'cut short')
        self.assertTrue(self.lease_free(request))
        self.assertFalse(self.adapter._live, 'no lease is left open')
        self.assertTrue(self.adapter.fenced(owner_id), 'and the handed-out request stays fenced')

    def test_the_lease_is_closed_before_an_ask_is_marked_done(self):
        owner_id, request = self.offered()
        close = self.adapter._close
        seen = []

        def slow_close(ask):
            time.sleep(.3)
            return close(ask)
        with mock.patch.object(self.adapter, '_close', side_effect=slow_close):
            self.assertIsNotNone(self.poll())
            ask = self.adapter._asks[owner_id]
            wait_for(lambda: ask.state == 'done', message='done')
            seen.append(self.lease_free(request))
        self.assertEqual(seen, [True])

    def test_a_call_arriving_during_the_drain_is_refused(self):
        self.block('holds.lookup')
        owner_id, _ = self.offered()
        self.assertIsNotNone(self.poll())                 # one answered ask the drain waits for
        drained = threading.Thread(target=self.adapter.drain, args=(2,))
        drained.start()
        time.sleep(.2)
        self.assertTrue(drained.is_alive(), 'still waiting for the answered ask')
        self.assertFalse(self.adapter._admission, 'admission is closed while the drain waits')
        self.assertIsNone(self.adapter.claim(str(uuid.uuid4()), owner_id, dict(self.entry), time.time() + 28),
                          'a call arriving during the drain is refused')
        drained.join(10)

    def test_the_request_is_fenced_before_its_lease_is_let_go(self):
        self.block('holds.lookup')
        seen = []
        close = self.adapter._close

        def watched(ask):
            seen.append(ask.owner_id in self.adapter._fence)
            return close(ask)
        with mock.patch.object(relay, 'LEASE_GRACE', .3), mock.patch.object(standin, 'CUTOFF', 1.0), \
                mock.patch.object(self.adapter, '_close', side_effect=watched):
            owner_id, request = self.offered()
            self.assertIsNotNone(self.poll())
            wait_for(lambda: self.lease_free(request), 5, 'released at the bound')
        self.assertEqual(seen, [True])

    def test_one_conflicting_read_is_not_a_refusal_for_good(self):
        owner_id, _ = self.offered()
        prepare, calls = self.adapter._prepare, []

        def once(*args):
            calls.append(1)
            if len(calls) == 1:
                raise relay.LedgerError('protected_claude_conflict')   # a read that does not repeat
            return prepare(*args)
        with mock.patch.object(self.adapter, '_prepare', side_effect=once):
            self.assertIsNotNone(self.poll())
            self.recorded(owner_id)
        self.assertNotIn('refused', [h['hold']['host_recording'] for h in self.bridge.holds.values()])

    def test_a_database_error_in_recording_is_contained_and_retried(self):
        owner_id, _ = self.offered()
        write, calls = self.adapter._write_claim, []

        def once(*args):
            calls.append(1)
            if len(calls) == 1:
                raise sqlite3.OperationalError('database is locked')
            return write(*args)
        with mock.patch.object(self.adapter, '_write_claim', side_effect=once):
            self.assertIsNotNone(self.poll())
            self.recorded(owner_id)

    def test_a_compact_hold_confirms_only_the_claim_of_its_own_attempt(self):
        owner_id, _ = self.offered()
        self.assertIsNotNone(self.poll())
        self.recorded(owner_id)
        hold = self.bridge.holds[owner_id]['hold']
        compact = {k: v for k, v in hold.items() if k not in ('offer', 'entry')}
        self.assertEqual(self.adapter._commit(owner_id, dict(compact, state='compact')), 'recorded')
        self.assertIsNone(self.adapter._commit(owner_id, dict(compact, state='compact', attempt_id=str(uuid.uuid4()))))

    def test_start_up_through_a_transient_fault_records_the_handout(self):
        gate = self.block('holds.lookup')
        owner_id, request = self.offered()
        self.assertIsNotNone(self.poll())
        old = self.adapter
        for ask in list(old._asks.values()):
            old._close(ask)
        old._enabled = False
        restarted = self.mount(start=str(uuid.uuid4()))
        faults = {'holds.lookup': iter([True]), 'holds.unrecorded': iter([True])}   # each fails once at start-up

        def flaky(operation):
            def hook(arguments, timeout):
                if threading.current_thread().name != 'relay-record' and next(faults[operation], False):
                    raise ConnectionError('fictional bridge restart')
            return hook
        for operation in faults:
            self.bridge.before[operation] = flaky(operation)
        with mock.patch.object(relay, 'CADENCE', .1):
            fence = restarted.recover([self.start_id])
            self.assertIn(owner_id, fence, 'fenced after one failed lookup')
            wait_for(lambda: not restarted.fenced(owner_id), message='retried until definite')
        gate.set()
        self.assertEqual(self.bridge.holds[owner_id]['hold']['host_recording'], 'recorded')
        restarted._enabled = False

    def test_the_offers_two_times_come_from_one_source(self):
        seen = []
        self.bridge.before['offers.put'] = lambda arguments, timeout: seen.append(arguments)
        owner_id, request = self.offered()
        with self.f.store._gate():
            created = self.f.requests._request(request['id'])['created']
        created_at = int(created * 1000) / 1000
        self.assertEqual((seen[0]['created_at'], seen[0]['expires_at']),
                         (created_at, int((created_at + 900) * 1000) / 1000))
        self.assertIsNotNone(self.poll())
        self.recorded(owner_id)
        self.assertEqual(self.bridge.holds[owner_id]['hold']['offer']['expires_at'], seen[0]['expires_at'])

    def test_the_real_clean_up_and_prune_entry_points_refuse_a_relay_request_in_every_fenced_state(self):
        gate = self.block('holds.lookup')
        with mock.patch.object(relay, 'LEASE_GRACE', .3), mock.patch.object(standin, 'CUTOFF', 1.0):
            owner_id, request = self.offered()
            self.assertIsNotNone(self.poll())
            states = []
            for state in ('answered', 'unknown'):
                if state == 'unknown':
                    wait_for(lambda: self.adapter._asks[owner_id].state == 'unknown', 5, 'past its bound')
                self.assertTrue(self.adapter.fenced(owner_id))
                before = self.stored(request)
                status = self.f.status(request)
                with self.assertRaises(AttachmentError) as refused:
                    self.f.requests.begin_saved_cleanup(request['id'], request['capability'], status['revision'])
                states.append((state, 'saved clean-up', refused.exception.code))
                expected = self.f.mirror._expected(request['id'])
                with self.permission.operation('prune', request['id'], ()):
                    with self.assertRaises(relay.LedgerError) as pinned:
                        self.f.owner.prune_payload(owner_id, expected.digest, now_ms=int(time.time() * 1000) + 10**9)
                states.append((state, 'payload prune', pinned.exception.code))
                if state == 'answered':
                    with self.assertRaises(AttachmentError) as busy:
                        self.f.resources.close()
                    states.append((state, 'resource close', busy.exception.code))
                self.assertEqual(self.stored(request), before, 'byte-identical: nothing changed')
        gate.set()
        self.assertEqual(states, [('answered', 'saved clean-up', 'handoff_uncertain'),
                                  ('answered', 'payload prune', 'payload_pinned'),
                                  ('answered', 'resource close', 'resource_busy'),
                                  ('unknown', 'saved clean-up', 'handoff_uncertain'),
                                  ('unknown', 'payload prune', 'payload_pinned')])

    def stored(self, request):
        """Every stored byte a clean-up path could change for this request, and the workspace copy itself."""
        f = self.f
        with f.store._gate():
            rows = [tuple(f.store.db.execute('SELECT * FROM ' + table + ' WHERE ' + column + '=?',
                                             (request['id'],)).fetchall())
                    for table, column in (('attachment_requests', 'id'), ('attachment_outbox', 'request_id'),
                                          ('workspace_copies', 'request_id'))]
        copies = sorted(p.read_bytes() for p in Path(f.context.root).rglob('*') if p.is_file()
                        and '.watch-attachments' in p.parts)
        return rows, self.owner_rows(), copies


class CallbackAuthenticationTests(unittest.TestCase):
    def test_a_call_without_the_start_key_never_reaches_the_host(self):
        host = mock.Mock()
        host.claim.return_value = None
        fixture = next(c for c in SHARED if c['name'] == 'callback-wire-pair')
        raw = json.dumps(fixture['args']).encode()
        for key in ('', 'wrong', 'f' * 63):
            self.assertEqual(handle_claim(host, 'f' * 64, key, raw), REFUSED)
        host.claim.assert_not_called()
        handle_claim(host, 'f' * 64, 'f' * 64, raw)
        host.claim.assert_called_once()


FIXTURE = ROOT / 'duplum' / 'tests' / 'fixtures' / 'relay_contract_v1.json'
SHARED = json.loads(FIXTURE.read_text(encoding='utf-8'))
CLIENT_OPS = {'starts.register', 'offers.check', 'offers.put', 'offers.clear', 'holds.lookup', 'holds.unrecorded',
              'holds.recorded'}
CALLBACK = 'POST /attachment-relay/v1/claim'
CONTRACT_OPS = CLIENT_OPS | {'receipts.pending', 'receipts.refused', 'receipts.verdict', CALLBACK}
NEVER_SENT = {'clear-malformed', 'recorded-timeout-not-permanent'}   # calls the host never makes
DEFAULTS = {'holds.unrecorded': dict(after=0, limit=50), 'holds.recorded': dict(code=None)}


class SharedFixtureTests(unittest.TestCase):
    """Contract v1's shared fixture, replayed through the host's client: it builds exactly each case's arguments,
    accepts each answer, and maps each error. The receipt operations are C2b.2's."""

    def test_the_fixture_is_the_pinned_one_and_covers_the_contracts_operations(self):
        pin = re.search(r'"([0-9a-f]{64})"', (ROOT / 'duplum/tests/relay_contract_version.py').read_text()).group(1)
        self.assertEqual(hashlib.sha256(FIXTURE.read_bytes()).hexdigest(), pin)
        self.assertEqual({case['op'] for case in SHARED}, CONTRACT_OPS)

    def call(self, case, seen):
        args = case['args']

        def transport(operation, arguments, timeout):
            seen.append((operation, arguments))
            return case['expect']
        client = BridgeClient(transport, args.get('start', START))
        op = case['op']
        if op == 'starts.register':
            return client.starts_register(args['port'], args['key'])
        if op == 'offers.check':
            return client.offers_check(**args)
        if op == 'offers.put':
            return client.offers_put(**{k: v for k, v in args.items() if k != 'start'})
        if op == 'offers.clear':
            return client.offers_clear(args['starts'])
        if op == 'holds.lookup':
            return client.holds_lookup(args['request_id'], args.get('call_id'))
        if op == 'holds.unrecorded':
            return client.holds_unrecorded(args.get('after', 0), limit=args.get('limit', 50))
        return client.holds_recorded(**args)

    def test_every_case_the_client_makes(self):
        names = []
        for case in SHARED:
            if case['op'] not in CLIENT_OPS:
                continue
            with self.subTest(case=case['name']):
                seen, expect = [], case['expect']
                if case['name'] in NEVER_SENT:
                    with self.assertRaises(ValueError):
                        self.call(case, seen)
                    self.assertEqual(seen, [], 'refused before it is sent')
                elif expect.get('error') == 'conflict':
                    with self.assertRaises(BridgeConflict):
                        self.call(case, seen)
                elif expect.get('error') == 'unavailable':
                    with self.assertRaises(relay.BridgeUnavailable):
                        self.call(case, seen)
                else:
                    self.call(case, seen)
                if seen:                                   # the fixture spells defaults only sometimes
                    defaults = DEFAULTS.get(case['op'], {})
                    self.assertEqual(seen, [(case['op'], dict(defaults, **case['args']))], "the case's arguments")
                names.append(case['name'])
        self.assertGreaterEqual(len(names), 40)

    def test_the_callback_cases(self):
        for case in SHARED:
            if case['op'] != CALLBACK:
                continue
            with self.subTest(case=case['name']):
                parsed = parse_claim(json.dumps(case['args']).encode())
                self.assertEqual(parsed['entry']['receipt_only'], False)
                host = mock.Mock()
                if case['name'] == 'callback-wire-pair':
                    host.claim.return_value = case['expect']
                    self.assertEqual(json.loads(handle_claim(host, 'k', 'k', json.dumps(case['args']).encode())),
                                     case['expect'])
                else:                                      # an oversized answer or envelope is never sent
                    host.claim.return_value = dict(SHARED_PAIR, envelope='x' * (
                        40000 if case['name'] == 'callback-oversized-answer' else 4001))
                    self.assertEqual(handle_claim(host, 'k', 'k', json.dumps(case['args']).encode()), REFUSED)


SHARED_PAIR = next(c for c in SHARED if c['name'] == 'callback-wire-pair')['expect']


if __name__ == '__main__':
    unittest.main()
