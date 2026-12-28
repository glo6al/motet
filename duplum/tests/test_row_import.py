"""Historical import plans carry evidence without obtaining send authority."""
import copy
import json
import sqlite3
import threading
import unittest
from unittest.mock import patch
import uuid

from duplum import owner_protocol as protocol
from duplum import row_import


def prepared():
    return dict(request_id=str(uuid.UUID(int=1)), agent='x:' + str(uuid.UUID(int=2)),
                name='Fictional chat', question='A fictional question.', author='owner',
                envelope='A fictional envelope.', created=1000.125, state='sending',
                launched=False, reply='', error='', runtime='codex', path='/fictional/records.jsonl',
                device=1, inode=2, cursor=0)


class ImportPlanTests(unittest.TestCase):
    def plan(self, row=None, **kw):
        row = prepared() if row is None else row
        return row_import.plan_owner_import(row['request_id'], json.dumps(row), payload_state=0, **kw)

    def accepted(self):
        row = prepared()
        original = protocol.Identity(row)
        return row, original, dict(id=original.id, hash=original.digest, outcome='accepted', at=1001.25, rev=3)

    def mirror(self, row, digest='a' * 64):
        return dict(id=row['request_id'], hash=digest, created=row['created'], expiry=2000.75,
                    rev=2, data=dict(row, state='unknown', reply='An older result.'),
                    annotations=dict(warnings=['A host warning.'], opened=[dict(at=1100.25, outcome='opened')]),
                    local_unknown=False)

    def test_exact_stored_text_is_kept_instead_of_reencoded(self):
        row = prepared()
        text = json.dumps(row, indent=3, ensure_ascii=False) + '\n '
        plan = row_import.plan_owner_import(row['request_id'], text, payload_state=0)
        self.assertEqual(plan['bridge']['stored_text'], text)
        self.assertEqual(plan['bridge']['row'], row)
        self.assertEqual(plan['host']['retained_row'], row)
        historical = plan['bridge']['historical_binding'].dump()
        self.assertEqual(historical['stored_text'], text)
        self.assertEqual(historical['profile'], row_import.HISTORICAL_PROFILE)
        self.assertEqual(historical['authority'], 'past-only')
        self.assertNotIn('deadline', historical)
        self.assertNotIn('transport_pin', historical)
        self.assertIsNone(plan['bridge']['admission'])
        self.assertIsNone(plan['bridge']['identity'])

    def test_missing_author_is_not_filled_in_and_kept_envelope_is_unchanged(self):
        row = prepared()
        row.pop('author')
        plan = self.plan(row)
        self.assertEqual(plan['bridge']['row'], row)
        self.assertNotIn('author', plan['repeat']['row'])
        self.assertEqual(plan['repeat']['row']['envelope'], row['envelope'])
        self.assertNotIn('author', json.loads(plan['bridge']['historical_binding'].dump()['stored_text']))

    def test_classifier_refused_envelope_is_not_repaired_or_invented(self):
        for absent in (True, False):
            row = prepared()
            if absent:
                row.pop('envelope')
            else:
                row['envelope'] = ''
            with self.subTest(absent=absent), self.assertRaisesRegex(row_import.ImportRefused, 'invalid_row'):
                self.plan(row)

    def test_finished_rows_never_call_admission_or_fresh_identity(self):
        for state in ('answered', 'failed', 'unknown', 'expired'):
            row = dict(prepared(), state=state, launched=True, cursor=123, reply='A kept result.')
            with self.subTest(state=state), \
                    patch.object(protocol.BridgeAdmissions, 'admit', side_effect=AssertionError('No fresh admission.')), \
                    patch.object(protocol, 'Identity', side_effect=AssertionError('No invented original identity.')):
                plan = self.plan(row)
            self.assertEqual(plan['bridge']['row'], row)
            self.assertEqual(plan['repeat']['row'], row)
            self.assertFalse(plan['repeat']['fresh_admission'])

    def test_historical_binding_cannot_be_admitted_or_dispatched(self):
        row = prepared()
        historical = self.plan(row)['bridge']['historical_binding']
        connection = sqlite3.connect(':memory:')
        self.addCleanup(connection.close)
        protocol.initialize(connection)
        bridge = protocol.BridgeAdmissions(connection, threading.RLock())
        before = connection.total_changes
        for value in (historical, historical.dump(), json.dumps(historical.dump())):
            with self.subTest(value=type(value).__name__), self.assertRaises(protocol.ProtocolError):
                bridge.admit(value, now=1001)
        self.assertEqual(connection.total_changes, before)
        self.assertFalse(connection.in_transaction)
        # A carried row without accepted admission is not a dispatch candidate,
        # even if an offline plan was made while it was still sending.
        connection.execute('INSERT INTO requests VALUES (?,?)', (row['request_id'], json.dumps(row)))
        connection.commit()
        self.assertEqual(bridge.dispatchable(), [])

    def test_historical_binding_is_immutable_and_dump_is_defensive(self):
        binding = self.plan()['bridge']['historical_binding']
        original = binding.dump()
        changed = binding.dump()
        changed['authority'] = 'accepted'
        with self.assertRaises(AttributeError):
            binding._record = '{}'
        self.assertEqual(binding.dump(), original)

    def test_repeat_policy_distinguishes_retention_from_an_original_admission_binding(self):
        historical = self.plan()
        self.assertEqual(historical['repeat']['after_retention'], dict(
            policy='ordinary-new-send-under-current-checks', historical_binding_authorizes=False))
        self.assertFalse(historical['repeat']['fresh_admission'])
        row, identity, binding = self.accepted()
        original = self.plan(row, binding=binding, identity=identity.dump())
        self.assertEqual(original['repeat']['after_retention'], dict(
            policy='original-admission-replay', historical_binding_authorizes=False))

    def test_plan_is_independent_of_a_database_and_the_current_clock(self):
        row = prepared()
        before = copy.deepcopy(row)
        with patch.object(sqlite3, 'connect', side_effect=AssertionError('No store may be opened.')), \
                patch.object(protocol.time, 'time', side_effect=AssertionError('No new deadline.')):
            plan = self.plan(row)
        self.assertEqual(row, before)
        self.assertEqual(plan['bridge']['row']['created'], row['created'])

    def test_existing_admission_and_original_identity_are_preserved_exactly(self):
        row, identity, binding = self.accepted()
        saved = json.dumps(identity.dump(), indent=2) + '\n'
        row.update(state='answered', reply='A final answer.', cursor=789)
        plan = self.plan(row, binding=binding, identity=saved)
        self.assertEqual(plan['bridge']['admission'], binding)
        self.assertEqual(plan['bridge']['identity'], saved)
        self.assertIsNone(plan['bridge']['historical_binding'])
        self.assertEqual(plan['bridge']['row'], row)
        self.assertEqual(json.loads(saved)['body']['transport_pin']['cursor'], 0)
        self.assertEqual(plan['bridge']['row']['cursor'], 789)

    def test_existing_binding_is_not_reconstructed_from_changed_question_or_hash(self):
        row, original, binding = self.accepted()
        variants = [dict(row, question='Different question.'), dict(row, agent='x:' + str(uuid.UUID(int=3))),
                    dict(row, created=row['created'] + 1), dict(row, author='motet')]
        for changed in variants:
            with self.subTest(changed=changed), self.assertRaisesRegex(row_import.ImportRefused, 'invalid_admission'):
                self.plan(changed, binding=binding, identity=original.dump())
        for field, value in (('id', str(uuid.UUID(int=9))), ('hash', '0' * 64), ('outcome', 'refused'),
                             ('at', True), ('rev', 0), ('rev', True), ('rev', 9223372036854775808)):
            with self.subTest(field=field, value=value), self.assertRaisesRegex(row_import.ImportRefused, 'invalid_admission'):
                self.plan(row, binding=dict(binding, **{field: value}), identity=original.dump())
        for identity in ('not json', {}, dict(original.dump(), hash='0' * 64)):
            with self.subTest(identity=identity), self.assertRaisesRegex(row_import.ImportRefused, 'invalid_admission'):
                self.plan(row, binding=binding, identity=identity)

    def test_partial_binding_pair_refuses_without_manufacturing_the_other_half(self):
        row, original, binding = self.accepted()
        for kw in (dict(binding=binding), dict(identity=original.dump())):
            with self.subTest(keys=tuple(kw)), self.assertRaisesRegex(row_import.ImportRefused, 'incomplete_admission'):
                self.plan(row, **kw)

    def test_host_expiry_notes_and_mirror_are_preserved_but_delivery_wins(self):
        row, original, binding = self.accepted()
        row.update(state='answered', reply='The authoritative answer.', delivery_warning='Bridge warning.\nShared warning.')
        mirror = self.mirror(row, original.digest)
        mirror['annotations']['warnings'] += ['Shared warning.\nHost warning.', 'Bridge warning.']
        before = copy.deepcopy((row, binding, mirror))
        plan = self.plan(row, binding=binding, identity=original.dump(), host_copy=mirror)
        self.assertEqual((row, binding, mirror), before)
        self.assertEqual(plan['host']['copy'], mirror)
        self.assertEqual(plan['host']['retained_row'], row)
        self.assertEqual(plan['host']['retention'], dict(created=row['created'], expiry=2000.75,
                                                        expired_when='now-at-or-after-expiry'))
        self.assertFalse(plan['host']['dispatchable'])
        self.assertEqual(plan['repeat']['row']['state'], 'answered')
        self.assertEqual(plan['repeat']['row']['reply'], 'The authoritative answer.')
        self.assertEqual(plan['repeat']['row']['delivery_warning'],
                         'Bridge warning.\nShared warning.\nA host warning.\nHost warning.')
        self.assertEqual(plan['repeat']['row']['host_annotations'], mirror['annotations'])
        plan['host']['copy']['annotations']['warnings'].append('Changed returned value.')
        plan['bridge']['admission']['rev'] = 99
        self.assertEqual((row, binding, mirror), before)

    def test_shared_row_retention_stays_the_strict_original_age_rule(self):
        row = prepared()
        plan = self.plan(row)
        self.assertIsNone(plan['host']['copy'])
        self.assertEqual(plan['host']['retention'], dict(created=row['created'], seconds=86400,
                                                        expired_when='age-greater-than-retention'))
        self.assertNotIn('expiry', plan['host']['retention'])
        self.assertEqual(plan['repeat']['policy'], 'retained-row')
        self.assertEqual(plan['repeat']['checks'], ('same-chat', 'same-question', 'compatible-author'))

    def test_host_copy_must_match_the_retained_identity_and_usable_retention(self):
        row, original, binding = self.accepted()
        mirror = self.mirror(row, original.digest)
        variants = [dict(mirror, id='other'), dict(mirror, hash='0' * 64), dict(mirror, annotations=None),
                    dict(mirror, annotations=dict(warnings=None, opened=[])),
                    dict(mirror, annotations=dict(warnings=[None], opened=[])),
                    dict(mirror, annotations=dict(warnings=[], opened=None)),
                    dict(mirror, created=True), dict(mirror, created=row['created'] + 1),
                    dict(mirror, expiry=float('inf')), dict(mirror, expiry=row['created'] - 1)]
        for value in variants:
            with self.subTest(value=value), self.assertRaisesRegex(row_import.ImportRefused, 'invalid_host_copy'):
                self.plan(row, binding=binding, identity=original.dump(), host_copy=value)

    def test_only_classifier_approved_ordinary_owner_rows_have_an_import_plan(self):
        row = prepared()
        for text, state, reason in [('not json', 0, 'unreadable'), (json.dumps(row), 1, 'not_owner'),
                                    (json.dumps(row), 2, 'payload_uncertain'),
                                    (json.dumps(dict(row, origin='peer')), 0, 'peer_without_admission')]:
            with self.subTest(reason=reason), self.assertRaisesRegex(row_import.ImportRefused, reason):
                row_import.plan_owner_import(row['request_id'], text, payload_state=state)


if __name__ == '__main__':
    unittest.main()
