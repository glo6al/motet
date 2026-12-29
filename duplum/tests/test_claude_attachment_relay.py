"""The dormant Claude file relay with a fixture plugin, host and clock."""
from dataclasses import asdict, replace
import hashlib
import json
from pathlib import Path
import sqlite3
from threading import RLock, Thread
import unittest
from unittest.mock import patch
from uuid import UUID

from duplum.claude_attachment_records import encode, RECEIPTS
from duplum.claude_attachment_relay import (
    CallbackUnavailable, Enrollment, Offer, Poll, ReceiptDeferred, ReceiptRejected, Relay, RelayConflict,
    RelayUnavailable,
)
from duplum.namespace import FOREIGN_SQL


def ident(n):
    return str(UUID(int=n, version=4))


def digest(value):
    return hashlib.sha256(value.encode('utf-8')).hexdigest()


class RelayFixture:
    def setUp(self):
        self.db = sqlite3.connect(':memory:')
        self.addCleanup(self.db.close)
        self.db.execute(FOREIGN_SQL)
        self.lock = RLock()
        self.now, self.calls, self.blocked = 1200, [], set()
        self.envelope = 'Fixture file question.'
        self.reply = lambda claim: json.dumps(claim).encode()
        self.before_reply = lambda: None
        self.binding = self.enrollment(0)
        self.offer = self.reserve(0)
        self.relay = Relay(self.db, self.lock, self.authenticate, self.blocked.__contains__,
                           self.callback, clock=lambda: self.now)
        self.relay.initialize()

    def enrollment(self, offset):
        return Enrollment('c:' + ident(100 + offset), ident(2000 + offset), ident(3), str(Path.cwd()),
                          ident(4), ident(5), self.now)

    def reserve(self, offset):
        binding = self.enrollment(offset)
        offer = Offer(ident(6), ident(7), ident(1000 + offset), binding.chat,
                      binding.enrollment, binding.grant, binding.project, digest('fixture admission'),
                      digest(self.envelope), self.now)
        with self.db:
            self.db.execute('INSERT INTO foreign_ids VALUES (?, ?)', (offer.request_id, 'attachment'))
        return offer

    def authenticate(self, token):
        return self.binding if token == 'fixture token' else None

    def callback(self, offer, call, entry, cutoff):
        self.assertFalse(self.lock._is_owned())
        self.assertFalse(self.db.in_transaction)
        self.calls.append((offer, call, cutoff))
        self.before_reply()
        attempt = ident(UUID(call).int ^ 1)
        return self.reply(dict(request_id=offer.request_id, attempt_id=attempt,
                               native_id=offer.chat[2:], generation=ident(4),
                               envelope=self.envelope, expires_at=offer.expires_at,
                               lifecycle_protocol=2, proof_expires_at=self.now + 2))

    def poll(self, *, received=None, result=None, **changes):
        poll = Poll(ident(4), ident(5), self.binding.chat[2:], True, self.binding.project)
        ordinary = {'claim': None, 'heartbeat': 'kept'} if result is None else result
        return self.relay.poll(self.now if received is None else received, 'fixture token',
                               replace(poll, **changes), ordinary)

    def charges(self, table):
        return self.db.execute('SELECT reserved_bytes FROM claude_attachment_' + table).fetchall()


