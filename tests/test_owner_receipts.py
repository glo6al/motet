"""Pure dormant receipt boundaries: no store, schema or provider is opened."""
import copy
from pathlib import Path
import sys
import unittest
from unittest.mock import patch
import uuid

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'src'))
import officer_owner_admission as host_module
from duplum.owner_protocol import ProtocolError

IDENT = '12345678-1234-4234-8234-abcdefabcdef'
DIGEST = 'ab' * 32
AGENT = 'x:' + str(uuid.UUID(int=90))
MESSAGE = 'The fictional admission was refused.'


def receipt(outcome='accepted', *, kind='generic', status=409, message=MESSAGE):
    value = dict(request_id=IDENT, hash=DIGEST, outcome=outcome, at=100000.25,
                 rev=0 if outcome == 'refused' else 1)
    if outcome == 'refused':
        value['refusal'] = dict(kind=kind, status=status, message=message)
    return value


class OwnerReceiptTests(unittest.TestCase):
    def rejected(self, value, ident=IDENT, digest=DIGEST):
        for function in (host_module.validate_receipt, host_module.project_receipt):
            with self.subTest(boundary=function.__name__):
                with self.assertRaises(ProtocolError):
                    function(value, ident, digest)

    def test_valid_receipt_outcomes_and_finite_time_boundaries(self):
        for outcome in ('accepted', 'admitted_but_pruned', 'refused'):
            for at in (-1, 0, .5, 100000.25):
                with self.subTest(outcome=outcome, at=at):
                    value = receipt(outcome); value['at'] = at
                    self.assertEqual(host_module.validate_receipt(value, IDENT, DIGEST), value)
        for outcome in ('accepted', 'admitted_but_pruned'):
            value = receipt(outcome); value['rev'] = 7
            self.assertEqual(host_module.validate_receipt(value, IDENT, DIGEST), value)

    def test_receipt_requires_an_exact_object_and_exact_keys(self):
        class Derived(dict):
            pass
        for value in (None, False, 0, '', [], (), object(), Derived(receipt())):
            with self.subTest(shape=type(value).__name__):
                self.rejected(value)
        for outcome in ('accepted', 'admitted_but_pruned', 'refused'):
            original = receipt(outcome)
            for key in original:
                with self.subTest(outcome=outcome, missing=key):
                    value = copy.deepcopy(original); del value[key]; self.rejected(value)
            for key in ('extra', 'row', 'decision'):
                with self.subTest(outcome=outcome, extra=key):
                    value = copy.deepcopy(original); value[key] = None; self.rejected(value)
        for outcome in ('accepted', 'admitted_but_pruned'):
            value = receipt(outcome); value['refusal'] = None; self.rejected(value)

    def test_receipt_is_bound_to_the_exact_canonical_identity_and_hash(self):
        for field, wrong in (('request_id', str(uuid.UUID(int=2))), ('hash', 'cd' * 32)):
            with self.subTest(mismatch=field):
                value = receipt(); value[field] = wrong; self.rejected(value)
        for bad in (None, 1, '', 'fictional', IDENT.upper(), IDENT.replace('-', '')):
            with self.subTest(invalid_id=repr(bad)):
                value = receipt(); value['request_id'] = bad
                self.rejected(value, bad, DIGEST)
        for bad in (None, 1, '', 'a' * 63, 'a' * 65, DIGEST.upper(), 'g' * 64):
            with self.subTest(invalid_hash=repr(bad)):
                value = receipt(); value['hash'] = bad
                self.rejected(value, IDENT, bad)

    def test_receipt_rejects_unknown_outcomes_and_nonfinite_or_boolean_times(self):
        for outcome in ('', 'unknown', 'not_submitted', 'Accepted', None, True, 1):
            with self.subTest(outcome=outcome):
                value = receipt(); value['outcome'] = outcome; self.rejected(value)
        for at in (None, True, False, '100000', float('inf'), -float('inf'), float('nan'), 1 << 4000):
            with self.subTest(at=repr(at)):
                value = receipt(); value['at'] = at; self.rejected(value)

    def test_receipt_revision_is_exact_and_has_the_outcomes_required_range(self):
        for outcome in ('accepted', 'admitted_but_pruned'):
            for rev in (None, True, False, '1', 1., 0, -1, float('inf'), float('nan')):
                with self.subTest(outcome=outcome, rev=repr(rev)):
                    value = receipt(outcome); value['rev'] = rev; self.rejected(value)
        for rev in (None, True, False, '0', 0., 1, -1):
            with self.subTest(refused_revision=repr(rev)):
                value = receipt('refused'); value['rev'] = rev; self.rejected(value)

    def test_refusal_profile_has_exact_keys_and_canonical_values(self):
        class Derived(dict):
            pass
        for profile in (None, [], (), '', Derived(receipt('refused')['refusal'])):
            with self.subTest(profile_type=type(profile).__name__):
                value = receipt('refused'); value['refusal'] = profile; self.rejected(value)
        for key in ('kind', 'status', 'message'):
            with self.subTest(missing_profile_key=key):
                value = receipt('refused'); del value['refusal'][key]; self.rejected(value)
        value = receipt('refused'); value['refusal']['retry'] = True; self.rejected(value)
        for kind in ('', 'unknown', 'accepted', None, False):
            with self.subTest(kind=kind):
                self.rejected(receipt('refused', kind=kind))
        for status in (None, True, False, '409', 409., 399, 600):
            with self.subTest(status=status):
                self.rejected(receipt('refused', status=status))
        for message in (None, False, '', ' \t\n', 'fictional\0refusal', '\ud800'):
            with self.subTest(message=repr(message)):
                self.rejected(receipt('refused', message=message))
        for kind in ('generic', 'not_submitted'):
            for status in (400, 409, 429, 599):
                value = receipt('refused', kind=kind, status=status)
                self.assertEqual(host_module.validate_receipt(value, IDENT, DIGEST), value)

    def test_validation_defensively_copies_refusal_and_preserves_supplied_words(self):
        value = receipt('refused', message='  Fictional refusal Ω.  ')
        before = copy.deepcopy(value)
        validated = host_module.validate_receipt(value, IDENT, DIGEST)
        self.assertEqual(validated, before)
        self.assertIsNot(validated, value)
        self.assertIsNot(validated['refusal'], value['refusal'])
        value['refusal']['message'] = 'Changed fictional input.'
        self.assertEqual(validated, before)
        fresh = copy.deepcopy(before)
        validated = host_module.validate_receipt(fresh, IDENT, DIGEST)
        validated['refusal']['message'] = 'Changed fictional output.'
        self.assertEqual(fresh, before)

    def test_accepted_projection_is_a_defensive_result_and_no_exception(self):
        for outcome in ('accepted', 'admitted_but_pruned'):
            with self.subTest(outcome=outcome):
                value = receipt(outcome); before = copy.deepcopy(value)
                projected = host_module.project_receipt(value, IDENT, DIGEST)
                self.assertIs(type(projected), host_module.ReceiptProjection)
                self.assertEqual(projected._fields, ('result', 'error'))
                self.assertEqual(projected.result, before)
                self.assertIsNone(projected.error)
                self.assertIsNot(projected.result, value)
                projected.result['rev'] = 99
                self.assertEqual(value, before)
                value['rev'] = 2
                self.assertEqual(projected.result['rev'], 99)

    def test_confirmed_refusal_projection_returns_exact_error_class_status_and_words(self):
        for kind, expected_type in (('generic', host_module.MessagingError),
                                    ('not_submitted', host_module.MessageNotSubmitted)):
            for status in (400, 409, 429, 599):
                with self.subTest(kind=kind, status=status):
                    value = receipt('refused', kind=kind, status=status, message='  Fictional refusal Ω.  ')
                    before = copy.deepcopy(value)
                    projected = host_module.project_receipt(value, IDENT, DIGEST)
                    expected = {'error': before['refusal']['message']}
                    if kind == 'not_submitted':
                        expected.update(delivery='not_submitted', request_id=IDENT)
                    self.assertEqual(projected.result, expected)
                    self.assertIs(type(projected.error), expected_type)
                    self.assertEqual(projected.error.status, status)
                    self.assertEqual(str(projected.error), before['refusal']['message'])
                    self.assertEqual(value, before)
                    value['refusal']['message'] = 'Changed fictional input.'
                    self.assertEqual(projected.result, expected)
                    self.assertEqual(str(projected.error), before['refusal']['message'])
                    again = host_module.project_receipt(before, IDENT, DIGEST)
                    self.assertIsNot(projected.error, again.error)

    def test_not_submitted_agent_is_added_only_for_the_existing_relay_decision_shape(self):
        for decision in (None, {}, {'kind': 'queue', 'agent': AGENT}, {'kind': 'relay', 'agent': AGENT}):
            for kind in ('generic', 'not_submitted'):
                with self.subTest(decision=decision, kind=kind):
                    frozen = copy.deepcopy(decision)
                    projected = host_module.project_receipt(receipt('refused', kind=kind), IDENT, DIGEST, decision)
                    expected = {'error': MESSAGE}
                    if kind == 'not_submitted':
                        expected.update(delivery='not_submitted', request_id=IDENT)
                        if decision and decision.get('kind') == 'relay':
                            expected['agent'] = AGENT
                    self.assertEqual(projected.result, expected)
                    self.assertEqual(decision, frozen)

    def test_unbound_refusal_cannot_construct_a_business_error_or_compensation_result(self):
        for kind in ('generic', 'not_submitted'):
            for field, wrong in (('request_id', str(uuid.UUID(int=2))), ('hash', 'cd' * 32)):
                with self.subTest(kind=kind, field=field):
                    value = receipt('refused', kind=kind); value[field] = wrong
                    with patch.object(host_module, 'MessagingError', side_effect=AssertionError('Unbound refusal projected a business error.')), \
                            patch.object(host_module, 'MessageNotSubmitted', side_effect=AssertionError('Unbound refusal projected compensation.')):
                        with self.assertRaises(ProtocolError):
                            host_module.project_receipt(value, IDENT, DIGEST,
                                                        {'kind': 'relay', 'agent': AGENT})

    def test_validation_and_projection_have_no_sql_or_host_compensation_side_effect(self):
        with patch.object(host_module.sqlite3, 'connect', side_effect=AssertionError('Receipt boundary opened a database.')), \
                patch.object(host_module.HostAdmissions, '_writer', side_effect=AssertionError('Receipt boundary entered a host writer.')), \
                patch.object(host_module.HostAdmissions, '_restore', side_effect=AssertionError('Receipt boundary compensated a source.')):
            for value in (receipt(), receipt('admitted_but_pruned'), receipt('refused'),
                          receipt('refused', kind='not_submitted')):
                before = copy.deepcopy(value)
                self.assertEqual(host_module.validate_receipt(value, IDENT, DIGEST), before)
                self.assertIsInstance(host_module.project_receipt(value, IDENT, DIGEST), host_module.ReceiptProjection)
                self.assertEqual(value, before)
            self.rejected(None)
            bad = receipt('refused'); bad['hash'] = 'cd' * 32
            self.rejected(bad)


if __name__ == '__main__':
    unittest.main()
