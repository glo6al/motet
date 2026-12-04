#!/usr/bin/env python3
"""Fictional missing-head, age-policy, volume and replacement pin boundaries."""
from contextlib import contextmanager
import json
import os
import shutil
from pathlib import Path
import sys
from types import SimpleNamespace
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parent))
import test_chat_directory as fixtures

d = fixtures.d


class BoundaryTests(unittest.TestCase):
    setUp = fixtures.DirectoryTests.setUp
    tearDown = fixtures.DirectoryTests.tearDown
    append = fixtures.DirectoryTests.append
    claude_chat = fixtures.DirectoryTests.claude_chat
    directory = fixtures.DirectoryTests.directory
    complete = fixtures.DirectoryTests.complete
    selected = fixtures.PinnedClaudeTests.selected
    covered = fixtures.PinnedClaudeTests.covered

    def sibling(self, target, native, *, large=False):
        path = os.path.join(os.path.dirname(target), native + '.jsonl')
        if large:
            self.append(path, {'type': 'file-history-snapshot', 'data': 'x' * (3 * 1024 * 1024)})
        self.append(path, {'type': 'user', 'sessionId': native, 'cwd': self.root,
                          'message': {'content': 'Fictional ordinary opening.'}})
        return path

    def successor_bytes(self, path, native, target, size=None):
        boundary = {'type': 'system', 'subtype': 'compact_boundary', 'sessionId': native,
                    'uuid': '80000000-0000-4000-8000-000000000008', 'parentUuid': None}
        summary = {'type': 'user', 'sessionId': native, 'cwd': self.root, 'isCompactSummary': True,
                   'message': {'content': 'read the full transcript at: ' + target}, 'padding': ''}
        first = (json.dumps(boundary) + '\n').encode()
        if size is not None:
            padding = size - len(first) - len((json.dumps(summary) + '\n').encode())
            self.assertGreaterEqual(padding, 0)
            summary['padding'] = 'x' * padding
        raw = first + (json.dumps(summary) + '\n').encode()
        if size is not None:
            self.assertEqual(len(raw), size)
        return raw

    def test_complete_metadata_with_missing_discovery_heads_uses_private_progress(self):
        aid, target, revision = self.selected()
        sibling = self.sibling(target, '10000000-0000-4000-8000-000000000001', large=True)
        directory = self.directory()
        self.assertTrue(self.complete(directory, maximum=1000)['directory']['complete'])
        directory.continuations.retain(set())
        self.assertIsNone(directory.continuations.snapshot(sibling))
        with patch.object(d.continuation_storage, 'supports_stamp_reuse', return_value=True), \
                patch.object(d.time, 'monotonic', return_value=0):
            with self.assertRaises(d.ContinuationCheckDeferred) as caught:
                directory.resolve(aid, revision)
            self.assertEqual(caught.exception.reason_code, 'head_pending')
            for _ in range(12):
                try:
                    resolved = directory.resolve(aid, revision)
                    break
                except d.ContinuationCheckDeferred:
                    pass
            else:
                self.fail('Private missing-head work did not converge')
        self.assertEqual(resolved['identity_revision'], revision)
        self.assertIsNone(directory.continuations.snapshot(sibling), 'Gate mutated discovery state')

    def test_policy_excluded_old_sibling_still_refuses_its_new_continuation(self):
        aid, target, revision = self.selected()
        native = '20000000-0000-4000-8000-000000000002'
        sibling = self.sibling(target, native)
        old = d.time.time() - 90 * 86400
        os.utime(sibling, (old, old))
        directory = self.directory(policy={'providers': ['claude'], 'history_days': 14})
        self.assertTrue(self.complete(directory, maximum=1000)['directory']['complete'])
        self.assertNotIn(sibling, directory._files)
        self.assertIsNone(directory.continuations.snapshot(sibling))
        self.assertFalse(directory._continued)
        Path(sibling).write_bytes(self.successor_bytes(sibling, native, target))
        os.utime(sibling, (old, old))
        with patch.object(d.time, 'monotonic', return_value=0):
            with self.assertRaises(d.DirectoryError) as caught:
                directory.resolve(aid, revision)
        self.assertEqual(caught.exception.reason_code, 'continued')

    def test_many_siblings_keep_cold_work_bounded_and_warm_head_reads_zero(self):
        aid, target, revision = self.selected()
        paths = [self.sibling(target, '%08x-0000-4000-8000-%012x' % (n, n)) for n in range(1, 301)]
        paths += [self.sibling(target, '%08x-0000-4000-8000-%012x' % (n, n), large=True)
                  for n in (1001, 1002)]
        directory = self.directory()
        self.assertTrue(self.complete(directory, maximum=1000)['directory']['complete'])
        directory.continuations.retain(set())
        tokens = {(os.stat(path).st_dev, os.stat(path).st_ino) for path in paths}
        wanted, counts = set(paths), {'bytes': 0, 'opens': 0}
        read, safe_open = d.os.read, d.private_storage.NoLinkFolder.open_stat

        def counted_read(fd, amount):
            info = os.fstat(fd)
            raw = read(fd, amount)
            if (info.st_dev, info.st_ino) in tokens:
                counts['bytes'] += len(raw)
            return raw

        def counted_open(held, name, *args, **kwargs):
            if os.path.join(held.path, name) in wanted:
                counts['opens'] += 1
            return safe_open(held, name, *args, **kwargs)

        with patch.object(d.os, 'read', counted_read), \
                patch.object(d.private_storage.NoLinkFolder, 'open_stat', counted_open), \
                patch.object(d.continuation_storage, 'supports_stamp_reuse', return_value=True), \
                patch.object(d.time, 'monotonic', return_value=0):
            with self.assertRaises(d.ContinuationCheckDeferred):
                directory.resolve(aid, revision)
            self.assertGreater(counts['bytes'], 0)
            self.assertLessEqual(counts['bytes'], directory.max_bytes)
            self.assertGreaterEqual(counts['opens'], len(paths))
            self.assertLessEqual(counts['opens'], 6 * len(paths))
            for _ in range(16):
                try:
                    directory.resolve(aid, revision)
                    break
                except d.ContinuationCheckDeferred:
                    pass
            else:
                self.fail('Stable many-sibling check did not converge')
            counts.update(bytes=0, opens=0)
            self.assertEqual(directory.resolve(aid, revision)['agent_id'], aid)
            self.assertEqual(counts['bytes'], 0)
            self.assertEqual(counts['opens'], 2 * len(paths), 'Two relative descriptor opens per warm sibling')

    def test_warm_sibling_opens_use_checked_metadata_without_restat(self):
        aid, target, revision = self.selected()
        paths = [self.sibling(target, '%08x-0000-4000-8000-%012x' % (n, n)) for n in range(1, 12)]
        directory = self.directory(); self.complete(directory)
        wanted, active, records = set(paths), {}, []
        safe_open, fstat, close = d.private_storage.NoLinkFolder.open_stat, d.os.fstat, d.os.close

        def counted_open(held, name, *args, **kwargs):
            # Register after the safe open checked and returned its metadata.
            # A second gate query would repeat that same observation.
            fd, info = safe_open(held, name, *args, **kwargs)
            if os.path.join(held.path, name) in wanted:
                self.assertNotIn(fd, active)
                record = {'name': name, 'stats': 0, 'closed': False}
                records.append(record)
                active[fd] = record
            return fd, info

        def counted_stat(fd):
            if fd in active:
                active[fd]['stats'] += 1
            # Do not stat again merely to identify the descriptor: registration
            # above provides that identity without adding native calls.
            return fstat(fd)

        def counted_close(fd):
            record = active.pop(fd, None)
            if record is not None:
                record['closed'] = True
            return close(fd)

        with patch.object(d.continuation_storage, 'supports_stamp_reuse', return_value=False), \
                patch.object(d.time, 'monotonic', return_value=0):
            # Complete the individual verifies before counting the warm path.
            self.assertEqual(directory.resolve(aid, revision)['agent_id'], aid)
            with patch.object(d.private_storage.NoLinkFolder, 'open_stat', counted_open), \
                    patch.object(d.os, 'fstat', counted_stat), patch.object(d.os, 'close', counted_close):
                self.assertEqual(directory.resolve(aid, revision)['agent_id'], aid)
        self.assertFalse(active, 'A registered sibling descriptor escaped the check')
        self.assertEqual(len(records), 2 * len(paths), 'Two relative opens per warm sibling')
        self.assertEqual([record['stats'] for record in records], [0] * (2 * len(paths)),
                         'Use the fresh checked metadata without duplicate gate queries')
        self.assertTrue(all(record['closed'] for record in records))

    def test_warm_inventory_parses_each_id_name_once(self):
        aid, target, revision = self.selected()
        paths = [self.sibling(target, '%08x-0000-4000-8000-%012x' % (n, n)) for n in range(1, 12)]
        directory = self.directory(); self.complete(directory)
        check_id, checked = d._uuid, []

        def counted(value):
            checked.append(value)
            return check_id(value)

        with patch.object(d.time, 'monotonic', return_value=0):
            self.assertEqual(directory.resolve(aid, revision)['agent_id'], aid)
            with patch.object(d, '_uuid', counted):
                directory._claude_folder_heads(target, aid[2:])
        for filename in [target] + paths:
            native = os.path.basename(filename)[:-6]
            self.assertEqual(checked.count(native), 1, 'Reuse the checked name across both inventories and opens')

    def inventory_replacement(self, new_inode):
        aid, target, revision = self.selected()
        native = '30000000-0000-4000-8000-000000000003'
        sibling = self.sibling(target, native)
        self.append(sibling, {'type': 'file-history-snapshot', 'data': 'x' * 2048})
        before = os.stat(sibling)
        raw = self.successor_bytes(sibling, native, target, before.st_size)
        directory = self.directory(); self.covered(directory)
        iter_names, calls, changed = d.private_storage.NoLinkFolder.iter_names, [0], []

        @contextmanager
        def inventory(held):
            if held.path == os.path.dirname(target):
                calls[0] += 1
                if calls[0] == 2:
                    if new_inode:
                        replacement = sibling + '.replacement'
                        Path(replacement).write_bytes(raw)
                        os.replace(replacement, sibling)
                    else:
                        with open(sibling, 'r+b') as source:
                            source.write(raw)
                    after = os.stat(sibling)
                    self.assertEqual(after.st_size, before.st_size)
                    if new_inode:
                        self.assertNotEqual(after.st_ino, before.st_ino)
                    else:
                        self.assertEqual(after.st_ino, before.st_ino)
                    changed.append(True)
            with iter_names(held) as names:
                yield names

        with patch.object(d.private_storage.NoLinkFolder, 'iter_names', inventory), \
                patch.object(d.continuation_storage, 'supports_stamp_reuse', return_value=False), \
                patch.object(d.time, 'monotonic', return_value=0):
            with self.assertRaises(d.ContinuationCheckDeferred) as caught:
                directory.resolve(aid, revision)
        self.assertEqual(changed, [True])
        self.assertEqual(caught.exception.reason_code, 'inventory_changed' if new_inode else 'verify_changed')

    def test_new_inode_between_inventories_refuses(self):
        self.inventory_replacement(True)

    def test_same_inode_same_size_rewrite_between_inventories_refuses(self):
        self.inventory_replacement(False)


    @unittest.skipIf(os.name == 'nt', 'POSIX recycled-inode descriptor/stat simulation')
    def test_recycled_inode_with_new_version_does_not_inherit_discovery_authority(self):
        aid, target, revision = self.selected()
        native = '40000000-0000-4000-8000-000000000004'
        sibling = self.sibling(target, native)
        self.append(sibling, {'type': 'file-history-snapshot', 'data': 'x' * 2048})
        directory = self.directory(); self.complete(directory)
        old = os.stat(sibling)
        snapshot = directory.continuations.snapshot(sibling)
        self.assertEqual(snapshot.result, 'none')
        self.assertEqual(snapshot.clean_stamp[:2], (old.st_dev, old.st_ino))
        replacement = sibling + '.replacement'
        Path(replacement).write_bytes(self.successor_bytes(sibling, native, target, old.st_size))
        os.replace(replacement, sibling)
        os.utime(sibling, ns=(old.st_atime_ns, old.st_mtime_ns + 1000000))
        new = os.stat(sibling)
        self.assertNotEqual((new.st_dev, new.st_ino), (old.st_dev, old.st_ino))
        fstat, observed = d.os.fstat, []

        def recycled(info):
            if (info.st_dev, info.st_ino) != (new.st_dev, new.st_ino):
                return info
            fields = {key: getattr(info, key) for key in dir(info) if key.startswith('st_')}
            fields['st_dev'], fields['st_ino'] = old.st_dev, old.st_ino
            result = SimpleNamespace(**fields)
            observed.append(d.continued_chats.file_stamp(result))
            return result

        # Both inventories now get their authority from descriptor stats; bare
        # names do not need a separate DirEntry stat alias.
        with patch.object(d.os, 'fstat', side_effect=lambda fd: recycled(fstat(fd))), \
                patch.object(d.continuation_storage, 'supports_stamp_reuse', return_value=True), \
                patch.object(d.time, 'monotonic', return_value=0):
            with self.assertRaises(d.ContinuationCheckDeferred) as caught:
                directory.resolve(aid, revision)
        self.assertTrue(observed)
        self.assertTrue(all(stamp[:2] == snapshot.token and stamp != snapshot.clean_stamp for stamp in observed))
        self.assertEqual(caught.exception.reason_code, 'verify_changed')


    def test_republished_identical_rejected_proof_cannot_starve_private_reparse(self):
        aid, target, revision = self.selected()
        native = '50000000-0000-4000-8000-000000000005'
        sibling = self.sibling(target, native)
        directory = self.directory(); self.complete(directory)
        stale = directory.continuations.snapshot(sibling)
        self.assertEqual(stale.result, 'none')
        Path(sibling).write_bytes(self.successor_bytes(sibling, native, target))
        snapshot, publications = directory.continuations.snapshot, []

        def republished(filename):
            if filename == sibling:
                publications.append(True)
                return stale._replace(generation=stale.generation + len(publications))
            return snapshot(filename)

        outcomes = []
        with patch.object(directory.continuations, 'snapshot', republished), \
                patch.object(d.continuation_storage, 'supports_stamp_reuse', return_value=True), \
                patch.object(d.time, 'monotonic', return_value=0):
            for _ in range(12):
                try:
                    directory.resolve(aid, revision)
                except d.DirectoryError as error:
                    outcomes.append(error.reason_code)
                    if not isinstance(error, d.ContinuationCheckDeferred):
                        self.assertEqual(error.reason_code, 'continued')
                        break
                else:
                    self.fail('Republished stale negative admitted a continued-away target')
            else:
                self.fail('Identical rejected proof with new generations starved private reparsing')
        self.assertGreaterEqual(len(publications), 2)
        self.assertEqual(outcomes[0], 'verify_changed')
        self.assertEqual(outcomes[-1], 'continued')


    @unittest.skipIf(os.name == 'nt', 'POSIX folder rename ABA; Windows holds prevent the swap')
    def test_descriptor_inventory_cannot_hide_a_successor_during_folder_path_aba(self):
        aid, target, revision = self.selected()
        sibling = self.sibling(target, '60000000-0000-4000-8000-000000000006')
        directory = self.directory(); self.complete(directory)
        folder, backup = os.path.dirname(target), os.path.dirname(target) + '.held'
        old = os.stat(folder)
        scandir, calls, restored = d.os.scandir, [], []
        native = '90000000-0000-4000-8000-000000000009'

        def is_selected_folder(value):
            if type(value) is int:
                info = os.fstat(value)
                return (info.st_dev, info.st_ino) == (old.st_dev, old.st_ino)
            return os.fspath(value) == folder

        def restore():
            if os.path.isdir(backup):
                shutil.rmtree(folder)
                os.rename(backup, folder)

        @contextmanager
        def confuse_path_names(value):
            selected = is_selected_folder(value)
            if selected:
                calls.append(True)
                if len(calls) == 1:
                    os.rename(folder, backup)
                    os.mkdir(folder)
                    for original in (target, sibling):
                        name = os.path.basename(original)
                        shutil.copyfile(os.path.join(backup, name), os.path.join(folder, name))
                    Path(backup, native + '.jsonl').write_bytes(
                        self.successor_bytes('', native, target))
            try:
                with scandir(value) as entries:
                    yield entries
            finally:
                if selected and len(calls) == 2:
                    restore()
                    restored.append(True)

        try:
            with patch.object(d.os, 'scandir', confuse_path_names), \
                    patch.object(d.time, 'monotonic', return_value=0):
                with self.assertRaises(d.DirectoryError) as caught:
                    directory.resolve(aid, revision)
            self.assertEqual(calls, [True, True])
            self.assertEqual(restored, [True], 'Restore must precede final folder-path check')
            self.assertEqual(caught.exception.reason_code, 'continued')
        finally:
            restore()

    @unittest.skipIf(os.name == 'nt', 'POSIX folder replacement; Windows holds prevent the swap')
    def test_folder_replaced_after_final_inventory_with_moved_target_and_successor(self):
        aid, target, revision = self.selected()
        self.sibling(target, '60000000-0000-4000-8000-000000000006')
        directory = self.directory(); self.complete(directory)
        folder, backup = os.path.dirname(target), os.path.dirname(target) + '.held'
        target_info = os.stat(target)
        target_identity = target_info.st_dev, target_info.st_ino
        native = '90000000-0000-4000-8000-000000000009'
        iter_names, passes, replaced = d.private_storage.NoLinkFolder.iter_names, [], []

        @contextmanager
        def inventory(held):
            with iter_names(held) as names:
                yield names
            if held.path == folder:
                passes.append(True)
                if len(passes) == 2:
                    # Keep the replacement in place through the final path
                    # check. The held inventory cannot see its successor.
                    os.rename(folder, backup)
                    os.mkdir(folder)
                    os.rename(os.path.join(backup, os.path.basename(target)), target)
                    Path(folder, native + '.jsonl').write_bytes(
                        self.successor_bytes('', native, target))
                    replaced.append(True)

        with patch.object(d.private_storage.NoLinkFolder, 'iter_names', inventory), \
                patch.object(d.time, 'monotonic', return_value=0):
            with self.assertRaises(d.ContinuationCheckDeferred) as caught:
                directory.resolve(aid, revision)
        self.assertEqual(passes, [True, True])
        self.assertEqual(replaced, [True])
        current = os.stat(target)
        self.assertEqual((current.st_dev, current.st_ino), target_identity)
        self.assertTrue(Path(folder, native + '.jsonl').is_file())
        self.assertEqual(caught.exception.reason_code, 'inventory_changed')

    def test_cached_head_openers_do_not_keep_a_closed_folder_hold(self):
        aid, target, revision = self.selected()
        sibling = self.sibling(target, '70000000-0000-4000-8000-000000000007')
        directory = self.directory(); self.complete(directory)
        seed, callbacks = d.continued_chats.Continuations.seed, []

        def observe_seed(heads, filename, snapshot):
            if filename == sibling:
                callbacks.append(heads._open)
                unlisted = os.path.join(os.path.dirname(sibling), '90000000-0000-4000-8000-000000000009.jsonl')
                with patch.object(d.private_storage.NoLinkFolder, 'open_stat',
                                  side_effect=AssertionError('Unlisted path reached the held folder')):
                    with self.assertRaises(OSError):
                        heads._open(unlisted)
            return seed(heads, filename, snapshot)

        with patch.object(d.continued_chats.Continuations, 'seed', observe_seed):
            self.assertEqual(directory.resolve(aid, revision)['agent_id'], aid)
        self.assertTrue(callbacks)
        with self.assertRaises(OSError):
            callbacks[0](sibling)
        cached = directory._claude_pinned_passes[sibling]['heads']
        self.assertNotEqual(cached._open, callbacks[0])
        with patch.object(d, '_open', wraps=d._open) as cold:
            fd, _ = cached._open(sibling)
            os.close(fd)
        cold.assert_called_once_with(self.claude, sibling)
        self.assertEqual(directory.resolve(aid, revision)['agent_id'], aid)


if __name__ == '__main__':
    unittest.main()
