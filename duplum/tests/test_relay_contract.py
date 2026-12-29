"""Run the shared bridge/host contract on a disposable relay database."""
import hashlib
import json
from pathlib import Path
import runpy
import sqlite3
import tempfile
from threading import RLock
import unittest
from unittest.mock import patch
from uuid import UUID

from duplum.claude_attachment_callback import CallbackClient
from duplum.claude_attachment_records import ASKS, HOLDS, RECEIPTS, RETIRED
from duplum.claude_attachment_relay import (
    Enrollment, Poll, Relay, RelayConflict, RelayUnavailable,
)
from duplum.namespace import FOREIGN_SQL


FIXTURES = Path(__file__).with_name('fixtures')
CALLBACK = 'POST /attachment-relay/v1/claim'
OPERATIONS = {
    'starts.register': 'register_start',
    'offers.check': 'check',
    'offers.put': 'put',
    'offers.clear': 'clear',
    'holds.lookup': 'lookup',
    'holds.unrecorded': 'unrecorded',
    'holds.recorded': 'recorded',
    'receipts.pending': 'pending_receipts',
    'receipts.refused': 'refused_receipts',
    'receipts.verdict': 'verdict',
}


def uid(value):
    return str(UUID(int=value, version=4))


def wire(value):
    return json.dumps(value, ensure_ascii=True, sort_keys=True, separators=(',', ':')).encode('ascii')


OWNER = uid(6)
TOKEN = 'fixture enrollment'
START = uid(7)
BASE_PROJECT = '//relay-fixture/project'
ENVELOPE = 'Describe the fictional fixture.'


def enrollment(i=0, *, project=BASE_PROJECT):
    return Enrollment('c:' + uid(100 + i), uid(2000 + i), uid(3), project, uid(4), uid(5), 1200.0)


def hold_batch(i, project):
    binding = enrollment(i, project=project)
    admission = hashlib.sha256(b'fixture admission').hexdigest()
    offer = {
        'request_id': uid(1000 + i), 'start': START, 'chat': binding.chat, 'enrollment': binding.enrollment,
        'grant': binding.grant, 'project': project, 'admission_digest': admission,
        'envelope_digest': hashlib.sha256(ENVELOPE.encode()).hexdigest(), 'created_at': 1200.0, 'expires_at': 2100.0,
    }
    return {
        'state': 'handed_out', 'call_id': uid(20 + 2 * i), 'attempt_id': uid(21 + 2 * i),
        'admission_digest': admission, 'chat': binding.chat, 'enrollment': binding.enrollment,
        'handed_out_at': 1200.0, 'released_at': None, 'recorded_at': None,
        'host_recording': 'awaiting', 'recording_code': None, 'offer': offer,
        'entry': {
            'id': binding.enrollment, 'agent': binding.chat, 'grant_id': binding.grant, 'project': project,
            'generation': binding.generation, 'client_id': binding.client, 'last_seen': binding.last_seen,
            'active': 1, 'lifecycle_protocol': 2, 'receipt_only': False,
        },
    }


