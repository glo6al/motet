"""Direct owner-shape rules, using only disposable real-builder records."""
import json
from pathlib import Path
import sys
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parent))
import test_duplum_row_shapes as shapes


class RequiredRuleTests(unittest.TestCase):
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


if __name__ == '__main__':
    unittest.main()
