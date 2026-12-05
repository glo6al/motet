#!/usr/bin/env python3
"""Self publication and consent against fictional releases and temporary homes."""
import copy
import errno
import json
import os
from pathlib import Path
import stat
import sys
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / 'src'))
import motet_self as writer
import motet_self_history as history
import private_storage as storage

FILES = {'SOUL.md': 'Fictional soul.\n', 'RULES.md': 'Fictional rules.\n',
         'IDENTITY.md': 'Fictional identity.\n', 'VOCABULARY.md': 'Fictional vocabulary.\n',
         'ASKING_MOTET.md': 'Fictional help.\n',
         'skills/shift-report.md': 'Name: Shift report\nUse when: A fictional update is wanted.\nTools: room_snapshot\n\nRead the stage.\n'}
BUILT = 'Fictional built powers.\nActive cards: shift-report\n'


class WriterTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.directory = Path(os.path.realpath(self.temp.name))
        self.home = self.directory / 'home'; self.home.mkdir()
        self.release = self.directory / 'release'; self.source = self.release / 'motet'
        (self.source / 'skills').mkdir(parents=True)
        self.files = dict(FILES)
        self.catalog = {'schema': 1, 'release': 'fictional-1',
                        'current': {n: history.sha256(t) for n, t in self.files.items()},
                        'shipped': {n: [history.sha256(t)] for n, t in self.files.items()}}
        self.write_release()
        self.live = self.home / '.live-room'; self.root = self.live / 'motet-self'

    def write_release(self):
        for name, text in self.files.items():
            path = self.source / name; path.parent.mkdir(parents=True, exist_ok=True); path.write_bytes(text.encode())
        (self.source / 'BUILT.md').write_text(BUILT)
        (self.source / 'TEMPLATE_DIGESTS.json').write_text(json.dumps(self.catalog))

    def plan(self, operation='install', args=None):
        return writer.preview(operation, args if args is not None else {'source': str(self.source)},
                              home=str(self.home), release_root=str(self.release))

    def confirm(self, plan):
        return writer.confirm(plan.operation, plan.args, plan.id, home=str(self.home), release_root=str(self.release))

    def install(self):
        plan = self.plan(); self.assertEqual(plan.refusals, []); return self.confirm(plan)

    def edit(self, name, text):
        (self.root / name).write_bytes(text.encode())

    def scan(self):
        return writer.scan(home=str(self.home))

    def tree(self):
        locks = (self.live / writer.LOCK, self.root / '.history' / '.lock')
        # Windows denies reads of held lock files. Their contents are not
        # publication state; keep checking every working/history/activation byte.
        return {str(p.relative_to(self.home)): p.read_bytes() for p in self.home.rglob('*')
                if p.is_file() and (os.name != 'nt' or p not in locks)}

    def manifest(self, n):
        return self.root / '.history' / 'manifests' / ('m%d.json' % n)

    def activation(self):
        return json.loads((self.live / writer.CHECKPOINT).read_bytes())

    def refresh(self, name='RULES.md', text='Fictional refreshed rules.\n'):
        self.files[name] = text; self.catalog['current'][name] = history.sha256(text)
        self.catalog['shipped'].setdefault(name, []).append(history.sha256(text)); self.write_release()

    def test_preview_is_read_only_and_id_is_canonical(self):
        before = self.tree(); plan = self.plan(); self.assertEqual(self.tree(), before)
        self.assertFalse(self.live.exists())
        data = plan.to_dict(); claimed = data.pop('id'); data.pop('refusals')
        self.assertEqual(claimed, history.digest(history.canonical(data)))
        self.assertEqual(plan.id, self.plan().id)
        data['roster'].clear(); self.assertTrue(plan.roster)

    def test_fresh_install_publishes_private_tree_history_and_checkpoint(self):
        result = self.install(); self.assertEqual(result.generation, 1); self.assertTrue(result.durable)
        self.assertIsNone(result.previous_generation); self.assertEqual(result.previous_state, 'absent')
        self.assertEqual(self.activation()['manifest_sha256'], history.digest(self.manifest(1).read_bytes()))
        for name, text in FILES.items():
            self.assertEqual((self.root / name).read_bytes(), text.encode())
            records = history.load_history(str(self.root), name)
            self.assertEqual(records[0][0]['version'], 1); self.assertEqual(records[0][0]['content'], text)
        if os.name != 'nt':
            for p in self.live.rglob('*'):
                self.assertEqual(stat.S_IMODE(p.stat().st_mode), 0o700 if p.is_dir() else 0o600)

    def test_stale_id_is_refused_without_records_or_working_replacement(self):
        self.install(); plan = self.plan(); self.edit('RULES.md', 'An unscanned fictional owner edit.\n')
        before = self.tree()
        with self.assertRaises(writer.PlanRefused) as error: self.confirm(plan)
        self.assertTrue(any('RULES.md' in sentence for sentence in error.exception.refusals))
        self.assertEqual(error.exception.refusals, tuple(error.exception.plan.refusals))
        self.assertEqual(self.tree(), before)

    def test_modified_source_is_refused_before_comparing_working_copies(self):
        (self.source / 'RULES.md').write_text('A fictional changed source.\n')
        plan = self.plan(); self.assertTrue(any("isn't this release" in x for x in plan.refusals))
        self.assertFalse(self.live.exists())

    def test_older_source_matching_working_copies_is_still_refused(self):
        self.install(); self.refresh(); (self.source / 'RULES.md').write_bytes(FILES['RULES.md'].encode())
        self.assertTrue(self.plan().refusals)

    def test_first_cutover_existing_home_requires_exact_working_and_latest(self):
        self.install(); (self.live / writer.CHECKPOINT).unlink(); self.manifest(1).unlink()
        self.edit('RULES.md', 'Fictional owner version.\n'); self.scan()
        plan = self.plan(); self.assertTrue(any('RULES.md differs' in x for x in plan.refusals))

    def test_scanning_does_not_change_manifests_or_checkpoint(self):
        self.install(); checkpoint = (self.live / writer.CHECKPOINT).read_bytes(); manifest = self.manifest(1).read_bytes()
        self.edit('RULES.md', 'Fictional owner edit.\n')
        self.assertIn(('RULES.md', 'recorded v2'), self.scan())
        self.assertEqual(self.manifest(1).read_bytes(), manifest)
        self.assertEqual((self.live / writer.CHECKPOINT).read_bytes(), checkpoint)
        self.assertFalse(self.manifest(2).exists())

    def test_named_activation_changes_only_named_entry(self):
        self.install(); self.edit('IDENTITY.md', 'An edited fictional identity.\n'); self.scan()
        plan = self.plan('activate', {'changes': {'IDENTITY.md': 2}})
        self.assertEqual([x['name'] for x in plan.changes], ['IDENTITY.md']); self.assertEqual(plan.refusals, [])
        result = self.confirm(plan); self.assertEqual(result.previous_generation, 1)
        manifest = json.loads(self.manifest(2).read_bytes())
        self.assertEqual(next(x for x in manifest['roster'] if x['name'] == 'RULES.md')['sha256'], history.sha256(FILES['RULES.md']))

    def test_named_activation_after_refresh_keeps_refreshed_unnamed_text(self):
        self.install(); self.refresh(); self.confirm(self.plan())
        self.edit('IDENTITY.md', 'Fictional identity after refresh.\n'); self.scan()
        plan = self.plan('activate', {'changes': {'IDENTITY.md': 2}})
        self.assertEqual([x['name'] for x in plan.changes], ['IDENTITY.md'])
        self.confirm(plan)
        data = json.loads(self.manifest(3).read_bytes())
        self.assertEqual(next(x for x in data['roster'] if x['name'] == 'RULES.md')['sha256'], self.catalog['current']['RULES.md'])
        self.assertEqual((self.root / 'RULES.md').read_text(), FILES['RULES.md'])

    def test_scanned_owner_edit_blocks_refresh_even_when_active_is_template(self):
        self.install(); self.edit('RULES.md', 'Fictional scanned custom rules.\n'); self.scan(); self.refresh()
        self.assertTrue(any('RULES.md holds an owner edit' in x for x in self.plan().refusals))

    def test_activate_refuses_empty_outside_missing_version_and_unscanned(self):
        self.install()
        for changes in ({}, {'skills/new.md': 1}, {'RULES.md': 99}):
            with self.subTest(changes=changes): self.assertTrue(self.plan('activate', {'changes': changes}).refusals)
        self.edit('RULES.md', 'Fictional unscanned rules.\n')
        self.assertTrue(any('unscanned' in x for x in self.plan('activate', {'changes': {'RULES.md': 1}}).refusals))

    def test_missing_working_file_stays_missing_after_refresh_and_repair(self):
        self.install(); (self.root / 'RULES.md').unlink(); self.confirm(self.plan())
        self.assertFalse((self.root / 'RULES.md').exists())
        self.confirm(self.plan('repair', {'to': 1})); self.assertFalse((self.root / 'RULES.md').exists())

    def test_repair_ignores_pending_and_damaged_latest_history(self):
        self.install(); pending = self.root / '.history' / history.PENDING
        fd = storage.create_private_file(str(pending)); os.write(fd, b'broken'); os.close(fd)
        (self.root / '.history' / 'RULES.md' / history.LATEST).write_bytes(b'broken')
        self.assertTrue(any('scan first' in x for x in self.plan().refusals))
        plan = self.plan('repair', {'to': 1}); self.assertEqual(plan.refusals, [])
        self.assertEqual(self.confirm(plan).generation, 2); self.assertEqual(pending.read_bytes(), b'broken')

    def test_repair_accepts_malformed_plain_checkpoint_but_binds_its_bytes(self):
        self.install(); cp = self.live / writer.CHECKPOINT; cp.write_bytes(b'broken')
        plan = self.plan('repair', {'to': 1})
        self.assertEqual(plan.base_checkpoint, {'kind': 'file', 'sha256': history.digest(b'broken')})
        result = self.confirm(plan); self.assertEqual(result.previous_state, 'unreadable')
        self.assertIsNone(result.previous_generation)

    def test_plan_id_changes_when_checkpoint_bytes_change(self):
        self.install(); plan = self.plan('repair', {'to': 1}); (self.live / writer.CHECKPOINT).write_bytes(b'broken')
        with self.assertRaisesRegex(history.SelfError, 'preview changed'): self.confirm(plan)
        self.assertFalse(self.manifest(2).exists())

    def test_orphan_first_manifest_requires_exact_repair_sequence(self):
        original = storage.replace_child
        def stop(parent, name, target, final):
            if final == writer.CHECKPOINT: raise OSError('fictional interrupted checkpoint')
            return original(parent, name, target, final)
        plan = self.plan()
        with patch.object(storage, 'replace_child', stop):
            with self.assertRaisesRegex(history.SelfError, 'repair --to 1') as error: self.confirm(plan)
        self.assertIn(writer.ORPHAN, str(error.exception))
        self.assertNotIn('same command', str(error.exception))
        self.assertTrue(self.manifest(1).exists()); self.assertFalse((self.live / writer.CHECKPOINT).exists())
        self.assertIn(writer.ORPHAN, self.plan().refusals)
        repair = self.plan('repair', {'to': 1}); self.assertEqual(repair.refusals, [])
        self.assertEqual(self.confirm(repair).generation, 2)

    def test_rerun_refresh_uses_integrity_base_despite_a_newer_orphan(self):
        self.install(); self.refresh(); original = storage.replace_child
        def stop(parent, name, target, final):
            if final == writer.CHECKPOINT: raise OSError('fictional interrupted checkpoint')
            return original(parent, name, target, final)
        with patch.object(storage, 'replace_child', stop):
            with self.assertRaises(history.SelfError): self.confirm(self.plan())
        self.assertEqual(self.activation()['generation'], 1); self.assertTrue(self.manifest(2).exists())
        rerun = self.plan(); self.assertEqual(rerun.refusals, []); self.assertEqual(rerun.highest_manifest, 2)
        self.assertEqual(self.confirm(rerun).generation, 3)

    def test_final_flush_failure_returns_durability_unknown_only_after_rename(self):
        original_sync, original_replace = storage.NoLinkFolder.sync, storage.replace_child
        renamed = [False]
        def replace(*args):
            result = original_replace(*args)
            if args[-1] == writer.CHECKPOINT: renamed[0] = True
            return result
        def sync(folder):
            if renamed[0]: raise OSError('fictional final flush failure')
            return original_sync(folder)
        plan = self.plan()
        with patch.object(storage, 'replace_child', replace), patch.object(storage.NoLinkFolder, 'sync', sync):
            result = self.confirm(plan)
        self.assertFalse(result.durable); self.assertEqual(self.activation()['generation'], result.generation)

    def test_lock_is_exclusive_before_any_publication(self):
        self.install(); fd = storage.open_lock_file(str(self.live / writer.LOCK))
        try:
            self.assertTrue(storage.try_lock(fd)); before = self.tree()
            with self.assertRaisesRegex(history.SelfError, 'Another self-file command'): self.confirm(self.plan())
            self.assertEqual(self.tree(), before)
            self.assertFalse(self.manifest(2).exists())
        finally: storage.close_lock(fd)

    def test_windows_tree_snapshot_omits_only_known_lock_bytes(self):
        self.install()
        locks = (self.live / writer.LOCK, self.root / '.history' / '.lock')
        read = Path.read_bytes
        def refuse_lock(path):
            if path in locks:
                raise PermissionError('Fictional held Windows lock')
            return read(path)
        with patch.object(sys.modules[__name__], 'os', SimpleNamespace(name='nt')), \
                patch.object(Path, 'read_bytes', refuse_lock):
            snapshot = self.tree()
        self.assertIn(str((self.root / 'RULES.md').relative_to(self.home)), snapshot)
        self.assertIn(str((self.live / writer.CHECKPOINT).relative_to(self.home)), snapshot)
        self.assertTrue(all(str(path.relative_to(self.home)) not in snapshot for path in locks))
        def refuse_working(path):
            if path == self.root / 'RULES.md':
                raise PermissionError('Fictional unavailable working file')
            return read(path)
        with patch.object(sys.modules[__name__], 'os', SimpleNamespace(name='nt')), \
                patch.object(Path, 'read_bytes', refuse_working), self.assertRaises(PermissionError):
            self.tree()

    def test_old_history_lock_is_also_respected(self):
        self.install(); fd = storage.open_lock_file(str(self.root / '.history' / '.lock'))
        try:
            self.assertTrue(storage.try_lock(fd))
            with self.assertRaisesRegex(history.SelfError, 'Another self-file command'): self.scan()
        finally: storage.close_lock(fd)

    def test_crashed_staging_is_cleaned_under_lock_then_fresh_install_succeeds(self):
        original = storage.publish_no_replace
        def stop(source, temporary, target, final):
            if final == 'motet-self': raise OSError('fictional crash before fresh-tree publication')
            return original(source, temporary, target, final)
        with patch.object(storage, 'publish_no_replace', stop):
            with self.assertRaises(history.SelfError): self.confirm(self.plan())
        self.assertFalse(self.root.exists()); self.assertTrue(list(self.live.glob('.motet-self-install-*')))
        self.assertEqual(self.install().generation, 1); self.assertFalse(list(self.live.glob('.motet-self-install-*')))

    def test_new_card_refresh_is_added_and_custom_copy_refuses(self):
        self.install(); name = 'skills/watch-rule.md'; text = FILES['skills/shift-report.md'].replace('Shift report', 'Watch rule')
        self.refresh(name, text)
        plan = self.plan(); self.assertEqual(next(x for x in plan.changes if x['name'] == name)['kind'], 'added')
        self.confirm(plan); self.assertFalse((self.root / name).exists())
        fd = storage.create_private_file(str(self.root / name)); os.close(fd)
        self.edit(name, 'Name: Custom rule\nUse when: A custom rule.\nTools: room_snapshot\n\nFictional custom method.\n')
        self.scan(); self.assertTrue(any(name in x for x in self.plan().refusals))

    def test_refusal_validation_always_has_the_fixed_shape(self):
        plan = self.plan('activate', {'changes': {}})
        self.assertFalse(plan.validation['ok']); self.assertEqual(set(plan.validation), {'ok','platform','codex','claude','api','cards'})
        self.assertIsNone(plan.validation['codex']['developer_arg_bytes'])

    def test_roster_refusal_keeps_measurements_but_marks_validation_not_ok(self):
        self.install()
        plan = self.plan('activate', {'changes': {'skills/missing.md': 1}})
        self.assertTrue(plan.refusals)
        self.assertFalse(plan.validation['ok'])
        self.assertIsInstance(plan.validation['codex']['developer_arg_bytes'], int)
        with self.assertRaises(writer.PlanRefused) as error:
            self.confirm(plan)
        self.assertFalse(error.exception.plan.validation['ok'])

    def test_nonrename_flush_errors_are_not_mislabeled_as_publication_unsupported(self):
        for code in (errno.EINVAL, errno.ENOSYS, errno.EOPNOTSUPP,
                     getattr(errno, 'ENOTSUP', errno.EOPNOTSUPP)):
            with self.subTest(code=code), patch.object(storage, 'sync_file', side_effect=OSError(code, 'Fictional flush failure')):
                with self.assertRaises(history.SelfError) as error:
                    self.confirm(self.plan())
            self.assertNotIn('unsupported', str(error.exception).lower())
            self.assertFalse((self.live / writer.CHECKPOINT).exists())

    def test_mkdir_einval_is_an_ordinary_save_failure(self):
        with patch.object(storage.NoLinkFolder, 'mkdir', side_effect=OSError(errno.EINVAL, 'Fictional mkdir failure')):
            with self.assertRaises(history.SelfError) as error:
                self.confirm(self.plan())
        self.assertNotIn('unsupported', str(error.exception).lower())
        self.assertFalse(self.live.exists())

    def test_rename_unsupported_uses_specific_wording_before_and_after_manifest(self):
        for phase in ('record', 'checkpoint'):
            with self.subTest(phase=phase):
                if phase == 'record':
                    operation = patch.object(storage, 'publish_no_replace',
                                             side_effect=storage.PublicationUnsupported(errno.EOPNOTSUPP, 'Fictional unsupported rename'))
                else:
                    original = storage.replace_child
                    def checkpoint_only(*args):
                        if args[-1] == writer.CHECKPOINT:
                            raise storage.PublicationUnsupported(errno.EOPNOTSUPP, 'Fictional unsupported rename')
                        return original(*args)
                    operation = patch.object(storage, 'replace_child', side_effect=checkpoint_only)
                with operation, self.assertRaises(history.SelfError) as error:
                    self.confirm(self.plan())
                self.assertIn('Publication is unsupported on this filesystem.', str(error.exception))
                self.assertFalse((self.live / writer.CHECKPOINT).exists())
                if phase == 'checkpoint':
                    self.assertIn(writer.ORPHAN, str(error.exception))

    def test_refresh_refuses_serialized_sealed_text_larger_than_reader_limit(self):
        self.install(); self.refresh('ASKING_MOTET.md', '\x01' * (history.MAX_RECORD_BYTES // 6))
        plan = self.plan()
        self.assertTrue(any('ASKING_MOTET.md exceeds the sealed-record' in x for x in plan.refusals))
        with self.assertRaises(writer.PlanRefused): self.confirm(plan)
        self.assertEqual(self.activation()['generation'], 1)

    def test_removed_working_write_apis_are_not_available(self):
        for name in ('init', 'save', 'restore'):
            self.assertFalse(hasattr(writer, name))

    def test_aliases_normalize_and_bool_versions_are_refused(self):
        self.install()
        args = {'changes': {'skills\\shift-report.md': 'V1'}}
        self.assertEqual(self.plan('activate', args).args, {'changes': {'skills/shift-report.md': 1}})
        with self.assertRaises(history.SelfError): self.plan('activate', {'changes': {'RULES.md': True}})

    def test_scan_recovers_version_published_before_latest_replacement(self):
        self.install(); self.edit('RULES.md', 'Fictional scan crash text.\n')
        original = storage.replace_child
        def stop(*args):
            if args[-1] == history.LATEST: raise OSError('fictional marker crash')
            return original(*args)
        with patch.object(storage, 'replace_child', stop):
            with self.assertRaises(history.SelfError): self.scan()
        self.assertTrue((self.root / '.history' / history.PENDING).exists())
        self.scan(); records = history.load_history(str(self.root), 'RULES.md')
        self.assertEqual(len(records), 2); self.assertEqual(records[-1][0]['content'], 'Fictional scan crash text.\n')
        self.assertFalse((self.root / '.history' / history.PENDING).exists())

    def test_scan_recovers_pending_record_before_version_publication(self):
        self.install(); self.edit('RULES.md', 'Fictional pending scan text.\n')
        original = storage.publish_no_replace
        def stop(*args):
            if args[-1] == 'v000002.json': raise OSError('fictional version crash')
            return original(*args)
        with patch.object(storage, 'publish_no_replace', stop):
            with self.assertRaises(history.SelfError): self.scan()
        self.scan(); self.assertEqual(len(history.load_history(str(self.root), 'RULES.md')), 2)

    def test_scan_checks_all_working_inputs_before_recording_any(self):
        self.install(); self.edit('IDENTITY.md', 'Fictional valid edit.\n')
        (self.root / 'RULES.md').write_bytes(b'fictional\x00invalid')
        before = {p: p.read_bytes() for p in (self.root / '.history').rglob('v*.json')}
        with self.assertRaises(history.SelfError): self.scan()
        self.assertEqual({p: p.read_bytes() for p in (self.root / '.history').rglob('v*.json')}, before)

    def test_repair_does_not_parse_working_owner_text(self):
        self.install(); (self.root / 'RULES.md').write_bytes(b'fictional\x00invalid')
        plan = self.plan('repair', {'to': 1}); self.assertEqual(plan.refusals, [])
        self.assertEqual(self.confirm(plan).generation, 2)
        self.assertEqual((self.root / 'RULES.md').read_bytes(), b'fictional\x00invalid')

    def test_checkpoint_name_missing_manifest_can_be_repaired(self):
        self.install(); cp = self.live / writer.CHECKPOINT
        cp.write_bytes(history.canonical({'generation': 99, 'manifest_sha256': 'a' * 64}) + b'\n')
        result = self.confirm(self.plan('repair', {'to': 1}))
        self.assertEqual(result.previous_generation, 99); self.assertEqual(result.previous_state, 'unreadable')

    def test_missing_sealed_target_is_not_repaired_from_working_copy(self):
        self.install(); digest = history.sha256(FILES['RULES.md'])
        (self.root / '.history' / 'sealed' / (digest + '.json')).unlink()
        plan = self.plan('repair', {'to': 1}); self.assertTrue(plan.refusals)
        with self.assertRaises(writer.PlanRefused): self.confirm(plan)

    def test_corrupt_existing_candidate_sealed_record_is_named_and_kept(self):
        self.install(); self.edit('RULES.md', 'Fictional candidate rules.\n'); self.scan()
        sha = history.sha256('Fictional candidate rules.\n')
        target = self.root / '.history' / 'sealed' / (sha + '.json')
        fd = storage.create_private_file(str(target)); os.write(fd, b'broken'); os.close(fd)
        plan = self.plan('activate', {'changes': {'RULES.md': 2}})
        with self.assertRaisesRegex(history.SelfError, r'\.history/sealed/' + sha): self.confirm(plan)
        self.assertEqual(target.read_bytes(), b'broken'); self.assertEqual(self.activation()['generation'], 1)

    def test_source_aliases_have_identical_normalized_args_and_id(self):
        a = self.plan()
        b = self.plan('install', {'source': str(self.source / '..' / 'motet')})
        self.assertEqual(a.args, b.args); self.assertEqual(a.id, b.id)

    def test_manifest_number_change_invalidates_prior_preview(self):
        self.install(); plan = self.plan('repair', {'to': 1})
        fd = storage.create_private_file(str(self.manifest(9))); os.write(fd, b'broken'); os.close(fd)
        with self.assertRaisesRegex(history.SelfError, 'preview changed'): self.confirm(plan)
        self.assertEqual(self.activation()['generation'], 1)

    def test_hardlinked_checkpoint_refuses_before_publication(self):
        self.install(); cp = self.live / writer.CHECKPOINT
        try: os.link(cp, self.live / 'fictional-second-name')
        except OSError: self.skipTest('This filesystem cannot create a hard link')
        with self.assertRaisesRegex(history.SelfError, 'Move .*motet-activation.json'):
            self.plan('repair', {'to': 1})

    def test_cleanup_ignores_unrelated_self_init_folder(self):
        self.install(); unrelated = self.live / '.motet-self-init-fictional'; unrelated.mkdir()
        (unrelated / 'keep').write_text('keep')
        self.confirm(self.plan('repair', {'to': 1}))
        self.assertEqual((unrelated / 'keep').read_text(), 'keep')

    @unittest.skipIf(os.name == 'nt', 'POSIX parent rename race; Windows holds can deny the rename')
    def test_moved_sealed_parent_never_redirects_a_record_or_checkpoint(self):
        self.install(); self.edit('RULES.md', 'Fictional parent-race rules.\n'); self.scan()
        plan = self.plan('activate', {'changes': {'RULES.md': 2}})
        original = storage.publish_no_replace; moved = [False]
        sealed = self.root / '.history' / 'sealed'; displaced = self.root / '.history' / 'fictional-displaced'
        def move(source, temporary, target, final):
            if source.path == str(sealed) and not moved[0]:
                moved[0] = True; sealed.rename(displaced); sealed.mkdir(mode=0o700)
            return original(source, temporary, target, final)
        with patch.object(storage, 'publish_no_replace', move):
            with self.assertRaises(history.SelfError): self.confirm(plan)
        self.assertTrue(moved[0]); self.assertEqual(list(sealed.iterdir()), [])
        self.assertEqual(self.activation()['generation'], 1)

    @unittest.skipIf(os.name == 'nt', 'POSIX synthetic link fixture')
    def test_checkpoint_link_is_refused_with_move_aside_instruction(self):
        self.install(); cp = self.live / writer.CHECKPOINT; backup = self.live / 'fictional-backup'
        cp.rename(backup); cp.symlink_to(backup)
        with self.assertRaisesRegex(history.SelfError, 'Move .*motet-activation.json'): self.plan('repair', {'to': 1})

    @unittest.skipIf(os.name == 'nt', 'POSIX synthetic link fixture')
    def test_temp_link_is_not_cleaned_or_followed(self):
        self.install(); outside = self.home / 'fictional-outside'; outside.write_text('keep')
        temp = self.live / '.motet-activation-fake'; temp.symlink_to(outside)
        with self.assertRaises(history.SelfError): self.confirm(self.plan('repair', {'to': 1}))
        self.assertTrue(temp.is_symlink()); self.assertEqual(outside.read_text(), 'keep')


if __name__ == '__main__': unittest.main()
