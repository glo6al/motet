"""Real provider and progress callers keep their named storage routes and locks."""
from contextlib import contextmanager, ExitStack
import importlib.util
from pathlib import Path
import sys
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'src'))
import test_antigravity_messages as antigravity_fixture
import test_codex_transcript as codex_fixture
from duplum import delivery_records, peer_progress

_progress_spec = importlib.util.spec_from_file_location('_provider_progress_fixture', Path(__file__).with_name('test_common_record_writes.py'))
progress_fixture = importlib.util.module_from_spec(_progress_spec)
sys.modules[_progress_spec.name] = progress_fixture
_progress_spec.loader.exec_module(progress_fixture)


@contextmanager
def fixture(kind):
    if getattr(kind, '__unittest_skip__', False):
        raise unittest.SkipTest(kind.__unittest_skip_why__)
    value = kind(methodName='runTest')
    value.setUp()
    try:
        yield value
    finally:
        try:
            value.tearDown()
        finally:
            value.doCleanups()


class ProviderRouteCases(unittest.TestCase):
    def test_real_antigravity_peer_claim_and_report_use_named_operations_inside_the_existing_writer(self):
        names = ('antigravity_peer_claim', 'antigravity_launch', 'antigravity_insert_claim',
                 'antigravity_claim_result', 'antigravity_record_result')
        with fixture(antigravity_fixture.AntigravityMessagesTests) as current:
            seen = []
            with ExitStack() as stack:
                for name in names:
                    original = getattr(delivery_records.DeliveryRecords, name)
                    def call(view, *args, original=original, name=name):
                        self.assertIs(view.db, current.store.db)
                        self.assertTrue(current.store.lock._is_owned())
                        self.assertTrue(current.store.db.in_transaction)
                        seen.append(name)
                        return original(view, *args)
                    stack.enter_context(patch.object(delivery_records.DeliveryRecords, name, call))
                current.test_bridge_send_helper_claim_and_native_capture_publish_the_same_reply()
            self.assertEqual(seen[:5], list(names))
            self.assertTrue(set(names) <= set(seen))

    def test_real_retained_codex_envelope_uses_the_named_legacy_or_shared_record_reads(self):
        for version in (1, 2):
            with self.subTest(version=version), fixture(codex_fixture.TranscriptTests) as current:
                current.retain_previous_worker_binding(version=version)
                names = ('codex_shared_client', 'shared_envelope_key') if version == 2 else ('codex_legacy_envelope',)
                seen = []
                with ExitStack() as stack:
                    for name in names:
                        original = getattr(delivery_records.DeliveryRecords, name)
                        def read(view, *args, original=original, name=name):
                            self.assertIs(view.db, current.store.db)
                            self.assertTrue(current.store.lock._is_owned())
                            seen.append(name)
                            return original(view, *args)
                        stack.enter_context(patch.object(delivery_records.DeliveryRecords, name, read))
                    answer = current.store.codex._previous_codex_envelope(
                        current.row, str(current.old), current.old.stat(), str(current.root))
                self.assertEqual(answer, current.row['envelope'])
                self.assertEqual(seen, list(names))

    def test_real_progress_success_and_failure_keep_savepoint_order_and_outer_transaction(self):
        for outer in (False, True):
            for invalid in (False, True):
                with self.subTest(outer=outer, invalid=invalid), fixture(progress_fixture.HostWriteCases) as current:
                    row = current.progress_row()
                    if invalid:
                        row = dict(row, created=row['created'] + 1)
                    db, seen = current.store.db, []
                    if outer:
                        db.execute('BEGIN')
                    with ExitStack() as stack:
                        for name in ('progress_savepoint', 'progress_release', 'progress_rollback'):
                            original = getattr(delivery_records.DeliveryRecords, name)
                            def call(view, *args, original=original, name=name):
                                self.assertIs(view.db, db)
                                self.assertTrue(current.store.lock._is_owned())
                                seen.append((name, db.in_transaction))
                                return original(view, *args)
                            stack.enter_context(patch.object(delivery_records.DeliveryRecords, name, call))
                        outcome = peer_progress.ensure(current.store.bridge_host, row)
                    self.assertIs(outcome, not invalid)
                    expected = [('progress_savepoint', outer)]
                    if invalid:
                        expected.append(('progress_rollback', True))
                    expected.append(('progress_release', True))
                    self.assertEqual(seen, expected)
                    self.assertIs(db.in_transaction, outer)
                    db.rollback()


if __name__ == '__main__':
    unittest.main()
