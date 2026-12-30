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
import copy
import re
import sqlite3
from pathlib import Path
import sys
import threading
import time
import types
import unittest
from unittest import mock
import uuid

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE.parent / 'src'))
sys.path.insert(0, str(HERE))
import attachments_bridge_namespace
import attachments_materialize
from attachments_claude_service import EARLIER_DELIVERY_UNRESOLVED
from attachments_types import AttachmentError
import claude_relay_bridge_standin as standin
import claude_relay_bridge_client as relay_client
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


def fixture_failure(error):
    """What stopped the shared fixture being built, with the cause its namespace fence suppresses ('from None'):
    Python still keeps that cause as the error's __context__."""
    return 'the shared fixture could not be built: %r (reason %r); its hidden cause: %r' % (
        error, getattr(error, 'reason', None), error.__context__)


def wall(clock):
    """The time module as one module sees it, its wall clock replaced: patched into that module only, never into
    the process's time.time, so no other thread's clock moves."""
    module = types.SimpleNamespace(**{name: getattr(time, name) for name in dir(time) if not name.startswith('__')})
    module.time = clock
    return module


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


FIXTURE = ROOT / 'duplum' / 'tests' / 'fixtures' / 'relay_contract_v1.json'
CONTRACT = json.loads(FIXTURE.read_text(encoding='utf-8'))
VALUES, SHARED = CONTRACT['values'], CONTRACT['cases']
START = VALUES['start']


def concrete(value):
    """A fixture value made concrete for replay: '$NAME' from 'values', each '<any:...>' one valid instance, each
    '<...-of:NAME>' computed as the fixture's rules say."""
    if isinstance(value, dict):
        return {k: concrete(v) for k, v in value.items()}
    if isinstance(value, list):
        return [concrete(v) for v in value]
    if not isinstance(value, str):
        return value
    if value.startswith('$'):
        return VALUES[value[1:]]
    if value.startswith('<') and value.endswith('>'):
        kind, _, name = value[1:-1].partition(':')
        if kind == 'any':
            return {'time': 1767225600.5, 'int': 1, 'digest': 'd' * 64, 'object': {}}.get(name, [])
        if kind == 'digest-of':
            return hashlib.sha256(VALUES[name].encode('utf-8')).hexdigest()
        if kind == 'ms-as-seconds':
            return VALUES[name] / 1000
        if kind == 'bytes-longer-than':
            return 'x' * (int(name) + 1)
        if kind == 'receipt-key':
            return 'e' * 63 + name                      # the N-th stored completion's key, read back
        if kind == 'refused-at':
            return 1767225601.0 + int(name)
    return value


def case(name):
    return next(c for c in SHARED if c['name'] == name)


def page(name):
    """A receipt-page case's answer made concrete; its '<any:object>' body is the stored plugin event, which
    always names the page's request and attempt (the decoder refuses one that does not)."""
    answer = concrete(case(name)['expect'])
    if answer.get('receipt') is not None:
        r = answer['receipt']
        r['body'] = dict(r['body'], request_id=r['request_id'], attempt_id=r['attempt_id'])
    return answer


class MalformedAnswerTests(unittest.TestCase):
    """Answers outside the contract's shapes are 'unavailable', never taken as results (the fixture's valid answers
    and errors are replayed in SharedFixtureTests)."""

    def client(self, answer, seen=None):
        def transport(operation, arguments, timeout):
            if seen is not None:
                seen.append((operation, arguments, timeout))
            if isinstance(answer, Exception):
                raise answer
            return answer
        return BridgeClient(transport, START)

    def test_malformed_answers_are_unavailable(self):
        rid, hold = VALUES['request'], concrete(case('lookup_handed_out')['expect'])
        self.assertEqual(self.client(hold).holds_lookup(rid)[0], 'handed_out')
        for broken in (dict(hold, state='later'), dict(hold, host_recording='refused'), dict(hold, extra=1),
                       {k: v for k, v in hold.items() if k != 'entry'}, {k: v for k, v in hold.items() if k != 'request_id'},
                       dict(hold, entry=dict(hold['entry'], receipt_only=True)),
                       dict(hold, offer=dict(hold['offer'], admission_digest='c' * 64)),
                       dict(hold, offer=dict(hold['offer'], expires_ms=hold['offer']['expires_ms'] + 1)),
                       dict(hold, request_id=VALUES['request_other'],     # a whole hold, of another request
                            offer=dict(hold['offer'], request_id=VALUES['request_other']))):
            with self.subTest(broken=sorted(broken)), self.assertRaises(relay.BridgeUnavailable):
                self.client(broken).holds_lookup(rid)
        for answer in ({'state': 'busy', 'reason': None}, {'state': 'ready'}, {'state': 'refused', 'reason': 'expired'}):
            with self.subTest(answer=answer), self.assertRaises(relay.BridgeUnavailable):
                self.client(answer).offers_check(VALUES['chat'], VALUES['enrollment'], VALUES['grant'], VALUES['project'])
        for answer in (dict(holds=[], next=0), dict(holds=[hold] * 51, next=None), dict(holds=[])):
            with self.subTest(answer=str(answer)[:40]), self.assertRaises(relay.BridgeUnavailable):
                self.client(answer).holds_unrecorded(0)

    def test_raised_conflicts_odd_reasons_and_oversized_times_are_unavailable(self):
        rid, hold = VALUES['request'], concrete(case('lookup_handed_out')['expect'])
        with self.assertRaises(relay.BridgeUnavailable):     # only the wire object is a conflict
            self.client(BridgeConflict('raised by the transport')).holds_lookup(rid)
        check = lambda answer: self.client(answer).offers_check(VALUES['chat'], VALUES['enrollment'], VALUES['grant'],
                                                                VALUES['project'])
        not_ready = lambda reason: self.client(dict(state='refused', reason='not_ready', check=dict(
            state='busy', reason=reason))).offers_put(**{k: v for k, v in concrete(case('put_accepted')['args']).items()
                                                         if k != 'start'})
        huge = 10 ** 400
        for name, attempt in (('a list as the check reason', lambda: check(dict(state='busy', reason=['hold']))),
                              ('a list as the state', lambda: check(dict(state=['busy'], reason='hold'))),
                              ("a list in a put's check", lambda: not_ready(['offer'])),
                              ('a list as the refusal reason', lambda: self.client(dict(
                                  state='refused', reason=['expired'])).offers_put(**{
                                      k: v for k, v in concrete(case('put_accepted')['args']).items() if k != 'start'})),
                              ('an oversized handout time', lambda: self.client(dict(
                                  hold, handed_out_at=huge)).holds_lookup(rid)),
                              ('an oversized release time', lambda: self.client(dict(
                                  hold, released_at=huge)).holds_lookup(rid)),
                              ('an oversized offer time', lambda: self.client(dict(hold, offer=dict(
                                  hold['offer'], created_ms=huge, expires_ms=huge + 900000))).holds_lookup(rid)),
                              ('an oversized float time', lambda: self.client(dict(
                                  hold, handed_out_at=1e300)).holds_lookup(rid))):
            with self.subTest(name), self.assertRaises(relay.BridgeUnavailable):
                attempt()

    def test_malformed_receipt_pages_and_verdicts_are_unavailable(self):
        good = page('pending_one')
        r = good['receipt']
        self.assertEqual(self.client(good).receipts_pending(0), (r, good['next']))
        for broken in (dict(good, receipt=dict(r, chat='c:' + VALUES['request_other'])),
                       dict(good, receipt=dict(r, enrollment=VALUES['grant'])),
                       dict(good, receipt=dict(r, key='K' * 64)), dict(good, receipt=dict(r, body=[])),
                       dict(good, receipt=dict(r, ordinal=-1)), dict(good, receipt=dict(r, committed_at=10 ** 400)),
                       dict(good, receipt=dict(r, extra=1)), dict(good, next=0), dict(good, next=None),
                       dict(good, receipt=dict(r, body=dict(r['body'], request_id=VALUES['request_other']))),
                       dict(good, receipt=dict(r, body=dict(r['body'], attempt_id=VALUES['request_other']))),
                       dict(receipt=None, next=3)):
            with self.subTest(broken=str(broken)[:60]), self.assertRaises(relay.BridgeUnavailable):
                self.client(broken).receipts_pending(0)
        verdict = dict(request_id=VALUES['request'], attempt_id=VALUES['attempt'], key='e' * 64, outcome='first',
                       witness=VALUES['witness_first'])
        for answer in ({'state': 'collision'}, {'state': 'first', 'extra': 1}, {}):
            with self.subTest(answer=answer), self.assertRaises(relay.BridgeUnavailable):
                self.client(answer).receipts_verdict(**verdict)
        for wrong in (dict(verdict, outcome='refused'), dict(verdict, witness='claude_attachment_conflict'),
                      dict(verdict, outcome='later')):
            with self.subTest(wrong=wrong['outcome']), self.assertRaises(ValueError):
                self.client({'state': wrong['outcome']}).receipts_verdict(**wrong)

    def test_the_refusal_comes_only_on_the_refused_page(self):
        good = page('refused_one')
        r = good['receipt']
        self.assertEqual(self.client(good).receipts_refused(0)[0]['refused_at'], r['refused_at'])
        for broken in ({k: v for k, v in r.items() if k != 'refused_at'}, {k: v for k, v in r.items() if k != 'refusal'},
                       dict(r, refusal='later'), dict(r, refusal=['mirror_conflict']), dict(r, refused_at=10 ** 400)):
            with self.subTest(broken=str(broken)[:60]), self.assertRaises(relay.BridgeUnavailable):
                self.client(dict(good, receipt=broken)).receipts_refused(0)
        with self.assertRaises(relay.BridgeUnavailable):                # the pending page has neither key
            self.client(good).receipts_pending(0)

    def test_errors_timeouts_and_deadlines(self):
        seen = []
        for error in (TimeoutError('fictional'), ConnectionError('fictional'), ValueError('fictional')):
            with self.assertRaises(relay.BridgeUnavailable):
                self.client(error, seen).holds_lookup(VALUES['request'], timeout=60)
        with self.assertRaises(relay.BridgeUnavailable):
            self.client(TimeoutError('fictional'), seen).offers_clear([START])
        self.assertEqual([call[2] for call in seen], [5.0, 5.0, 5.0, 5.0], 'every call has a deadline of at most 5 s')


