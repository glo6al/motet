"""An interrupted Apply stays reserved until activation recovery resolves it."""
import json
import os
import shutil
from pathlib import Path
import sys
import unittest
import uuid
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / 'src'))
import motet_self as writer
import motet_self_history as history
import officer_self_store as cards
import private_storage as storage
import test_officer_self_http as http_fixtures
from test_motet_self_failures import fictional_home


class ApplyOutcomeHttpTests(unittest.TestCase):
    setUp = http_fixtures.SelfHttpTests.setUp
    write_release = http_fixtures.SelfHttpTests.write_release
    plan = http_fixtures.SelfHttpTests.plan
    confirm = http_fixtures.SelfHttpTests.confirm
    install = http_fixtures.SelfHttpTests.install
    stop_server = http_fixtures.SelfHttpTests.stop_server
    request = http_fixtures.SelfHttpTests.request
    card = http_fixtures.SelfHttpTests.card
    action = http_fixtures.SelfHttpTests.action
    ask = http_fixtures.SelfHttpTests.ask

    def checkpoint(self):
        return json.loads((self.live / writer.CHECKPOINT).read_bytes())['generation']

    def test_marker_failure_after_durable_checkpoint_cannot_be_dismissed_then_recovers(self):
        self.marker_failure(False)

    def test_failure_after_marker_publication_stays_reserved_until_recovery(self):
        self.marker_failure(True)

    def test_typed_owner_approval_reports_postdurable_failure_as_unknown_and_recovers(self):
        self.marker_failure(False, typed=True)

    def marker_failure(self, marker_already_saved, *, typed=False):
        card, op = self.card(), str(uuid.uuid4())
        working = (self.root / 'RULES.md').read_bytes()
        original = writer._marker
        def fail(*args, **kwargs):
            if marker_already_saved:
                original(*args, **kwargs)
            raise history.SelfError('Fictional failure after durable checkpoint publication.')
        with patch.object(writer, '_marker', side_effect=fail):
            status, value = (self.ask('yes, please add', card, op=op) if typed else self.action(card, op=op))
        self.assertEqual((status, value), (503, {'error': cards.UNCONFIRMED}))
        self.assertEqual(self.store.get(card['id'])['status'], 'applying')
        self.assertEqual(self.service.snapshot.running_generation, 1)
        self.assertEqual(self.checkpoint(), 2)
        self.assertFalse(self.gate.in_flight)
        status, _ = self.action(card, 'dismiss')
        self.assertEqual(status, 409)
        self.assertEqual(self.store.get(card['id'])['status'], 'applying')
        self.service.recover()
        self.assertEqual(self.service.snapshot.running_generation, 2)
        self.assertEqual(self.service.snapshot.texts['RULES.md'], card['text'])
        self.assertEqual(self.store.get(card['id'])['status'], 'applied')
        self.assertTrue((self.root / '.history/changes/c2.json').exists())
        self.assertEqual(self.request('GET', '/officer/self')[1]['unseen'][0]['generation'], 2)
        replay = self.ask('yes, please add', card, op=op) if typed else self.action(card, op=op)
        self.assertEqual(replay[0], 200)
        self.assertEqual(self.checkpoint(), 2)
        self.assertEqual((self.root / 'RULES.md').read_bytes(), working)

    def test_pre_checkpoint_change_record_also_keeps_unknown_apply_reserved(self):
        card = self.card()
        publish = writer._publish
        def fail(parent, name, *args, **kwargs):
            result = publish(parent, name, *args, **kwargs)
            if name == 'g2.json':
                raise history.SelfError('Fictional failure after saving the operation record.')
            return result
        with patch.object(writer, '_publish', side_effect=fail):
            self.assertEqual(self.action(card), (503, {'error': cards.UNCONFIRMED}))
        self.assertEqual(self.checkpoint(), 1)
        self.assertEqual(self.store.get(card['id'])['status'], 'applying')
        self.assertEqual(self.action(card, 'dismiss')[0], 409)
        self.service.recover()
        self.assertEqual(self.service.snapshot.running_generation, 1)
        self.assertEqual(self.store.get(card['id'])['status'], 'open')
        self.assertEqual(self.action(card, 'dismiss')[0], 200)

    @unittest.skipIf(os.name == 'nt', 'Windows held folder handles prevent this POSIX replacement fixture')
    def test_moved_self_cannot_exonerate_original_publication_using_a_clean_replacement(self):
        self.moved_publication('self')

    @unittest.skipIf(os.name == 'nt', 'Windows held folder handles prevent this POSIX replacement fixture')
    def test_moved_live_state_cannot_exonerate_original_publication_using_a_clean_replacement(self):
        self.moved_publication('live')

    def moved_publication(self, part):
        card = self.card()
        target = self.root if part == 'self' else self.live
        replacement = target.with_name('fictional-clean-replacement')
        moved = target.with_name('fictional-published-state')
        shutil.copytree(target, replacement)
        old_checkpoint = (self.live / writer.CHECKPOINT).read_bytes()
        replacement_before = {path.relative_to(replacement): (path.read_bytes(), path.stat().st_mtime_ns)
                              for path in replacement.rglob('*') if path.is_file()}
        saved_checkpoint = []
        def fail(*args, **kwargs):
            saved_checkpoint.append((self.live / writer.CHECKPOINT).read_bytes())
            target.rename(moved)
            replacement.rename(target)
            if part == 'self':
                (self.live / writer.CHECKPOINT).write_bytes(old_checkpoint)
            raise history.SelfError('Fictional post-publication path replacement.')
        try:
            with patch.object(writer, '_marker', side_effect=fail):
                status, value = self.action(card)
            self.assertEqual((status, value), (503, {'error': cards.UNCONFIRMED}))
            # Read the original SQLite connection: a moved live pathname is
            # intentionally unavailable to the store's public path guards.
            row = self.store.db.execute('SELECT status FROM cards WHERE id=?', (card['id'],)).fetchone()
            self.assertEqual(row[0], 'applying')
            self.assertEqual({path.relative_to(target): (path.read_bytes(), path.stat().st_mtime_ns)
                              for path in target.rglob('*') if path.is_file()}, replacement_before)
            self.assertTrue((moved / '.history/changes/g2.json').exists() if part == 'self'
                            else (moved / 'motet-self/.history/changes/g2.json').exists())
            self.assertEqual(self.service.snapshot.running_generation, 1)
            self.assertFalse(self.gate.in_flight)
        finally:
            if moved.exists():
                shutil.rmtree(target)
                moved.rename(target)
                if part == 'self':
                    (self.live / writer.CHECKPOINT).write_bytes(saved_checkpoint[0])
        self.service.recover()
        self.assertEqual(self.service.snapshot.running_generation, 2)
        self.assertEqual(self.store.get(card['id'])['status'], 'applied')

    @unittest.skipIf(os.name == 'nt', 'Windows held folder handles prevent this POSIX replacement fixture')
    def test_moved_changes_directory_cannot_hide_the_saved_operation_record(self):
        card = self.card()
        target = self.root / '.history/changes'
        replacement = target.with_name('fictional-clean-changes')
        moved = target.with_name('fictional-published-changes')
        shutil.copytree(target, replacement)
        before = {path.name: (path.read_bytes(), path.stat().st_mtime_ns)
                  for path in replacement.iterdir() if path.is_file()}
        publish = writer._publish
        def fail(parent, name, *args, **kwargs):
            result = publish(parent, name, *args, **kwargs)
            if name == 'g2.json':
                target.rename(moved)
                replacement.rename(target)
            return result
        try:
            with patch.object(writer, '_publish', side_effect=fail):
                self.assertEqual(self.action(card), (503, {'error': cards.UNCONFIRMED}))
            self.assertEqual(self.store.get(card['id'])['status'], 'applying')
            self.assertTrue((moved / 'g2.json').exists())
            self.assertEqual({path.name: (path.read_bytes(), path.stat().st_mtime_ns)
                              for path in target.iterdir() if path.is_file()}, before)
            self.assertEqual(self.checkpoint(), 1)
        finally:
            if moved.exists():
                shutil.rmtree(target)
                moved.rename(target)
        self.service.recover()
        self.assertEqual(self.service.snapshot.running_generation, 1)
        self.assertEqual(self.store.get(card['id'])['status'], 'open')

    def test_proven_prepublication_refusal_reopens_under_both_writer_locks(self):
        card = self.card()
        original_proof = writer.publication_absent
        checked = []
        def proof(*args, **kwargs):
            for path in (self.live / writer.LOCK, self.root / '.history/.lock'):
                descriptor = storage.open_lock_file(str(path))
                try:
                    self.assertFalse(storage.try_lock(descriptor), 'Publication proof ran after writer unlock')
                finally:
                    storage.close_lock(descriptor)
            result = original_proof(*args, **kwargs)
            checked.append(result)
            return result
        def fail(*args, **kwargs):
            raise history.SelfError('Fictional refusal before the first publication.')
        with patch.object(writer, '_publish', side_effect=fail), \
                patch.object(writer, 'publication_absent', side_effect=proof):
            status, value = self.action(card)
        self.assertEqual(status, 409)
        self.assertEqual(value['error'], 'Fictional refusal before the first publication.')
        self.assertEqual(checked, [True])
        self.assertEqual(self.store.get(card['id'])['status'], 'open')
        self.assertEqual(self.checkpoint(), 1)
        self.assertFalse(self.gate.in_flight)
        self.assertEqual(self.action(card)[0], 200)

    def test_unreadable_absence_proof_does_not_turn_a_failure_into_a_refusal(self):
        card = self.card()
        with patch.object(writer, '_publish', side_effect=history.SelfError('Fictional prepublication failure.')), \
                patch.object(writer, 'publication_absent', side_effect=OSError('Fictional unreadable evidence')):
            self.assertEqual(self.action(card), (503, {'error': cards.UNCONFIRMED}))
        self.assertEqual(self.store.get(card['id'])['status'], 'applying')
        self.assertEqual(self.action(card, 'dismiss')[0], 409)
        self.service.recover()
        self.assertEqual(self.store.get(card['id'])['status'], 'open')
        self.assertEqual(self.service.snapshot.running_generation, 1)


