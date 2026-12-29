"""The dormant Claude file relay with a fixture plugin, host and clock."""
from contextlib import closing
from dataclasses import replace
import hashlib
import json
from pathlib import Path
import sqlite3
from tempfile import TemporaryDirectory
from threading import RLock, Thread
import unittest
from unittest.mock import patch
from uuid import UUID

from duplum import claude_attachment_relay as relay_module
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
        self.elapsed = 0
        self.relay = self.open_relay(self.db)

    def open_relay(self, db):
        relay = self.make_relay(db)
        relay.initialize()
        return relay

    def make_relay(self, db):
        return Relay(db, self.lock, self.authenticate, self.blocked.__contains__, self.callback,
                     clock=lambda: self.now, monotonic=lambda: self.elapsed,
                     enrollment_for_chat=self.enrollment_for_chat)

    def enrollment_for_chat(self, chat):
        return self.binding if chat == self.binding.chat else None

    def put(self, offer, *, register=True):
        if register:
            self.relay.register_start(offer.owner, offer.start, 9012, digest('fictional start'))
        return self.relay.put(offer.owner, offer.request_id, offer.start, offer.chat, offer.enrollment,
                              offer.grant, offer.project, offer.admission_digest, offer.envelope_digest,
                              offer.created_ms, offer.expires_ms)

    def lookup(self, request_id, *, owner=None, call_id=None):
        owner = owner or self.offer.owner
        hold = self.relay.lookup(owner, request_id, call_id)
        if hold['state'] in ('handed_out', 'released', 'compact'):
            return dict(hold, owner=owner)
        return hold

    def check(self, chat):
        return self.relay.check(self.offer.owner, chat, self.binding.enrollment, self.binding.grant,
                                self.binding.project)

    def enrollment(self, offset):
        return Enrollment('c:' + ident(100 + offset), ident(2000 + offset), ident(3), str(Path.cwd()),
                          ident(4), ident(5), self.now)

    def reserve(self, offset):
        binding = self.enrollment(offset)
        created_ms = int(self.now * 1000)
        offer = Offer(ident(6), ident(7), ident(1000 + offset), binding.chat,
                      binding.enrollment, binding.grant, binding.project, digest('fixture admission'),
                      digest(self.envelope), created_ms, created_ms + 900000)
        with self.db:
            self.db.execute('INSERT INTO foreign_ids VALUES (?, ?)', (offer.request_id, 'attachment'))
        return offer

    def authenticate(self, token):
        return self.binding if token == 'fixture token' else None

    def callback(self, offer, call, entry, cutoff, address):
        self.assertFalse(self.lock._is_owned())
        self.assertFalse(self.db.in_transaction)
        self.assertEqual(address, (9012, digest('fictional start')))
        self.calls.append((offer, call, cutoff))
        self.before_reply()
        attempt = ident(UUID(call).int ^ 1)
        return self.reply(dict(request_id=offer.request_id, attempt_id=attempt,
                               native_id=offer.chat[2:], generation=ident(4),
                               envelope=self.envelope, expires_at=offer.expires_ms / 1000,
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
        self.assertEqual(self.put(self.offer), {'state': 'accepted'})
        self.assertEqual(self.put(self.offer), {'state': 'replayed'})
        self.assertEqual(self.put(replace(self.offer, admission_digest=digest('other admission'))),
                         {'state': 'refused', 'reason': 'changed'})

        def try_second_poll():
            self.assertEqual(self.lookup(request), {'state': 'pending'})
            self.assertEqual(self.lookup(request, call_id=self.calls[0][1]), {'state': 'pending'})
            self.assertEqual(self.lookup(request, call_id=ident(29)), {'state': 'none'})
            self.assertEqual(self.charges('asks'), [(262144,)])
            self.before_reply = lambda: self.fail('The same request cannot run two callbacks.')
            self.assertIsNone(self.poll()['claim'])
            self.assertEqual(self.charges('asks'), [(262144,)])

        self.before_reply = try_second_poll
        result = self.poll()
        self.assertEqual(result['heartbeat'], 'kept')
        self.assertEqual(result['claim']['request_id'], request)
        self.assertNotIn('proof_expires_at', result['claim'])
        self.assertEqual(self.charges('asks'), [])
        self.assertEqual(self.charges('holds'), [(262144,)])
        self.assertEqual(self.put(self.offer), {
            'state': 'handed_out', 'hold': self.relay.lookup(self.offer.owner, request),
        })
        self.assertIsNone(self.poll()['claim'])
        self.assertEqual(len(self.calls), 1)
        facts = self.lookup(request)
        self.assertEqual(facts['state'], 'handed_out')
        self.assertEqual(facts['call_id'], self.calls[0][1])
        self.assertEqual(facts['attempt_id'], result['claim']['attempt_id'])
        self.assertEqual(facts['admission_digest'], self.offer.admission_digest)

    def test_ordinary_work_wins_before_and_after_file_check(self):
        self.put(self.offer)
        ordinary = {'claim': {'request_id': ident(9)}, 'heartbeat': 'kept'}
        self.assertEqual(self.poll(result=dict(ordinary)), ordinary)
        self.assertIsNone(self.poll(accept=False)['claim'])
        self.assertIsNone(self.poll(native_id=ident(9))['claim'])
        self.blocked.add(self.offer.chat)
        self.assertIsNone(self.poll()['claim'])
        self.assertEqual(self.calls, [])
        self.assertEqual(self.charges('asks'), [])
        self.blocked.clear()
        self.before_reply = lambda: self.blocked.add(self.offer.chat)
        self.assertIsNone(self.poll()['claim'])
        self.assertEqual(self.lookup(self.offer.request_id)['state'], 'none')
        self.assertEqual(self.charges('asks'), [])
        self.blocked.clear()
        self.before_reply = lambda: None
        self.assertIsNotNone(self.poll()['claim'])

    def test_final_authentication_rejects_changed_enrollment(self):
        self.put(self.offer)
        original = self.binding
        for change in ({'generation': ident(9)}, {'client': ident(9)}, {'receipt_only': True}):
            with self.subTest(change=change):
                self.binding = original
                self.before_reply = lambda: setattr(self, 'binding', replace(original, **change))
                self.assertIsNone(self.poll()['claim'])
                self.assertEqual(self.lookup(self.offer.request_id)['state'], 'none')
        self.assertEqual(len(self.calls), 3)

    def test_ready_check_runs_again_inside_put_after_copying(self):
        chat = self.offer.chat
        self.assertEqual(self.check(chat), {'state': 'ready', 'reason': None})
        self.blocked.add(chat)
        self.assertEqual(self.put(self.offer), {
            'state': 'refused', 'reason': 'not_ready', 'check': {'state': 'uncertain', 'reason': None},
        })
        self.blocked.clear()
        self.assertEqual(self.check(chat), {'state': 'ready', 'reason': None})

    def test_poll_refuses_before_ordinary_result_when_called_inside_a_writer(self):
        self.put(self.offer)
        ordinary = {'claim': {'request_id': ident(9)}}
        with self.lock, self.assertRaises(RelayUnavailable):
            self.poll(result=ordinary)
        self.db.execute('BEGIN')
        try:
            with self.assertRaises(RelayUnavailable):
                self.poll(accept=False)
            self.assertTrue(self.db.in_transaction)
        finally:
            self.db.rollback()
        self.assertEqual(self.calls, [])
        self.assertIsNotNone(self.poll()['claim'])

    def test_late_callback_cannot_hand_out_after_refusal_even_if_wall_clock_rewinds(self):
        with TemporaryDirectory() as root, closing(sqlite3.connect(Path(root) / 'relay.sqlite')) as db:
            self.db = db
            self.db.execute(FOREIGN_SQL)
            self.offer = self.reserve(0)
            self.relay = self.open_relay(db)
            self.put(self.offer)
            observed = []

            def after_cutoff():
                _, call, cutoff = self.calls[-1]
                self.now = cutoff + .001

                def refuse_in_other_writer():
                    try:
                        with closing(sqlite3.connect(Path(root) / 'relay.sqlite')) as other:
                            writer = self.make_relay(other)
                            observed.append(writer.lookup(self.offer.owner, self.offer.request_id, call))
                    except Exception as error:
                        observed.append(error)

                worker = Thread(target=refuse_in_other_writer, daemon=True)
                worker.start()
                worker.join(timeout=5)
                self.assertFalse(worker.is_alive())
                self.assertEqual(observed, [{'state': 'none'}])
                self.assertEqual(self.charges('asks'), [])
                # Wall time would now permit handout. The committed deletion must win.
                self.now = cutoff - 27

            self.before_reply = after_cutoff
            self.assertIsNone(self.poll()['claim'])
            self.assertEqual(self.charges('holds'), [])
            self.assertEqual(self.lookup(self.offer.request_id), {'state': 'none'})
            self.before_reply = lambda: None
            self.assertIsNotNone(self.poll()['claim'])

    def test_startup_reclaims_an_ask_only_after_the_cutoff_and_refunds_it(self):
        class Interrupted(BaseException):
            pass

        with TemporaryDirectory() as root:
            path = Path(root) / 'relay.sqlite'
            with closing(sqlite3.connect(path)) as db:
                self.db = db
                db.execute(FOREIGN_SQL)
                self.offer = self.reserve(0)
                self.relay = self.open_relay(db)
                self.put(self.offer)

                def interrupt():
                    raise Interrupted()

                self.before_reply = interrupt
                with self.assertRaises(Interrupted):
                    self.poll()
                offer, call, cutoff = self.calls[-1]
                self.assertEqual(self.charges('asks'), [(262144,)])
            for now, expected in ((cutoff - .001, [(262144,)]), (cutoff + .001, [])):
                with self.subTest(now=now), closing(sqlite3.connect(path)) as db:
                    self.now = now
                    self.db = db
                    self.relay = self.open_relay(db)
                    self.assertEqual(self.charges('asks'), expected)
                    self.assertEqual(self.relay.records.budgets(offer.chat),
                                     (1, 262144, 262144) if expected else (0, 0, 0))
                    self.assertEqual(self.lookup(offer.request_id, call_id=call),
                                     {'state': 'pending' if expected else 'none'})
                    self.assertEqual(self.charges('holds'), [])

    def test_proof_and_offer_expiry_boundaries(self):
        for offset, drift in enumerate((.001, -.001)):
            with self.subTest(drift=drift):
                self.now = 1200 + 20 * offset
                self.binding = self.enrollment(offset)
                offer = self.offer if offset == 0 else self.reserve(offset)
                self.assertEqual(self.put(offer), {'state': 'accepted'})
                expiry = self.now + 2
                self.reply = lambda claim: json.dumps(dict(claim, proof_expires_at=expiry)).encode()
                self.before_reply = lambda: setattr(self, 'now', expiry + drift)
                self.assertEqual(self.poll()['claim'] is not None, drift < 0)

        self.before_reply = lambda: None
        self.reply = lambda claim: json.dumps(claim).encode()
        for offset, drift in enumerate((1, 0, -1), start=2):
            with self.subTest(offer_expiry=drift):
                self.now = 3000 + 1000 * offset
                self.binding = self.enrollment(offset)
                offer = self.reserve(offset)
                self.assertEqual(offer.expires_ms, offer.created_ms + 900000)
                self.now = (offer.expires_ms + drift) / 1000
                self.binding = replace(self.binding, last_seen=self.now)
                answer = self.put(offer)
                self.assertEqual(answer, {'state': 'accepted'} if drift < 0 else
                                 {'state': 'refused', 'reason': 'expired'})
                self.assertEqual(self.poll()['claim'] is not None, drift < 0)

    def test_offer_requires_integer_milliseconds_and_exact_lifetime(self):
        for created, expires in ((False, 900000), (1200000.0, 2100000), (1200000, 2100000.0),
                                 (1200000, True), (1200000, 2099999), (1200000, 2100001)):
            with self.subTest(created=created, expires=expires), self.assertRaises(RelayConflict):
                self.put(replace(self.offer, created_ms=created, expires_ms=expires))
        self.assertEqual(self.lookup(self.offer.request_id), {'state': 'none'})
        self.assertEqual(self.check(self.offer.chat), {'state': 'ready', 'reason': None})

    def test_claim_expiry_matches_integer_offer_without_float_addition(self):
        self.now = 1200.003
        self.binding = self.enrollment(1)
        offer = self.reserve(1)
        self.assertEqual((offer.created_ms, offer.expires_ms), (1200003, 2100003))
        self.assertEqual(self.put(offer), {'state': 'accepted'})
        for delta in (-1, 1):
            with self.subTest(delta=delta):
                self.reply = lambda claim: encode(dict(claim, expires_at=(offer.expires_ms + delta) / 1000)).encode()
                self.assertIsNone(self.poll()['claim'])
        self.reply = lambda claim: encode(dict(claim, proof_expires_at=self.now + 2.0004)).encode()
        claim = self.poll()['claim']
        self.assertEqual(claim['expires_at'], 2100.003)
        held = self.lookup(offer.request_id)
        self.assertEqual(held['request_id'], offer.request_id)
        self.assertEqual((held['offer']['created_ms'], held['offer']['expires_ms']), (1200003, 2100003))
        self.assertNotIn('expires_at', held['offer'])
        self.assertNotIn('created_at', held['offer'])

    def test_callback_byte_limit_accepts_valid_json_only_inside_the_cap(self):
        self.assertEqual(self.put(self.offer), {'state': 'accepted'})
        for length in (32769, 32767):
            with self.subTest(length=length):
                self.reply = lambda claim: json.dumps(claim).encode().ljust(length)
                self.assertEqual(self.poll()['claim'] is not None, length < 32768)

    def test_a_retired_start_remains_fenced_for_900_seconds(self):
        start, owner = self.offer.start, self.offer.owner
        self.put(self.offer)
        retired_at = self.now
        self.assertEqual(self.relay.clear(owner, [start]),
                         {'state': 'cleared', 'offers': 1, 'asks': 0, 'retired': 1})
        self.now = retired_at + 899.999
        self.assertEqual(self.relay.register_start(owner, start, 9012, digest('fictional start')),
                         {'state': 'refused', 'reason': 'retired_start'})
        self.assertEqual(self.put(self.offer, register=False),
                         {'state': 'refused', 'reason': 'retired_start'})
        self.now = retired_at + 900.001
        self.assertEqual(self.relay.register_start(owner, start, 9012, digest('fictional start')),
                         {'state': 'registered'})
        # Expiring the retirement row never revives an offer from that start.
        self.assertEqual(self.put(self.offer, register=False), {'state': 'refused', 'reason': 'expired'})

    def test_first_reservation_at_both_byte_budget_boundaries(self):
        for offset, (budget, drift) in enumerate((('chat', 1), ('chat', -1), ('total', 1), ('total', -1))):
            with self.subTest(budget=budget, drift=drift):
                self.binding = self.enrollment(offset)
                offer = self.offer if offset == 0 else self.reserve(offset)
                self.assertEqual(self.put(offer), {'state': 'accepted'})
                if budget == 'chat':
                    local = total = 524288 - 262144 + drift
                else:
                    local, total = 0, 33554432 - 262144 + drift
                with patch.object(self.relay.records, 'budgets', return_value=(0, local, total)):
                    self.assertEqual(self.poll()['claim'] is not None, drift < 0)

    def test_dormant_store_enforces_only_one_busy_hold_per_chat(self):
        self.put(self.offer)
        self.assertIsNotNone(self.poll()['claim'])
        another = replace(self.offer, request_id=ident(27))
        with self.assertRaises(sqlite3.IntegrityError), self.db:
            self.relay.records.handout(another, ident(28), ident(29), {}, self.now)
        self.assertEqual(self.charges('holds'), [(262144,)])

    def test_fetch_lease_proof_and_answer_shape_are_final_checks(self):
        self.put(self.offer)
        for field, bad in (('proof_expires_at', self.now - 1), ('expires_at', self.offer.expires_ms / 1000 + 1),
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
        self.assertEqual(self.lookup(self.offer.request_id)['state'], 'none')

    def test_expiry_and_clear_fence_late_callbacks_and_replayed_puts(self):
        for clear in (False, True):
            with self.subTest(clear=clear):
                offer = self.offer if not clear else self.reserve(1)
                self.binding = self.enrollment(int(clear))
                self.put(offer)

                def remove_during_callback():
                    if clear:
                        self.relay.clear(offer.owner, [offer.start])
                    else:
                        self.now = offer.expires_ms / 1000
                        self.relay.upkeep()
                    self.assertEqual(self.lookup(offer.request_id)['state'], 'none')

                self.before_reply = remove_during_callback
                self.assertIsNone(self.poll()['claim'])
                self.assertEqual(self.charges('asks'), [])
                self.assertEqual(self.put(offer), {
                    'state': 'refused', 'reason': 'retired_start' if clear else 'expired',
                })
        self.assertEqual(len(self.calls), 2)

    def test_unavailable_host_refunds_ask_and_backs_off_only_ten_seconds(self):
        def unavailable():
            raise CallbackUnavailable()

        self.put(self.offer)
        self.before_reply = unavailable
        self.assertIsNone(self.poll()['claim'])
        self.assertEqual(self.lookup(self.offer.request_id)['state'], 'none')
        self.assertEqual(self.charges('asks'), [])
        self.before_reply = lambda: None
        self.now += 9
        self.assertIsNone(self.poll()['claim'])
        self.assertEqual(len(self.calls), 1)
        self.now += 1
        self.assertIsNotNone(self.poll()['claim'])

    def test_lookup_remains_pending_during_late_uncommitted_handout(self):
        self.put(self.offer)
        request = self.offer.request_id
        handout = self.relay.records.handout
        observed = []

        def lookup():
            try:
                observed.append(self.lookup(request)['state'])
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
        self.assertEqual(self.lookup(request)['state'], 'handed_out')

    def test_recorded_binds_exact_handout_and_remains_recoverable_after_release(self):
        self.put(self.offer)
        claim = self.poll()['claim']
        request = self.offer.request_id
        args = (self.offer.owner, request, self.calls[0][1], claim['attempt_id'], self.offer.admission_digest)
        with self.assertRaises(RelayConflict):
            self.relay.recorded(*args[:3], ident(9), args[4])
        with self.assertRaises(RelayConflict):
            self.relay.recorded(*args, outcome='refused', code='invalid_request')
        self.assertEqual(self.lookup(request)['host_recording'], 'awaiting')
        refusal = self.relay.recorded(*args, outcome='refused', code='protected_claude_conflict')
        self.assertEqual(refusal, {'state': 'refused', 'code': 'protected_claude_conflict'})
        self.assertEqual(self.check(self.offer.chat)['state'], 'blocked')
        for _ in range(2):
            self.assertEqual(self.relay.recorded(*args), {'state': 'recorded'})
        with self.assertRaises(RelayConflict):
            self.relay.recorded(*args, outcome='refused', code='protected_claude_conflict')
        self.assertEqual(self.check(self.offer.chat)['state'], 'busy')
        with self.db:
            self.db.execute("UPDATE claude_attachment_holds SET state='released(ended)', released_at=?, "
                            'reserved_bytes=0 WHERE request_id=?', (self.now, request))
        facts = self.lookup(request)
        self.assertEqual(facts['state'], 'released')
        self.assertEqual(facts['request_id'], request)
        self.assertEqual((facts['call_id'], facts['attempt_id']), args[2:4])
        self.assertEqual(facts['host_recording'], 'recorded')

    def test_global_first_place_budget_and_owner_scoped_recovery_pages(self):
        for index in range(128):
            self.binding = self.enrollment(index)
            offer = self.offer if index == 0 else self.reserve(index)
            self.put(replace(offer, owner=ident(9)) if index == 1 else offer)
            self.assertIsNotNone(self.poll()['claim'])
        first = self.lookup(self.offer.request_id)
        self.relay.recorded(first['owner'], first['request_id'], first['call_id'],
                            first['attempt_id'], first['admission_digest'])
        cursor, seen = 0, []
        while cursor is not None:
            page = self.relay.unrecorded(self.offer.owner, after=cursor)
            self.assertLessEqual(len(page['holds']), 50)
            self.assertNotIn(self.envelope, json.dumps(page))
            seen.extend(hold['request_id'] for hold in page['holds'])
            cursor = page['next']
        self.assertEqual(seen, [ident(n) for n in range(1002, 1128)])
        self.binding = self.enrollment(128)
        extra = self.reserve(128)
        self.put(extra)
        self.assertIsNone(self.poll()['claim'])
        self.assertEqual(len(self.calls), 128)
        self.assertEqual(self.lookup(extra.request_id)['state'], 'none')

    def test_envelope_limit_counts_unicode_characters_and_offer_survives_to_minute_14(self):
        self.reply = lambda claim: json.dumps(claim, ensure_ascii=False).encode()
        for index, length in enumerate((4000, 4001), start=1):
            with self.subTest(length=length):
                self.envelope = '🌱' * length
                self.binding = self.enrollment(index)
                offer = self.reserve(index)
                self.put(offer)
                self.now += 840
                self.binding = replace(self.binding, last_seen=self.now)
                self.assertEqual(self.poll()['claim'] is not None, length == 4000)


TOKEN = 'fixture token'
REFUSAL = 'protected_claude_conflict'
FINISHED = 'Finished. Motet has not read the reply yet.'


class AttachmentReceiptTests(RelayFixture, unittest.TestCase):
    def handout(self, offer=None):
        offer = offer or self.offer
        self.assertEqual(self.put(offer), {'state': 'accepted'})
        claim = self.poll()['claim']
        self.assertEqual(claim['request_id'], offer.request_id)
        return self.lookup(offer.request_id)

    def another_handout(self, number):
        request = ident(5000 + number)
        with self.db:
            self.db.execute('INSERT INTO foreign_ids VALUES (?,?)', (request, 'attachment'))
        created_ms = int(self.now * 1000)
        return self.handout(replace(self.offer, request_id=request, created_ms=created_ms,
                                    expires_ms=created_ms + 900000))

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

    def rejected(self, data, token=TOKEN, status=409, code='receipt_rejected'):
        with self.assertRaises(ReceiptRejected) as error:
            self.relay.event(token, data)
        self.assertEqual(error.exception.status, status)
        if status == 409:
            self.assertEqual(error.exception.code, code)

    def deferred(self, data):
        with self.assertRaises(ReceiptDeferred) as error:
            self.relay.event(TOKEN, data)
        self.assertEqual(error.exception.status, 503)

    def pages(self, *, refused=False, owner=None, enrollment=None):
        cursor = 0
        owner = owner or self.offer.owner
        while cursor is not None:
            page = (self.relay.refused_receipts(owner, cursor, enrollment) if refused else
                    self.relay.pending_receipts(owner, cursor))
            self.assertLessEqual(len(encode(page).encode('utf-8')), 278528)
            self.assertEqual(set(page), {'receipt', 'next'})
            if page['receipt'] is None:
                self.assertIsNone(page['next'])
                return
            self.assertEqual(page['next'], page['receipt']['ordinal'])
            self.assertGreater(page['next'], cursor)
            yield page['receipt']
            cursor = page['next']

    def keys(self, request_id):
        return [
            row[0] for row in self.db.execute(
                f'SELECT receipt_key FROM {RECEIPTS} WHERE request_id=? ORDER BY ordinal', (request_id,))
        ]

    def post(self, hold, key, outcome, witness=None, *, owner=None):
        stored = self.relay.records.replay(hold['request_id'], key)
        repairs = None
        if stored and stored['refusal'] is not None and outcome in ('first', 'collision'):
            repairs = {'refusal': stored['refusal'], 'refused_at': stored['refused_at']}
        return self.relay.verdict(owner or hold['owner'], hold['request_id'], hold['attempt_id'], key, outcome,
                                  witness or (REFUSAL if outcome == 'refused' else digest(key)), repairs=repairs)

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
        self.assertEqual(original_page[0]['body'], data)
        self.assertEqual(original_page[0]['entry'], {
            'id': self.binding.enrollment, 'agent': self.binding.chat, 'project': self.binding.project,
            'grant_id': self.binding.grant, 'generation': self.binding.generation, 'client_id': self.binding.client,
            'last_seen': self.binding.last_seen, 'active': 1, 'lifecycle_protocol': 2, 'receipt_only': False,
        })
        self.assertEqual(original_page[0]['committed_at'], self.now)
        self.binding = replace(self.binding, generation=ident(902), client=ident(903), receipt_only=True)
        self.now += 13
        replay = dict(data, generation=ident(902), client_id=ident(903))
        self.rejected(replay, token='wrong token', status=403)
        self.submit(replay)
        self.submit(data)
        self.rejected(dict(replay, answer='Changed answer.'), code='invalid_request')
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
        for change, code in (({'generation': ident(993)}, 'stale_connection'),
                             ({'client': ident(994)}, 'host_conflict'),
                             ({'last_seen': self.now - 12}, 'invalid_request'),
                             ({'lifecycle': 1}, 'invalid_request')):
            with self.subTest(change=change):
                self.binding = replace(original, **change)
                self.rejected(data, code=code)
                self.assertTrue(self.relay.ordinary_blocked_by_attachment(hold['chat']))
        for binding_change, body_change in (
            ({'grant': ident(992)}, {}),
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
                               last_seen=hold['offer']['created_ms'] / 1000 + 903, receipt_only=True)
        self.now = self.binding.last_seen
        valid = self.completion(hold, 2, answer='Structurally valid without a reply marker.', occurred_at=2**53 - 1)
        self.submit(valid)
        self.assertEqual(len(self.keys(hold['request_id'])), 1)
        self.assertFalse(self.relay.ordinary_blocked_by_attachment(hold['chat']))

    def test_stored_body_byte_limit_is_checked_before_release(self):
        hold = self.handout()
        completion = self.completion(hold, 1)
        for target in (262145, 262143):
            with self.subTest(target=target):
                def padded_encoding(fields):
                    raw = encode(fields)
                    if isinstance(fields, dict) and fields.get('event') == completion:
                        return raw.ljust(target)
                    return raw

                with patch.object(relay_module, 'encode', side_effect=padded_encoding):
                    if target > 262144:
                        self.rejected(completion)
                        self.assertEqual(self.charges('holds'), [(262144,)])
                        self.assertEqual(self.keys(hold['request_id']), [])
                    else:
                        self.submit(completion)
                        self.assertEqual(self.charges('holds'), [(0,)])
                        self.assertEqual(self.db.execute('SELECT body_bytes FROM ' + RECEIPTS).fetchone(),
                                         (target,))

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
        self.assertEqual(self.lookup(hold['request_id'])['state'], 'handed_out')
        self.assertTrue(self.relay.ordinary_blocked_by_attachment(hold['chat']))

        self.now += 1
        self.submit(data)
        self.assertEqual(self.lookup(hold['request_id'])['released_at'], self.now)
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
        with self.assertRaises(RelayConflict):
            self.post(hold, second, 'first')
        self.assertEqual(self.relay.records.replay(request, first)['verdict'], None)
        self.assertEqual(self.relay.records.replay(request, second)['verdict'], None)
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
        self.now += 86400
        self.relay.upkeep()
        self.assertEqual(self.lookup(hold['request_id'])['state'], 'compact')
        self.binding = replace(self.binding, last_seen=self.now)
        second_hold = self.another_handout(1)
        late = self.completion(hold, 2)
        self.submit(late)
        self.submit(late)
        compact = self.lookup(hold['request_id'])
        self.assertEqual(compact['state'], 'compact')
        self.assertNotIn('offer', compact)
        self.assertNotIn('entry', compact)
        self.assertEqual(self.lookup(second_hold['request_id'])['state'], 'handed_out')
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
        self.assertEqual(self.check(hold['chat'])['state'], 'ready')
        self.assertEqual(self.relay.records.replay(request, key)['refused_at'], refused_at)
        self.assertEqual(self.relay.records.replay(request, key)['refusal'], REFUSAL)
        self.assertEqual(self.relay.records.replay(request, key)['verdict_at'], self.now)
        self.assertEqual(self.relay.records.replay(request, key)['verdict'], 'first')
        self.assertFalse(self.relay.records.replay(request, key)['body_kept'])
        self.post(hold, key, 'first')
        self.assertEqual(len(self.keys(request)), 8)

    def test_repair_requires_the_exact_fractional_refusal_timestamp(self):
        hold = self.handout()
        self.recorded(hold)
        self.submit(self.completion(hold, 1))
        request = hold['request_id']
        key, = self.keys(request)
        refused_at = self.now + .0004
        with self.db:
            self.relay.records.decide_receipt(request, key, 'refused', REFUSAL, refused_at)
        self.now += 1
        with self.assertRaises(RelayConflict):
            self.relay.verdict(hold['owner'], request, hold['attempt_id'], key, 'first', digest(key),
                               repairs={'refusal': REFUSAL, 'refused_at': round(refused_at, 3)})
        self.assertEqual(self.post(hold, key, 'first'), {'state': 'first'})
        self.assertEqual(self.relay.records.replay(request, key)['refused_at'], refused_at)

    def test_refused_page_provides_exact_repair_in_wire_seconds(self):
        self.now = 1200.125
        hold = self.handout()
        self.recorded(hold)
        self.submit(self.completion(hold, 1))
        pending, = self.pages()
        self.assertFalse({'refusal', 'refused_at'} & pending.keys())
        self.assertEqual(pending['committed_at'], 1200.125)
        self.now = 1200.375
        self.post(hold, pending['key'], 'refused')
        refused, = self.pages(refused=True)
        repair = {'refusal': refused['refusal'], 'refused_at': refused['refused_at']}
        self.assertEqual(repair, {'refusal': REFUSAL, 'refused_at': 1200.375})
        self.assertEqual(refused['committed_at'], pending['committed_at'])
        expect = (hold['owner'], hold['request_id'], hold['attempt_id'], refused['key'], 'first', digest(refused['key']))
        for stale in (pending['committed_at'], 1200375):
            with self.subTest(stale=stale), self.assertRaises(RelayConflict):
                self.relay.verdict(*expect, repairs=dict(repair, refused_at=stale))
        self.assertEqual(self.relay.verdict(*expect, repairs=repair), {'state': 'first'})
        self.assertEqual(list(self.pages(refused=True)), [])
        saved = self.relay.records.replay(hold['request_id'], refused['key'])
        self.assertEqual(saved['refused_at'], 1200.375)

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
            self.assertEqual(self.check(hold['chat'])['state'], 'busy')
            self.assertEqual(self.relay.status(hold['chat'])['message'], FINISHED)
            self.assertEqual(self.lookup(request)['state'], 'released')
            self.assertEqual(self.relay.unrecorded(self.offer.owner), {'holds': [], 'next': None})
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
        self.assertEqual(self.check(hold['chat'])['state'], 'blocked')

    def test_owner_page_has_a_wire_size_guard_even_when_a_row_grows(self):
        hold = self.handout()
        self.recorded(hold)
        self.submit(self.completion(hold, 1))
        row, cursor = self.relay.records.receipt_page(hold['owner'], 0, False)
        page = self.relay.pending_receipts(hold['owner'])
        room = 278528 - len(encode(page).encode('ascii')) + len(page['receipt']['body']['answer'])
        for target in (278528, 278529):
            with self.subTest(target=target):
                stored = json.loads(row['body'])
                stored['event']['answer'] = 'x' * (room + target - 278528)
                with patch.object(self.relay.records, 'receipt_page',
                                  return_value=(dict(row, body=encode(stored).encode('ascii')), cursor)):
                    if target > 278528:
                        with self.assertRaises(RelayUnavailable):
                            self.relay.pending_receipts(hold['owner'])
                    else:
                        page = self.relay.pending_receipts(hold['owner'])
                        self.assertEqual(len(encode(page).encode('ascii')), target)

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
        self.assertEqual(self.check(chat)['state'], 'blocked')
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
        self.assertIsNone(self.relay.records.hold(request)['compact_at'])
        self.now += 1
        self.relay.upkeep()
        compact = self.lookup(request)
        self.assertEqual(compact['state'], 'compact')
        self.assertEqual(compact['request_id'], request)
        self.assertEqual(self.relay.records.hold(request)['compact_at'], self.now)
        self.assertNotIn('offer', compact)
        self.assertNotIn('entry', compact)
        self.assertEqual(self.relay.unrecorded(self.offer.owner), {'holds': [], 'next': None})
        self.assertEqual(self.keys(request), [key])
        self.assertEqual(self.put(self.offer), {
            'state': 'handed_out', 'hold': self.relay.lookup(self.offer.owner, request),
        })
        self.submit(data)
        with self.assertRaises(RelayConflict):
            self.relay.prune(self.offer.owner, request, retention_confirmed=False)
        self.relay.prune(ident(998), request, retention_confirmed=True)
        self.assertEqual(self.keys(request), [key])
        self.relay.prune(self.offer.owner, request, retention_confirmed=True)
        self.assertEqual(self.keys(request), [])
        self.assertEqual(self.lookup(request)['state'], 'none')
        self.rejected(data)
        self.assertEqual(self.put(self.offer), {'state': 'refused', 'reason': 'expired'})

    def test_pending_collision_fences_compaction_pruning_and_disk_copy(self):
        hold = self.completed_handout(self.handout())
        request = hold['request_id']
        self.submit(self.completion(hold, 2))
        first, collision = self.keys(request)
        self.now += 7 * 86400
        self.relay.upkeep()
        self.assertIsNone(self.relay.records.hold(request)['compact_at'])
        self.relay.prune(self.offer.owner, request, retention_confirmed=True)
        self.assertEqual(self.keys(request), [first, collision])
        self.assertFalse(self.relay.disk_copy_check())
        self.assertEqual(list(self.pages())[0]['committed_at'], self.now - 7 * 86400)
        self.post(hold, collision, 'collision')
        self.assertTrue(self.relay.disk_copy_check())
        self.relay.upkeep()
        self.assertIsNone(self.relay.records.hold(request)['compact_at'])