@unittest.skipUnless(os.name == 'posix' and base.GIT, 'Requires private POSIX SQLite fixtures and Git.')
class RelayHostTests(unittest.TestCase):
    setUp_base = base.ClaudeAttachmentAdapterTests.setUp
    staged = base.ClaudeAttachmentAdapterTests.staged
    reconcile = base.ClaudeAttachmentAdapterTests.reconcile

    def setUp(self):
        self.now = time.time                              # every clock the host and the bridge read here
        quiet = mock.patch.object(relay, 'WAKE', 3600)       # the verdict worker waits for a request or this
        quiet.start()
        self.addCleanup(quiet.stop)
        self.bridge = standin.StandInBridge(clock=lambda: self.now())
        self.start_id = str(uuid.uuid4())
        try:
            self.setUp_base()
        except Exception as error:                        # the fence hides its cause ('from None'): name it, then
            raise AssertionError(fixture_failure(error)) from error.__context__     # fail exactly as before
        f, permission = self.f, self.permission
        self.bridge.probe = lambda: ('owner lock' if f.messaging.lock._is_owned() else
                                     'writer' if f.owner._writer_active and f.owner._writer_thread == threading.get_ident()
                                     else 'claim scope' if getattr(permission.thread, 'scope', None) else None)
        self.adapters = [self.adapter]
        self.addCleanup(self.let_go)
        self.adapter.recover([])

    def let_go(self):
        """The test process's leases end with it: each adapter stops, and every relay thread it started is joined
        (bounded) before the locks close."""
        for adapter in self.adapters:
            adapter.stop()
            for ask in list(adapter._asks.values()):
                adapter._close(ask)
        for adapter in self.adapters:
            self.assertTrue(adapter.join(10), 'every relay thread ended')

    def mount(self, *, install=False, reconcile=True, start=None):
        f = self.f
        client = BridgeClient(self.bridge.transport, start or self.start_id)
        adapter = relay.RelayClaudeAdapter(f.requests, f.owner, f.mirror, f.resources, f.materializer,
            owner_scope=self.permission.operation, reconcile=self.reconcile if reconcile else None,
            allow_install=install, enabled=True, clock=lambda: self.now(), bridge=client)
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
        self.entry['last_seen'] = self.now()
        self.assertTrue(self.adapter.offer(request['id'], saved, self.binding, enrollment=self.entry))
        return self.f.mirror._expected(request['id']).admission.owner_request_id, request

    def poll(self, adapter=None, **kwargs):
        self.entry['last_seen'] = self.now()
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

    def background(self, work):
        """Run work on a thread; the result is read only once its own event says it has finished."""
        done, result = threading.Event(), {}

        def run():
            try:
                result['value'] = work()
            finally:
                done.set()
        threading.Thread(target=run).start()
        return done, result

    def ended(self, running, seconds=30):
        done, result = running
        self.assertTrue(done.wait(seconds), 'finished')
        return result.get('value')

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
        """Every clock the window depends on, each where it is read: the host's and the bridge's (self.now), the
        relay's and the proof's wall clock (their modules only, never the process's time.time), the store's."""
        stack = contextlib.ExitStack()
        stack.enter_context(mock.patch.object(relay, 'time', wall(clock)))
        stack.enter_context(mock.patch.object(attachments_materialize, 'time', wall(clock)))
        stack.enter_context(mock.patch.object(self.f.requests.store, 'clock', clock))
        stack.enter_context(mock.patch.object(self, 'now', clock))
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
        self.entry['last_seen'] = self.now()
        self.assertFalse(self.adapter.offer(request['id'], saved, self.binding, enrollment=self.entry),
                         'an expired offer with its ask outstanding is not replaced')

    def test_a_refused_put_drops_the_offer_and_leaves_the_request_unknown(self):
        self.bridge.retired.add(self.start_id)
        request, saved, _ = self.staged()
        self.entry['last_seen'] = self.now()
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
        with mock.patch.object(self.adapter, '_claim', side_effect=paused):
            poller = self.background(self.poll)
            self.assertTrue(entered.wait(10))
            drainer = self.background(lambda: self.adapter.drain(30))
            wait_for(lambda: not self.adapter._admission, message='the drain has begun')
            self.assertFalse(drainer[0].is_set(), 'the drain waits for the admitted callback')
            self.assertNotIn('offers.clear', self.bridge.calls[-1:])
            go.set()
            self.ended(poller)
            drained = self.ended(drainer, 60)
        self.assertTrue(drained)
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
            poller = self.background(self.poll)
            self.assertTrue(stuck.wait(10))
            self.assertFalse(self.lease_free(request), 'the stuck call holds the lease')
            wait_for(lambda: self.lease_free(request), 5, 'a stuck check holds the lease no longer than its bound')
            go.set()
            claim = self.ended(poller)
        self.assertIsNone(claim, 'a call whose lease was closed is not answered')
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
        gate = self.block('holds.lookup')                 # the recorder waits, so the ask is there to be read
        owner_id, request = self.offered()
        self.keys(request)
        done, seen = self.adapter._done, []

        def watched(ask):                                 # under the adapter's lock, at the moment it is done
            if ask.state != 'done':
                seen.append(self.lease_free(request))
            return done(ask)
        with mock.patch.object(self.adapter, '_done', side_effect=watched):
            self.assertIsNotNone(self.poll())
            ask = self.adapter._asks[owner_id]
            gate.set()
            wait_for(lambda: ask.state == 'done', message='done')
        self.assertEqual(seen, [True], 'the lease was free when the ask became done')

    def test_a_call_arriving_during_the_drain_is_refused(self):
        gate = self.block('holds.lookup')
        owner_id, _ = self.offered()
        self.assertIsNotNone(self.poll())                 # one answered ask the drain waits for
        drained = self.background(lambda: self.adapter.drain(30))
        wait_for(lambda: not self.adapter._admission, message='the drain has begun')
        self.assertFalse(drained[0].is_set(), 'still waiting for the answered ask')
        self.assertIsNone(self.adapter.claim(str(uuid.uuid4()), owner_id, dict(self.entry), time.time() + 28),
                          'a call arriving during the drain is refused')
        gate.set()
        self.assertTrue(self.ended(drained), 'drained once the ask was recorded')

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

    def test_start_up_retries_its_clear_and_first_scan_then_the_page_scan_finds_the_handout(self):
        self.bridge.lose.add('holds.recorded')              # the claim is written; its acknowledgement is lost
        owner_id, _ = self.offered()
        self.assertIsNotNone(self.poll())
        wait_for(lambda: self.bridge.calls.count('holds.recorded') >= 1, message='first recorded attempt')
        self.adapter.stop()
        self.bridge.lose.clear()
        self.bridge.holds[owner_id]['hold']['host_recording'] = 'awaiting'   # only the page scan can find it now
        with self.f.owner.lock:
            self.assertNotEqual(self.adapter._linked(owner_id)[0]['claim'], 'unclaimed')
        restarted = self.mount(start=str(uuid.uuid4()))
        faults = {'clear': iter([True]), 'scan': iter([True])}

        def clear_once(arguments, timeout):
            if next(faults['clear'], False):
                raise ConnectionError('fictional bridge restart')
        self.bridge.before['offers.clear'] = clear_once
        profile_ids = relay._profile_ids

        def scan_once(db):
            if next(faults['scan'], False):
                raise sqlite3.OperationalError('database is locked')
            return profile_ids(db)
        with mock.patch.object(relay, 'CADENCE', .05), mock.patch.object(relay, '_profile_ids', side_effect=scan_once), \
                mock.patch.object(restarted, '_write_claim', side_effect=AssertionError('written twice')):
            self.assertEqual(restarted.recover([self.start_id]), set())
        self.assertEqual((next(faults['clear'], 'spent'), next(faults['scan'], 'spent')), ('spent', 'spent'))
        self.assertEqual(self.bridge.holds[owner_id]['hold']['host_recording'], 'recorded')
        self.assertTrue(restarted._admission)
        restarted.stop()

    def test_admission_stays_closed_while_start_up_retries(self):
        restarted = self.mount(start=str(uuid.uuid4()))
        at_retry, go = threading.Event(), threading.Event()
        faults = iter([1, 2])

        def clear_once(arguments, timeout):
            attempt = next(faults, None)
            if attempt == 2:                                 # the first failure has been handled: retrying now
                at_retry.set()
                go.wait(5)
            if attempt is not None:
                raise ConnectionError('fictional bridge restart')
        self.bridge.before['offers.clear'] = clear_once
        with mock.patch.object(relay, 'CADENCE', .05):
            runner = self.background(lambda: restarted.recover([self.start_id]))
            self.assertTrue(at_retry.wait(5))
            self.assertFalse(restarted._admission)
            self.assertTrue(restarted.fenced(str(uuid.uuid4())), 'fenced while recovery retries')
            go.set()
            self.ended(runner)
        self.assertTrue(restarted._admission)
        restarted.stop()

    def test_settling_an_earlier_call_reads_its_state_once(self):
        gate = self.block('holds.lookup')                 # call 1's recorder is still waiting on the bridge
        clock = Clock()
        main = threading.get_ident()
        adapter = self.adapter

        class SettledJustAfterTheRead(relay._Ask):
            """The recorder settles call 1 just after the first read of its state on this thread."""
            def __getattribute__(self, name):
                value = object.__getattribute__(self, name)
                if name == 'state' and object.__getattribute__(self, 'armed') and threading.get_ident() == main:
                    object.__setattr__(self, 'armed', False)
                    held = object.__getattribute__(self, 'held')
                    object.__setattr__(self, 'held', None)
                    object.__setattr__(self, 'closing', True)
                    held.__exit__(None, None, None)
                    object.__getattribute__(self, 'released').set()
                    object.__setattr__(self, 'state', 'done')
                    adapter._asks.pop(object.__getattribute__(self, 'owner_id'), None)
                    adapter._live.discard(self)
                return value
        settle = adapter._settle_earlier

        def armed(earlier, call):
            object.__setattr__(earlier, 'armed', True)
            earlier.__class__ = SettledJustAfterTheRead
            return settle(earlier, call)
        with self.driven(clock):
            owner_id, request = self.offered()
            self.assertIsNone(self.poll(after_answer=lambda a: setattr(clock, 't', a['proof_expires_at'] + .001)))
            clock.t += 1
            with mock.patch.object(adapter, '_settle_earlier', side_effect=armed):
                self.assertIsNotNone(self.poll(), 'poll 2 is not refused')
        gate.set()
        self.recorded(owner_id)
        wait_for(lambda: self.lease_free(request), message='lease released')

    def test_a_conflicting_acknowledgement_is_not_sent_again_and_stays_fenced(self):
        sent = []

        def conflicting(**arguments):
            sent.append(arguments)
            return {'error': 'conflict'}
        self.bridge.holds_recorded = conflicting
        owner_id, request = self.offered()
        with mock.patch.object(relay, 'CADENCE', .05):
            self.assertIsNotNone(self.poll())
            wait_for(lambda: self.lease_free(request), message='let go once fenced')
            self.assertTrue(self.adapter.fenced(owner_id))
            for _ in range(3):
                self.assertFalse(self.adapter._recover_one(owner_id), 'not settled')
        self.assertEqual(len(sent), 1, 'never sent again with the same arguments')
        self.assertTrue(self.adapter.fenced(owner_id))

    # The lease, its owner lock and shutdown --------------------------------------------------------------------
    def gated_hold(self, *, on_enter=None, on_exit=None):
        """The resource lease, with a pause at its acquisition or release (each bounded)."""
        hold = self.f.resources.hold

        class Paused:
            def __init__(self, keys, **kwargs):
                self.inner = hold(keys, **kwargs)

            def __enter__(self):
                if on_enter is not None:
                    on_enter()
                return self.inner.__enter__()

            def __exit__(self, *exc):
                if on_exit is not None:
                    on_exit()
                return self.inner.__exit__(*exc)
        return mock.patch.object(self.adapter._resources, 'hold', side_effect=Paused)

    def test_a_drain_before_the_ask_is_registered_refuses_it_and_no_lease_is_taken(self):
        owner_id, request = self.offered()
        self.keys(request)
        at_register, go, taken = threading.Event(), threading.Event(), []
        resource_keys = self.adapter._requests.resource_keys

        def paused(request_id):
            keys = resource_keys(request_id)
            at_register.set()
            go.wait(5)
            return keys
        with mock.patch.object(self.adapter._requests, 'resource_keys', side_effect=paused), \
                self.gated_hold(on_enter=lambda: taken.append(1)):
            poller = self.background(self.poll)
            self.assertTrue(at_register.wait(5))
            drained = self.background(lambda: self.adapter.drain(30))   # it waits for the call in flight
            wait_for(lambda: not self.adapter._admission, message='admission closed')
            self.assertEqual(self.adapter._in_flight, 1)
            go.set()                                      # the call reaches its registration while the drain waits
            self.assertIsNone(self.ended(poller))
            self.ended(drained)
        self.assertEqual(taken, [], 'no lease is taken after the drain')
        self.assertFalse(self.adapter._live)
        self.assertTrue(self.lease_free(request))

    def test_a_drain_during_acquisition_lets_the_lease_go_where_it_was_taken(self):
        owner_id, request = self.offered()
        self.keys(request)
        acquiring, go = threading.Event(), threading.Event()

        def pause():
            acquiring.set()
            go.wait(5)
        with self.gated_hold(on_enter=pause):
            poller = self.background(self.poll)
            self.assertTrue(acquiring.wait(5))
            ask = next(iter(self.adapter._live))
            self.assertFalse(self.adapter.drain(.1), 'cut short: one lease being taken')
            self.assertFalse(ask.released.is_set(), 'not yet released: it is still being taken')
            go.set()
            self.assertIsNone(self.ended(poller))
        self.assertTrue(ask.released.is_set())
        self.assertIsNone(ask.held, 'never published')
        self.assertFalse(self.adapter._live)
        self.assertTrue(self.lease_free(request))

    def test_an_ask_is_done_only_once_another_threads_release_has_finished(self):
        self.block('holds.lookup')
        releasing, go = threading.Event(), threading.Event()

        def pause():
            releasing.set()
            go.wait(5)
        owner_id, request = self.offered()
        with self.gated_hold(on_exit=pause):
            self.assertIsNotNone(self.poll())
            ask = self.adapter._asks[owner_id]
            closer = self.background(lambda: self.adapter._lease_bound(ask))
            self.assertTrue(releasing.wait(5))
            self.adapter._finish(ask)
            self.assertNotEqual(ask.state, 'done', 'not done while the other thread is still releasing')
            self.assertIn(owner_id, self.adapter._asks)
            go.set()
            self.ended(closer)
        self.assertEqual(ask.state, 'done')
        self.assertNotIn(owner_id, self.adapter._asks)
        self.assertTrue(self.lease_free(request))

    # Verdicts (C2b.2) ------------------------------------------------------------------------------------------
    def completed(self, owner_id, claim, **overrides):
        """The plugin's completed report for this claim, stored by the bridge."""
        body = dict({'request_id': owner_id, 'attempt_id': claim['attempt_id'], 'native_id': self.entry['agent'][2:],
                     'generation': self.entry['generation'], 'client_id': self.entry['client_id'],
                     'kind': 'completed', 'turn_id': 'fictional-turn', 'event_id': str(uuid.uuid4()),
                     'occurred_at': 17, 'outcome': 'answered',
                     'answer': 'WATCH_REPLY ' + owner_id + '\nFictional answer.'}, **overrides)
        return self.bridge.complete(owner_id, body)

    def handed(self):
        owner_id, request = self.offered()
        claim = self.poll()
        self.assertIsNotNone(claim)
        self.recorded(owner_id)
        return owner_id, request, claim

    def verdict(self, key):
        """The receipt's latest verdict and what it holds: the witness, or the refusal code."""
        return next((r['verdict'], r['refusal'] if r['verdict'] == 'refused' else r['witness'])
                    for r in self.bridge.receipts if r['key'] == key)

    def test_a_stored_completion_gets_first_with_the_bridges_receipt_time(self):
        owner_id, request, claim = self.handed()
        key = self.completed(owner_id, claim)
        stored = next(r for r in self.bridge.receipts if r['key'] == key)
        stored['committed_at'] = round(time.time() - 600, 3)      # the bridge's commit, well before this pass
        self.assertEqual(self.adapter.verdicts(), 1)
        with self.f.owner.lock:
            _, outcome, _, record, _ = self.adapter._linked(owner_id)
        self.assertEqual(self.verdict(key), ('first', record['first']['fingerprint']))
        self.assertEqual((outcome['accepted_at'], outcome['ended_at']), (int(stored['committed_at'] * 1000),) * 2,
                         "the terminal takes the bridge's receipt time")
        self.assertEqual(self.adapter.observe(request['id'])['reply'], 'Fictional answer.')
        self.assertEqual(self.adapter.verdicts(), 0, 'nothing left without a verdict')
        self.assertEqual(self.bridge.violations, [], 'no bridge call under a host lock, writer or claim scope')

    def test_a_second_completion_is_a_collision_and_a_third_is_refused(self):
        owner_id, _, claim = self.handed()
        first = self.completed(owner_id, claim)
        second = self.completed(owner_id, claim, turn_id='fictional-other-turn', occurred_at=18)
        self.assertEqual(self.adapter.verdicts(), 2)
        self.assertEqual(self.verdict(first)[0], 'first')
        self.assertEqual(self.verdict(second)[0], 'collision')
        third = self.completed(owner_id, claim, turn_id='fictional-third-turn', occurred_at=19)
        self.assertEqual(self.adapter.verdicts(), 1)
        self.assertEqual(self.verdict(third), ('refused', 'claude_attachment_conflict'), 'never a third witness')

    def test_a_refusal_needs_two_agreeing_reads_and_unavailable_posts_nothing(self):
        owner_id, _, claim = self.handed()
        key = self.completed(owner_id, claim)
        event, calls = self.adapter.event, []

        def once(*args, **kwargs):
            calls.append(1)
            if len(calls) == 1:
                raise relay.LedgerError('claude_attachment_conflict')   # a read that does not repeat
            return event(*args, **kwargs)
        with mock.patch.object(self.adapter, 'event', side_effect=once):
            self.assertEqual(self.adapter.verdicts(), 1)
        self.assertEqual(self.verdict(key)[0], 'first', 'one conflicting read is not a refusal')
        other = self.completed(owner_id, claim, turn_id='fictional-other-turn')
        with mock.patch.object(self.adapter, 'event', side_effect=relay.LedgerError('claude_attachment_unavailable')):
            self.assertEqual(self.adapter.verdicts(), 0)
        self.assertEqual(self.verdict(other), (None, None), 'not known: nothing posted, tried at the next pass')
        bad = self.completed(owner_id, claim, turn_id='fictional-bad-turn', answer='no marker here')
        self.bridge.receipts = [r for r in self.bridge.receipts if r['key'] != other]
        self.assertEqual(self.adapter.verdicts(), 1)
        self.assertEqual(self.verdict(bad), ('refused', 'claude_attachment_conflict'))

    def test_a_conflicting_verdict_is_not_sent_again(self):
        owner_id, _, claim = self.handed()
        self.completed(owner_id, claim)
        sent = []

        def conflicting(**arguments):
            sent.append(arguments)
            return {'error': 'conflict'}
        self.bridge.receipts_verdict = conflicting
        for _ in range(3):
            self.assertEqual(self.adapter.verdicts(), 0)
        self.assertEqual(len(sent), 1)

    def checks(self):
        return self.bridge.calls.count('offers.check')

    def test_the_check_before_copying_runs_one_verdict_pass_for_an_unchecked_completion(self):
        owner_id, _, claim = self.handed()
        key = self.completed(owner_id, claim)
        self.assertEqual(self.bridge.offers_check(self.entry['agent'], None, None, None),
                         {'state': 'busy', 'reason': 'unchecked'})
        checks, passes, timeouts = self.checks(), self.adapter._pass_done, []
        self.bridge.before['offers.check'] = lambda arguments, timeout: timeouts.append(timeout)
        start = time.monotonic()
        self.assertEqual(self.adapter.check_before_copy(dict(self.entry)), 'ready')
        self.assertLess(time.monotonic() - start, relay.CHECK_BOUND)
        self.assertEqual(self.checks() - checks, 2, 'asked, one pass, asked again')
        self.assertLess(timeouts[1], relay.CHECK_BOUND, 'the second ask within what is left, not a fresh bound')
        self.assertEqual(self.adapter._pass_done - passes, 1, 'by the verdict worker')
        self.assertEqual(self.verdict(key)[0], 'first')

    def test_the_check_before_copying_is_bounded_as_a_whole(self):
        owner_id, _, claim = self.handed()
        key = self.completed(owner_id, claim)
        held, go = threading.Event(), threading.Event()
        verdicts = self.adapter.verdicts

        def stuck():                                      # the worker's pass is stuck on a lock or a write
            held.set()
            go.wait(5)
            return verdicts()
        self.addCleanup(go.set)
        checks = self.checks()
        with mock.patch.object(relay, 'CHECK_BOUND', .5), mock.patch.object(self.adapter, 'verdicts', side_effect=stuck):
            start = time.monotonic()
            self.assertEqual(self.adapter.check_before_copy(dict(self.entry)), 'busy', 'refused before copying')
            elapsed = time.monotonic() - start
            self.assertTrue(held.is_set(), 'the pass was asked for')
        self.assertLess(elapsed, .5 + 1.0, 'within its bound, the pass and its waits included')
        self.assertEqual(self.checks() - checks, 1, 'the bridge is not asked again once the bound has passed')
        go.set()

    def test_the_wake_path_gives_a_stored_completion_its_verdict_with_no_send(self):
        owner_id, _, claim = self.handed()
        restarted = self.mount(start=str(uuid.uuid4()))
        self.adapter.stop()
        with mock.patch.object(relay, 'WAKE', .05):
            restarted.recover([self.start_id])
            key = self.completed(owner_id, claim)
            wait_for(lambda: self.verdict(key)[0] == 'first', 5, 'the wake pass posted it')
        restarted.stop()

    def test_start_up_gives_verdicts_before_it_admits_an_ask(self):
        owner_id, _, claim = self.handed()
        key = self.completed(owner_id, claim)
        restarted = self.mount(start=str(uuid.uuid4()))
        self.adapter.stop()
        seen, passes = [], restarted.verdicts

        def watched(*args, **kwargs):
            seen.append(restarted._admission)
            return passes(*args, **kwargs)
        with mock.patch.object(restarted, 'verdicts', side_effect=watched), mock.patch.object(relay, 'CADENCE', 60):
            restarted.recover([self.start_id])
        self.assertEqual(seen[0], False, 'the first pass runs before admission opens')
        self.assertEqual(self.verdict(key)[0], 'first')
        restarted.stop()

    def test_a_recording_refused_for_good_is_retried_once_in_the_next_start(self):
        prepare = self.adapter._prepare
        with mock.patch.object(self.adapter, '_prepare', side_effect=relay.LedgerError('protected_claude_conflict')):
            owner_id, _ = self.offered()
            self.assertIsNotNone(self.poll())
            wait_for(lambda: self.bridge.holds[owner_id]['hold']['host_recording'] == 'refused', message='refused')
        self.adapter.stop()
        restarted = self.mount(start=str(uuid.uuid4()))
        tries = []

        def counted(*args):
            tries.append(1)
            return prepare(*args)
        refused = copy.deepcopy(self.bridge.holds[owner_id]['hold'])
        with mock.patch.object(restarted, '_prepare', side_effect=counted), mock.patch.object(relay, 'CADENCE', 60):
            self.assertEqual(restarted.recover([self.start_id]), set())
            self.assertEqual(self.bridge.holds[owner_id]['hold']['host_recording'], 'recorded', 'retried and recorded')
            first = len(tries)
            self.assertEqual(restarted._commit(owner_id, refused), 'refused')
            self.assertEqual(len(tries), first, 'not tried again in the same start')
        restarted.stop()

    def test_a_put_answered_with_a_handout_starts_one_recorder_per_request(self):
        gate = self.block('holds.lookup')
        request, saved, _ = self.staged()
        started, start = [], self.adapter._start

        def counted(name, *args, **kwargs):
            started.append(name)
            return start(name, *args, **kwargs)
        with mock.patch.object(self.adapter, '_put', return_value=('handed_out', None)), \
                mock.patch.object(self.adapter, '_start', side_effect=counted):
            self.entry['last_seen'] = self.now()          # the put is answered "handed out": offer starts it
            self.assertTrue(self.adapter.offer(request['id'], saved, self.binding, enrollment=self.entry))
            owner_id = self.f.mirror._expected(request['id']).admission.owner_request_id
            self.assertEqual(started, ['relay-record'], 'started by the offer itself')
            for _ in range(4):                            # and any later put answered the same way does not
                self.adapter._recording(owner_id)
        self.assertEqual(started, ['relay-record'], 'one recorder, however many puts')
        self.assertIn(owner_id, self.adapter._recorders)
        gate.set()
        wait_for(lambda: owner_id not in self.adapter._recorders, message='it can start again once it has ended')

    def refused_receipt(self):
        owner_id, request, claim = self.handed()
        key = self.completed(owner_id, claim)
        with mock.patch.object(self.adapter, 'event', side_effect=relay.LedgerError('claude_attachment_conflict')):
            self.assertEqual(self.adapter.verdicts(), 1)
        self.assertEqual(self.verdict(key), ('refused', 'claude_attachment_conflict'))
        return owner_id, request, key

    def test_repair_turns_a_kept_refusal_into_first_echoing_the_refusal_it_saw(self):
        owner_id, request, key = self.refused_receipt()
        stored = next(r for r in self.bridge.receipts if r['key'] == key)
        refused_at = stored['refused_at']
        sent = []
        verdict = self.bridge.receipts_verdict

        def seen(**arguments):
            sent.append(arguments['repairs'])
            return verdict(**arguments)
        self.bridge.receipts_verdict = seen
        self.assertEqual(self.adapter.repair(), 1)
        self.assertEqual(sent, [dict(refusal='claude_attachment_conflict', refused_at=refused_at)])
        self.assertEqual(self.verdict(key)[0], 'first')
        self.assertEqual(stored['refused_at'], refused_at, 'the refusal stays as an earlier observation')
        self.assertEqual(self.adapter.observe(request['id'])['reply'], 'Fictional answer.')

    def test_repair_of_a_body_refused_again_sends_nothing(self):
        owner_id, _, key = self.refused_receipt()
        sent, pages = [], self.bridge.calls.count('receipts.refused')
        self.bridge.receipts_verdict = lambda **arguments: sent.append(arguments) or {'state': arguments['outcome']}
        with mock.patch.object(self.adapter, 'event', side_effect=relay.LedgerError('claude_attachment_conflict')) \
                as decided:
            self.assertEqual(self.adapter.repair(), 0)
        self.assertGreater(self.bridge.calls.count('receipts.refused'), pages, 'the refused page was read')
        self.assertEqual(decided.call_count, 2, 'and the kept body decided again, on two reads')
        self.assertEqual(sent, [], 'refused again: nothing sent')
        self.assertFalse(self.adapter._repair_due, 'the pass completed')

    def test_a_repair_the_bridge_has_not_confirmed_is_not_passed_and_is_tried_again(self):
        owner_id, _, one = self.refused_receipt()
        claim = dict(attempt_id=self.bridge.holds[owner_id]['hold']['attempt_id'])
        two = self.completed(owner_id, claim, turn_id='fictional-other-turn', occurred_at=18)
        with mock.patch.object(self.adapter, 'event', side_effect=relay.LedgerError('claude_attachment_conflict')):
            self.assertEqual(self.adapter.verdicts(), 1)
        self.assertEqual((self.verdict(one)[0], self.verdict(two)[0]), ('refused', 'refused'))
        posted, verdict, lost = [], self.bridge.receipts_verdict, iter([True])

        def once_lost(**arguments):
            if next(lost, False):
                raise ConnectionError('fictional bridge restart')   # H has its witness; the bridge does not
            posted.append(arguments['key'])
            return verdict(**arguments)
        self.bridge.receipts_verdict = once_lost
        self.adapter._repair_due = True
        self.assertEqual(self.adapter.repair(), 0)
        self.assertEqual(posted, [], 'not past the unconfirmed repair')
        self.assertTrue(self.adapter._repair_due, 'still due: the worker tries again')
        with mock.patch.object(relay, 'WAKE', .05):
            self.adapter._wakeup.set()
            wait_for(lambda: not self.adapter._repair_due, 5, 'the verdict worker repaired it')
        self.assertEqual(posted, [one, two])
        self.assertEqual((self.verdict(one)[0], self.verdict(two)[0]), ('first', 'collision'))
        self.assertFalse(self.adapter._repair_due)

    def test_an_unconfirmed_repair_goes_before_a_later_collision(self):
        owner_id, _, a = self.refused_receipt()
        lost, verdict = iter([True]), self.bridge.receipts_verdict

        def once_lost(**arguments):
            if next(lost, False):
                raise ConnectionError('fictional bridge restart')   # A's repair: H has it as first; the bridge not
            return verdict(**arguments)
        self.bridge.receipts_verdict = once_lost
        self.adapter._repair_due = True
        self.assertEqual(self.adapter.repair(), 0)
        claim = dict(attempt_id=self.bridge.holds[owner_id]['hold']['attempt_id'])
        b = self.completed(owner_id, claim, turn_id='fictional-other-turn', occurred_at=18)   # B arrives
        with mock.patch.object(relay, 'WAKE', .05):
            self.adapter._wakeup.set()                    # the worker's next cycle
            wait_for(lambda: self.verdict(b)[0] == 'collision', 5, "B's collision, once A's repair is in")
        self.assertEqual(self.verdict(a)[0], 'first')
        self.assertFalse(self.adapter._repair_due)

    def test_at_start_up_an_unconfirmed_repair_goes_before_a_later_collision(self):
        owner_id, _, a = self.refused_receipt()
        lost, verdict = iter([True]), self.bridge.receipts_verdict

        def once_lost(**arguments):
            if next(lost, False):
                raise ConnectionError('fictional bridge restart')
            return verdict(**arguments)
        self.bridge.receipts_verdict = once_lost
        self.adapter._repair_due = True
        self.assertEqual(self.adapter.repair(), 0)       # H has A as first; the bridge still holds A refused
        claim = dict(attempt_id=self.bridge.holds[owner_id]['hold']['attempt_id'])
        b = self.completed(owner_id, claim, turn_id='fictional-other-turn', occurred_at=18)
        self.adapter.stop()
        restarted = self.mount(start=str(uuid.uuid4()))
        restarted.recover([self.start_id])
        self.assertEqual((self.verdict(a)[0], self.verdict(b)[0]), ('first', 'collision'), 'both, in this start')
        restarted.stop()

    def test_the_check_before_copying_takes_the_lock_within_its_bound(self):
        owner_id, _, claim = self.handed()
        self.completed(owner_id, claim)
        held, go = threading.Event(), threading.Event()

        def hold_the_lock():
            with self.adapter._lock:
                held.set()
                go.wait(10)
        holder = self.background(hold_the_lock)
        self.addCleanup(go.set)
        self.assertTrue(held.wait(5))
        with mock.patch.object(relay, 'CHECK_BOUND', .5):
            start = time.monotonic()
            self.assertEqual(self.adapter.check_before_copy(dict(self.entry)), 'busy', 'refused before copying')
            elapsed = time.monotonic() - start
        go.set()
        self.ended(holder)
        self.assertLess(elapsed, .5 + 1.0, 'it did not wait on the lock past its bound')

    def test_a_conflicting_repair_is_cached_with_the_refusal_it_echoed(self):
        owner_id, _, key = self.refused_receipt()
        found, _ = self.adapter._bridge.receipts_refused(0)
        sent = []
        self.bridge.receipts_verdict = lambda **arguments: sent.append(arguments['repairs']) or {'error': 'conflict'}
        self.assertEqual(self.adapter._verdict(found), 'conflict')
        self.assertEqual(self.adapter._verdict(found), 'conflict')
        self.assertEqual(len(sent), 1, 'the same repair is not sent again')
        self.assertEqual(self.adapter._verdict(dict(found, refused_at=found['refused_at'] + 1)), 'conflict')
        self.assertEqual(len(sent), 2, 'a repair of another refusal is another call')

    def test_start_up_repairs_kept_refusals_before_it_admits_an_ask(self):
        owner_id, _, key = self.refused_receipt()
        restarted = self.mount(start=str(uuid.uuid4()))
        self.adapter.stop()
        seen, repair = [], restarted.repair

        def watched():
            seen.append(restarted._admission)
            return repair()
        with mock.patch.object(restarted, 'repair', side_effect=watched), mock.patch.object(relay, 'CADENCE', 60):
            restarted.recover([self.start_id])
        self.assertEqual(seen, [False], 'once, before admission opens')
        self.assertEqual(self.verdict(key)[0], 'first')
        restarted.stop()

    def test_a_restart_runs_the_stores_sweep_then_records_the_handout_with_its_copy_kept(self):
        """The real start-up order: the request store's own sweep marks an in-flight handoff unknown (as 0.6.8),
        then the relay's recovery records the bridge's handout and the maintenance checkpoint moves it on."""
        gate = self.block('holds.lookup')
        owner_id, request = self.offered()
        self.assertIsNotNone(self.poll())
        copies = self.copies()
        self.adapter.stop()                                # the process ends: its lease and its threads go
        self.assertTrue(self.adapter.join(10), "the old recorder has really exited, its lookup unanswered")
        stage = lambda: self.f.store.db.execute('SELECT stage FROM attachment_requests WHERE id=?',
                                                (request['id'],)).fetchone()[0]
        self.f.store._recover()                            # the store's start-up sweep comes first
        with self.f.store._gate():
            self.assertEqual(stage(), 'unknown')
        restarted = self.mount(start=str(uuid.uuid4()))
        gate.set()
        with mock.patch.object(relay, 'CADENCE', 60):
            self.assertEqual(restarted.recover([self.start_id]), set())
        self.assertEqual(self.bridge.holds[owner_id]['hold']['host_recording'], 'recorded')
        self.assertEqual(restarted.reconcile_pending(), 1)    # the composition's checkpoint
        with self.f.store._gate():
            self.assertEqual(stage(), 'delivery_pending')
        attempt = self.bridge.holds[owner_id]['hold']['attempt_id']
        key = self.completed(owner_id, dict(attempt_id=attempt))   # the chat's report arrives after the restart
        self.assertFalse(self.bridge.move_allowed(owner_id), 'no move before the host has the first witness')
        with mock.patch.object(relay, 'WAKE', .05):
            restarted._wakeup.set()
            wait_for(lambda: self.verdict(key)[0] == 'first', 5, 'the verdict worker posted it')
        self.assertTrue(self.bridge.move_allowed(owner_id), 'and then the move is allowed')
        self.assertEqual(self.copies(), copies, 'the workspace copy is kept throughout')
        restarted.stop()

    # Ordering, restart and agreeing reads (C2b.2 correction) -------------------------------------------------
    def test_a_later_completion_waits_while_an_earlier_one_of_its_attempt_is_unconfirmed(self):
        owner_id, request, claim = self.handed()
        a = self.completed(owner_id, claim)
        b = self.completed(owner_id, claim, turn_id='fictional-other-turn', occurred_at=18)
        event, calls = self.adapter.event, []

        def a_unavailable_once(entry, data, **kwargs):
            calls.append(data['turn_id'])
            if len(calls) == 1:
                raise relay.LedgerError('claude_attachment_unavailable')   # A, before its witness is written
            return event(entry, data, **kwargs)
        with mock.patch.object(self.adapter, 'event', side_effect=a_unavailable_once):
            self.assertEqual(self.adapter.verdicts(), 0)
        self.assertEqual(calls, ['fictional-turn'], 'B is not decided while A is unconfirmed')
        with self.f.owner.lock:
            self.assertIsNone(self.adapter._linked(owner_id)[3]['first'], 'and no witness was written')
        self.assertEqual(self.adapter.verdicts(), 2)
        self.assertEqual((self.verdict(a)[0], self.verdict(b)[0]), ('first', 'collision'))
        with self.f.owner.lock:
            record = self.adapter._linked(owner_id)[3]
        self.assertEqual((record['first']['fingerprint'], record['collision']['fingerprint']),
                         (self.verdict(a)[1], self.verdict(b)[1]), "H's witnesses in the bridge's order")

    def test_a_restart_after_the_host_committed_a_verdict_the_bridge_lacks_posts_it(self):
        owner_id, _, claim = self.handed()
        key = self.completed(owner_id, claim)
        verdict = self.bridge.receipts_verdict
        self.bridge.receipts_verdict = mock.Mock(side_effect=ConnectionError('fictional answer lost'))
        self.assertEqual(self.adapter.verdicts(), 0)
        with self.f.owner.lock:
            witness = self.adapter._linked(owner_id)[3]['first']['fingerprint']
        self.assertEqual(self.verdict(key), (None, None), 'the host has its witness; the bridge has none')
        self.bridge.receipts_verdict = verdict
        self.adapter.stop()
        restarted = self.mount(start=str(uuid.uuid4()))
        restarted.recover([self.start_id])
        self.assertEqual(self.verdict(key), ('first', witness), 'read back and posted at the next start')
        restarted.stop()

    def test_two_conflicting_reads_agree_only_on_the_same_host_state(self):
        owner_id, _, claim = self.handed()
        key = self.completed(owner_id, claim)
        other = dict(self.bridge.receipts[-1]['body'], turn_id='fictional-other-turn', event_id=str(uuid.uuid4()))
        event, calls = self.adapter.event, []

        def conflicting(entry, data, **kwargs):
            calls.append(1)
            if len(calls) == 2:                           # between the reads, H changes: another report lands
                event(entry, other, recheck=kwargs['recheck'])
            raise relay.LedgerError('claude_attachment_conflict')
        with mock.patch.object(self.adapter, 'event', side_effect=conflicting):
            self.assertEqual(self.adapter.verdicts(), 0)
        self.assertEqual(self.verdict(key), (None, None), 'the same code on two different reads is no refusal')

    # The thread bound -------------------------------------------------------------------------------------------
    def counted(self, adapter=None):
        """The relay's own count, once every thread seen to have ended has been let go: (threads, slots)."""
        adapter = adapter or self.adapter
        with adapter._lock:
            adapter._reap()
            return len(adapter._threads), adapter._slots

    def two_chats(self):
        """A second chat with a staged offer, made before the first chat's ask takes the workspace lease."""
        first = self.f.binding, self.binding, dict(self.entry)
        other_id, _ = self.second_chat_offer()
        second = self.f.binding, self.binding, dict(self.entry)
        self.f.binding, self.binding, self.entry = first
        return other_id, second

    def test_the_relay_never_has_more_threads_than_its_bound(self):
        gate = self.block('holds.lookup')
        most, start = [], self.adapter._start

        def watched(name, *args, **kwargs):
            thread = start(name, *args, **kwargs)
            most.append(self.counted()[0])
            return thread
        other_id, second = self.two_chats()
        with mock.patch.object(relay, 'ASK_THREADS', 2), mock.patch.object(relay, 'MAX_THREADS', 4), \
                mock.patch.object(self.adapter, '_start', side_effect=watched):
            owner_id, request = self.offered()
            self.assertIsNotNone(self.poll(), 'the first ask takes both slots')
            self.assertEqual(self.counted()[1], 2)
            self.f.binding, self.binding, self.entry = second
            self.assertIsNone(self.poll(), 'at capacity: refused, before it is answered')
            self.assertNotIn(other_id, self.adapter._asks)
            self.assertEqual(self.counted()[1], 2, 'and nothing was started for it')
            self.assertLessEqual(max(most), 4)
            self.assertLessEqual(self.counted()[0], 4)
            gate.set()
            self.recorded(owner_id)
            wait_for(lambda: self.counted()[1] == 0, message='slots returned once their threads have ended')

    def test_at_capacity_a_committed_handout_goes_to_the_settling_worker(self):
        other_id, second = self.two_chats()
        with mock.patch.object(relay, 'ASK_THREADS', 2), mock.patch.object(relay, 'MAX_THREADS', 6), \
                mock.patch.object(relay, 'CADENCE', .05):
            owner_id, request = self.offered()
            self.assertIsNotNone(self.poll())
            self.recorded(owner_id)
            wait_for(lambda: self.counted()[1] == 0, message="the first ask's recorder has gone")
            gate = self.block('holds.lookup')             # the second ask's recorder waits: both slots in use
            self.f.binding, self.binding, self.entry = second
            self.assertIsNotNone(self.poll())
            self.assertEqual(self.counted()[1], 2)
            self.bridge.holds[owner_id]['hold']['host_recording'] = 'awaiting'   # its acknowledgement was lost
            self.assertIsNone(self.adapter._recording(owner_id), 'no slot: the recorder is not started')
            self.assertIn(owner_id, self.adapter._fence, 'it is fenced, for the settling worker')
            wait_for(lambda: self.bridge.holds[owner_id]['hold']['host_recording'] == 'recorded', 5,
                     'recorded by the settling worker, with every slot still in use')
            wait_for(lambda: not self.adapter.fenced(owner_id), 5, 'and its fence lifted')
            self.assertEqual(self.counted()[1], 2)
            gate.set()

    def test_a_retiring_thread_counts_until_it_has_ended(self):
        leaving, go = threading.Event(), threading.Event()

        def work():
            leaving.set()                                 # its work is done; it is on its way out
            go.wait(10)
        with mock.patch.object(relay, 'ASK_THREADS', 1):
            with self.adapter._lock:
                self.assertTrue(self.adapter._reserve(1))
            thread = self.adapter._start('relay-record', work, slot=True)
            self.assertTrue(leaving.wait(5))
            with self.adapter._lock:
                self.assertFalse(self.adapter._reserve(1), 'still alive: its slot is still held')
            go.set()
            thread.join(10)
            with self.adapter._lock:
                self.assertTrue(self.adapter._reserve(1), 'seen ended: its slot is free')
                self.adapter._slots -= 1

    def test_a_start_that_fails_leaves_the_count_as_it_was(self):
        before = self.counted()
        with self.adapter._lock:
            self.assertTrue(self.adapter._reserve(1))
        with mock.patch.object(threading.Thread, 'start', side_effect=RuntimeError("can't start new thread")):
            with self.assertRaises(RuntimeError):
                self.adapter._start('relay-record', lambda: None, slot=True)
        self.assertEqual(self.counted(), before, 'the registration and its reservation are undone')
        owner_id, request = self.offered()
        with mock.patch.object(threading.Thread, 'start', side_effect=RuntimeError("can't start new thread")):
            self.assertIsNone(self.poll(), 'a callback whose watchdog cannot start is refused')
        self.assertEqual(self.counted(), before)
        self.assertTrue(self.lease_free(request))

    def test_no_thread_starts_past_the_bound(self):
        with mock.patch.object(relay, 'MAX_THREADS', self.counted()[0]):
            self.assertIsNone(self.adapter._start('relay-record', lambda: None))
        self.assertLessEqual(self.counted()[0], relay.MAX_THREADS)

    def test_recovery_is_single_entry_and_starts_one_verdict_worker(self):
        with self.assertRaises(relay.LedgerError):
            self.adapter.recover([])
        names = [t.name for t in self.adapter._threads]
        self.assertEqual(sorted(names), ['relay-settle', 'relay-verdicts'])

    def test_stopping_ends_every_relay_thread(self):
        self.block('holds.lookup')
        owner_id, request = self.offered()
        self.assertIsNotNone(self.poll())                 # a watchdog and a recorder, blocked in a lookup
        self.adapter._fence.add(str(uuid.uuid4()))
        self.adapter._settle()                            # and the settling worker, at work
        threads = list(self.adapter._threads)
        self.assertEqual(sorted(t.name for t in threads), ['relay-record', 'relay-settle', 'relay-verdicts',
                                                           'relay-watch'])
        self.adapter.stop()
        self.assertTrue(self.adapter.join(10), 'all joined')
        self.assertEqual([t.name for t in threads if t.is_alive()], [], 'every one has really exited')
        self.assertTrue(self.lease_free(request))
        self.assertIsNone(self.adapter._start('relay-record', lambda: None), 'and none starts once stopped')

    def test_two_callers_never_both_retry_one_refused_recording(self):
        with mock.patch.object(self.adapter, '_prepare', side_effect=relay.LedgerError('protected_claude_conflict')):
            owner_id, _ = self.offered()
            self.assertIsNotNone(self.poll())
            wait_for(lambda: self.bridge.holds[owner_id]['hold']['host_recording'] == 'refused', message='refused')
        facts = copy.deepcopy(self.bridge.holds[owner_id]['hold'])
        inside, go, tries = threading.Event(), threading.Event(), []
        acknowledge = self.adapter._acknowledge

        def slow(*args):
            tries.append(1)
            inside.set()
            go.wait(10)
            return acknowledge(*args)
        with mock.patch.object(self.adapter, '_acknowledge', side_effect=slow):
            first = self.background(lambda: self.adapter._commit(owner_id, facts))
            self.assertTrue(inside.wait(5))
            self.assertIsNone(self.adapter._commit(owner_id, facts), 'the second caller: not known yet')
            go.set()
            self.ended(first)
            self.assertEqual(self.adapter._commit(owner_id, facts), 'refused', 'spent once it was answered')
        self.assertEqual(len(tries), 1, 'only one attempt')

    def test_a_refused_recording_retry_is_spent_only_on_a_definite_answer(self):
        prepare = self.adapter._prepare
        with mock.patch.object(self.adapter, '_prepare', side_effect=relay.LedgerError('protected_claude_conflict')):
            owner_id, _ = self.offered()
            self.assertIsNotNone(self.poll())
            wait_for(lambda: self.bridge.holds[owner_id]['hold']['host_recording'] == 'refused', message='refused')
        self.adapter.stop()
        restarted = self.mount(start=str(uuid.uuid4()))
        faults = iter([True])

        def locked_once(*args):
            if next(faults, False):
                raise sqlite3.OperationalError('database is locked')   # not an answer: the retry is not spent
            return prepare(*args)
        with mock.patch.object(restarted, '_prepare', side_effect=locked_once), mock.patch.object(relay, 'CADENCE', .05):
            restarted.recover([self.start_id])
            wait_for(lambda: self.bridge.holds[owner_id]['hold']['host_recording'] == 'recorded', 5, 'retried')
        self.assertEqual(next(faults, 'spent'), 'spent', 'the first attempt met the fault')
        restarted.stop()

    def test_the_stand_in_replays_an_original_refusal_after_repair_as_the_bridge(self):
        owner_id, _, key = self.refused_receipt()
        self.assertEqual(self.adapter.repair(), 1)
        hold = self.bridge.holds[owner_id]['hold']
        replay = dict(request_id=owner_id, attempt_id=hold['attempt_id'], key=key, outcome='refused',
                      witness='claude_attachment_conflict', repairs=None)
        self.assertEqual(self.bridge.receipts_verdict(**replay), {'state': 'refused'}, 'the frozen refusal')
        self.assertEqual(self.verdict(key)[0], 'first', 'the repair stands')
        self.assertEqual(self.bridge.receipts_verdict(**dict(replay, witness='mirror_conflict')), {'error': 'conflict'})

    def test_a_fixture_that_cannot_be_built_names_its_hidden_cause(self):
        import test_attachments_native_composition as composition
        case = RelayHostTests('test_the_offers_two_times_come_from_one_source')
        lost = OSError(24, 'Too many open files (fictional)')
        try:
            with mock.patch.object(composition.namespace, '_sync_directory', side_effect=lost):
                with self.assertRaises(AssertionError) as failed:
                    case.setUp()
        finally:
            case.doCleanups()
        self.assertIn('managed_unavailable', str(failed.exception))
        self.assertIn('Too many open files (fictional)', str(failed.exception), 'the hidden cause is shown')
        self.assertIs(failed.exception.__cause__, lost)

    def test_the_offers_two_times_come_from_one_source(self):
        seen = []
        self.bridge.before['offers.put'] = lambda arguments, timeout: seen.append(arguments)
        owner_id, request = self.offered()
        with self.f.store._gate():
            created = self.f.requests._request(request['id'])['created']
        self.assertEqual((seen[0]['created_ms'], seen[0]['expires_ms']),
                         (int(created * 1000), int(created * 1000) + 900000))
        self.assertIsNotNone(self.poll())
        self.recorded(owner_id)
        self.assertEqual(self.bridge.holds[owner_id]['hold']['offer']['expires_ms'], seen[0]['expires_ms'])

    def test_the_real_clean_up_and_prune_entry_points_refuse_a_relay_request_in_every_fenced_state(self):
        gate = self.block('holds.lookup')
        drafts, create = [], self.f.store.create_draft
        with mock.patch.object(relay, 'LEASE_GRACE', .3), mock.patch.object(standin, 'CUTOFF', 1.0), \
                mock.patch.object(self.f.store, 'create_draft', side_effect=lambda *a, **k: drafts.append(
                    create(*a, **k)) or drafts[-1]):
            owner_id, request = self.offered()
            self.assertIsNotNone(self.poll())
            draft = drafts[0]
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
                try:                                       # the owner's discard of the request's draft
                    self.f.store.discard_draft(draft['id'], draft['capability'], base.fence(draft), self.f.key())
                    states.append((state, 'discard', 'done'))
                except AttachmentError as error:
                    states.append((state, 'discard', error.code))
                later = time.time() + 10 ** 8               # every retention window long past
                prune = self.f.messaging._prune_rows
                with mock.patch('officer_messaging.time', wall(lambda: later)), \
                        mock.patch.object(self.f.messaging, '_prune_rows', side_effect=prune) as pass_ran:
                    self.f.messaging.tick()                # the messaging worker's retention pass
                states.append((state, 'retention pass', pass_ran.call_count))
                if state == 'answered':
                    with self.assertRaises(AttachmentError) as busy:
                        self.f.resources.close()
                    states.append((state, 'resource close', busy.exception.code))
                self.assertEqual(self.stored(request), before, 'byte-identical: nothing changed')
        gate.set()
        self.assertEqual(states, [('answered', 'saved clean-up', 'handoff_uncertain'),
                                  ('answered', 'payload prune', 'payload_pinned'),
                                  ('answered', 'discard', DISCARD),
                                  ('answered', 'retention pass', 1),
                                  ('answered', 'resource close', 'resource_busy'),
                                  ('unknown', 'saved clean-up', 'handoff_uncertain'),
                                  ('unknown', 'payload prune', 'payload_pinned'),
                                  ('unknown', 'discard', DISCARD),
                                  ('unknown', 'retention pass', 1)])

    def snapshot(self):
        """Every row of every table in both stores (the attachment store and the owner's messaging store)."""
        f, out = self.f, {}
        for name, db, hold in (('store', f.store.db, f.store._gate), ('owner', f.owner.db, lambda: f.owner.lock)):
            with hold():
                for table, in db.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall():
                    rows = db.execute('SELECT * FROM "%s"' % table).fetchall()
                    out[name + '.' + table] = tuple(sorted((tuple(row) for row in rows), key=repr))
        return out

    def copies(self):
        return sorted(p.read_bytes() for p in Path(self.f.context.root).rglob('*') if p.is_file()
                      and '.watch-attachments' in p.parts)

    def stored(self, request):
        """Everything a clean-up path could change: every stored record of both stores, and the workspace copy."""
        return self.snapshot(), self.copies()

    def test_the_census_lists_every_record_the_relay_writes(self):
        owner_id, request = self.offered()
        before = self.snapshot()
        claim = self.poll()
        self.recorded(owner_id)
        wait_for(lambda: self.lease_free(request), message='let go')
        self.completed(owner_id, claim)
        self.assertEqual(self.adapter.verdicts(), 1)
        after = self.snapshot()
        written = {table for table in set(before) | set(after) if before.get(table) != after.get(table)}
        self.assertLessEqual(written, set(RELAY_RECORDS), 'a record the relay writes is missing from the census')
        self.assertIn('store.native_outcome_mirror', written, 'terminal reconciliation writes the mirror')
        self.assertLessEqual(set(RELAY_RECORDS), set(after), 'every listed record exists')

