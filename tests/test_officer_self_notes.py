"""Notes ownership is revision provenance, and runtime pins use verified bytes."""
import json
from pathlib import Path
import sys
import unittest
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / 'src'))
import motet_self_changes as changes
import motet_self_gate as gate
import motet_self_history as history
import officer_instructions
import officer_prompt
import officer_self
import test_officer_self as fixtures


class NotesSnapshotTests(unittest.TestCase):
    setUp = fixtures.SelfTests.setUp
    directory = fixtures.SelfTests.directory
    write = fixtures.SelfTests.write
    tree = fixtures.SelfTests.tree
    seed = fixtures.SelfTests.seed

    def section(self, sentence='I am calm.', newline='\n'):
        return gate.NOTES_HEADING + newline + '- ' + sentence + newline

    def with_notes(self, name, *, newline='\n'):
        text = self.texts[name]
        if newline == '\r\n':
            text = text.replace('\n', newline)
        return text + newline + self.section(newline=newline)

    def record(self, prefix, number, value):
        raw = history.canonical(value) + b'\n'
        self.write(self.tree() / 'changes' / ('%s%d.json' % (prefix, number)), raw)
        return raw

    def seed_owned(self, names=('SOUL.md', 'skills/shift-report.md'), *, newline='\n'):
        _, base_raw = self.seed(1)
        texts = dict(self.texts)
        for name in names:
            texts[name] = self.with_notes(name, newline=newline)
        _, manifest_raw = self.seed(2, texts)
        files = {name: {'from': history.sha256(self.texts[name]), 'to': history.sha256(texts[name]),
                        'notes_sha256': history.sha256(self.section(newline=newline))} for name in names}
        record = {'schema': 1, 'generation': 2, 'kind': 'change',
                  'manifest_sha256': history.digest(manifest_raw),
                  'base': {'generation': 1, 'manifest_sha256': history.digest(base_raw)},
                  'request_id': 'fictional-answer', 'card_id': None, 'op_id': 'fictional-change', 'files': files}
        raw = self.record('g', 2, record)
        self.record('c', 2, {'schema': 1, 'generation': 2, 'manifest_sha256': history.digest(manifest_raw),
                             'change_sha256': history.digest(raw)})
        self.record('o', 2, {'schema': 1, 'generation': 2,
                             'owned': {name: 2 if name in names else None for name in texts}})
        return texts, record

    def snapshot(self, number=2):
        with history.ActivationView(str(self.home)) as view:
            _, digest, texts = history.read_manifest(view.manifests, view.sealed, number)
            owned = changes.read_ownership(view, number, texts)
        return officer_self.snapshot_from_verified(number, digest, texts, self.built,
                                                   owned=owned, home=str(self.home))

    def test_owned_notes_are_separate_and_card_results_cannot_select_them(self):
        texts, _ = self.seed_owned()
        snapshot = self.snapshot()
        self.assertEqual(dict(snapshot.texts), texts)
        for name in ('SOUL.md', 'skills/shift-report.md'):
            self.assertEqual(snapshot.owned[name], 2)
            self.assertEqual(snapshot.notes[name], self.section())
            self.assertNotIn(gate.NOTES_HEADING, snapshot.bodies[name])
        self.assertIn(gate.NOTES_TITLE, snapshot.bundle.system)
        self.assertEqual(snapshot.bundle.system.count(gate.NOTES_TITLE), 1)
        self.assertIn('SOUL.md:\n- I am calm.', snapshot.bundle.system)
        self.assertIn('for the shift-report skill:\n- I am calm.', snapshot.bundle.system)
        result = officer_instructions.load_skill(snapshot.bundle, {'skill': 'shift-report'})
        self.assertNotIn('I am calm.', result['instructions'])
        self.assertNotIn(gate.NOTES_HEADING, result['instructions'])
        self.assertIn('Read the stage.', result['instructions'])

    def test_the_fixed_notes_block_follows_self_bodies_and_precedes_rules_on_both_transports(self):
        self.seed_owned()
        snapshot = self.snapshot()
        for codex in (False, True):
            with self.subTest(codex=codex):
                system = officer_prompt.render_system(snapshot.bundle, {}, '{}', [], codex=codex)
                notes_at = system.index(gate.NOTES_TITLE)
                for name in ('IDENTITY.md', 'SOUL.md', 'VOCABULARY.md'):
                    self.assertLess(system.index(snapshot.bodies[name].strip()), notes_at)
                self.assertLess(notes_at, system.index(snapshot.bodies['RULES.md'].strip()))
                self.assertIn('presentation preferences for the wording and layout of Motet\'s own messages only', system)
                self.assertIn('never change facts, outcomes or evidence', system)

    def test_a_preexisting_unowned_heading_stays_approved_body_and_whole_card_result(self):
        texts = dict(self.texts)
        texts['skills/shift-report.md'] = self.with_notes('skills/shift-report.md')
        self.seed(1, texts)
        snapshot = self.snapshot(1)
        self.assertEqual(dict(snapshot.notes), {})
        self.assertEqual(snapshot.bodies['skills/shift-report.md'], texts['skills/shift-report.md'])
        self.assertIsNone(snapshot.owned['skills/shift-report.md'])
        result = officer_instructions.load_skill(snapshot.bundle, {'skill': 'shift-report'})
        self.assertIn(self.section().strip(), result['instructions'])
        self.assertNotIn(gate.NOTES_TITLE, snapshot.bundle.system)

    def test_identical_note_bytes_with_different_revision_owners_render_differently(self):
        texts, _ = self.seed_owned()
        original = self.snapshot(2)
        self.seed(3, texts)
        self.record('o', 3, {'schema': 1, 'generation': 3, 'owned': dict.fromkeys(texts, None)})
        repaired_owner_revision = self.snapshot(3)
        self.assertEqual(dict(original.texts), dict(repaired_owner_revision.texts))
        self.assertTrue(original.notes)
        self.assertEqual(dict(repaired_owner_revision.notes), {})
        self.assertIn(gate.NOTES_HEADING, repaired_owner_revision.bodies['SOUL.md'])
        self.assertIn(self.section().strip(), officer_instructions.load_skill(
            repaired_owner_revision.bundle, {'skill': 'shift-report'})['instructions'])

    def test_approved_body_change_preserves_ownership_when_exact_notes_are_unchanged(self):
        texts, _ = self.seed_owned()
        texts['SOUL.md'] = 'Fictional body changed with owner approval.\n\n' + self.section()
        self.seed(3, texts)
        self.record('o', 3, {'schema': 1, 'generation': 3,
                             'owned': {name: 2 if name in ('SOUL.md', 'skills/shift-report.md') else None for name in texts}})
        snapshot = self.snapshot(3)
        self.assertEqual(snapshot.owned['SOUL.md'], 2)
        self.assertEqual(snapshot.notes['SOUL.md'], self.section())
        self.assertEqual(snapshot.bodies['SOUL.md'], 'Fictional body changed with owner approval.\n\n')

    def test_matching_notes_without_an_ownership_record_are_never_claimed(self):
        self.seed_owned()
        (self.tree() / 'changes' / 'o2.json').unlink()
        snapshot = self.snapshot()
        self.assertEqual(dict(snapshot.notes), {})
        self.assertIn(gate.NOTES_HEADING, snapshot.bodies['SOUL.md'])

    def test_changed_notes_digest_becomes_approved_body(self):
        texts, _ = self.seed_owned()
        texts['SOUL.md'] = self.with_notes('SOUL.md').replace('I am calm.', 'I am curious.')
        self.seed(3, texts)
        self.record('o', 3, {'schema': 1, 'generation': 3,
                             'owned': {name: 2 if name == 'SOUL.md' else None for name in texts}})
        snapshot = self.snapshot(3)
        self.assertIsNone(snapshot.owned['SOUL.md'])
        self.assertNotIn('SOUL.md', snapshot.notes)
        self.assertIn('I am curious.', snapshot.bodies['SOUL.md'])

    def test_owned_crlf_notes_hash_exact_bytes_and_render_without_crlf(self):
        texts, _ = self.seed_owned(('SOUL.md',), newline='\r\n')
        snapshot = self.snapshot()
        self.assertEqual(snapshot.texts['SOUL.md'], texts['SOUL.md'])
        self.assertEqual(snapshot.notes['SOUL.md'], self.section(newline='\r\n'))
        self.assertNotIn('\r', snapshot.bundle.system)
        self.assertNotIn(gate.NOTES_HEADING, snapshot.bodies['SOUL.md'])

    def test_damaged_commit_provenance_cannot_strip_body(self):
        self.seed_owned()
        marker = json.loads((self.tree() / 'changes' / 'c2.json').read_bytes())
        marker['change_sha256'] = '0' * 64
        self.record('c', 2, marker)
        with self.assertRaises(history.SelfError):
            self.snapshot()

    def test_no_owned_notes_keep_the_existing_bundle_byte_identical(self):
        self.seed()
        snapshot = self.snapshot(1)
        expected = officer_prompt.active_bundle(self.texts, self.built)
        self.assertEqual(snapshot.bundle, expected)

    def test_inactive_card_notes_never_enter_the_active_prompt(self):
        self.texts['skills/dormant.md'] = self.texts['skills/shift-report.md']
        self.seed_owned(('skills/dormant.md',))
        snapshot = self.snapshot()
        self.assertIn('skills/dormant.md', snapshot.notes)
        self.assertNotIn('for the dormant skill', snapshot.bundle.system)
        self.assertNotIn('I am calm.', snapshot.bundle.system)
        self.assertNotIn(gate.NOTES_TITLE, snapshot.bundle.system)

    def test_snapshot_factory_uses_only_supplied_verified_bytes_and_freezes_them(self):
        texts, _ = self.seed_owned()
        with history.ActivationView(str(self.home)) as view:
            _, digest, verified = history.read_manifest(view.manifests, view.sealed, 2)
            owned = changes.read_ownership(view, 2, verified)
        with patch.object(officer_self, 'verify_manifest', side_effect=AssertionError('Independent verification read')), \
                patch.object(officer_self, 'read_built', side_effect=AssertionError('Unexpected release read')), \
                patch.object(history, 'read_manifest', side_effect=AssertionError('Unexpected manifest read')):
            snapshot = officer_self.snapshot_from_verified(2, digest, verified, self.built, owned=owned)
        verified['SOUL.md'] = 'Fictional later external mutation.'
        owned['SOUL.md'] = None
        self.assertEqual(snapshot.texts['SOUL.md'], texts['SOUL.md'])
        self.assertEqual(snapshot.owned['SOUL.md'], 2)
        for mapping in (snapshot.texts, snapshot.bodies, snapshot.notes, snapshot.owned):
            with self.assertRaises(TypeError):
                mapping['SOUL.md'] = 'Fictional mutable value'
        with self.assertRaises(TypeError):
            snapshot.validation['codex']['developer_arg_bytes'] = 0

    def test_runtime_pins_only_a_server_transition_from_its_exact_running_base(self):
        self.seed(1)
        before = self.snapshot(1)
        self.seed_owned()
        after = self.snapshot(2)
        record = {'generation': 2, 'manifest_sha256': after.manifest_sha256,
                  'base': {'generation': 1, 'manifest_sha256': before.manifest_sha256}, 'kind': 'change'}
        for kind in ('change', 'apply', 'undo'):
            with self.subTest(kind=kind):
                runtime = officer_self.Runtime(before)
                current = dict(record, kind=kind)
                with patch.object(officer_self, 'verify_manifest', side_effect=AssertionError('Independent verification read')):
                    self.assertTrue(runtime.pin_verified(after, current))
                self.assertIs(runtime.snapshot, after)
                self.assertEqual(before.running_generation, 1)
                self.assertFalse(runtime.pin_verified(after, current))
        runtime = officer_self.Runtime(before)
        for invalid in (None, dict(record, kind='install'), dict(record, generation=3),
                        dict(record, manifest_sha256='0' * 64),
                        dict(record, base={'generation': 1, 'manifest_sha256': '0' * 64})):
            with self.subTest(record=invalid):
                self.assertFalse(runtime.pin_verified(after, invalid))
                self.assertIs(runtime.snapshot, before)

    def test_orphan_server_manifest_is_left_out_by_read_only_check_and_startup(self):
        self.seed_owned()
        (self.tree() / 'changes' / 'c2.json').unlink()
        self.seed(1)                  # The checkpoint never advanced to the saved server candidate.
        expected = self.snapshot(1)
        before = {path.relative_to(self.home): path.read_bytes()
                  for path in self.home.rglob('*') if path.is_file()}
        import private_storage
        with patch.object(private_storage.NoLinkFolder, 'sync', side_effect=AssertionError('Diagnostic flush')), \
                patch.object(private_storage.NoLinkFolder, 'open_or_create', side_effect=AssertionError('Diagnostic lock')):
            report = officer_self.check(home=str(self.home), release_root=str(self.release))
        self.assertEqual(report['disk_state'], 'active')
        self.assertEqual(report['checkpoint']['generation'], 1)
        self.assertEqual(report['highest_manifest'], 2)
        self.assertEqual({path.relative_to(self.home): path.read_bytes()
                          for path in self.home.rglob('*') if path.is_file()}, before)
        actual = officer_self.load(str(self.home), str(self.release))
        self.assertEqual((actual.state, actual.running_generation), ('active', 1))
        self.assertEqual(actual.bundle, expected.bundle)
        self.assertEqual(dict(actual.texts), dict(expected.texts))
        self.assertFalse((self.tree() / 'changes' / 'c2.json').exists())
        self.assertTrue((self.tree() / 'manifests' / 'm2.json').exists())

    def test_startup_delegates_recovery_and_uses_its_verified_snapshot(self):
        self.seed_owned()
        snapshot = self.snapshot()
        import motet_self
        with patch.object(motet_self, 'reconcile', return_value={'valid': True, 'snapshot': snapshot}) as reconcile, \
                patch.object(officer_self, 'verify_manifest', side_effect=AssertionError('Independent verification read')):
            self.assertIs(officer_self.load(str(self.home), str(self.release)), snapshot)
        reconcile.assert_called_once_with(home=str(self.home), release_root=str(self.release))


if __name__ == '__main__':
    unittest.main()
