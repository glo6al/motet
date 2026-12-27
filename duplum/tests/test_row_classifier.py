"""Pure classification checks; real transport row builders live in host tests."""
import json
import unittest
from unittest.mock import patch
import uuid

from duplum import row_classifier as classifier


class ClassifierTests(unittest.TestCase):
    def test_payload_uncertainty_precedes_json_and_attachments(self):
        for verdict in (2, None, False, True, '0', -1, 3):
            with self.subTest(verdict=verdict):
                self.assertEqual(classifier.classify_row('not-a-row', 'not-json', payload_state=verdict),
                                 classifier.Classification('refuse', 'payload_uncertain'))

    def test_marker_fact_preserves_an_opaque_attachment_before_parsing(self):
        self.assertEqual(classifier.classify_row('not-a-row', 'opaque protected payload', payload_state=1),
                         classifier.Classification('attachment', None))

    def test_clear_unreadable_text_never_becomes_an_empty_legacy_row(self):
        for text in ('{', b'{}', '{"request_id":1,"request_id":2}', '{"created":NaN}'):
            with self.subTest(text=text):
                self.assertEqual(classifier.classify_row(str(uuid.uuid4()), text, payload_state=0),
                                 classifier.Classification('refuse', 'unreadable'))

    def test_clear_json_requires_an_object_with_its_exact_stored_id(self):
        identity = str(uuid.uuid4())
        for stored_id, text in ((identity, '[]'), (identity, '{}'), ('bad', json.dumps({'request_id': identity})),
                                (identity, json.dumps({'request_id': str(uuid.uuid4())}))):
            with self.subTest(stored_id=stored_id, text=text):
                self.assertEqual(classifier.classify_row(stored_id, text, payload_state=0),
                                 classifier.Classification('refuse', 'invalid_row'))

    def test_classification_has_no_file_or_database_side_effect(self):
        with patch('builtins.open', side_effect=AssertionError('classification opened a file')):
            self.assertEqual(classifier.classify_row('opaque', 'opaque', payload_state=1),
                             classifier.Classification('attachment', None))
            self.assertEqual(classifier.classify_row('opaque', '{}', payload_state=0),
                             classifier.Classification('refuse', 'invalid_row'))

    def test_results_are_immutable_and_refusal_vocabulary_is_bounded(self):
        result = classifier.classify_row('opaque', '{}', payload_state=0)
        with self.assertRaises(AttributeError):
            result.kind = 'legacy'
        self.assertEqual(result._fields, ('kind', 'reason'))
        self.assertEqual(classifier.REFUSALS, frozenset({'payload_uncertain', 'unreadable', 'invalid_row',
            'unknown_fields', 'invalid_peer', 'peer_without_admission', 'conflicting_shape', 'unrecognized_shape'}))


if __name__ == '__main__':
    unittest.main()