class CallbackAuthenticationTests(unittest.TestCase):
    def test_a_call_without_the_start_key_never_reaches_the_host(self):
        host = mock.Mock()
        host.claim.return_value = None
        raw = json.dumps(concrete(case('callback_valid')['args'])).encode()
        for key in ('', 'wrong', 'f' * 63):
            self.assertEqual(handle_claim(host, 'f' * 64, key, raw), REFUSED)
        host.claim.assert_not_called()
        handle_claim(host, 'f' * 64, 'f' * 64, raw)
        host.claim.assert_called_once()


CLIENT_OPS = {'starts.register', 'offers.check', 'offers.put', 'offers.clear', 'holds.lookup', 'holds.unrecorded',
              'holds.recorded', 'receipts.pending', 'receipts.refused', 'receipts.verdict'}
CONTRACT_OPS = ['starts.register', 'offers.check', 'offers.put', 'offers.clear', 'holds.lookup', 'holds.unrecorded',
                'holds.recorded', 'receipts.pending', 'receipts.refused', 'receipts.verdict', 'callback.claim']
DISCARD = 'draft_admitted'                         # an admitted draft cannot be discarded
RELAY_RECORDS = {                                  # what the relay's handout, recording and verdicts write
    'owner.owner_attachment_links': 'the claim and its terminal state',
    'owner.owner_attachment_outcomes': 'the outcome of each step',
    'owner.owner_claude_attachment_claims': 'the Claude claim slot, its witnesses',
    'owner.requests': "the messaging store's own record of the request",
    'store.attachment_requests': 'the stage, by reconciliation',
    'store.attachment_outbox': 'the outbox, by reconciliation',
    'store.native_outcome_mirror': 'the mirrored outcome, by terminal reconciliation'}