class RelayTests(RelayFixture, unittest.TestCase):
    def test_overlapping_poll_has_one_atomic_handout_and_readback(self):
        request = self.offer.request_id
        self.assertEqual(self.relay.put(self.offer), 'offered')
        self.assertEqual(self.relay.put(self.offer), 'offered')
        with self.assertRaises(RelayConflict):
            self.relay.put(replace(self.offer, admission_digest=digest('other admission')))

        def check_chat_budget():
            self.assertEqual(self.charges('asks'), [(262144,), (262144,)])
            self.before_reply = lambda: self.fail('A third ask would exceed the chat byte budget.')
            self.assertIsNone(self.poll()['claim'])

        def finish_second_poll_first():
            self.assertEqual(self.relay.lookup(request)['state'], 'pending')
            self.assertEqual(self.charges('asks'), [(262144,)])
            self.before_reply = check_chat_budget
            result = self.poll()
            self.assertEqual(result['heartbeat'], 'kept')
            self.assertEqual(result['claim']['request_id'], request)
            self.assertNotIn('proof_expires_at', result['claim'])
            self.assertEqual(self.relay.lookup(request)['attempt_id'], result['claim']['attempt_id'])

        self.before_reply = finish_second_poll_first
        self.assertIsNone(self.poll()['claim'])
        self.assertEqual(self.charges('asks'), [])
        self.assertEqual(self.charges('holds'), [(262144,)])
        self.assertEqual(self.relay.put(self.offer), 'handed_out')
        self.assertIsNone(self.poll()['claim'])
        self.assertEqual(len(self.calls), 2)
        facts = self.relay.lookup(request)
        self.assertEqual(facts['state'], 'handed_out')
        self.assertEqual(facts['call_id'], self.calls[1][1])
        self.assertEqual(facts['admission_digest'], self.offer.admission_digest)

    def test_ordinary_work_wins_before_and_after_file_check(self):
        self.relay.put(self.offer)
        ordinary = {'claim': {'request_id': ident(9)}, 'heartbeat': 'kept'}
        self.assertEqual(self.poll(result=dict(ordinary)), ordinary)
        self.assertIsNone(self.poll(accept=False)['claim'])
        self.assertIsNone(self.poll(native_id=ident(9))['claim'])
        self.assertEqual(self.calls, [])
        self.before_reply = lambda: self.blocked.add(self.offer.chat)
        self.assertIsNone(self.poll()['claim'])
        self.assertEqual(self.relay.lookup(self.offer.request_id)['state'], 'none')
        self.assertEqual(self.charges('asks'), [])
        self.blocked.clear()
        self.before_reply = lambda: None
        self.assertIsNotNone(self.poll()['claim'])

    def test_final_authentication_rejects_changed_enrollment(self):
        self.relay.put(self.offer)
        original = self.binding
        for change in ({'generation': ident(9)}, {'client': ident(9)}, {'receipt_only': True}):
            with self.subTest(change=change):
                self.binding = original
                self.before_reply = lambda: setattr(self, 'binding', replace(original, **change))
                self.assertIsNone(self.poll()['claim'])
                self.assertEqual(self.relay.lookup(self.offer.request_id)['state'], 'none')
        self.assertEqual(len(self.calls), 3)

    def test_fetch_lease_proof_and_answer_shape_are_final_checks(self):
        self.relay.put(self.offer)
        for field, bad in (('proof_expires_at', self.now - 1), ('expires_at', self.offer.expires_at + 1),
                           ('generation', ident(9)), ('native_id', ident(9)), ('request_id', ident(9)),
                           ('attempt_id', 'bad ID'), ('envelope', 'changed question'),
                           ('lifecycle_protocol', 1), ('extra', True)):
            with self.subTest(field=field):
                self.reply = lambda claim: json.dumps(dict(claim, **{field: bad})).encode()
                self.assertIsNone(self.poll()['claim'])
                self.assertEqual(self.charges('asks'), [])
        self.reply = lambda claim: b' ' * 32769 + json.dumps(claim).encode()
        self.assertIsNone(self.poll()['claim'])
        self.reply = lambda claim: json.dumps(claim).encode()
        self.before_reply = lambda: setattr(self, 'now', 1212)
        self.assertIsNone(self.poll()['claim'])
        self.now = 1300
        self.binding = replace(self.binding, last_seen=self.now)
        self.before_reply = lambda: setattr(self, 'now', 1301)
        self.assertIsNone(self.poll(received=1273)['claim'])
        self.assertEqual(self.calls[-1][2], 1301)
        self.assertEqual(self.relay.lookup(self.offer.request_id)['state'], 'none')

    def test_expiry_and_clear_fence_late_callbacks_and_replayed_puts(self):
        for clear in (False, True):
            with self.subTest(clear=clear):
                offer = self.offer if not clear else self.reserve(1)
                self.binding = self.enrollment(int(clear))
                self.relay.put(offer)

                def remove_during_callback():
                    if clear:
                        self.relay.clear(offer.owner, offer.start)
                    else:
                        self.now = offer.expires_at
                        self.relay.upkeep()
                    self.assertEqual(self.relay.lookup(offer.request_id)['state'], 'none')

                self.before_reply = remove_during_callback
                self.assertIsNone(self.poll()['claim'])
                self.assertEqual(self.charges('asks'), [])
                with self.assertRaises(RelayConflict):
                    self.relay.put(offer)
        self.assertEqual(len(self.calls), 2)

    def test_unavailable_host_refunds_ask_and_backs_off_only_ten_seconds(self):
        def unavailable():
            raise CallbackUnavailable()

        self.relay.put(self.offer)
        self.before_reply = unavailable
        self.assertIsNone(self.poll()['claim'])
        self.assertEqual(self.relay.lookup(self.offer.request_id)['state'], 'none')
        self.assertEqual(self.charges('asks'), [])
        self.before_reply = lambda: None
        self.now += 9
        self.assertIsNone(self.poll()['claim'])
        self.assertEqual(len(self.calls), 1)
        self.now += 1
        self.assertIsNotNone(self.poll()['claim'])

    def test_lookup_remains_pending_during_late_uncommitted_handout(self):
        self.relay.put(self.offer)
        request = self.offer.request_id
        handout = self.relay.records.handout
        observed = []

        def lookup():
            try:
                observed.append(self.relay.lookup(request)['state'])
            except Exception as exc:
                observed.append(exc)

        def stalled_commit(*args):
            handout(*args)
            self.now = self.calls[-1][2] + 1
            reader = Thread(target=lookup, daemon=True)
            reader.start()
            reader.join(timeout=2)
            self.assertEqual(observed, ['pending'])

        with patch.object(self.relay.records, 'handout', side_effect=stalled_commit):
            self.assertEqual(self.poll()['claim']['request_id'], request)
        self.assertEqual(self.relay.lookup(request)['state'], 'handed_out')

    def test_recorded_binds_exact_handout_and_remains_recoverable_after_release(self):
        self.relay.put(self.offer)
        claim = self.poll()['claim']
        request = self.offer.request_id
        args = (self.offer.owner, request, self.calls[0][1], claim['attempt_id'], self.offer.admission_digest)
        with self.assertRaises(RelayConflict):
            self.relay.recorded(*args[:3], ident(9), args[4])
        refusal = self.relay.recorded(*args, outcome='refused', code='protected_claude_conflict')
        self.assertEqual(refusal, 'refused')
        self.assertEqual(self.relay.check(self.offer.chat), 'blocked')
        for _ in range(2):
            self.assertEqual(self.relay.recorded(*args), 'recorded')
        self.assertEqual(self.relay.check(self.offer.chat), 'busy')
        with self.db:
            self.db.execute("UPDATE claude_attachment_holds SET state='released(ended)', released_at=?, "
                            'reserved_bytes=0 WHERE request_id=?', (self.now, request))
        facts = self.relay.lookup(request)
        self.assertEqual(facts['state'], 'released(ended)')
        self.assertEqual((facts['call_id'], facts['attempt_id']), args[2:4])
        self.assertEqual(facts['host_recording'], 'recorded')

    def test_global_first_place_budget_and_owner_scoped_recovery_pages(self):
        for index in range(128):
            self.binding = self.enrollment(index)
            offer = self.offer if index == 0 else self.reserve(index)
            self.relay.put(replace(offer, owner=ident(9)) if index == 1 else offer)
            self.assertIsNotNone(self.poll()['claim'])
        first = self.relay.lookup(self.offer.request_id)
        self.relay.recorded(first['owner'], first['request_id'], first['call_id'],
                            first['attempt_id'], first['admission_digest'])
        page, cursor = self.relay.unrecorded(self.offer.owner)
        self.assertEqual([m['request_id'] for m in page], [ident(n) for n in range(1002, 1066)])
        self.assertIsNotNone(cursor)
        page, end = self.relay.unrecorded(self.offer.owner, after=cursor)
        self.assertEqual([m['request_id'] for m in page], [ident(n) for n in range(1066, 1128)])
        self.assertNotIn(self.envelope, json.dumps(page))
        self.assertIsNone(end)
        self.binding = self.enrollment(128)
        extra = self.reserve(128)
        self.relay.put(extra)
        self.assertIsNone(self.poll()['claim'])
        self.assertEqual(len(self.calls), 128)
        self.assertEqual(self.relay.lookup(extra.request_id)['state'], 'none')

    def test_envelope_limit_counts_unicode_characters_and_offer_survives_to_minute_14(self):
        self.reply = lambda claim: json.dumps(claim, ensure_ascii=False).encode()
        for index, length in enumerate((4000, 4001), start=1):
            with self.subTest(length=length):
                self.envelope = '🌱' * length
                self.binding = self.enrollment(index)
                offer = self.reserve(index)
                self.relay.put(offer)
                self.now += 840
                self.binding = replace(self.binding, last_seen=self.now)
                self.assertEqual(self.poll()['claim'] is not None, length == 4000)


