"""The dormant Claude file relay with a fixture plugin, host and clock."""
from dataclasses import replace
import hashlib
import json
from pathlib import Path
import sqlite3
from threading import RLock, Thread
import unittest
from unittest.mock import patch
from uuid import UUID

from duplum.claude_attachment_relay import (
    CallbackUnavailable, Enrollment, Offer, Poll, Relay, RelayConflict,
)
from duplum.namespace import FOREIGN_SQL


def ident(n):
    return str(UUID(int=n, version=4))


def digest(value):
    return hashlib.sha256(value.encode('utf-8')).hexdigest()


class RelayTests(unittest.TestCase):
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