NEVER_SENT = {'clear_empty_conflict', 'recorded_bad_code_conflict', 'pending_bad_cursor_conflict'}   # calls the host's client refuses to make


class SharedFixtureTests(unittest.TestCase):
    """Contract v1.2's shared fixture, replayed through the host's client: it builds exactly each case's arguments,
    accepts each valid answer and maps each error. The receipt operations are C2b.2's."""

    def test_the_fixture_is_the_pinned_one_and_names_the_contracts_operations(self):
        pin = re.search(r'''["']([0-9a-f]{64})["']''', (ROOT / 'duplum/tests/relay_contract_version.py').read_text()).group(1)
        self.assertEqual(hashlib.sha256(FIXTURE.read_bytes()).hexdigest(), pin)
        self.assertEqual((CONTRACT['version'], CONTRACT['ops'], CONTRACT['errors']),
                         ('1.2', CONTRACT_OPS, ['conflict', 'unavailable']))
        self.assertEqual({c['op'] for c in SHARED}, set(CONTRACT_OPS) | {'wire'})

    def test_every_state_and_reason_of_every_operation_appears(self):
        found = {}
        for c in SHARED:
            e = c['expect']
            if 'error' in e:
                found.setdefault(c['op'], set()).add(('error', e['error']))
            elif c['op'] in ('offers.check', 'starts.register') or 'reason' in e:
                found.setdefault(c['op'], set()).add((e['state'], e.get('reason')))
            elif c['op'] == 'holds.recorded':
                found.setdefault(c['op'], set()).add((e['state'], e.get('code')))
            elif c['op'] in ('holds.lookup', 'offers.put', 'offers.clear', 'receipts.verdict'):
                found.setdefault(c['op'], set()).add((e['state'], None))
            elif c['op'] == 'holds.unrecorded':
                found.setdefault(c['op'], set()).add(('page', 'more' if e['next'] is not None else 'last'))
            elif c['op'] in ('receipts.pending', 'receipts.refused'):
                found.setdefault(c['op'], set()).add(('receipt', 'one' if e['receipt'] is not None else 'none'))
            elif c['op'] == 'callback.claim':
                found.setdefault(c['op'], set()).add((e['outcome'], None))
            else:
                found.setdefault(c['op'], set()).add(('client_error', e['client_error']))
        conflict, unavailable = ('error', 'conflict'), ('error', 'unavailable')
        self.assertEqual(found, {
            'starts.register': {('registered', None), ('refused', 'retired_start'), conflict},
            'offers.check': set(relay_client.CHECK) | {conflict},
            'offers.put': {('accepted', None), ('replayed', None), ('handed_out', None), conflict,
                           *(('refused', reason) for reason in relay_client.PUT_REFUSALS)},
            'offers.clear': {('cleared', None), conflict},
            'holds.lookup': {('none', None), ('pending', None), ('handed_out', None), ('released', None),
                             ('compact', None), conflict},
            'holds.unrecorded': {('page', 'more'), ('page', 'last'), conflict},
            'holds.recorded': {('recorded', None), conflict,
                               *(('refused', code) for code in relay_client.CONFLICT_CODES[:1])},
            'receipts.pending': {('receipt', 'one'), ('receipt', 'none'), conflict},     # C2b.2's client reads these
            'receipts.refused': {('receipt', 'one'), ('receipt', 'none')},
            'receipts.verdict': {('first', None), ('collision', None), ('refused', None), conflict},
            'callback.claim': {('handed_out', None), ('no_claim', None)},
            'wire': {conflict, unavailable, ('client_error', 'unavailable')}})

    def call(self, case, seen):
        args = concrete(case['args'])

        def transport(operation, arguments, timeout):
            seen.append((operation, arguments))
            return page(case['name']) if case['op'].startswith('receipts.') else concrete(case['expect'])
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
            return client.holds_lookup(args['request_id'], args['call_id'])
        if op == 'holds.unrecorded':
            return client.holds_unrecorded(args['after'], limit=args['limit'])
        if op == 'receipts.pending':
            return client.receipts_pending(args['after'])
        if op == 'receipts.refused':
            return client.receipts_refused(args['after'], args['enrollment'])
        if op == 'receipts.verdict':
            return client.receipts_verdict(**args)
        return client.holds_recorded(**args)

    @staticmethod
    def returned(c):
        """What the client gives back for a valid answer, from the fixture's answer alone."""
        e, op = (page(c['name']) if c['op'].startswith('receipts.') else concrete(c['expect'])), c['op']
        if op == 'starts.register':
            return e['state']
        if op == 'offers.check':
            return e['state'], e['reason']
        if op == 'offers.put':
            return e['state'], e.get('hold', e.get('reason'))
        if op == 'offers.clear':
            return e
        if op == 'holds.lookup':
            return (e['state'], None) if set(e) == {'state'} else (e['state'], e)
        if op == 'holds.unrecorded':
            return e['holds'], e['next']
        if op in ('receipts.pending', 'receipts.refused'):
            return e['receipt'], e['next']
        return e['state']

    def test_a_lookup_through_a_busy_writer_waits_and_answers_none(self):
        """lookup_busy_not_in_flight_waits, through the stand-in: its writer held for 200 ms by another thread."""
        c = case('lookup_busy_not_in_flight_waits')
        bridge, args = standin.StandInBridge(), concrete(c['args'])
        client = BridgeClient(bridge.transport, START)
        put = concrete(next(step['args'] for step in c['setup'] if step.get('call') == 'offers.put'))
        bridge.offers[put['request_id']] = put
        taken, freed = threading.Event(), threading.Event()

        def writer():
            with bridge.writer:
                taken.set()
                time.sleep(.2)                             # the case's release_after_ms
                freed.set()                                # marked while still held: set before any lookup runs
        held = threading.Thread(target=writer)
        held.start()
        self.assertTrue(taken.wait(5))
        answer = client.holds_lookup(args['request_id'], args['call_id'])
        self.assertTrue(freed.is_set(), 'answered only once the writer was let go')
        self.assertEqual(answer, self.returned(c))
        held.join(5)

    def test_every_case_the_client_makes(self):
        done = []
        for c in SHARED:
            if c['op'] not in CLIENT_OPS:
                continue
            with self.subTest(case=c['name']):
                seen, expect = [], c['expect']
                if c['name'] in NEVER_SENT:
                    with self.assertRaises(ValueError):
                        self.call(c, seen)
                    self.assertEqual(seen, [], 'refused before it is sent')
                elif expect.get('error') == 'conflict':
                    with self.assertRaises(BridgeConflict):
                        self.call(c, seen)
                elif expect.get('error') == 'unavailable':
                    with self.assertRaises(relay.BridgeUnavailable):
                        self.call(c, seen)
                else:
                    self.assertEqual(self.call(c, seen), self.returned(c), 'the value the client returned')
                if seen:
                    self.assertEqual(seen, [(c['op'], concrete(c['args']))], "exactly the case's arguments")
                done.append(c['name'])
        self.assertEqual(len(done), sum(c['op'] in CLIENT_OPS for c in SHARED))

    def test_the_wire_cases(self):
        lookup = lambda answer: BridgeClient(lambda *_: answer, START).holds_lookup(VALUES['request'])
        check = lambda answer: BridgeClient(lambda *_: answer, START).offers_check(
            VALUES['chat'], VALUES['enrollment'], VALUES['grant'], VALUES['project'])
        for c in SHARED:
            if c['op'] != 'wire':
                continue
            with self.subTest(case=c['name']):
                args = c['args']
                if 'raised' in args:
                    error = BridgeConflict if c['expect'] == {'error': 'conflict'} else relay.BridgeUnavailable
                    with self.assertRaises(error):
                        lookup(c['expect'])
                else:
                    self.assertEqual(c['expect'], {'client_error': 'unavailable'})
                    with self.assertRaises(relay.BridgeUnavailable):
                        check(args['answer_bytes'] if 'answer_bytes' in args else args['answer'])

    def test_the_callback_cases(self):
        offer = dict(request_id=VALUES['request'], expires_ms=VALUES['expires_ms'],
                     envelope_digest=hashlib.sha256(VALUES['envelope'].encode('utf-8')).hexdigest())
        for c in SHARED:
            if c['op'] != 'callback.claim':
                continue
            with self.subTest(case=c['name']):
                args, expect = concrete(c['args']), concrete(c['expect'])
                raw = json.dumps(args).encode()
                self.assertEqual(parse_claim(raw)['entry']['receipt_only'], False)
                host = mock.Mock()
                host.claim.return_value = expect['answer'] if isinstance(expect['answer'], dict) else None
                if c['name'] == 'callback_oversize':          # a short envelope, over the byte cap all the same
                    valid = concrete(case('callback_valid')['expect'])['answer']
                    host.claim.return_value = dict(valid, attempt_id=expect['answer'])
                    self.assertLessEqual(len(valid['envelope']), 4000)
                    self.assertGreater(len(json.dumps(host.claim.return_value).encode()), 32768)
                body = handle_claim(host, 'k', 'k', raw)
                if c['name'] == 'callback_valid':
                    self.assertEqual(json.loads(body), expect['answer'])
                    self.assertTrue(standin.StandInBridge.claim_ok(json.loads(body), offer, args['entry']))
                elif c['name'] in ('callback_long_envelope', 'callback_oversize', 'callback_host_refusal'):
                    self.assertEqual(body, REFUSED, 'the host never sends it')
                else:                                      # the bridge refuses the answer
                    self.assertFalse(standin.StandInBridge.claim_ok(expect['answer'], offer, args['entry']))
                self.assertEqual(expect['outcome'], 'handed_out' if c['name'] == 'callback_valid' else 'no_claim')


if __name__ == '__main__':
    unittest.main()