TOKEN = 'fixture token'
REFUSAL = 'protected_claude_conflict'
FINISHED = 'Finished. Motet has not read the reply yet.'


class AttachmentReceiptTests(RelayFixture, unittest.TestCase):
    def handout(self, offer=None):
        offer = offer or self.offer
        self.assertEqual(self.relay.put(offer), 'offered')
        claim = self.poll()['claim']
        self.assertEqual(claim['request_id'], offer.request_id)
        return self.relay.lookup(offer.request_id)

    def another_handout(self, number):
        request = ident(5000 + number)
        with self.db:
            self.db.execute('INSERT INTO foreign_ids VALUES (?,?)', (request, 'attachment'))
        return self.handout(replace(self.offer, request_id=request, created_at=self.now))

    def completed_handout(self, hold):
        self.recorded(hold)
        self.submit(self.completion(hold, 1))
        key, = self.keys(hold['request_id'])
        self.post(hold, key, 'first')
        return hold

    def completion(self, hold, sequence, **changes):
        data = dict(generation=self.binding.generation, native_id=hold['chat'][2:], client_id=self.binding.client,
                    request_id=hold['request_id'], attempt_id=hold['attempt_id'], kind='completed',
                    turn_id='fixture turn', outcome='answered', answer=f'Fixture result {sequence}.',
                    event_id=ident(8000 + sequence), occurred_at=1000 + sequence)
        return dict(data, **changes)

    def submit(self, data, token=TOKEN):
        self.assertEqual(self.relay.event(token, data),
                         dict(request_id=data['request_id'], state='unknown', turn_id=''))

    def rejected(self, data, token=TOKEN, status=409):
        with self.assertRaises(ReceiptRejected) as error:
            self.relay.event(token, data)
        self.assertEqual(error.exception.status, status)
        if status == 409:
            self.assertEqual(error.exception.code, 'receipt_rejected')

    def deferred(self, data):
        with self.assertRaises(ReceiptDeferred) as error:
            self.relay.event(TOKEN, data)
        self.assertEqual(error.exception.status, 503)

    def pages(self, *, refused=False, owner=None, enrollment=None):
        cursor = 0
        while cursor is not None:
            page, next_cursor = self.relay.receipts(owner or self.offer.owner, cursor, refused=refused,
                                                    enrollment=enrollment)
            self.assertLessEqual(len(page), 1)
            self.assertLessEqual(len(encode((page, next_cursor)).encode('utf-8')), 278528)
            if next_cursor is not None:
                self.assertGreater(next_cursor, cursor)
                self.assertEqual(len(page), 1)
            yield from page
            cursor = next_cursor

    def keys(self, request_id):
        return [
            row[0] for row in self.db.execute(
                f'SELECT receipt_key FROM {RECEIPTS} WHERE request_id=? ORDER BY ordinal', (request_id,))
        ]

    def post(self, hold, key, outcome, witness=None, *, owner=None):
        return self.relay.verdict(owner or hold['owner'], hold['request_id'], hold['attempt_id'], key, outcome,
                                  witness or (REFUSAL if outcome == 'refused' else digest(key)))

    def recorded(self, hold):
        return self.relay.recorded(*(hold[key] for key in
                                    ('owner', 'request_id', 'call_id', 'attempt_id', 'admission_digest')))

    def test_only_authenticated_exact_replay_bypasses_current_binding(self):
        hold = self.handout()
        request = hold['request_id']
        data = self.completion(hold, 1)
        self.submit(data)
        key, = self.keys(request)
        self.assertEqual(list(self.pages()), [])
        self.recorded(hold)
        original_page = list(self.pages())
        self.assertEqual(len(original_page), 1)
        self.assertEqual(original_page[0]['body'], {'event': data, 'entry': asdict(self.binding)})
        self.assertEqual(original_page[0]['received_at'], self.now)
        self.binding = replace(self.binding, generation=ident(902), client=ident(903), receipt_only=True)
        self.now += 13
        replay = dict(data, generation=ident(902), client_id=ident(903))
        self.rejected(replay, token='wrong token', status=403)
        self.submit(replay)
        self.submit(data)
        self.rejected(dict(replay, answer='Changed answer.'))
        self.rejected(dict(replay, native_id=ident(904)))
        self.rejected(dict(replay, attempt_id=ident(904)))
        self.rejected(dict(replay, extra_field='Extra fields cannot borrow an acknowledged key.'))
        previous = self.binding
        for change in ({'project': str(Path(previous.project) / 'new fixture project')},
                       {'enrollment': ident(901)}, {'grant': ident(904)}, {'chat': 'c:' + ident(905)}):
            with self.subTest(scope=change):
                self.binding = replace(previous, **change)
                self.rejected(replay)
        self.assertEqual(self.keys(request), [key])
        self.assertEqual(list(self.pages()), original_page)

    def test_fresh_receipt_validates_scope_lease_and_shape_but_not_reply_marker(self):
        hold = self.handout()
        data = self.completion(hold, 1)
        original = self.binding
        for binding_change, body_change in (
            ({'last_seen': self.now - 12}, {}),
            ({'lifecycle': 1}, {}),
            ({'grant': ident(992)}, {}),
            ({'generation': ident(993)}, {}),
            ({'client': ident(994)}, {}),
            ({}, {'attempt_id': ident(995)}),
            ({}, {'request_id': self.reserve(50).request_id}),
            ({}, {'outcome': ['answered']}),
            ({}, {'outcome': 'held'}),
            ({}, {'outcome': 'withheld', 'answer': 'Not empty.'}),
            ({}, {'answer': '\x00'}),
            ({}, {'answer': '\ud800'}),
            ({}, {'answer': 'x' * 16001}),
            ({}, {'turn_id': 'a\nb'}),
            ({}, {'turn_id': 'x' * 129}),
            ({}, {'occurred_at': True}),
            ({}, {'occurred_at': -1}),
            ({}, {'occurred_at': 2**53}),
            ({}, {'event_id': 'not an ID'}),
            ({}, {'extra_field': 'not part of the event'}),
        ):
            with self.subTest(binding_change=binding_change, fields=tuple(body_change)):
                self.binding = replace(original, **binding_change)
                self.rejected(dict(data, **body_change))
                self.assertTrue(self.relay.ordinary_blocked_by_attachment(hold['chat']))
        self.assertIsNone(self.relay.event(TOKEN, dict(data, request_id=ident(996))))
        self.binding = replace(original, generation=ident(998), client=ident(999),
                               last_seen=hold['facts']['offer']['created_at'] + 903, receipt_only=True)
        self.now = self.binding.last_seen
        valid = self.completion(hold, 2, answer='Structurally valid without a reply marker.', occurred_at=2**53 - 1)
        self.submit(valid)
        self.assertEqual(len(self.keys(hold['request_id'])), 1)
        self.assertFalse(self.relay.ordinary_blocked_by_attachment(hold['chat']))

    def test_only_completion_releases_and_receipt_write_rolls_back_with_release(self):
        hold = self.handout()
        data = self.completion(hold, 1)
        common = {key: data[key] for key in ('generation', 'native_id', 'client_id', 'request_id', 'attempt_id')}
        for kind in ('submitted', 'started', 'unknown', 'dropped'):
            nonterminal = dict(common, kind=kind)
            if kind == 'started':
                nonterminal['turn_id'] = data['turn_id']
            self.submit(nonterminal)
            self.assertTrue(self.relay.ordinary_blocked_by_attachment(hold['chat']))
            self.assertEqual(list(self.pages()), [])
        self.assertEqual(self.charges('holds'), [(262144,)])

        store_receipt = self.relay.records.store_receipt

        def fail_before_commit(*args, **kwargs):
            store_receipt(*args, **kwargs)
            raise sqlite3.OperationalError('Fixture writer broke before commit.')

        with patch.object(self.relay.records, 'store_receipt', side_effect=fail_before_commit):
            self.deferred(data)
        self.assertEqual(self.keys(hold['request_id']), [])
        self.assertEqual(self.charges('holds'), [(262144,)])
        self.assertEqual(self.relay.lookup(hold['request_id'])['state'], 'handed_out')
        self.assertTrue(self.relay.ordinary_blocked_by_attachment(hold['chat']))

        self.now += 1
        self.submit(data)
        self.assertEqual(self.relay.lookup(hold['request_id'])['released_at'], self.now)
        self.assertEqual(self.charges('holds'), [(0,)])
        self.assertFalse(self.relay.ordinary_blocked_by_attachment(hold['chat']))
        self.recorded(hold)
        self.assertEqual(len(list(self.pages())), 1)

    def test_extra_pending_place_ends_at_first_and_a_third_witness_is_rejected(self):
        hold = self.handout()
        request = hold['request_id']
        bodies = [self.completion(hold, i) for i in range(1, 6)]
        for data in bodies[:3]:
            self.submit(data)
        self.deferred(bodies[3])
        first, second, third = self.keys(request)
        self.recorded(hold)
        self.post(hold, first, 'first')
        self.deferred(bodies[3])
        self.post(hold, second, 'refused')
        self.deferred(bodies[3])
        self.post(hold, third, 'refused')
        self.submit(bodies[3])
        _, _, _, collision = self.keys(request)
        self.post(hold, collision, 'collision')
        self.rejected(bodies[4])
        self.submit(bodies[1])
        for old in (second, third):
            with self.assertRaises(RelayConflict):
                self.post(hold, old, 'collision')

    def test_late_collision_cannot_release_a_new_hold_in_the_same_chat(self):
        hold = self.handout()
        self.recorded(hold)
        self.submit(self.completion(hold, 1))
        first, = self.keys(hold['request_id'])
        self.post(hold, first, 'first')
        second_hold = self.another_handout(1)
        late = self.completion(hold, 2)
        self.submit(late)
        self.submit(late)
        self.assertEqual(self.relay.lookup(second_hold['request_id'])['state'], 'handed_out')
        self.assertTrue(self.relay.ordinary_blocked_by_attachment(hold['chat']))

    def test_chat_places_count_the_reserved_first_body_but_transfer_its_place(self):
        old = [self.completed_handout(self.handout())]
        old.extend(self.completed_handout(self.another_handout(number)) for number in range(1, 4))
        newest = self.another_handout(4)
        for hold in old[:3]:
            self.submit(self.completion(hold, 2))
        fourth_collision = self.completion(old[3], 2)
        self.deferred(fourth_collision)
        self.submit(self.completion(newest, 1))
        self.deferred(fourth_collision)
        self.post(old[0], self.keys(old[0]['request_id'])[-1], 'collision')
        self.submit(fourth_collision)

    def test_both_pending_byte_budgets_include_first_place_reservations(self):
        first = self.completed_handout(self.handout())
        second = self.completed_handout(self.another_handout(1))
        waiting = self.another_handout(2)
        large = '🙂' * 16000
        self.submit(self.completion(first, 2, answer=large))
        second_collision = self.completion(second, 2, answer=large)
        self.deferred(second_collision)
        self.post(first, self.keys(first['request_id'])[-1], 'collision')
        self.completed_handout(waiting)
        for index in range(1, 129):
            self.binding = self.enrollment(index)
            last = self.handout(self.reserve(index))
        self.binding = self.enrollment(0)
        self.deferred(second_collision)
        self.binding = self.enrollment(128)
        self.submit(self.completion(last, 1))
        self.binding = self.enrollment(0)
        self.submit(second_collision)

    def test_refusal_history_survives_eviction_and_repair_and_does_not_consume_a_place(self):
        hold = self.handout()
        request = hold['request_id']
        self.recorded(hold)
        rejected = []
        for sequence in range(1, 9):
            data = self.completion(hold, sequence)
            self.submit(data)
            self.now += 1
            rejected_at = self.now
            key = self.keys(request)[-1]
            self.post(hold, key, 'refused')
            rejected.append((data, key, rejected_at))
        self.assertEqual(len(list(self.pages(refused=True))), 2)
        ninth = self.completion(hold, 9)
        self.rejected(ninth)
        self.submit(rejected[0][0])
        self.assertEqual(len(self.keys(request)), 8)

        _, key, refused_at = rejected[-1]
        self.now += 1
        self.post(hold, key, 'first')
        self.assertFalse(self.relay.ordinary_blocked_by_attachment(hold['chat']))
        self.assertEqual(len(list(self.pages(refused=True))), 1)
        self.assertEqual(self.relay.check(hold['chat']), 'ready')
        self.assertEqual(self.relay.records.replay(request, key)['refused_at'], refused_at)
        self.assertEqual(self.relay.records.replay(request, key)['refusal'], REFUSAL)
        self.assertEqual(self.relay.records.replay(request, key)['verdict_at'], self.now)
        self.assertEqual(self.relay.records.replay(request, key)['verdict'], 'first')
        self.assertFalse(self.relay.records.replay(request, key)['body_kept'])
        self.post(hold, key, 'first')
        self.assertEqual(len(self.keys(request)), 8)

    def test_owner_pages_and_enrollment_removal_keep_keys_private(self):
        hold = self.handout()
        request = hold['request_id']
        self.recorded(hold)
        self.submit(self.completion(hold, 1))
        self.submit(self.completion(hold, 2))
        first, second = self.keys(request)
        self.assertEqual(len(list(self.pages())), 2)
        self.assertEqual(list(self.pages(owner=ident(80))), [])
        self.assertFalse(self.relay.disk_copy_check())

        def metadata_only(action, table, column, database, trigger):
            if (action == sqlite3.SQLITE_READ and table == RECEIPTS and column == 'body'):
                return sqlite3.SQLITE_DENY
            return sqlite3.SQLITE_OK

        self.db.set_authorizer(metadata_only)
        try:
            self.assertEqual(self.relay.check(hold['chat']), 'busy')
            self.assertEqual(self.relay.status(hold['chat'])['message'], FINISHED)
            self.assertEqual(self.relay.lookup(request)['state'], 'released(ended)')
            self.assertEqual(self.relay.unrecorded(self.offer.owner), ([], None))
            self.assertFalse(self.relay.disk_copy_check())
            self.submit(self.completion(hold, 1))
            with self.assertRaises(RelayUnavailable):
                list(self.pages())
        finally:
            self.db.set_authorizer(lambda *_: sqlite3.SQLITE_OK)

        self.post(hold, first, 'refused')
        self.post(hold, second, 'refused')
        self.assertEqual(len(list(self.pages(refused=True, enrollment=self.binding.enrollment))), 2)
        self.assertEqual(list(self.pages(refused=True, enrollment=ident(80))), [])
        self.relay.remove_refused(ident(80), self.binding.enrollment)
        self.assertEqual(len(list(self.pages(refused=True))), 2)
        self.db.execute('PRAGMA secure_delete=OFF')
        self.assertEqual(self.db.execute('PRAGMA secure_delete').fetchone(), (0,))
        self.relay.remove_refused(hold['owner'], self.binding.enrollment)
        self.assertEqual(self.db.execute('PRAGMA secure_delete').fetchone(), (1,))
        self.assertEqual(list(self.pages(refused=True)), [])
        self.assertEqual(self.keys(request), [first, second])
        self.assertTrue(self.relay.disk_copy_check())
        self.submit(self.completion(hold, 1))
        self.assertEqual(list(self.pages()), [])
        self.assertEqual(self.relay.check(hold['chat']), 'blocked')

    def test_owner_page_has_a_wire_size_guard_even_when_a_row_grows(self):
        hold = self.handout()
        self.recorded(hold)
        self.submit(self.completion(hold, 1))
        row, cursor = self.relay.records.receipt_page(hold['owner'], 0, False)
        decoded, _ = self.relay.receipts(hold['owner'])
        overhead = len(encode(([dict(decoded[0], fixture_padding='')], cursor)).encode('utf-8'))
        room = 278528 - overhead
        with patch.object(self.relay.records, 'receipt_page',
                          return_value=(dict(row, fixture_padding='x' * room), cursor)):
            page, after = self.relay.receipts(hold['owner'])
            self.assertEqual(len(encode((page, after)).encode('utf-8')), 278528)
        with patch.object(self.relay.records, 'receipt_page',
                          return_value=(dict(row, fixture_padding='x' * (room + 1)), cursor)):
            with self.assertRaises(RelayUnavailable):
                self.relay.receipts(hold['owner'])

    def test_refused_byte_ceiling_evicts_bodies_globally_in_arrival_order(self):
        reports = []
        for index in range(33):
            self.binding = self.enrollment(index)
            hold = self.handout(self.reserve(index) if index else self.offer)
            self.recorded(hold)
            data = self.completion(hold, 1)
            self.submit(data)
            key, = self.keys(hold['request_id'])
            # A persisted body may carry more entry facts than this fixture does.
            # Pad the valid JSON to the documented stored-body cap.
            with self.db:
                body, = self.db.execute(f'SELECT body FROM {RECEIPTS} WHERE request_id=?',
                                        (hold['request_id'],)).fetchone()
                body = body.ljust(262144)
                self.db.execute(f'UPDATE {RECEIPTS} SET body=?,body_bytes=? WHERE request_id=?',
                                (body, len(body), hold['request_id']))
            self.post(hold, key, 'refused')
            reports.append(data)
        self.assertEqual([row['request_id'] for row in self.pages(refused=True)],
                         [data['request_id'] for data in reports[1:]])
        self.assertEqual(self.db.execute(f'SELECT sum(body_bytes) FROM {RECEIPTS}').fetchone(),
                         (8388608,))
        self.binding = self.enrollment(0)
        self.submit(reports[0])
        self.assertEqual(len(self.keys(reports[0]['request_id'])), 1)

    def test_move_and_visible_status_wait_for_first_and_for_permanent_recording_repair(self):
        hold = self.handout()
        chat, entry = hold['chat'], self.binding
        target = str(Path(entry.project) / 'new project')

        def can_move():
            return self.relay.move_check(chat, entry.enrollment, entry.project, target)

        self.assertTrue(self.relay.move_check(chat, entry.enrollment, entry.project, entry.project))
        self.assertFalse(can_move())
        self.assertNotIn(FINISHED, encode(self.relay.status(chat)))
        self.submit(self.completion(hold, 1))
        self.assertIn(FINISHED, encode(self.relay.status(chat)))
        self.assertFalse(can_move())
        refusal_args = tuple(hold[key] for key in ('owner', 'request_id', 'call_id', 'attempt_id', 'admission_digest'))
        self.relay.recorded(*refusal_args, outcome='refused', code=REFUSAL)
        key, = self.keys(hold['request_id'])
        with self.assertRaises(RelayConflict):
            self.post(hold, key, 'first')
        self.assertFalse(can_move())
        self.recorded(hold)
        self.post(hold, key, 'refused')
        self.assertEqual(self.relay.check(chat), 'blocked')
        self.assertFalse(can_move())
        self.post(hold, key, 'first')
        self.assertNotIn(FINISHED, encode(self.relay.status(chat)))
        self.assertTrue(can_move())

    def test_compaction_uses_latest_commit_time_retains_exact_replay_and_requires_host_retention(self):
        hold = self.handout()
        request = hold['request_id']
        data = self.completion(hold, 1)
        self.submit(data)
        key, = self.keys(request)
        self.now += 3
        self.recorded(hold)
        self.now += 2
        self.post(hold, key, 'refused')
        self.now += 1
        self.post(hold, key, 'first')
        verified_at = self.now
        self.now = verified_at + 86399
        self.relay.upkeep()
        self.assertIsNone(self.relay.lookup(request)['compact_at'])
        self.now += 1
        self.relay.upkeep()
        compact = self.relay.lookup(request)
        self.assertEqual(compact['state'], 'released(ended)')
        self.assertEqual(compact['compact_at'], self.now)
        self.assertNotIn(self.binding.client, encode(compact['facts']))
        self.assertEqual(self.keys(request), [key])
        self.assertEqual(self.relay.put(self.offer), 'handed_out')
        self.submit(data)
        with self.assertRaises(RelayConflict):
            self.relay.prune(self.offer.owner, request, retention_confirmed=False)
        self.relay.prune(ident(998), request, retention_confirmed=True)
        self.assertEqual(self.keys(request), [key])
        self.relay.prune(self.offer.owner, request, retention_confirmed=True)
        self.assertEqual(self.keys(request), [])
        self.assertEqual(self.relay.lookup(request)['state'], 'none')
        self.rejected(data)
        with self.assertRaises(RelayConflict):
            self.relay.put(self.offer)

    def test_pending_collision_fences_compaction_pruning_and_disk_copy(self):
        hold = self.completed_handout(self.handout())
        request = hold['request_id']
        self.submit(self.completion(hold, 2))
        first, collision = self.keys(request)
        self.now += 7 * 86400
        self.relay.upkeep()
        self.assertIsNone(self.relay.lookup(request)['compact_at'])
        self.relay.prune(self.offer.owner, request, retention_confirmed=True)
        self.assertEqual(self.keys(request), [first, collision])
        self.assertFalse(self.relay.disk_copy_check())
        self.assertEqual(list(self.pages())[0]['received_at'], self.now - 7 * 86400)
        self.post(hold, collision, 'collision')
        self.assertTrue(self.relay.disk_copy_check())
        self.relay.upkeep()
        self.assertIsNone(self.relay.lookup(request)['compact_at'])
