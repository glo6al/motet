"""Dormant owner admission uses explicit bridge-only transactions."""
import json
import sqlite3
from pathlib import Path
import tempfile
import threading
import unittest
import uuid

from duplum import owner_protocol as protocol
from duplum import owner_admission as existing_policy


def prepared(number=1, **changes):
    ident = str(uuid.UUID(int=number))
    row = dict(request_id=ident, agent='x:' + str(uuid.UUID(int=999)), name='Fictional chat',
               question='Fictional question ' + str(number), author='owner', envelope='Fictional envelope ' + str(number),
               created=1000.0, state='sending', launched=False, reply='', error='', runtime='codex',
               path='/fictional/native.jsonl', device=1, inode=2, cursor=0)
    row.update(changes)
    return row


class FaultConnection(sqlite3.Connection):
    stop_at = None
    commit_fault = None
    observe_sql = None

    def execute(self, sql, parameters=()):
        if self.observe_sql:
            self.observe_sql(sql, parameters)
        if self.stop_at and sql.startswith(self.stop_at):
            raise sqlite3.OperationalError('fictional write interrupted')
        return super().execute(sql, parameters)

    def commit(self):
        fault, self.commit_fault = self.commit_fault, None
        if fault == 'before':
            raise sqlite3.OperationalError('fictional commit refused')
        result = super().commit()
        if fault == 'after':
            raise sqlite3.OperationalError('fictional acknowledgement lost')
        return result


