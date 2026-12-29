"""Drive the v1.1 host/bridge fixture through a scratch relay database."""
from contextlib import closing
from dataclasses import asdict
import hashlib
import json
import math
from pathlib import Path
import posixpath
import runpy
import sqlite3
import tempfile
from threading import Event, RLock, Thread
import time
import unittest
from unittest.mock import patch
from uuid import UUID

from duplum.claude_attachment_callback import CallbackClient, entry_facts
from duplum.claude_attachment_records import HOLDS, RECEIPTS, encode
from duplum.claude_attachment_relay import Enrollment, Offer, Poll, Relay, RelayOwnerChannel
from duplum.claude_delivery import digest
from duplum.namespace import FOREIGN_SQL


FIXTURE = Path(__file__).with_name('fixtures') / 'relay_contract_v1.json'
CALLBACK = 'callback.claim'
OPERATIONS = {
    'starts.register', 'offers.check', 'offers.put', 'offers.clear', 'holds.lookup',
    'holds.unrecorded', 'holds.recorded', 'receipts.pending', 'receipts.refused',
    'receipts.verdict', CALLBACK,
}
HOST_WIRE_CASES = {'wire_malformed_answer', 'wire_unknown_key'}
TOKEN = 'fixture enrollment'


def uid(n):
    return str(UUID(int=n, version=4))