class AbsenceProofTests(unittest.TestCase):
    def test_absence_check_is_read_only_and_never_reacquires_writer(self):
        with fictional_home() as case:
            case.install()
            base = case.activation()
            with writer._writer(str(case.home)) as held, held[3].folder('changes', private=True, listing=True) as changes:
                before = case.tree()
                with patch.object(writer, '_writer', side_effect=AssertionError('Reacquired writer locks')):
                    self.assertTrue(writer.publication_absent('fictional-op', base, home=str(case.home), held=(*held, changes)))
                self.assertEqual(case.tree(), before)

    def test_missing_held_authority_never_proves_an_absence(self):
        with fictional_home() as case:
            case.install()
            self.assertFalse(writer.publication_absent('fictional-op', case.activation(), home=str(case.home)))
            with writer._writer(str(case.home)) as held:
                self.assertFalse(writer.publication_absent('fictional-op', case.activation(), home=str(case.home), held=held))

    def test_malformed_change_record_prevents_a_positive_absence_proof(self):
        with fictional_home() as case:
            case.install()
            path = case.root / '.history/changes/g7.json'
            descriptor = storage.create_private_file(str(path))
            os.write(descriptor, b'{fictional incomplete change')
            os.close(descriptor)
            with writer._writer(str(case.home)) as held, held[3].folder('changes', private=True, listing=True) as changes:
                self.assertFalse(writer.publication_absent('fictional-op', case.activation(), home=str(case.home), held=(*held, changes)))


if __name__ == '__main__':
    unittest.main()