class OwnerProtocolTests(unittest.TestCase):
    def setUp(self):
        self.conn = sqlite3.connect(':memory:', factory=FaultConnection)
        self.addCleanup(self.conn.close)
        protocol.initialize(self.conn)
        self.bridge = protocol.BridgeAdmissions(self.conn, threading.RLock())

    def identity(self, number=1, **changes):
        return protocol.Identity(prepared(number, **changes))

    def seed(self, row):
        self.conn.execute('INSERT INTO requests VALUES (?,?)', (row['request_id'], json.dumps(row)))
        self.conn.commit()

    def test_constructor_is_dormant_and_initialization_is_explicit(self):
        self.assertEqual(self.bridge.limits, dict(max_pending=8, max_records=256))
        conn = sqlite3.connect(':memory:')
        self.addCleanup(conn.close)
        protocol.BridgeAdmissions(conn, threading.RLock())
        self.assertEqual(conn.execute('SELECT name FROM sqlite_master').fetchall(), [])
        protocol.initialize(conn)
        before = conn.execute('SELECT name,sql FROM sqlite_master ORDER BY name').fetchall()
        protocol.initialize(conn)
        self.assertEqual(conn.execute('SELECT name,sql FROM sqlite_master ORDER BY name').fetchall(), before)
        for limits in ({}, dict(max_pending=8, max_records=256, extra=1),
                       dict(max_pending=8.0, max_records=256), dict(max_pending=True, max_records=256),
                       dict(max_pending=0, max_records=256)):
            with self.subTest(limits=limits), self.assertRaises(protocol.ProtocolError):
                protocol.BridgeAdmissions(conn, threading.RLock(), limits=limits)
        interrupted = sqlite3.connect(':memory:', factory=FaultConnection)
        self.addCleanup(interrupted.close)
        interrupted.stop_at = 'CREATE TABLE IF NOT EXISTS owner_admissions'
        with self.assertRaises(sqlite3.OperationalError):
            protocol.initialize(interrupted)
        self.assertFalse(interrupted.in_transaction)
        self.assertEqual(interrupted.execute('SELECT name FROM sqlite_master').fetchall(), [])

    def test_identity_is_immutable_and_ignores_cosmetic_delivery_fields(self):
        row = prepared()
        identity = protocol.Identity(row)
        original = identity.dump()
        row['question'] = 'changed after preparation'
        identity.row['question'] = 'changed defensive copy'
        with self.assertRaises(AttributeError):
            identity._digest = '0' * 64
        self.assertEqual(identity.dump(), original)
        same = protocol.Identity(prepared(name='Renamed chat', state='answered', reply='Fictional answer'))
        self.assertEqual(same.digest, identity.digest)
        self.assertEqual(protocol.Identity.load(identity.dump()).dump(), identity.dump())

    def test_immutable_fields_change_hash_and_saved_identity_tampering_refuses(self):
        identity = self.identity()
        alternatives = [dict(request_id=str(uuid.UUID(int=88))), dict(agent='x:' + str(uuid.UUID(int=998))),
                        dict(question='Different words'), dict(author='motet'), dict(envelope='Different envelope'),
                        dict(created=1001.0), dict(directory_revision='different'), dict(cursor=4)]
        for changes in alternatives:
            with self.subTest(changes=changes):
                self.assertNotEqual(protocol.Identity(prepared(**changes)).digest, identity.digest)
        for field in ('body', 'hash', 'row'):
            changed = identity.dump()
            if field == 'body':
                changed['body']['question'] = 'changed only in saved identity'
            elif field == 'hash':
                changed['hash'] = '0' * 64
            else:
                changed['row']['path'] = '/fictional/different-native.jsonl'
            with self.subTest(field=field), self.assertRaises(protocol.ProtocolError):
                protocol.Identity.load(changed)
        for changes in (dict(path='/fictional/different-native.jsonl'), dict(runtime='claude')):
            pin = dict(identity.dump()['body']['transport_pin'], **changes)
            with self.subTest(pin=pin), self.assertRaises(protocol.ProtocolError):
                protocol.Identity(prepared(), transport_pin=pin)
        claude = prepared(agent='c:' + str(uuid.UUID(int=999)), runtime='claude', transport='claude_mod',
                          mod_enrollment=str(uuid.UUID(int=10)), mod_project='/fictional')
        claude_identity = protocol.Identity(claude)
        pin = dict(claude_identity.dump()['body']['transport_pin'], mod_enrollment=str(uuid.UUID(int=11)))
        with self.assertRaises(protocol.ProtocolError):
            protocol.Identity(claude, transport_pin=pin)
        for invalid in (None, [], {}, dict(identity.dump(), extra=True),
                        dict(identity.dump(), body=[])):
            with self.subTest(saved=invalid), self.assertRaises(protocol.ProtocolError):
                protocol.Identity.load(invalid)
        missing = identity.dump()
        del missing['body']['deadline']
        with self.assertRaises(protocol.ProtocolError):
            protocol.Identity.load(missing)

    def test_identity_deadline_and_invalid_facts_are_refused(self):
        self.assertEqual(self.identity().deadline, 1060.0)
        for value in (None, [], 'not a prepared row'):
            with self.subTest(prepared=value), self.assertRaises(protocol.ProtocolError):
                protocol.Identity(value)
        for changes in (dict(request_id='wrong'), dict(agent='x:wrong'), dict(question=''), dict(author='peer'),
                        dict(envelope=''), dict(created=True), dict(created=10**400), dict(origin='peer'),
                        dict(question='invalid\0words'), dict(question='\ud800'), dict(question=42),
                        dict(device=float('nan')), dict(extra=object()), dict(directory_revision=''), dict(runtime='unknown'),
                        dict(agent='c:' + str(uuid.UUID(int=999)))):
            with self.subTest(changes=changes), self.assertRaises(protocol.ProtocolError):
                protocol.Identity(prepared(**changes))
        for deadline in (False, 1059.0, 1061.0):
            with self.subTest(deadline=deadline), self.assertRaises(protocol.ProtocolError):
                protocol.Identity(prepared(), deadline=deadline)
        with self.assertRaises(protocol.ProtocolError):
            protocol.Identity(prepared(created=-60), deadline=False)
        with self.assertRaises(protocol.ProtocolError):
            protocol.Identity(prepared(), transport_pin=[1])
        for now in (True, float('inf'), float('-inf'), float('nan'), 10**400):
            with self.subTest(now=now), self.assertRaises(protocol.ProtocolError):
                self.bridge.admit(self.identity(), now=now)
            with self.subTest(refusal_time=now), self.assertRaises(protocol.ProtocolError):
                self.bridge.refuse_missing((self.identity().id, self.identity().digest),
                    protocol.Refusal('generic', 409, 'Fictional refusal.'), now=now)
        for changes in (dict(state='queued'), dict(launched=True)):
            with self.subTest(preparation=changes), self.assertRaises(protocol.ProtocolError):
                self.bridge.admit(self.identity(**changes), now=1001)
        self.assertEqual(self.conn.execute('SELECT COUNT(*) FROM owner_admissions').fetchone()[0], 0)

    def test_only_typed_refusals_become_durable_and_preserve_the_profile(self):
        for kind in ('generic', 'not_submitted'):
            identity = self.identity(10 if kind == 'generic' else 11)
            refusal = protocol.Refusal(kind, 409, 'Fictional business refusal.')
            receipt = self.bridge.admit(identity, now=1001, refusal=refusal)
            self.assertEqual(receipt['outcome'], 'refused')
            self.assertEqual(receipt['refusal'], refusal.dump())
            self.assertEqual(self.bridge.lookup(identity.id, identity.digest), receipt)
            with self.assertRaises(AttributeError):
                refusal._content = '{}'
            refusal.dump()['message'] = 'not the retained profile'
            self.assertEqual(refusal.dump()['message'], 'Fictional business refusal.')
        for refused in (ValueError('unexpected'), OSError('uncertain transport'), lambda: None):
            with self.subTest(refused=type(refused).__name__), self.assertRaises(protocol.ProtocolError):
                self.bridge.admit(self.identity(12), now=1001, refusal=refused)
        self.assertIsNone(self.bridge.lookup(self.identity(12).id, self.identity(12).digest))
        for args in (('unknown', 409, 'no'), ('generic', True, 'no'), ('generic', 409.0, 'no'),
                     ('generic', 399, 'no'), ('generic', 600, 'no'), ('generic', 409, ''),
                     ('generic', 409, 'invalid\0message'), ('generic', 409, '\ud800')):
            with self.subTest(args=args), self.assertRaises(protocol.ProtocolError):
                protocol.Refusal(*args)
        damaged = self.identity(99)
        self.bridge.admit(damaged, now=1001, refusal=protocol.Refusal('generic', 409, 'Fictional refusal.'))
        self.conn.execute('DELETE FROM owner_refusals WHERE id=?', (damaged.id,))
        self.conn.commit()
        with self.assertRaises(protocol.AdmissionUnavailable):
            self.bridge.lookup(damaged.id, damaged.digest)

    def test_accepted_replay_precedes_deadline_and_never_submits_again(self):
        identity = self.identity()
        first = self.bridge.admit(identity, now=1001)
        self.assertEqual(first['outcome'], 'accepted')
        self.assertEqual((first['request_id'], first['hash'], first['rev']), (identity.id, identity.digest, 1))
        self.assertEqual(self.bridge.admit(identity, now=2000), first)
        self.assertEqual(self.bridge.admit(identity, now=2001), first)
        self.assertEqual(self.conn.execute('SELECT COUNT(*) FROM requests').fetchone()[0], 1)
        self.assertEqual(self.conn.execute('SELECT COUNT(*) FROM owner_changes').fetchone()[0], 1)
        self.assertEqual(self.conn.execute('SELECT COUNT(*) FROM owner_refusals').fetchone()[0], 0)

    def test_deadline_refusal_is_permanent_and_does_not_create_delivery(self):
        identity = self.identity()
        refused = self.bridge.admit(identity, now=identity.deadline)
        self.assertEqual(refused['outcome'], 'refused')
        self.assertEqual(refused['refusal']['kind'], 'not_submitted')
        self.assertEqual(self.bridge.admit(identity, now=1001), refused)
        self.assertEqual(self.conn.execute('SELECT COUNT(*) FROM requests').fetchone()[0], 0)
        self.assertEqual(self.bridge.dispatchable(), [])

    def test_conflicting_hash_refusal_never_overwrites_the_accepted_binding(self):
        identity = self.identity()
        accepted = self.bridge.admit(identity, now=1001)
        changed = self.identity(question='A different question')
        refused = self.bridge.admit(changed, now=1001)
        self.assertEqual(refused['outcome'], 'refused')
        self.assertEqual(self.bridge.lookup(identity.id, identity.digest), accepted)
        self.assertEqual(self.bridge.lookup(changed.id, changed.digest), refused)
        self.assertEqual(self.conn.execute('SELECT hash,outcome FROM owner_admissions').fetchone(), (identity.digest, 'accepted'))

    def test_every_fixed_namespace_column_and_foreign_class_blocks_admission(self):
        columns = [('peer_requests', 'transport_id'), ('shared_bridge_requests', 'transport_id'),
                   ('peer_execution', 'request_id'), ('peer_execution_events', 'request_id'),
                   ('peer_reply_admissions', 'request_id'), ('foreign_ids', 'id')]
        for number, (table, column) in enumerate(columns, 20):
            with self.subTest(table=table):
                identity = self.identity(number)
                extra = ',execution TEXT' if table == 'peer_execution' else ',class TEXT' if table == 'foreign_ids' else ''
                self.conn.execute(f'CREATE TABLE {table} ({column} TEXT{extra})')
                if extra:
                    self.conn.execute(f'INSERT INTO {table} VALUES (?,?)',
                                      (identity.id, 'completed' if table == 'peer_execution' else 'attachment'))
                else:
                    self.conn.execute(f'INSERT INTO {table} VALUES (?)', (identity.id,))
                self.conn.commit()
                self.assertEqual(self.bridge.admit(identity, now=1001)['outcome'], 'refused')
                self.assertIsNone(self.conn.execute('SELECT 1 FROM owner_admissions WHERE id=?', (identity.id,)).fetchone())
                self.assertIsNone(self.conn.execute('SELECT 1 FROM requests WHERE id=?', (identity.id,)).fetchone())
                if table in ('peer_requests', 'shared_bridge_requests', 'foreign_ids'):
                    second = self.identity(number + 1000)
                    if extra:
                        self.conn.execute(f'INSERT INTO {table} VALUES (?,?)', (second.id, 'attachment'))
                    else:
                        self.conn.execute(f'INSERT INTO {table} VALUES (?)', (second.id,))
                    self.conn.commit()
                    self.seed(second.row)
                    self.assertEqual(self.bridge.admit(second, now=1001)['outcome'], 'refused')
                    self.assertEqual(json.loads(self.conn.execute('SELECT data FROM requests WHERE id=?',
                                      (second.id,)).fetchone()[0]), second.row)
                self.conn.execute(f'DROP TABLE {table}')
                self.conn.commit()

    def test_unbound_owner_payload_and_orphan_execution_do_not_prove_refusal(self):
        identity = self.identity()
        self.seed(dict(identity.row, state='unknown', launched=True))
        self.conn.execute('CREATE TABLE peer_execution (request_id TEXT,execution TEXT)')
        self.conn.execute('INSERT INTO peer_execution VALUES (?,?)', (identity.id, 'running'))
        self.conn.commit()
        with self.assertRaises(protocol.AdmissionUnavailable):
            self.bridge.admit(identity, now=1001)

        with self.assertRaises(protocol.AdmissionUnavailable):
            self.bridge.refuse_missing((identity.id, identity.digest), protocol.Refusal('generic', 409, 'Fictional refusal.'), now=1001)
        self.assertEqual(self.conn.execute('SELECT COUNT(*) FROM owner_refusals').fetchone()[0], 0)
        self.assertEqual(self.conn.execute('SELECT COUNT(*) FROM owner_admissions').fetchone()[0], 0)
        self.conn.execute('DELETE FROM requests')
        self.conn.commit()
        with self.assertRaises(protocol.AdmissionUnavailable):
            self.bridge.admit(identity, now=1001)

        earlier = self.identity(50)
        refusal = protocol.Refusal('generic', 409, 'Fictional original refusal.')
        original = self.bridge.admit(earlier, now=1001, refusal=refusal)
        changed = self.identity(50, question='Different uncertain words')
        self.seed(dict(changed.row, state='unknown', launched=True))
        with self.assertRaises(protocol.AdmissionUnavailable):
            self.bridge.admit(changed, now=1001)
        with self.assertRaises(protocol.AdmissionUnavailable):
            self.bridge.refuse_missing((changed.id, changed.digest), refusal, now=1001)
        self.assertIsNone(self.bridge.lookup(changed.id, changed.digest))
        self.assertEqual(self.bridge.lookup(earlier.id, earlier.digest), original)

    def test_absence_requires_a_durable_refusal_and_cannot_refuse_an_acceptance(self):
        identity = self.identity()
        self.assertIsNone(self.bridge.lookup(identity.id, identity.digest))
        refusal = protocol.Refusal('not_submitted', 409, 'Fictional definitive refusal.')
        result = self.bridge.refuse_missing((identity.id, identity.digest), refusal, now=1001)
        self.assertEqual(result['outcome'], 'refused')
        self.assertEqual(self.bridge.lookup(identity.id, identity.digest), result)
        accepted_identity = self.identity(2)
        accepted = self.bridge.admit(accepted_identity, now=1001)
        self.assertEqual(self.bridge.refuse_missing((accepted_identity.id, accepted_identity.digest), refusal, now=1002), accepted)
        self.assertEqual(self.conn.execute('SELECT COUNT(*) FROM owner_refusals WHERE id=?',
                                          (accepted_identity.id,)).fetchone()[0], 0)

    def test_pending_history_and_recent_limits_include_admitting_intents(self):
        cases = [('pending', 8, 'admitting', 1000.0, None, 'Too many unresolved'),
                 ('history', 2, 'answered', 1.0, dict(max_pending=8, max_records=2), 'Message history'),
                 ('recent', 10, 'answered', 1000.0, None, 'Too many messages'),
                 ('admitting_history', 2, 'admitting', 1.0, dict(max_pending=8, max_records=2), 'Message history'),
                 ('admitting_recent', 10, 'admitting', 1000.0, dict(max_pending=20, max_records=256), 'Too many messages'),
                 ('pending_priority', 8, 'admitting', 1000.0, dict(max_pending=8, max_records=2), 'Too many unresolved'),
                 ('history_priority', 10, 'answered', 1000.0, dict(max_pending=8, max_records=2), 'Message history')]
        for group, (name, count, state, created, limits, prefix) in enumerate(cases, 1):
            with self.subTest(limit=name):
                self.conn.execute('DELETE FROM requests')
                self.conn.commit()
                for number in range(count):
                    self.seed(prepared(100 * group + number, state=state, created=created))
                bridge = protocol.BridgeAdmissions(self.conn, threading.RLock(), limits=limits)
                identity = self.identity(900 + group)
                result = bridge.admit(identity, now=1001)
                self.assertEqual(result['outcome'], 'refused')
                self.assertTrue(result['refusal']['message'].startswith(prefix))
                self.assertEqual(result['refusal']['status'], 429)
                with self.assertRaises(existing_policy.OwnerAdmissionError) as old:
                    existing_policy.check_slots(count, count if state in protocol.ACTIVE else 0,
                        count if created > 941 else 0, **bridge.limits)
                self.assertEqual((result['refusal']['status'], result['refusal']['message']),
                                 (old.exception.status, str(old.exception)))
                self.assertIsNone(self.conn.execute('SELECT 1 FROM requests WHERE id=?', (identity.id,)).fetchone())
        self.conn.execute('DELETE FROM requests')
        self.conn.execute('CREATE TABLE peer_execution (request_id TEXT,execution TEXT)')
        orphan = prepared(5000, state='answered', created=1.0)
        self.conn.execute('INSERT INTO peer_execution VALUES (?,?)', (orphan['request_id'], 'completed'))
        self.conn.commit()
        self.seed(orphan)
        bridge = protocol.BridgeAdmissions(self.conn, threading.RLock(), limits=dict(max_pending=8, max_records=1))
        result = bridge.admit(self.identity(5001), now=1001)
        self.assertEqual(result['outcome'], 'refused')
        self.assertTrue(result['refusal']['message'].startswith('Message history'))
        for damaged in (dict(prepared(5100), request_id=str(uuid.UUID(int=5101))),
                        prepared(5100, state=7), prepared(5100, created=True)):
            self.conn.execute('DELETE FROM requests')
            self.conn.execute('INSERT INTO requests VALUES (?,?)', (str(uuid.UUID(int=5100)), json.dumps(damaged)))
            self.conn.commit()
            with self.subTest(damaged=damaged), self.assertRaises(protocol.AdmissionUnavailable):
                self.bridge.admit(self.identity(5102), now=1001)

    def test_retention_prunes_before_duplicate_pending_and_history_capacity(self):
        now = 1000.0 + 86400 + 1
        for group, (count, state, same_words) in enumerate(((8, 'unknown', False),
                                                         (256, 'answered', False),
                                                         (1, 'unknown', True)), 1):
            fresh = self.identity(60000 + group, created=now)
            for number in range(count):
                self.seed(prepared(10000 * group + number, created=1000.0, state=state,
                                   question=fresh.row['question'] if same_words else 'Fictional older ' + str(number)))
            with self.subTest(group=group):
                self.assertEqual(self.bridge.admit(fresh, now=now)['outcome'], 'accepted')
                self.assertEqual(self.conn.execute('SELECT id FROM requests').fetchall(), [(fresh.id,)])
            self.bridge.prune(fresh.id, fresh.digest)

        old = self.identity(61000)
        self.bridge.admit(old, now=1001)
        self.bridge.save(old.id, old.digest, dict(old.row, state='unknown', launched=True))
        fresh = self.identity(61001, created=now)
        self.assertEqual(self.bridge.admit(fresh, now=now)['outcome'], 'accepted')
        self.assertEqual(self.bridge.lookup(old.id, old.digest)['outcome'], 'admitted_but_pruned')
        self.assertEqual(self.bridge.record(old.id, old.digest),
                         dict(request_id=old.id, hash=old.digest, rev=3, kind='delete', row=None))
        self.assertIsNone(self.conn.execute('SELECT 1 FROM owner_record_identity WHERE id=?', (old.id,)).fetchone())
        self.assertEqual(self.conn.execute('SELECT hash,outcome,rev FROM owner_admissions WHERE id=?',
                                          (old.id,)).fetchone(), (old.digest, 'accepted', 3))

    def test_retention_keeps_the_exact_boundary_and_future_creation(self):
        now = 1000.0 + 86400
        for number in range(8):
            self.seed(prepared(62000 + number, created=1000.0, state='unknown'))
        boundary = self.identity(62010, created=now)
        self.assertEqual(self.bridge.admit(boundary, now=now)['refusal']['status'], 429)
        self.assertEqual(self.conn.execute('SELECT COUNT(*) FROM requests').fetchone()[0], 8)
        later = self.identity(62011, created=now + 1)
        self.assertEqual(self.bridge.admit(later, now=now + 1)['outcome'], 'accepted')
        self.assertEqual(self.conn.execute('SELECT id FROM requests').fetchall(), [(later.id,)])
        self.bridge.prune(later.id, later.digest)
        for number in range(8):
            self.seed(prepared(63000 + number, created=now + 10, state='unknown'))
        self.assertEqual(self.bridge.admit(self.identity(63010, created=now), now=now)['refusal']['status'], 429)

    def test_admitting_duplicate_blocks_but_neither_it_nor_unaccepted_rows_dispatch(self):
        identity = self.identity()
        self.seed(prepared(2, state='admitting', question=identity.row['question']))
        refused = self.bridge.admit(identity, now=1001)
        self.assertEqual(refused['outcome'], 'refused')
        self.assertIn('same message is still unresolved', refused['refusal']['message'])
        self.seed(identity.row)
        self.seed(prepared(3))
        self.assertEqual(self.bridge.dispatchable(), [])
        accepted_identity = self.identity(4)
        self.bridge.admit(accepted_identity, now=1001)
        self.assertEqual([row['request_id'] for row in self.bridge.dispatchable()], [accepted_identity.id])
        self.bridge.save(accepted_identity.id, accepted_identity.digest, dict(accepted_identity.row, launched=True))
        self.assertEqual(self.bridge.dispatchable(), [])
        self.bridge.save(accepted_identity.id, accepted_identity.digest, dict(accepted_identity.row, state='admitting'))
        self.assertEqual(self.bridge.dispatchable(), [])

    def test_cursor_progress_is_allowed_but_identity_and_class_changes_are_not(self):
        identity = self.identity()
        self.bridge.admit(identity, now=1001)
        advanced = dict(identity.row, cursor=42, path='/fictional/continuation.jsonl', state='queued', launched=True)
        current = self.bridge.save(identity.id, identity.digest, advanced)
        self.assertEqual(current['rev'], 2)
        self.assertEqual(current['row'], advanced)
        alternatives = [dict(request_id=str(uuid.UUID(int=88))), dict(agent='x:' + str(uuid.UUID(int=998))),
                        dict(question='Changed words'), dict(author='motet'), dict(envelope='Changed envelope'),
                        dict(created=1001.0), dict(directory_revision='different'), dict(runtime='claude'),
                        dict(transport='claude_mod'), dict(origin='peer')]
        for changes in alternatives:
            with self.subTest(changes=changes), self.assertRaises(protocol.ProtocolError):
                self.bridge.save(identity.id, identity.digest, dict(advanced, **changes))
        with self.assertRaises(protocol.ProtocolError):
            self.bridge.save(identity.id, '0' * 64, advanced)
        self.assertEqual(self.bridge.record(identity.id, identity.digest), current)
        self.conn.execute("UPDATE owner_admissions SET outcome='refused' WHERE id=?", (identity.id,))
        self.conn.commit()
        with self.assertRaises(protocol.ProtocolError):
            self.bridge.save(identity.id, identity.digest, advanced)
        self.conn.execute("UPDATE owner_admissions SET outcome='accepted' WHERE id=?", (identity.id,))
        self.conn.execute('DELETE FROM owner_record_identity WHERE id=?', (identity.id,))
        self.conn.commit()
        self.assertEqual(self.bridge.record(identity.id, identity.digest),
                         dict(request_id=identity.id, hash=identity.digest, rev=2,
                              kind='invalid', row=None, reason='invalid_record'))

    def test_bridge_and_mirror_row_contract_rejects_bad_initial_and_saved_rows(self):
        identity = self.identity()
        for changes in (dict(state='invalid'), dict(delivery_warning=None), dict(question=None),
                        dict(extra=float('nan')), dict(extra=object()), dict(extra='x' * 1_000_000),
                        dict(created=True), dict(created=float('inf'))):
            damaged = dict(identity.row, **changes)
            with self.subTest(validation=changes), self.assertRaises(protocol.RecordError):
                protocol.validate_row(damaged, identity.id)
        for changes in (dict(delivery_warning=None), dict(extra='x' * 1_000_000)):
            with self.subTest(initial=changes), self.assertRaises(protocol.RecordError):
                self.bridge.admit(self.identity(**changes), now=1001)
        self.assertIsNone(self.bridge.lookup(identity.id, identity.digest))
        self.bridge.admit(identity, now=1001)
        before = self.bridge.record(identity.id, identity.digest)
        for changes in (dict(state='invalid'), dict(delivery_warning=None), dict(extra='x' * 1_000_000)):
            with self.subTest(saved=changes), self.assertRaises(protocol.RecordError):
                self.bridge.save(identity.id, identity.digest, dict(identity.row, **changes))
            self.assertEqual(self.bridge.record(identity.id, identity.digest), before)
        value = identity.row
        checked = protocol.validate_row(value, identity.id)
        checked['question'] = 'Changed defensive copy'
        self.assertEqual(value['question'], 'Fictional question 1')

    def test_damaged_stored_rows_are_isolated_without_losing_healthy_changes(self):
        bad, healthy = self.identity(), self.identity(2)
        self.bridge.admit(bad, now=1001)
        self.bridge.admit(healthy, now=1001)
        self.bridge.save(healthy.id, healthy.digest, dict(healthy.row, state='answered', reply='Fictional answer'))
        expected = dict(request_id=bad.id, hash=bad.digest, rev=1, kind='invalid', row=None, reason='invalid_record')
        deep = json.dumps(bad.row)[:-1] + ', "extra": ' + '[' * 600 + '0' + ']' * 600 + '}'
        for raw in ('{', 'null', json.dumps(dict(bad.row, delivery_warning=None)),
                    json.dumps(dict(bad.row, state='invalid')), deep):
            self.conn.execute('UPDATE requests SET data=? WHERE id=?', (raw, bad.id))
            self.conn.commit()
            with self.subTest(raw=raw):
                self.assertEqual(self.bridge.record(bad.id, bad.digest), expected)
                records = self.bridge.records([(bad.id, bad.digest), (healthy.id, healthy.digest)])
                self.assertEqual(records[0], expected)
                self.assertEqual(records[1]['row']['state'], 'answered')
                page = self.bridge.changes(0)
                self.assertEqual(page['cursor'], 3)
                self.assertEqual(page['changes'][0], dict(expected, seq=1))
                self.assertEqual(page['changes'][1]['row']['state'], 'answered')
        self.conn.execute('UPDATE requests SET data=? WHERE id=?', (json.dumps(bad.row), bad.id))
        self.conn.execute('UPDATE owner_record_identity SET identity=? WHERE id=?', ('{', bad.id))
        self.conn.commit()
        self.assertEqual(self.bridge.record(bad.id, bad.digest), expected)
        self.conn.execute('UPDATE owner_record_identity SET identity=? WHERE id=?', (json.dumps(bad.dump()), bad.id))
        self.conn.execute("UPDATE requests SET data=CAST(X'80' AS TEXT) WHERE id=?", (bad.id,))
        self.conn.commit()
        self.assertEqual(self.bridge.changes(0)['changes'][0], dict(expected, seq=1))
        self.conn.execute('UPDATE requests SET data=? WHERE id=?', (json.dumps(bad.row), bad.id))
        self.conn.execute("UPDATE owner_record_identity SET identity=CAST(X'80' AS TEXT) WHERE id=?", (bad.id,))
        self.conn.commit()
        self.assertEqual(self.bridge.changes(0)['changes'][0], dict(expected, seq=1))

    def test_untrustworthy_ledger_headers_and_sql_errors_are_not_record_isolation(self):
        identity = self.identity()
        self.bridge.admit(identity, now=1001)
        for field, value in (('hash', 'wrong'), ('at', 'not a time'), ('rev', 0), ('rev', 1.5)):
            self.conn.execute('UPDATE owner_admissions SET ' + field + '=? WHERE id=?', (value, identity.id))
            self.conn.commit()
            with self.subTest(field=field, value=value), self.assertRaises(protocol.AdmissionUnavailable):
                self.bridge.record(identity.id, identity.digest)
            self.conn.execute('UPDATE owner_admissions SET hash=?,at=1001,rev=1 WHERE id=?', (identity.digest, identity.id))
            self.conn.commit()
        self.conn.stop_at = 'SELECT CAST(identity AS BLOB) FROM owner_record_identity'
        with self.assertRaises(sqlite3.OperationalError):
            self.bridge.record(identity.id, identity.digest)
        self.conn.stop_at = None

    def test_pruning_removes_payload_and_identity_text_but_never_readmits(self):
        identity = self.identity()
        self.bridge.admit(identity, now=1001)
        with self.assertRaises(protocol.ProtocolError):
            self.bridge.prune(identity.id, '0' * 64)
        self.assertEqual(self.bridge.record(identity.id, identity.digest)['row'], identity.row)
        deleted = self.bridge.prune(identity.id, identity.digest)
        self.assertEqual(deleted, dict(request_id=identity.id, hash=identity.digest, rev=2, kind='delete', row=None))
        self.assertEqual(self.bridge.prune(identity.id, identity.digest), deleted)
        self.assertEqual(self.bridge.admit(identity, now=2000)['outcome'], 'admitted_but_pruned')
        self.assertEqual(self.conn.execute('SELECT COUNT(*) FROM requests').fetchone()[0], 0)
        self.assertEqual(self.conn.execute('SELECT COUNT(*) FROM owner_record_identity').fetchone()[0], 0)
        self.assertEqual([row[1] for row in self.conn.execute('PRAGMA table_info(owner_admissions)')],
                         ['id', 'hash', 'outcome', 'at', 'rev'])
        for table in ('owner_admissions', 'owner_refusals', 'owner_changes'):
            self.assertNotIn(identity.row['question'], str(self.conn.execute('SELECT * FROM ' + table).fetchall()))
            self.assertNotIn(identity.row['envelope'], str(self.conn.execute('SELECT * FROM ' + table).fetchall()))
        with self.assertRaises(protocol.ProtocolError):
            self.bridge.save(identity.id, identity.digest, identity.row)
        self.assertEqual(self.bridge.dispatchable(), [])
        missing = self.identity(2)
        self.bridge.admit(missing, now=1001)
        self.conn.execute('DELETE FROM requests WHERE id=?', (missing.id,))
        self.conn.commit()
        before = self.conn.execute('SELECT rev FROM owner_admissions WHERE id=?', (missing.id,)).fetchone()
        changes = self.conn.execute('SELECT COUNT(*) FROM owner_changes').fetchone()[0]
        with self.assertRaises(protocol.ProtocolError):
            self.bridge.save(missing.id, missing.digest, missing.row)
        self.assertEqual(self.conn.execute('SELECT rev FROM owner_admissions WHERE id=?', (missing.id,)).fetchone(), before)
        self.assertEqual(self.conn.execute('SELECT COUNT(*) FROM owner_changes').fetchone()[0], changes)

    def test_changes_compact_to_current_revision_and_gap_head_survives_full_trim(self):
        first, second = self.identity(), self.identity(2)
        self.bridge.admit(first, now=1001)
        self.bridge.save(first.id, first.digest, dict(first.row, state='answered', reply='Fictional answer'))
        self.bridge.admit(second, now=1001)
        deleted = self.bridge.prune(first.id, first.digest)
        page = self.bridge.changes(0, limit=1)
        self.assertFalse(page['gap'])
        self.assertEqual(page['cursor'], 1)
        self.assertEqual(page['changes'], [dict(deleted, seq=1)])
        ordered = self.bridge.records([(second.id, second.digest), (first.id, first.digest), (first.id, '0' * 64)])
        self.assertEqual(ordered[0]['row'], second.row)
        self.assertEqual(ordered[1], deleted)
        self.assertIsNone(ordered[2])
        head = self.bridge.changes(1)['cursor']
        self.assertEqual(head, 4)
        self.bridge.trim_changes(head)
        self.assertEqual(self.bridge.changes(0), dict(changes=[], cursor=head, gap=True))
        self.assertEqual(self.bridge.changes(head), dict(changes=[], cursor=head, gap=False))
        third = self.identity(3)
        self.bridge.admit(third, now=1001)
        following = self.bridge.changes(head)
        self.assertEqual(following['cursor'], head + 1)
        self.assertEqual(following['changes'][0]['request_id'], third.id)
        self.conn.execute('DELETE FROM owner_admissions WHERE id=?', (third.id,))
        self.conn.commit()
        with self.assertRaises(protocol.AdmissionUnavailable):
            self.bridge.changes(head)

    def test_change_gap_boundary_reports_the_single_missing_event(self):
        first, second = self.identity(), self.identity(2)
        self.bridge.admit(first, now=1001)
        self.bridge.save(first.id, first.digest, dict(first.row, state='answered'))
        self.bridge.admit(second, now=1001)
        self.bridge.trim_changes(2)
        self.assertEqual(self.bridge.changes(1), dict(changes=[], cursor=3, gap=True))
        following = self.bridge.changes(2)
        self.assertFalse(following['gap'])
        self.assertEqual(following['cursor'], 3)
        self.assertEqual(following['changes'][0]['request_id'], second.id)

    def test_record_reads_binding_and_payload_in_one_sqlite_snapshot(self):
        with tempfile.TemporaryDirectory() as folder:
            path = str(Path(folder) / 'fictional-owner.sqlite3')
            reader = sqlite3.connect(path, factory=FaultConnection)
            writer = sqlite3.connect(path)
            try:
                self.assertEqual(reader.execute('PRAGMA journal_mode=WAL').fetchone()[0], 'wal')
                protocol.initialize(reader)
                first = protocol.BridgeAdmissions(reader, threading.RLock())
                second = protocol.BridgeAdmissions(writer, threading.RLock())
                identity = self.identity()
                first.admit(identity, now=1001)
                changed = dict(identity.row, state='answered', reply='Fictional later answer')
                interleaved = []

                def after_binding(sql, parameters):
                    if sql == 'SELECT CAST(data AS BLOB) FROM requests WHERE id=?' and not interleaved:
                        interleaved.append(True)
                        second.save(identity.id, identity.digest, changed)

                reader.observe_sql = after_binding
                observed = first.record(identity.id, identity.digest)
                reader.observe_sql = None
                self.assertEqual(interleaved, [True])
                self.assertEqual((observed['rev'], observed['row']), (1, identity.row))
                current = first.record(identity.id, identity.digest)
                self.assertEqual((current['rev'], current['row']), (2, changed))
            finally:
                reader.close()
                writer.close()

    def test_public_admissions_hold_the_supplied_mutex_through_actual_sql(self):
        conn = sqlite3.connect(':memory:', factory=FaultConnection, check_same_thread=False)
        self.addCleanup(conn.close)
        protocol.initialize(conn)
        lock = threading.RLock()
        bridge = protocol.BridgeAdmissions(conn, lock)
        first_sql = threading.Event()
        second_started = threading.Event()
        release_first = threading.Event()
        observations, errors, results = [], [], []

        def observe(sql, parameters):
            owned = lock._is_owned()
            observations.append(owned)
            if threading.current_thread() is first and sql == 'BEGIN IMMEDIATE':
                first_sql.set()
            if not owned:
                raise AssertionError('The supplied owner mutex is not held for actual SQL.')
            if threading.current_thread() is first and sql == 'BEGIN IMMEDIATE':
                if not release_first.wait(5):
                    raise AssertionError('Fictional admission release was not signalled.')

        def admit(number, started=None):
            if started:
                started.set()
            try:
                results.append(bridge.admit(self.identity(number), now=1001))
            except BaseException as error:
                errors.append(error)

        first = threading.Thread(target=admit, args=(1,))
        second = threading.Thread(target=admit, args=(2, second_started))
        conn.observe_sql = observe
        first.start()
        try:
            self.assertTrue(first_sql.wait(5))
            second.start()
            self.assertTrue(second_started.wait(5))
        finally:
            release_first.set()
            first.join(5)
            if second.ident is not None:
                second.join(5)
        self.assertFalse(first.is_alive())
        self.assertFalse(second.is_alive())
        self.assertEqual(errors, [])
        self.assertTrue(observations)
        self.assertTrue(all(observations))
        self.assertEqual(sorted(row['request_id'] for row in results), sorted((self.identity().id, self.identity(2).id)))
        self.assertEqual([row['outcome'] for row in results], ['accepted', 'accepted'])

    def test_paged_reads_and_cursors_are_bounded_and_validate_keys(self):
        identity = self.identity()
        self.bridge.admit(identity, now=1001)
        for call in (lambda: self.bridge.records([(identity.id, identity.digest)] * 65),
                     lambda: self.bridge.record(identity.id, 'wrong'), lambda: self.bridge.changes(True),
                     lambda: self.bridge.changes(-1), lambda: self.bridge.changes(0, 0),
                     lambda: self.bridge.changes(0, 65), lambda: self.bridge.changes(0, True),
                     lambda: self.bridge.changes(2), lambda: self.bridge.trim_changes(2),
                     lambda: self.bridge.trim_changes(-1), lambda: self.bridge.trim_changes(True),
                     lambda: self.bridge.records(None), lambda: self.bridge.records([()]),
                     lambda: self.bridge.lookup('not-an-id', identity.digest),
                     lambda: self.bridge.lookup(identity.id, 0), lambda: self.bridge.lookup(identity.id, 'G' * 64)):
            with self.subTest(call=call), self.assertRaises(protocol.ProtocolError):
                call()

    def test_no_public_operation_borrows_or_rolls_back_a_callers_transaction(self):
        identity = self.identity()
        self.bridge.admit(identity, now=1001)
        refusal = protocol.Refusal('generic', 409, 'Fictional refusal.')
        calls = [lambda: protocol.initialize(self.conn), lambda: self.bridge.admit(identity, now=1001),
                 lambda: self.bridge.lookup(identity.id, identity.digest),
                 lambda: self.bridge.refuse_missing((identity.id, identity.digest), refusal),
                 lambda: self.bridge.record(identity.id, identity.digest),
                 lambda: self.bridge.save(identity.id, identity.digest, identity.row),
                 lambda: self.bridge.prune(identity.id, identity.digest),
                 lambda: self.bridge.records([(identity.id, identity.digest)]),
                 lambda: self.bridge.changes(0), lambda: self.bridge.trim_changes(0), self.bridge.dispatchable]
        for call in calls:
            self.conn.execute('BEGIN')
            with self.subTest(call=call), self.assertRaises(protocol.ProtocolError):
                call()
            self.assertTrue(self.conn.in_transaction)
            self.conn.rollback()

    def test_interrupted_acceptance_and_refusal_roll_back_every_record(self):
        identity = self.identity()
        for prefix in ('INSERT INTO owner_admissions', 'INSERT INTO requests',
                       'INSERT INTO owner_record_identity', 'INSERT INTO owner_changes'):
            with self.subTest(prefix=prefix):
                self.conn.stop_at = prefix
                with self.assertRaises(sqlite3.OperationalError):
                    self.bridge.admit(identity, now=1001)
                self.conn.stop_at = None
                self.assertFalse(self.conn.in_transaction)
                self.assertIsNone(self.bridge.lookup(identity.id, identity.digest))
                for table in ('requests', 'owner_record_identity', 'owner_changes', 'owner_admissions'):
                    self.assertEqual(self.conn.execute('SELECT COUNT(*) FROM ' + table).fetchone()[0], 0)
        self.conn.stop_at = 'INSERT INTO owner_refusals'
        with self.assertRaises(sqlite3.OperationalError):
            self.bridge.admit(identity, now=1001, refusal=protocol.Refusal('generic', 429, 'Fictional capacity refusal.'))
        self.conn.stop_at = None
        self.assertIsNone(self.bridge.lookup(identity.id, identity.digest))

    def test_commit_failure_and_lost_acknowledgement_cannot_become_not_sent(self):
        identity = self.identity()
        self.conn.commit_fault = 'before'
        with self.assertRaises(sqlite3.OperationalError):
            self.bridge.admit(identity, now=1001)
        self.assertIsNone(self.bridge.lookup(identity.id, identity.digest))
        self.conn.commit_fault = 'after'
        with self.assertRaises(sqlite3.OperationalError):
            self.bridge.admit(identity, now=1001)
        accepted = self.bridge.lookup(identity.id, identity.digest)
        self.assertEqual(accepted['outcome'], 'accepted')
        self.assertEqual(self.bridge.admit(identity, now=2000, refusal=protocol.Refusal('not_submitted', 503, 'Transport unavailable.')), accepted)
        self.assertEqual(self.conn.execute('SELECT COUNT(*) FROM requests').fetchone()[0], 1)

    def test_save_and_prune_revision_logs_commit_atomically(self):
        identity = self.identity()
        self.bridge.admit(identity, now=1001)
        original = self.bridge.record(identity.id, identity.digest)
        self.conn.stop_at = 'INSERT INTO owner_changes'
        with self.assertRaises(sqlite3.OperationalError):
            self.bridge.save(identity.id, identity.digest, dict(identity.row, state='answered', reply='Fictional answer'))
        self.conn.stop_at = None
        self.assertEqual(self.bridge.record(identity.id, identity.digest), original)
        self.conn.stop_at = 'DELETE FROM owner_record_identity'
        with self.assertRaises(sqlite3.OperationalError):
            self.bridge.prune(identity.id, identity.digest)
        self.conn.stop_at = None
        self.assertEqual(self.bridge.record(identity.id, identity.digest), original)
        self.assertEqual(self.bridge.changes(0)['cursor'], 1)


if __name__ == '__main__':
    unittest.main()
