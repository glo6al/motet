"""Direct owner-shape rules, using only disposable real-builder records."""
import json
from pathlib import Path
import sys
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parent))
import test_duplum_row_shapes as shapes


class RequiredRuleTests(unittest.TestCase):
    def refuse_written_text(self, helper, store, identity, text, *, admitted=False):
        with store.db:
            store.db.execute('UPDATE requests SET data=? WHERE id=?', (text, identity))
        try:
            _, state, admission = helper.facts(store, identity)
            self.assertEqual(state, 0, 'The real payload predicate must reach the shape rule.')
            if admitted:
                self.assertIsNotNone(admission)
            else:
                self.assertIsNone(admission)
            helper.check(store, identity, 'refuse', 'invalid_row')
        finally:
            with store.db:
                store.db.execute('DELETE FROM requests WHERE id=?', (identity,))

    def refuse_changed(self, helper, store, identity, change, reason):
        raw = helper.facts(store, identity)[0]
        row = json.loads(raw)
        change(row)
        with store.db:
            store.db.execute('UPDATE requests SET data=? WHERE id=?', (json.dumps(row), identity))
        try:
            _, state, admission = helper.facts(store, identity)
            self.assertEqual(state, 0, 'The real guard must leave this ordinary row clear.')
            self.assertIsNone(admission, 'The owner rule must decide this row.')
            helper.check(store, identity, 'refuse', reason)
        finally:
            # Do not let a later builder enumerate an intentionally damaged row.
            with store.db:
                store.db.execute('DELETE FROM requests WHERE id=?', (identity,))

    def test_claude_owner_requires_enrollment_project_and_envelope(self):
        for field in ('mod_enrollment', 'mod_project', 'envelope'):
            with self.subTest(field=field), shapes.fixture(shapes.RowShapeTests) as helper:
                identity, *_ = helper.claude()
                helper.check(helper.store, identity, 'owner_claude')
                self.refuse_changed(helper, helper.store, identity, lambda row: row.pop(field), 'invalid_row')

    def test_antigravity_owner_requires_identity_project_and_envelope(self):
        for field in ('path', 'device', 'inode', 'ag_identity', 'target_project', 'envelope'):
            with self.subTest(field=field), shapes.fixture(shapes.RowShapeTests) as helper, \
                    shapes.fixture(shapes.antigravity_fixture.AntigravityMessagesTests) as current:
                identity = current.queue()
                helper.check(current.store, identity, 'owner_antigravity')
                self.refuse_changed(helper, current.store, identity, lambda row: row.pop(field), 'invalid_row')

    def test_retained_legacy_owner_requires_its_envelope(self):
        with shapes.fixture(shapes.RowShapeTests) as helper:
            identity = shapes.uid()
            # No live producer remains; use the existing documented retained form.
            helper.store._save(helper.retained_channel(identity))
            helper.check(helper.store, identity, 'legacy')
            self.refuse_changed(helper, helper.store, identity, lambda row: row.pop('envelope'), 'invalid_row')

    def test_unsent_receipt_requires_failed_state(self):
        with shapes.fixture(shapes.RowShapeTests) as helper:
            identity = helper.failed_receipt()
            helper.check(helper.store, identity, 'unsent')
            self.refuse_changed(helper, helper.store, identity,
                                lambda row: row.update(state='sending'), 'unrecognized_shape')

    def test_unsent_receipt_requires_no_launch(self):
        with shapes.fixture(shapes.RowShapeTests) as helper:
            identity = helper.failed_receipt()
            helper.check(helper.store, identity, 'unsent')
            self.refuse_changed(helper, helper.store, identity,
                                lambda row: row.update(launched=True), 'unrecognized_shape')

    def test_owner_origin_must_be_absent_or_owner(self):
        with shapes.fixture(shapes.RowShapeTests) as helper:
            identity = helper.failed_receipt()
            helper.check(helper.store, identity, 'unsent')
            self.refuse_changed(helper, helper.store, identity,
                                lambda row: row.update(origin='other'), 'invalid_row')

    def test_owner_author_must_be_owner_or_motet(self):
        with shapes.fixture(shapes.RowShapeTests) as helper:
            identity = helper.failed_receipt()
            helper.check(helper.store, identity, 'unsent')
            self.refuse_changed(helper, helper.store, identity,
                                lambda row: row.update(author='other'), 'invalid_row')

    def test_claude_owner_requires_the_plugin_transport(self):
        for absent in (True, False):
            with self.subTest(absent=absent), shapes.fixture(shapes.RowShapeTests) as helper:
                identity, *_ = helper.claude()
                helper.check(helper.store, identity, 'owner_claude')
                def change(row):
                    if absent:
                        row.pop('transport')
                    else:
                        row['transport'] = 'other'
                self.refuse_changed(helper, helper.store, identity, change, 'unrecognized_shape')

    def test_null_stored_peer_identity_cannot_match_a_missing_payload_identity(self):
        with shapes.fixture(shapes.RowShapeTests) as helper, \
                shapes.fixture(shapes.peer_fixture.PeerTests) as current:
            current.send()
            identity = current.row()['request_id']
            raw, state, admission = helper.facts(current.store, identity)
            helper.check(current.store, identity, 'peer')
            row = json.loads(raw)
            row.pop('request_id')
            damaged = json.dumps(row)
            predicate = shapes.guards.bind_uninstalled_payload_state(current.store.db)('data')
            state, = current.store.db.execute('SELECT ' + predicate + ' FROM (SELECT ? AS data)',
                                             (damaged,)).fetchone()
            self.assertEqual(state, 0)
            # These damaged function inputs are not asserted to be a normal
            # host admission: the immutable facts come from the real builder.
            result = shapes.classifier.classify_row(None, damaged,
                payload_state=state, admission=admission)
            self.assertEqual(result, shapes.classifier.Classification('refuse', 'invalid_row'))

    @unittest.skipUnless(shapes.messaging.codex_records_checkable(),
                         'The real Codex row builder needs native transcript identity checks.')
    def test_legacy_codex_without_envelope_is_a_needs_recovery_refusal(self):
        with shapes.fixture(shapes.RowShapeTests) as helper:
            identity = helper.codex()
            row = helper.check(helper.store, identity, 'owner_codex')
            row.pop('envelope')
            # Delivery still has its upgrade fallback; migration intentionally
            # refuses this older retained shape instead of inventing a new rule.
            self.assertEqual(shapes.messaging.outgoing_message(row),
                             shapes.messaging.envelope(identity, row['question'], version=1))
            self.refuse_changed(helper, helper.store, identity,
                                lambda value: value.pop('envelope'), 'invalid_row')

    def test_created_boolean_is_not_a_numeric_timestamp(self):
        with shapes.fixture(shapes.RowShapeTests) as helper:
            identity = helper.failed_receipt()
            helper.check(helper.store, identity, 'unsent')
            self.refuse_changed(helper, helper.store, identity,
                                lambda row: row.update(created=True), 'invalid_row')

    def test_created_numeric_overflow_is_not_a_finite_timestamp(self):
        with shapes.fixture(shapes.RowShapeTests) as helper:
            identity = helper.failed_receipt()
            row = helper.check(helper.store, identity, 'unsent')
            row['created'] = 0
            text = json.dumps(row)
            self.assertEqual(text.count('"created": 0'), 1)
            # 1e400 is valid JSON and decodes to infinity without entering the
            # parser's NaN/Infinity-token refusal, so _time decides this case.
            text = text.replace('"created": 0', '"created": 1e400', 1)
            self.refuse_written_text(helper, helper.store, identity, text)

    def test_question_with_a_nul_is_refused_after_the_payload_check(self):
        with shapes.fixture(shapes.RowShapeTests) as helper:
            identity = helper.failed_receipt()
            helper.check(helper.store, identity, 'unsent')
            self.refuse_changed(helper, helper.store, identity,
                                lambda row: row.update(question=row['question'] + '\x00'), 'invalid_row')

    def test_admitted_peer_target_identity_must_keep_its_pin_shape(self):
        with shapes.fixture(shapes.RowShapeTests) as helper, \
                shapes.fixture(shapes.shared_fixture.SharedTests) as current:
            client_id = shapes.uid()
            current.send(rid=client_id)
            identity = current.row(client_id)['request_id']
            row = helper.check(current.store, identity, 'peer')
            self.assertIn('target_identity', row)
            row['target_identity'] = {}
            self.refuse_written_text(helper, current.store, identity, json.dumps(row), admitted=True)

    def test_antigravity_identity_must_keep_its_pin_shape(self):
        with shapes.fixture(shapes.RowShapeTests) as helper, \
                shapes.fixture(shapes.antigravity_fixture.AntigravityMessagesTests) as current:
            identity = current.queue()
            row = helper.check(current.store, identity, 'owner_antigravity')
            self.assertIn('ag_identity', row)
            self.refuse_changed(helper, current.store, identity,
                                lambda value: value.update(ag_identity={}), 'invalid_row')


if __name__ == '__main__':
    unittest.main()
