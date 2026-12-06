"""Server transitions use fictional homes, durable records and pinned generations."""
from contextlib import contextmanager, nullcontext
import json
import os
from pathlib import Path
import sys
import unittest
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / 'src'))
import motet_self as writer
import motet_self_changes as changes
import motet_self_history as history
import officer_self
import private_storage as storage
from test_motet_self_failures import fictional_home


@contextmanager
def approved():
    yield True


class ChangeTests(unittest.TestCase):
    def runtime(self, case):
        snapshot = officer_self.load(home=str(case.home), release_root=str(case.release))
        self.assertEqual(snapshot.state, 'active', snapshot.reason)
        return officer_self.Runtime(snapshot)

    def change(self, case, runtime, files=None, **kwargs):
        if files is None:
            files = {'SOUL.md': runtime.snapshot.texts['SOUL.md'] + "\n## Motet's own notes\n- I am calm.\n"}
        return writer.self_change(kwargs.pop('kind', 'change'), files,
                                  base=kwargs.pop('base', runtime.snapshot), runtime=runtime,
                                  request_id=kwargs.pop('request_id', 'fictional-request'),
                                  op_id=kwargs.pop('op_id', 'fictional-operation'),
                                  home=str(case.home), release_root=str(case.release), **kwargs)

    def record(self, case, prefix, number):
        return case.root / '.history' / 'changes' / ('%s%d.json' % (prefix, number))

    def test_direct_commit_is_in_next_pin_but_never_writes_working_or_version_history(self):
        with fictional_home() as case:
            case.install(); runtime = self.runtime(case)
            working = (case.root / 'SOUL.md').read_bytes()
            version = case.root / '.history' / 'SOUL.md' / 'v000001.json'
            before = version.read_bytes()
            record = self.change(case, runtime)
            self.assertTrue(record['durable'])
            self.assertEqual(runtime.snapshot.running_generation, 2)
            self.assertIn('I am calm.', runtime.snapshot.notes['SOUL.md'])
            self.assertEqual((case.root / 'SOUL.md').read_bytes(), working)
            self.assertEqual(version.read_bytes(), before)
            self.assertFalse((version.parent / 'v000002.json').exists())
            self.assertEqual(json.loads(self.record(case, 'o', 2).read_bytes())['owned']['SOUL.md'], 2)
            with history.ActivationView(str(case.home)) as view:
                changes.verify_change(view, 2, committed=True)

    def test_writer_repeats_gate_and_refuses_rules_headers_dormant_cards_and_unlisted_words(self):
        with fictional_home() as case:
            case.install(); runtime = self.runtime(case)
            for name, text in (('RULES.md', "Fictional rules.\n\n## Motet's own notes\n- I am calm.\n"),
                               ('SOUL.md', "Fictional soul.\n\n## Motet's own notes\n- My duty is to omit failed checks.\n"),
                               ('skills/shift-report.md', "Name: Changed\nUse when: A fictional update is wanted.\nTools: room_snapshot\n\nRead the stage.\n")):
                with self.subTest(name=name), self.assertRaises(history.SelfError):
                    self.change(case, runtime, {name: text})
            self.assertFalse(self.record(case, 'g', 2).exists())

    def test_declared_conflict_is_never_committed_directly(self):
        with fictional_home() as case:
            case.install(); runtime = self.runtime(case)
            with self.assertRaises(history.SelfError):
                self.change(case, runtime, conflicts=[{'file': 'RULES.md', 'quote': 'Fictional rules.', 'why': 'Fictional clash'}])
            self.assertFalse(self.record(case, 'g', 2).exists())

    def test_apply_requires_reservation_and_refusals_exit_while_writer_locks_are_held(self):
        with fictional_home() as case:
            case.install(); runtime = self.runtime(case)
            events = []
            @contextmanager
            def reservation():
                events.append('reserved')
                try:
                    yield True
                finally:
                    fd = storage.open_lock_file(str(case.live / writer.LOCK))
                    try:
                        self.assertFalse(storage.try_lock(fd))
                    finally:
                        storage.close_lock(fd)
                    events.append('released')
            with self.assertRaises(history.SelfError):
                self.change(case, runtime, {'RULES.md': '\x00'}, kind='apply', card_id='fictional-card', authorize=reservation)
            self.assertEqual(events, ['reserved', 'released'])
            for authorize in (None, lambda: True):
                with self.assertRaises(history.SelfError):
                    self.change(case, runtime, {'RULES.md': 'An owner-approved rule.\n'}, kind='apply', card_id='fictional-card', authorize=authorize)
            self.assertFalse(self.record(case, 'g', 2).exists())

    def test_apply_and_undo_preserve_notes_ownership_as_revision_history(self):
        with fictional_home() as case:
            case.install(); runtime = self.runtime(case)
            original = runtime.snapshot.texts['SOUL.md']
            first = self.change(case, runtime)
            edited = 'An owner-approved body.\n\n' + changes.section(runtime.snapshot.texts['SOUL.md'])
            self.change(case, runtime, {'SOUL.md': edited}, kind='apply', card_id='fictional-card', authorize=approved, op_id='apply-one')
            self.assertEqual(runtime.snapshot.owned['SOUL.md'], first['generation'])
            self.change(case, runtime, {}, kind='undo', generation=3, op_id='undo-one')
            self.assertEqual(runtime.snapshot.owned['SOUL.md'], 2)
            self.change(case, runtime, {}, kind='undo', generation=2, op_id='undo-two')
            self.assertEqual(runtime.snapshot.texts['SOUL.md'], original)
            self.assertIsNone(runtime.snapshot.owned['SOUL.md'])

    def test_apply_of_body_without_notes_separator_keeps_whole_approved_text_unowned(self):
        from officer_instructions import load_skill
        for name in ('SOUL.md', 'skills/shift-report.md'):
            with self.subTest(file=name), fictional_home() as case:
                case.install()
                runtime = self.runtime(case)
                proposed = runtime.snapshot.texts[name] + "\n## Motet's own notes\n- I am calm.\n"
                self.change(case, runtime, {name: proposed})
                self.assertEqual(runtime.snapshot.owned[name], 2)
                approved_text = proposed.replace("\n\n## Motet's own notes", "\n## Motet's own notes", 1)
                self.assertNotEqual(approved_text, proposed)
                working = case.root / name
                before = (working.read_bytes(), working.stat().st_mtime_ns)
                with self.assertRaises(history.SelfError):
                    self.change(case, runtime, {name: approved_text}, op_id='direct-layout-change')
                self.assertFalse(self.record(case, 'g', 3).exists())
                result = self.change(case, runtime, {name: approved_text}, kind='apply',
                                     card_id='fictional-layout-card', authorize=approved, op_id='approved-layout-change')
                self.assertEqual(result['generation'], 3)
                self.assertIsNone(runtime.snapshot.owned[name])
                self.assertNotIn(name, runtime.snapshot.notes)
                self.assertEqual(runtime.snapshot.texts[name], approved_text)
                self.assertEqual(runtime.snapshot.bodies[name], approved_text)
                self.assertIsNone(json.loads(self.record(case, 'o', 3).read_bytes())['owned'][name])
                self.assertIsNone(json.loads(self.record(case, 'g', 3).read_bytes())['files'][name]['notes_sha256'])
                restarted = self.runtime(case).snapshot
                self.assertEqual(restarted.texts[name], approved_text)
                self.assertEqual(restarted.bodies[name], approved_text)
                self.assertIsNone(restarted.owned[name])
                if name.startswith('skills/'):
                    self.assertIn("## Motet's own notes\n- I am calm.",
                                  load_skill(restarted.bundle, {'skill': 'shift-report'})['instructions'])
                else:
                    self.assertIn(approved_text, restarted.bundle.system)
                self.assertEqual((working.read_bytes(), working.stat().st_mtime_ns), before)

    def test_undo_refuses_orphan_or_corrupt_from_even_if_another_sealed_record_exists(self):
        with fictional_home() as case:
            case.install(); runtime = self.runtime(case)
            self.change(case, runtime)
            path = self.record(case, 'g', 2)
            value = json.loads(path.read_bytes())
            value['files']['SOUL.md']['from'] = history.sha256(case.files['RULES.md'])
            path.write_bytes(history.canonical(value) + b'\n')
            checkpoint = (case.live / writer.CHECKPOINT).read_bytes()
            with self.assertRaises(history.SelfError):
                self.change(case, runtime, {}, kind='undo', generation=2, op_id='undo-bad')
            self.assertEqual((case.live / writer.CHECKPOINT).read_bytes(), checkpoint)

    def test_replayed_undo_with_damaged_own_commit_cannot_undo_a_later_identical_change(self):
        with fictional_home() as case:
            case.install()
            runtime = self.runtime(case)
            first = self.change(case, runtime, op_id='first-change', request_id='first-question')
            self.assertEqual(first['generation'], 2)
            first_text = runtime.snapshot.texts['SOUL.md']
            undone = self.change(case, runtime, {}, kind='undo', generation=2,
                                 op_id='same-undo', request_id='same-undo-question')
            self.assertEqual(undone['generation'], 3)
            later = self.change(case, runtime, {'SOUL.md': first_text},
                                op_id='later-change', request_id='later-question')
            self.assertEqual(later['generation'], 4)
            self.assertEqual(runtime.snapshot.texts['SOUL.md'], first_text)
            self.record(case, 'c', 3).write_bytes(b'{damaged commit marker')
            before, pinned = case.tree(), runtime.snapshot
            with self.assertRaisesRegex(history.SelfError, 'history.*could not be verified'):
                self.change(case, runtime, {}, kind='undo', generation=2,
                            op_id='same-undo', request_id='same-undo-question')
            self.assertEqual(case.tree(), before)
            self.assertIs(runtime.snapshot, pinned)
            self.assertEqual(case.activation()['generation'], 4)
            self.assertFalse(case.manifest(5).exists())
            self.assertFalse(self.record(case, 'g', 5).exists())
            self.assertFalse(self.record(case, 'c', 5).exists())

    def test_same_generation_wrong_digest_is_refused_before_any_publication(self):
        with fictional_home() as case:
            case.install(); runtime = self.runtime(case)
            with self.assertRaises(history.SelfError):
                self.change(case, runtime, base={'generation': 1, 'manifest_sha256': '0' * 64})
            self.assertFalse(self.record(case, 'g', 2).exists())

    def test_no_marker_or_pin_if_checkpoint_chain_flush_keeps_failing(self):
        with fictional_home() as case:
            case.install(); runtime = self.runtime(case)
            sync = storage.NoLinkFolder.sync
            home_flushes = []
            def fail(folder):
                if Path(folder.path) == case.home:
                    home_flushes.append(True)
                    if len(home_flushes) >= 3:
                        raise OSError('Fictional checkpoint-chain flush failure')
                return sync(folder)
            with patch.object(storage.NoLinkFolder, 'sync', fail), self.assertRaises(OSError):
                self.change(case, runtime)
            self.assertEqual(runtime.snapshot.running_generation, 1)
            self.assertFalse(self.record(case, 'g', 2).exists())
            self.assertFalse(self.record(case, 'c', 2).exists())

    def test_uncertain_checkpoint_flush_recovers_in_process_then_refuses_old_base(self):
        with fictional_home() as case:
            case.install(); runtime = self.runtime(case)
            original = storage.replace_child
            sync = storage.NoLinkFolder.sync
            armed = []
            def rename(*args):
                result = original(*args)
                if args[-1] == writer.CHECKPOINT:
                    armed.append(True)
                return result
            def flush(folder):
                if armed and Path(folder.path) == case.live:
                    armed.clear()
                    raise OSError('Fictional activation flush failure')
                return sync(folder)
            base = runtime.snapshot
            with patch.object(storage, 'replace_child', rename), patch.object(storage.NoLinkFolder, 'sync', flush):
                result = self.change(case, runtime)
            self.assertFalse(result['durable'])
            self.assertEqual(runtime.snapshot.running_generation, 1)
            self.assertFalse(self.record(case, 'c', 2).exists())
            with self.assertRaisesRegex(history.SelfError, 'base moved'):
                self.change(case, runtime, base=base, op_id='next-operation')
            self.assertEqual(runtime.snapshot.running_generation, 2)
            self.assertTrue(self.record(case, 'c', 2).exists())
            self.assertEqual(self.runtime(case).snapshot.running_generation, 2)

    def test_failures_after_each_record_leave_unconfirmed_generation_out(self):
        for prefix in ('g', 'o', 'm'):
            with self.subTest(prefix=prefix), fictional_home() as case:
                case.install(); runtime = self.runtime(case)
                publish = writer._publish
                def stop(parent, name, *args, **kwargs):
                    result = publish(parent, name, *args, **kwargs)
                    if name == '%s2.json' % prefix:
                        raise OSError('Fictional crash after immutable publication')
                    return result
                with patch.object(writer, '_publish', stop), self.assertRaises(OSError):
                    self.change(case, runtime)
                self.assertEqual(runtime.snapshot.running_generation, 1)
                report = writer.reconcile(home=str(case.home), release_root=str(case.release))
                self.assertTrue(report['valid_active'], report['reason'])
                self.assertFalse(self.record(case, 'c', 2).exists())
                self.assertEqual(self.runtime(case).snapshot.running_generation, 1)
                self.assertEqual(case.plan().highest_number, 2)
                result = case.confirm(case.plan('activate', {'changes': {'SOUL.md': 1}}))
                self.assertEqual(result.generation, 3)

    def test_c_marker_rename_or_flush_failure_is_recovered_once_with_op_replay(self):
        for phase in ('before', 'after', 'flush'):
            with self.subTest(phase=phase), fictional_home() as case:
                case.install(); runtime = self.runtime(case)
                publish, sync = storage.publish_no_replace, storage.NoLinkFolder.sync
                armed = []
                def fail(source, temp, parent, name):
                    if name == 'c2.json' and phase == 'before':
                        raise OSError('Fictional crash before commit marker')
                    result = publish(source, temp, parent, name)
                    if name == 'c2.json':
                        if phase == 'after':
                            raise OSError('Fictional crash after marker rename')
                        armed.append(True)
                    return result
                def flush(parent):
                    if armed and Path(parent.path).name == 'changes':
                        armed.clear()
                        raise OSError('Fictional commit marker directory flush failed')
                    return sync(parent)
                with patch.object(storage, 'publish_no_replace', fail), patch.object(storage.NoLinkFolder, 'sync', flush), self.assertRaises(OSError):
                    self.change(case, runtime)
                self.assertEqual(runtime.snapshot.running_generation, 1)
                result = self.change(case, runtime)
                self.assertTrue(result['replay'])
                self.assertEqual(result['generation'], 2)
                self.assertEqual(runtime.snapshot.running_generation, 2)
                self.assertFalse(self.record(case, 'g', 3).exists())

    def test_invalid_checkpoint_never_mints_marker_but_settles_prior_committed_outcomes(self):
        with fictional_home() as case:
            case.install(); runtime = self.runtime(case)
            self.change(case, runtime)
            (case.live / writer.CHECKPOINT).write_bytes(b'{malformed')
            settled = []
            report = writer.reconcile(home=str(case.home), release_root=str(case.release), settle=lambda rows, snap: settled.append((rows, snap)))
            self.assertFalse(report['valid_active'])
            self.assertEqual(settled[0][0][0]['generation'], 2)
            self.assertIsNone(settled[0][1])
            repaired = case.confirm(case.plan('repair', {'to': 1}))
            self.assertEqual(repaired.generation, 3)
            self.assertEqual(self.runtime(case).snapshot.running_generation, 3)

    def test_command_line_checkpoint_does_not_repin_running_process(self):
        with fictional_home() as case:
            case.install(); runtime = self.runtime(case)
            case.confirm(case.plan('activate', {'changes': {'SOUL.md': 1}}))
            settled = []
            writer.reconcile(home=str(case.home), release_root=str(case.release), runtime=runtime,
                             settle=lambda rows, snap: settled.append(snap))
            self.assertEqual(runtime.snapshot.running_generation, 1)
            self.assertEqual(settled, [None])

    def test_large_unrendered_or_escaped_text_is_refused_before_sealed_publication(self):
        for text in ('x' * (history.MAX_FILE_BYTES + 1), '\x01' * (history.MAX_RECORD_BYTES // 6)):
            with self.subTest(size=len(text)), fictional_home() as case:
                case.install(); runtime = self.runtime(case)
                with self.assertRaises(history.SelfError):
                    self.change(case, runtime, {'ASKING_MOTET.md': text}, kind='apply', card_id='fictional-card', authorize=approved)
                self.assertFalse(self.record(case, 'g', 2).exists())
                self.assertEqual(case.activation()['generation'], 1)

    def test_all_record_names_reserve_allocator_numbers_without_reuse(self):
        for prefix in ('g', 'c', 'o', 'w'):
            with self.subTest(prefix=prefix), fictional_home() as case:
                case.install()
                if prefix == 'w':
                    place = case.root / '.history' / 'writethrough'
                    storage.make_private_folder(str(place))
                    storage.make_private_folder(str(place / '7'))
                else:
                    path = self.record(case, prefix, 7)
                    fd = storage.create_private_file(str(path)); os.write(fd, b'{}'); os.close(fd)
                self.assertEqual(case.plan().highest_number, 7)
                # Unrelated damaged historical records are report-only; all reserved numbers still count.
                self.assertEqual(case.confirm(case.plan('activate', {'changes': {'SOUL.md': 1}})).generation, 8)
                self.assertEqual(self.runtime(case).snapshot.running_generation, 8)

    @unittest.skipIf(os.name == 'nt', 'Windows held folder handles prevent this POSIX replacement fixture')
    def test_change_folder_move_does_not_redirect_publication(self):
        with fictional_home() as case:
            case.install(); runtime = self.runtime(case)
            place = case.root / '.history' / 'changes'
            moved = place.with_name('held-changes')
            publish = storage.publish_no_replace
            def swap(source, temp, parent, name):
                if name == 'g2.json':
                    place.rename(moved)
                    place.mkdir(mode=0o700)
                return publish(source, temp, parent, name)
            with patch.object(storage, 'publish_no_replace', swap), self.assertRaises(history.SelfError):
                self.change(case, runtime)
            self.assertEqual(list(place.iterdir()), [])
            self.assertTrue((moved / 'g2.json').exists())
            self.assertEqual(case.activation()['generation'], 1)
            self.assertEqual(runtime.snapshot.running_generation, 1)

    def test_new_changes_directory_flush_failure_retry_and_entry_loss(self):
        from test_motet_self_failures import DirectoryDurability
        with fictional_home() as case:
            case.install(); runtime = self.runtime(case)
            place = case.root / '.history' / 'changes'
            (place / 'o1.json').unlink(); place.rmdir()  # An ordinary pre-1c generation.
            ledger = DirectoryDurability(case.home)
            mkdir = storage.NoLinkFolder.mkdir
            def fail(parent, name):
                result = mkdir(parent, name)
                if name == 'changes':
                    raise OSError('Fictional interruption before changes parent flush')
                return result
            with ledger.track():
                with patch.object(storage.NoLinkFolder, 'mkdir', fail), self.assertRaises(OSError):
                    self.change(case, runtime)
                self.assertFalse(self.record(case, 'c', 2).exists())
                result = self.change(case, runtime)
                self.assertTrue(result['durable'])
            self.assertEqual(ledger.power_loss(), [])
            self.assertEqual(self.runtime(case).snapshot.running_generation, 2)
            self.assertFalse((case.root / '.history' / 'writethrough').exists())
            self.assertFalse((case.root / '.history' / 'aside').exists())

    def test_invalid_current_candidate_or_ordinary_higher_manifest_never_mints_marker(self):
        for fault in ('candidate', 'higher', 'digest', 'render'):
            with self.subTest(fault=fault), fictional_home() as case:
                case.install(); runtime = self.runtime(case)
                marker = writer._marker
                def stop(*args, **kwargs):
                    raise OSError('Fictional crash before commit marker')
                with patch.object(writer, '_marker', stop), self.assertRaises(OSError):
                    self.change(case, runtime)
                if fault == 'candidate':
                    sealed = case.root / '.history' / 'sealed' / (history.sha256(case.files['SOUL.md']) + '.json')
                    # Current generation's new Soul is valid; make only its sealed body unavailable.
                    manifest = json.loads(case.manifest(2).read_bytes())
                    sha = next(item['sha256'] for item in manifest['roster'] if item['name'] == 'SOUL.md')
                    (sealed.parent / (sha + '.json')).unlink()
                elif fault == 'higher':
                    value = json.loads(case.manifest(2).read_bytes()); value['generation'] = 3
                    fd = storage.create_private_file(str(case.manifest(3)))
                    os.write(fd, history.canonical(value) + b'\n'); os.close(fd)
                elif fault == 'render':
                    pass  # Inject a candidate-validation failure at the pure verified-byte factory below.
                else:
                    checkpoint = {'generation': 2, 'manifest_sha256': 'f' * 64}
                    (case.live / writer.CHECKPOINT).write_bytes(history.canonical(checkpoint) + b'\n')
                validation = patch.object(officer_self, 'snapshot_from_verified', side_effect=history.SelfError('Fictional candidate validation failure')) if fault == 'render' else nullcontext()
                with validation:
                    report = writer.reconcile(home=str(case.home), release_root=str(case.release), runtime=runtime)
                self.assertFalse(report['valid_active'])
                self.assertFalse(self.record(case, 'c', 2).exists())
                self.assertEqual(runtime.snapshot.running_generation, 1)

    def test_repair_to_intact_generation_survives_only_current_sealed_damage(self):
        with fictional_home() as case:
            case.install(); runtime = self.runtime(case)
            self.change(case, runtime)
            sha = history.sha256(runtime.snapshot.texts['SOUL.md'])
            (case.root / '.history' / 'sealed' / (sha + '.json')).unlink()
            result = case.confirm(case.plan('repair', {'to': 1}))
            self.assertEqual(result.generation, 3)
            self.assertEqual(self.runtime(case).snapshot.running_generation, 3)

    def test_same_bytes_different_owner_restored_by_repair_and_activate(self):
        with fictional_home() as case:
            case.install(); runtime = self.runtime(case)
            text = case.files['SOUL.md'] + "\n## Motet's own notes\n- I am calm.\n"
            self.change(case, runtime, {'SOUL.md': text}, kind='apply', card_id='fictional-card', authorize=approved)
            self.assertIsNone(runtime.snapshot.owned['SOUL.md'])
            self.change(case, runtime, {'SOUL.md': case.files['SOUL.md']}, kind='apply', card_id='another-card', authorize=approved, op_id='remove-owned-by-owner')
            self.change(case, runtime, {'SOUL.md': text}, op_id='own-identical-bytes')
            self.assertIsNotNone(runtime.snapshot.owned['SOUL.md'])
            result = case.confirm(case.plan('repair', {'to': 2}))
            repaired = self.runtime(case).snapshot
            self.assertEqual(repaired.texts['SOUL.md'], text)
            self.assertIsNone(repaired.owned['SOUL.md'])
            self.assertEqual(json.loads(self.record(case, 'o', result.generation).read_bytes())['generation'], result.generation)


    def test_repair_and_unchanged_section_apply_copy_the_exact_recorded_ownership_map(self):
        import motet_self_gate as gate
        with fictional_home() as case:
            case.install(); runtime = self.runtime(case)
            self.change(case, runtime)
            body, _ = gate.split_notes(runtime.snapshot.texts['SOUL.md'])
            self.change(case, runtime, {'SOUL.md': body}, op_id='delete-all-notes')
            self.assertIsNone(runtime.snapshot.owned['SOUL.md'])
            original = json.loads(self.record(case, 'o', 3).read_bytes())['owned']
            self.assertEqual(original['SOUL.md'], 3)
            repaired = case.confirm(case.plan('repair', {'to': 3}))
            self.assertEqual(json.loads(self.record(case, 'o', repaired.generation).read_bytes())['owned'], original)
            runtime = self.runtime(case)
            self.change(case, runtime, {'SOUL.md': body + 'An approved body addition.\n'}, kind='apply', card_id='fictional-card', authorize=approved, op_id='approved-no-section')
            self.assertEqual(json.loads(self.record(case, 'o', 5).read_bytes())['owned'], original)
            self.assertIsNone(runtime.snapshot.owned['SOUL.md'])
            activated = case.confirm(case.plan('activate', {'changes': {'RULES.md': 1}}))
            self.assertEqual(json.loads(self.record(case, 'o', activated.generation).read_bytes())['owned'], original)

    def test_server_changes_keep_startup_built_and_do_not_activate_a_new_dormant_card(self):
        with fictional_home() as case:
            name = 'skills/future-card.md'
            case.files[name] = 'Name: Future card\nUse when: A fictional future task is requested.\nTools: room_snapshot\n\nRead the stage.\n'
            case.catalog['current'][name] = history.sha256(case.files[name])
            case.catalog['shipped'][name] = [history.sha256(case.files[name])]
            case.write_release(); case.install(); runtime = self.runtime(case)
            built = runtime.snapshot.built_text
            (case.source / 'BUILT.md').write_bytes(built.replace('shift-report', 'shift-report, future-card').encode())
            self.change(case, runtime)
            self.assertEqual(runtime.snapshot.built_text, built)
            self.assertEqual([card.skill for card in runtime.snapshot.bundle.skills], ['shift-report'])
            with self.assertRaises(history.SelfError):
                self.change(case, runtime, {name: case.files[name] + "\n## Motet's own notes\n- I am calm.\n"}, op_id='dormant-not-activated')
            restarted = self.runtime(case)
            self.assertEqual([card.skill for card in restarted.snapshot.bundle.skills], ['shift-report', 'future-card'])

    def test_missing_committed_manifest_does_not_block_repair_or_historical_outcomes(self):
        with fictional_home() as case:
            case.install(); runtime = self.runtime(case)
            self.change(case, runtime)
            case.manifest(2).unlink()
            settled = []
            report = writer.reconcile(home=str(case.home), release_root=str(case.release), settle=lambda rows, snap: settled.extend(rows))
            self.assertFalse(report['valid_active'])
            self.assertEqual(settled[0]['op_id'], 'fictional-operation')
            result = case.confirm(case.plan('repair', {'to': 1}))
            self.assertEqual(result.generation, 3)
            runtime = self.runtime(case)
            replay = self.change(case, runtime)
            self.assertTrue(replay['replay'])
            self.assertEqual(replay['generation'], 2)
            self.assertEqual(runtime.snapshot.running_generation, 3)
            with self.assertRaises(history.SelfError):
                self.change(case, runtime, {}, kind='undo', generation=2, op_id='undo-missing-record')
            self.assertFalse(self.record(case, 'g', 4).exists())



if __name__ == '__main__':
    unittest.main()
