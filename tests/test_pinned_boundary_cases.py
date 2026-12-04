#!/usr/bin/env python3
"""Fictional missing-head, age-policy, volume and replacement pin boundaries."""
from contextlib import contextmanager
import json
import os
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
        read, safe_open = d.os.read, d._open

        def counted_read(fd, amount):
            info = os.fstat(fd)
            raw = read(fd, amount)
            if (info.st_dev, info.st_ino) in tokens:
                counts['bytes'] += len(raw)
            return raw

        def counted_open(root, path):
            if path in wanted:
                counts['opens'] += 1
            return safe_open(root, path)

        with patch.object(d.os, 'read', counted_read), patch.object(d, '_open', counted_open), \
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
            self.assertGreaterEqual(counts['opens'], len(paths))
            self.assertLessEqual(counts['opens'], 3 * len(paths))

    def inventory_replacement(self, new_inode):
        aid, target, revision = self.selected()
        native = '30000000-0000-4000-8000-000000000003'
        sibling = self.sibling(target, native)
        self.append(sibling, {'type': 'file-history-snapshot', 'data': 'x' * 2048})
        before = os.stat(sibling)
        raw = self.successor_bytes(sibling, native, target, before.st_size)
        directory = self.directory(); self.covered(directory)
        scandir, calls, changed = d.os.scandir, [0], []

        @contextmanager
        def inventory(folder):
            if os.fspath(folder) == os.path.dirname(target):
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
            with scandir(folder) as items:
                yield items

        with patch.object(d.os, 'scandir', inventory), \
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
        fstat, scandir, observed = d.os.fstat, d.os.scandir, []

        def recycled(info):
            if (info.st_dev, info.st_ino) != (new.st_dev, new.st_ino):
                return info
            fields = {key: getattr(info, key) for key in dir(info) if key.startswith('st_')}
            fields['st_dev'], fields['st_ino'] = old.st_dev, old.st_ino
            result = SimpleNamespace(**fields)
            observed.append(d.continued_chats.file_stamp(result))
            return result

        @contextmanager
        def inventory(folder):
            with scandir(folder) as entries:
                def wrapped(entry):
                    return SimpleNamespace(name=entry.name, path=entry.path,
                                           is_symlink=entry.is_symlink, is_file=entry.is_file,
                                           stat=lambda **kwargs: recycled(entry.stat(**kwargs)))
                yield map(wrapped, entries)

        # Both descriptor stats and inventory report the recycled token while
        # preserving the replacement's actual size and changed full timestamps.
        with patch.object(d.os, 'fstat', side_effect=lambda fd: recycled(fstat(fd))), \
                patch.object(d.os, 'scandir', inventory), \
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


if __name__ == '__main__':
    unittest.main()