class ContractCase:
    def __init__(self, verifies, db, case):
        self.verifies, self.db, self.case = verifies, db, case
        self.now, self.ordinary, self.sent = 1200.0, False, []
        self.binding = enrollment()
        self.lock = RLock()
        self.callback_answer, self.callback_size = None, None
        self.oversized_page, self.during_callback, self.probe_result = None, False, None
        self.relay = Relay(
            db, self.lock, lambda token: self.binding if token == TOKEN else None,
            lambda chat: self.ordinary, CallbackClient(self.exchange, clock=lambda: self.now),
            clock=lambda: self.now, monotonic=lambda: self.now,
            enrollment_for_chat=lambda chat: self.binding if chat == self.binding.chat else None,
        )
        db.execute(FOREIGN_SQL)
        self.relay.initialize()

    def exchange(self, address, port, path, key, body, cutoff, cap):
        verify = self.verifies
        verify.assertFalse(self.lock._is_owned())
        verify.assertFalse(self.db.in_transaction)
        verify.assertEqual((address, port, path, key, cap),
                           ('127.0.0.1', 8912, '/attachment-relay/v1/claim',
                            hashlib.sha256(b'fixture callback key').hexdigest(), 32768))
        request = json.loads(body)
        verify.assertEqual(request['cutoff'], cutoff)
        self.sent.append(request)
        if self.during_callback:
            verify.assertEqual(self.relay.lookup(OWNER, request['owner_request'], request['call']), {'state': 'pending'})
            self.probe_result = self.call(self.case['op'], self.case['args'])
            return b''
        verify.assertIsNotNone(self.callback_answer)
        raw = wire(self.callback_answer)
        return raw.ljust(self.callback_size or len(raw), b' ')

    def insert_hold(self, value, *, owner=OWNER):
        seed = hold_batch(0, BASE_PROJECT)
        offer = value.get('offer', seed['offer'])
        entry = value.get('entry', seed['entry'])
        state = value['state']
        facts = {'offer': {'owner': owner, **offer}, 'entry': entry}
        with self.db:
            self.db.execute(f'''INSERT INTO {HOLDS}
                (request_id,owner,chat,call_id,attempt_id,admission_digest,state,facts,handed_out_at,
                 released_at,recorded_at,host_recording,recording_code,reserved_bytes,enrollment,compact_at)
                VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)''',
                (offer['request_id'], owner, value['chat'], value['call_id'], value['attempt_id'],
                 value['admission_digest'], 'handed_out' if state == 'handed_out' else 'released(ended)',
                 wire(facts).decode('ascii'), value['handed_out_at'], value['released_at'], value['recorded_at'],
                 value['host_recording'], value['recording_code'], 262144 if state == 'handed_out' else 0,
                 value['enrollment'], self.now if state == 'compact' else None))

    def insert_receipt(self, item, outcome, evicted):
        raw = None if evicted else wire({'entry': item['entry'], 'event': item['body']})
        when = item['committed_at']
        with self.db:
            self.db.execute(f'''INSERT INTO {RECEIPTS}
                (ordinal,request_id,receipt_key,chat,body,body_bytes,received_at,verdict,verdict_at,witness,refused_at,refusal)
                VALUES (?,?,?,?,?,?,?,?,?,?,?,?)''',
                (item['ordinal'], item['request_id'], item['key'], item['chat'], raw, len(raw or b''), when,
                 outcome, when if outcome else None,
                 hashlib.sha256(b'fixture witness').hexdigest() if outcome in ('first', 'collision') else None,
                 when if outcome == 'refused' else None, 'protected_claude_conflict' if outcome == 'refused' else None))

    def setup(self):
        self.during_callback = any(step.get('during_callback', False) for step in self.case['setup'])
        for step in self.case['setup']:
            if 'call' in step:
                self.verifies.assertEqual(self.call(step['call'], step['args']), step['expect'])
            elif 'reserve' in step:
                with self.db:
                    self.db.execute('INSERT INTO foreign_ids VALUES (?, ?)', (step['reserve'], 'attachment'))
            elif 'retire' in step:
                with self.db:
                    self.db.execute(f'INSERT INTO {RETIRED} VALUES (?,?,?)', (OWNER, step['retire'], self.now + 900))
            elif 'hold' in step:
                self.insert_hold(step['hold'])
            elif 'foreign_hold' in step:
                self.insert_hold(step['foreign_hold'], owner=uid(9))
            elif 'hold_batch' in step:
                batch = step['hold_batch']
                for i in range(batch['count']):
                    self.insert_hold(hold_batch(i, batch['project']))
            elif 'receipt' in step:
                self.insert_receipt(step['receipt'], step['verdict'], step.get('evicted', False))
            elif 'ask' in step:
                if not self.during_callback:
                    ask = step['ask']
                    with self.db:
                        self.db.execute(f'INSERT INTO {ASKS} VALUES (?,?,?,?,?,?)',
                                        (ask['call_id'], ask['request_id'], self.binding.chat,
                                         ask['cutoff'], wire(ask['entry']).decode('ascii'), 262144))
            elif 'time' in step:
                self.now = step['time']
            elif 'ordinary' in step:
                self.ordinary = step['ordinary']
            elif 'during_callback' in step:
                continue
            elif 'callback_answer' in step:
                self.callback_answer = step['callback_answer']
                self.callback_size = step.get('wire_bytes')
            elif 'oversized_page' in step:
                self.oversized_page = step['oversized_page']
            else:
                self.verifies.fail(f'Unknown setup entry: {tuple(step)}')

    def call(self, op, args):
        method = getattr(self.relay, OPERATIONS[op])
        try:
            return method(OWNER, **args)
        except RelayConflict:
            return {'error': 'conflict'}
        except RelayUnavailable:
            return {'error': 'unavailable'}

    def poll(self, call):
        poll = Poll(self.binding.generation, self.binding.client, self.binding.chat[2:], True, self.binding.project)
        with patch('duplum.claude_attachment_relay.uuid4', return_value=UUID(call)):
            return self.relay.poll(self.now, TOKEN, poll, {'claim': None})

    def assert_result(self):
        verify, case = self.verifies, self.case
        op, args, expected = case['op'], case['args'], case['expect']
        if self.during_callback:
            self.poll(uid(20))
            verify.assertEqual(len(self.sent), 1)
            verify.assertEqual(self.probe_result, expected)
        elif op == CALLBACK:
            if self.callback_answer is None:
                self.callback_answer = expected
            result = self.poll(args['call'])
            verify.assertEqual(self.sent, [args])
            if 'claim' in expected:
                verify.assertEqual(result, expected)
                verify.assertEqual(self.relay.lookup(OWNER, args['owner_request']), {'state': 'none'})
            else:
                verify.assertEqual(result, {'claim': {key: value for key, value in expected.items()
                                                     if key != 'proof_expires_at'}})
        elif self.oversized_page is not None:
            page, cursor = self.relay.records.receipt_page(OWNER, 0, False)
            raw = json.loads(page['body'])
            raw['event']['answer'] = 'X' * self.oversized_page
            with patch.object(self.relay.records, 'receipt_page',
                              return_value=(dict(page, body=wire(raw)), cursor)):
                verify.assertEqual(self.call(op, args), expected)
        else:
            actual = self.call(op, args)
            verify.assertEqual(actual, expected)
            if case['name'] == 'unrecorded-byte-ceiling':
                verify.assertLessEqual(len(wire(actual)), 278528)
                verify.assertLess(len(actual['holds']), 50)
                next_hold = hold_batch(len(actual['holds']), case['setup'][0]['hold_batch']['project'])
                verify.assertGreater(len(wire({'holds': actual['holds'] + [next_hold], 'next': actual['next']})),
                                     278528)


class RelayContractTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.raw = (FIXTURES / 'relay_contract_v1.json').read_bytes()
        cls.cases = json.loads(cls.raw)

    def test_fixture_has_one_pinned_version_and_covers_contract_states_and_reasons(self):
        pin = runpy.run_path(str(Path(__file__).with_name('relay_contract_version.py')))
        self.assertEqual(hashlib.sha256(self.raw).hexdigest(), pin['RELAY_CONTRACT_V1_SHA256'])
        self.assertEqual({row['op'] for row in self.cases}, set(OPERATIONS) | {CALLBACK})
        self.assertEqual(len({row['name'] for row in self.cases}), len(self.cases))
        for row in self.cases:
            self.assertEqual(set(row), {'name', 'op', 'setup', 'args', 'expect'})
        by_op = {op:{(r['expect'].get('state'), r['expect'].get('reason'))
                    for r in self.cases if r['op'] == op and 'state' in r['expect']} for op in OPERATIONS}
        self.assertEqual(by_op['starts.register'], {('registered', None), ('refused', 'retired_start')})
        self.assertEqual(by_op['offers.check'], {('ready', None), ('uncertain', None), ('blocked', None),
                                                ('busy', 'hold'), ('busy', 'unchecked'), ('busy', 'offer'),
                                                ('refused', 'scope_changed')})
        self.assertEqual(by_op['offers.put'], {('accepted', None), ('replayed', None), ('handed_out', None),
                                              ('refused', 'retired_start'), ('refused', 'expired'),
                                              ('refused', 'changed'), ('refused', 'not_protected'), ('refused', 'not_ready')})
        self.assertEqual(by_op['offers.clear'], {('cleared', None)})
        self.assertEqual({result[0] for result in by_op['holds.lookup']},
                         {'handed_out', 'released', 'compact', 'pending', 'none'})
        self.assertEqual({result[0] for result in by_op['holds.recorded']}, {'recorded', 'refused'})
        self.assertEqual({result[0] for result in by_op['receipts.verdict']}, {'first', 'collision', 'refused'})
        self.assertTrue({'conflict', 'unavailable'} <= {row['expect'].get('error') for row in self.cases})

    def test_each_shared_case_matches_the_real_bridge(self):
        with tempfile.TemporaryDirectory(prefix='relay-contract-') as root:
            for index, case in enumerate(self.cases):
                with self.subTest(case=case['name']):
                    db = sqlite3.connect(Path(root) / f'{index}.sqlite')
                    try:
                        fixture = ContractCase(self, db, case)
                        fixture.setup()
                        fixture.assert_result()
                    finally:
                        db.close()