class ContractCase:
    def __init__(self, test, db, values):
        self.test, self.db, self.values = test, db, values
        self.clock_ms = values['t0_ms']
        self.binding = None
        self.blocked = set()
        self.receipts = []
        self.lock = RLock()
        self.callback = None
        db.execute(FOREIGN_SQL)
        self.relay = Relay(
            db, self.lock, lambda token: self.binding if token == TOKEN else None,
            self.blocked.__contains__, CallbackClient(self.exchange, clock=self.now),
            clock=self.now, monotonic=self.now, enrollment_for_chat=self.enrollment_for_chat,
        )
        self.relay.initialize()
        self.channel = RelayOwnerChannel(self.relay)

    def now(self):
        return self.clock_ms / 1000

    def enrollment_for_chat(self, chat):
        if self.binding is not None and self.binding.chat == chat:
            return self.binding
        return None

    def resolve(self, value):
        """Resolve the fixture's named and computed inputs before each call."""
        if isinstance(value, dict):
            return {key: self.resolve(child) for key, child in value.items()}
        if isinstance(value, list):
            return [self.resolve(child) for child in value]
        if not isinstance(value, str):
            return value
        if value.startswith('$'):
            return self.values[value[1:]]
        if value.startswith('<digest-of:'):
            return digest(self.values[value[11:-1]])
        if value.startswith('<ms-as-seconds:'):
            return self.values[value[15:-1]] / 1000
        if value.startswith('<receipt-key:'):
            return self.receipts[int(value[13:-1]) - 1][1]
        if value.startswith('<refused-at:'):
            return self.relay.records.replay(*self.receipts[int(value[12:-1]) - 1])['refused_at']
        return value

    def verify(self, actual, expected):
        """Check closed objects, array lengths, and every literal or placeholder."""
        test = self.test
        if isinstance(expected, str) and expected.startswith('<any:'):
            kind = expected[5:-1]
            if kind == 'time':
                test.assertTrue(type(actual) in (int, float) and math.isfinite(actual), actual)
            elif kind == 'int':
                test.assertTrue(type(actual) is int and actual >= 0, actual)
            elif kind == 'object':
                test.assertIs(type(actual), dict)
            elif kind == 'digest':
                test.assertIs(type(actual), str)
                test.assertRegex(actual, r'\A[0-9a-f]{64}\Z')
            elif kind.startswith('list-shorter-than:'):
                test.assertIs(type(actual), list)
                test.assertLess(len(actual), int(kind.split(':', 1)[1]))
            else:
                test.fail(f'Unknown fixture wildcard {kind}')
        elif isinstance(expected, dict):
            test.assertIs(type(actual), dict)
            test.assertEqual(actual.keys(), expected.keys())
            for key, child in expected.items():
                with test.subTest(field=key):
                    self.verify(actual[key], child)
        elif isinstance(expected, list):
            test.assertIs(type(actual), list)
            test.assertEqual(len(actual), len(expected))
            for item, child in zip(actual, expected):
                self.verify(item, child)
        else:
            if type(expected) in (int, bool):
                test.assertIs(type(actual), type(expected))
            test.assertEqual(actual, expected)

    def call(self, operation, args):
        return self.channel.call(self.values['owner'], operation, **self.resolve(args))

    def reserve(self, request_id):
        with self.db:
            self.db.execute('INSERT INTO foreign_ids VALUES (?,?)', (request_id, 'attachment'))

    def exchange(self, host, port, path, key, body, cutoff, cap):
        self.test.assertFalse(self.lock._is_owned())
        self.test.assertFalse(self.db.in_transaction)
        self.test.assertEqual((host, port, path, key, cap),
                              ('127.0.0.1', self.values['port'], '/attachment-relay/v1/claim',
                               self.values['key'], 32768))
        request = json.loads(body)
        self.test.assertEqual(request['cutoff'], cutoff)
        return self.callback(request)

    def poll(self, call_id, callback):
        self.callback = callback
        entry = self.binding
        poll = Poll(entry.generation, entry.client, entry.chat[2:], True, entry.project)
        with patch('duplum.claude_attachment_relay.uuid4', return_value=UUID(call_id)):
            return self.relay.poll(self.now(), TOKEN, poll, {'claim': None})

    def valid_claim(self, attempt_id):
        values = self.values
        return {
            'request_id': values['request'], 'attempt_id': attempt_id,
            'native_id': self.binding.chat[2:], 'generation': self.binding.generation,
            'envelope': values['envelope'], 'expires_at': values['expires_ms'] / 1000,
            'lifecycle_protocol': 2, 'proof_expires_at': self.now() + 2,
        }

    def handout(self, call_id, attempt_id):
        claim = self.valid_claim(attempt_id)
        expected = {key: value for key, value in claim.items() if key != 'proof_expires_at'}
        self.test.assertEqual(self.poll(call_id, lambda _: encode(claim).encode('ascii')),
                              {'claim': expected})

    def complete(self, request_id, attempt_id, answer):
        entry = self.binding
        event = dict(request_id=request_id, attempt_id=attempt_id, native_id=entry.chat[2:],
                     generation=entry.generation, client_id=entry.client, kind='completed',
                     turn_id='fixture turn', outcome='answered', answer=answer,
                     event_id=uid(600 + len(self.receipts)), occurred_at=self.clock_ms)
        ack = self.relay.event(TOKEN, event)
        self.test.assertEqual(ack, {'request_id': request_id, 'state': 'unknown', 'turn_id': ''})
        key, = self.db.execute(f'SELECT receipt_key FROM main.{RECEIPTS} WHERE request_id=? '
                               'ORDER BY ordinal DESC LIMIT 1', (request_id,)).fetchone()
        self.test.assertNotIn((request_id, key), self.receipts)
        self.receipts.append((request_id, key))

    def many_holds(self, count, facts_bytes):
        # Two copies of the project fill most of the two facts objects.
        project = '/' + 'x' * (facts_bytes // 2 - 513)
        values = self.values
        with self.relay._writer():
            for index in range(count):
                entry = Enrollment('c:' + uid(1000 + index), uid(2000 + index), values['grant'],
                                   project, values['generation'], values['client'], self.now())
                offer = Offer(values['owner'], values['start'], uid(3000 + index), entry.chat,
                              entry.enrollment, entry.grant, project, values['admission_digest'],
                              digest(values['envelope']), values['t0_ms'], values['expires_ms'])
                facts = {'offer': asdict(offer), 'entry': entry_facts(entry)}
                self.relay.records.handout(offer, uid(4000 + index), uid(5000 + index), facts, self.now())

    def setup(self, steps):
        for index, step in enumerate(steps):
            if 'call' in step:
                result = self.call(step['call'], step['args'])
                self.test.assertNotIn('error', result)
                continue
            (action, value), = step.items()
            value = self.resolve(value)
            if action == 'clock_ms':
                self.clock_ms = value
            elif action == 'enroll':
                self.binding = Enrollment(**value, last_seen=self.now())
            elif action == 'reserve':
                self.reserve(value)
            elif action == 'handout':
                self.handout(**value)
            elif action == 'complete':
                self.complete(**value)
            elif action == 'ordinary_blocked':
                self.blocked.add(value)
            elif action == 'upkeep':
                self.relay.upkeep()
            elif action == 'many_holds':
                self.many_holds(**value)
            elif action == 'ask_refused':
                self.test.assertEqual(self.poll(value['call_id'], lambda _: b''), {'claim': None})
            elif action in ('ask_live', 'bridge_lock_held'):
                self.test.assertEqual(index, len(steps) - 1)
                return action, value
            else:
                self.test.fail(f'Unknown fixture step {action}')
        return None, None

    def paused_ask(self, call_id, operation, args):
        results = []

        def probe(request):
            self.test.assertEqual(request['call'], call_id)
            self.test.assertTrue(self.relay.records.pending(request['owner_request'], call_id))
            results.append(self.call(operation, args))
            return b''

        self.test.assertEqual(self.poll(call_id, probe), {'claim': None})
        result, = results
        return result

    def contended_call(self, operation, args, *, release_after_ms):
        acquired, waiting = Event(), Event()
        lock = self.lock

        class ObserveWait:
            def acquire(self, blocking=True):
                if blocking:
                    waiting.set()
                return lock.acquire(blocking=blocking)

            def release(self):
                lock.release()

        def hold():
            with lock:
                acquired.set()
                if waiting.wait(2):
                    time.sleep(release_after_ms / 1000)

        worker = Thread(target=hold)
        worker.start()
        try:
            self.test.assertTrue(acquired.wait(2))
            with patch.object(self.relay, 'lock', ObserveWait()):
                result = self.call(operation, args)
            self.test.assertTrue(waiting.is_set())
            return result
        finally:
            waiting.set()
            worker.join()

    def check_callback(self, args, expected):
        args, expected = self.resolve(args), self.resolve(expected)
        requests = []

        def answer(request):
            requests.append(request)
            body = expected['answer']
            if expected['status'] != 200:
                # The injected exchange represents a successful HTTP response by
                # its bytes and a non-success status by an empty response body.
                return b''
            if type(body) is str and body.startswith('<bytes-longer-than:'):
                return b' ' * (int(body[19:-1]) + 1)
            if type(body) is dict and body['proof_expires_at'] == '<any:time>':
                body = dict(body, proof_expires_at=self.now() + 2)
            return encode(body).encode('ascii') if body is not None else b''

        result = self.poll(args['call'], answer)
        self.verify(requests, [args])
        state = self.call('holds.lookup', {'request_id': self.values['request']})['state']
        if expected['outcome'] == 'handed_out':
            expected_claim = {key: value for key, value in expected['answer'].items() if key != 'proof_expires_at'}
            self.verify(result, {'claim': expected_claim})
            self.test.assertEqual(state, 'handed_out')
        else:
            self.test.assertEqual(expected['outcome'], 'no_claim')
            self.verify(result, {'claim': None})
            self.test.assertEqual(state, 'none')

    def run(self, case):
        operation, args, expected = case['op'], case['args'], case['expect']
        action, value = self.setup(case['setup'])
        if action == 'ask_live':
            actual = self.paused_ask(value['call_id'], operation, args)
        elif action == 'bridge_lock_held':
            actual = self.contended_call(operation, args, **value)
        elif operation == CALLBACK:
            self.check_callback(args, expected)
            return
        elif operation == 'wire':
            if args['raised'] == 'unavailable':
                self.db.execute(f'DROP TABLE main.{HOLDS}')
            request_id = 'not-an-id' if args['raised'] == 'conflict' else self.values['request']
            actual = self.call('holds.lookup', {'request_id': request_id})
        else:
            actual = self.call(operation, args)
        # Fixture issue 2 predates the two v1.2 refusal fields. Keep its
        # published bytes and pin, and check the additional exact wire values.
        if case['name'] == 'refused_one':
            expected = dict(expected, receipt=dict(expected['receipt'],
                refusal='protected_claude_conflict', refused_at=1767225600.0))
        self.verify(actual, self.resolve(expected))
        if operation == 'holds.unrecorded' and 'holds' in expected:
            self.test.assertLessEqual(len(encode(actual)), 278528)


class RelayContractTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.raw = FIXTURE.read_bytes()
        cls.contract = json.loads(cls.raw)

    def test_fixture_has_one_pin_and_covers_the_contract(self):
        pin = runpy.run_path(str(Path(__file__).with_name('relay_contract_version.py')))
        self.assertEqual(hashlib.sha256(self.raw).hexdigest(), pin['RELAY_CONTRACT_SHA256'])
        self.assertEqual(self.contract['version'], '1.1')
        self.assertEqual(set(self.contract['ops']), OPERATIONS)
        cases = self.contract['cases']
        self.assertEqual(len({case['name'] for case in cases}), len(cases))
        self.assertEqual(len(cases), 70)
        self.assertEqual({case['op'] for case in cases}, OPERATIONS | {'wire'})
        expected = {
            'starts.register': {('registered', None), ('refused', 'retired_start')},
            'offers.check': {('ready', None), ('uncertain', None), ('blocked', None),
                             ('busy', 'hold'), ('busy', 'unchecked'), ('busy', 'offer'),
                             ('refused', 'scope_changed')},
            'offers.put': {('accepted', None), ('replayed', None), ('handed_out', None),
                           ('refused', 'retired_start'), ('refused', 'expired'), ('refused', 'changed'),
                           ('refused', 'not_protected'), ('refused', 'not_ready')},
            'offers.clear': {('cleared', None)},
            'holds.lookup': {(state, None) for state in ('handed_out', 'released', 'compact', 'pending', 'none')},
            'holds.recorded': {('recorded', None), ('refused', None)},
            'receipts.verdict': {('first', None), ('collision', None), ('refused', None)},
        }
        for operation, states in expected.items():
            recorded = {(case['expect']['state'], case['expect'].get('reason')) for case in cases
                        if case['op'] == operation and 'state' in case['expect']}
            self.assertEqual(recorded, states, operation)
        errors = {case['expect']['error'] for case in cases if 'error' in case['expect']}
        self.assertEqual(errors, set(self.contract['errors']))
        self.assertEqual(errors, {'conflict', 'unavailable'})
        self.assertEqual({case['name'] for case in cases if 'client_error' in case['expect']}, HOST_WIRE_CASES)

    def test_each_shared_bridge_case_runs_on_the_real_relay(self):
        # These exact contract bytes name a fictional POSIX chat path on every OS.
        with tempfile.TemporaryDirectory(prefix='relay-contract-') as root, \
                patch('duplum.claude_delivery.PATH', posixpath):
            for index, case in enumerate(self.contract['cases']):
                if case['name'] in HOST_WIRE_CASES:
                    continue
                with self.subTest(case=case['name']), closing(sqlite3.connect(Path(root) / f'{index}.sqlite')) as db:
                    ContractCase(self, db, self.contract['values']).run(case)

    def test_wire_suppresses_unexpected_faults_and_rejects_caller_owner(self):
        with tempfile.TemporaryDirectory(prefix='relay-wire-') as root, \
                closing(sqlite3.connect(Path(root) / 'relay.sqlite')) as db:
            fixture = ContractCase(self, db, self.contract['values'])
            args = {'request_id': '$request'}
            self.assertEqual(fixture.call('holds.lookup', args), {'state': 'none'})
            self.assertEqual(fixture.call('holds.lookup', dict(args, owner='$owner')), {'error': 'unavailable'})
            with patch.object(fixture.relay.records, 'hold', side_effect=RuntimeError('internal detail')):
                self.assertEqual(fixture.call('holds.lookup', args), {'error': 'unavailable'})
            self.assertFalse(db.in_transaction)
