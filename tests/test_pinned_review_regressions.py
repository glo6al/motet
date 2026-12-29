#!/usr/bin/env python3
"""Review regressions use fictional histories and direct resolution, never transport."""
from contextlib import contextmanager
import json
import os
from pathlib import Path
import sys
import time
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parent))
import test_chat_directory as fixtures

d = fixtures.d


class PinnedReviewRegressionTests(unittest.TestCase):
    setUp = fixtures.DirectoryTests.setUp
    tearDown = fixtures.DirectoryTests.tearDown
    append = fixtures.DirectoryTests.append
    claude_chat = fixtures.DirectoryTests.claude_chat
    directory = fixtures.DirectoryTests.directory
    complete = fixtures.DirectoryTests.complete
    selected = fixtures.PinnedClaudeTests.selected
    covered = fixtures.PinnedClaudeTests.covered

    def write_sibling(self, target_path, number, *, opening_bytes=0, prelude=None, continued=False):
        native = '90000000-0000-4000-8000-' + format(number, '012x')
        path = os.path.join(os.path.dirname(target_path), native + '.jsonl')
        for record in prelude or []:
            self.append(path, record)
        if continued:
            self.append(path, {'type': 'system', 'subtype': 'compact_boundary', 'parentUuid': None,
                               'sessionId': native, 'uuid': fixtures.uid()})
            self.append(path, {'type': 'user', 'sessionId': native, 'cwd': self.root,
                               'isCompactSummary': True,
                               'message': {'content': 'read the full transcript at: ' + target_path}})
        else:
            self.append(path, {'type': 'user', 'sessionId': native, 'cwd': self.root,
                               'message': {'content': 'Fictional opening.' + 'x' * opening_bytes}})
        self.append(path, {'type': 'custom-title', 'sessionId': native, 'customTitle': 'Hazel'})
        return path

    def test_warm_500_small_siblings_resolve_with_real_production_deadline(self):
        aid, path, revision = self.selected()
        # 0.3.2 release decision (2026-12-04): Windows retains the existing
        # several-hundred-chat limit; cover 100 siblings there, 500 elsewhere.
        sibling_count = 100 if os.name == 'nt' else 500
        for number in range(1, sibling_count + 1):
            self.write_sibling(path, number)
        directory = self.directory()
        self.complete(directory, maximum=1000)
        self.assertEqual(directory.max_scan_seconds, .05)
        self.assertEqual(directory.max_bytes, 2 * 1024 * 1024)
        successes, deferred = 0, []
        # No clock patch and no elapsed-time assertion. Allow a temporarily busy
        # scheduler, but require repeated success rather than permanent deadline
        # refusal. Calls are test-only checks, not automatic transport retries.
        # The tries are bounded by time, not by a count: on a busy machine 18 of
        # 20 tries ran out of the 50 ms, and the scan itself was never wrong.
        detector = d.continuation_storage.supports_stamp_reuse
        give_up = time.monotonic() + 30
        with patch.object(d.continuation_storage, 'supports_stamp_reuse', wraps=detector) as detect:
            while time.monotonic() < give_up:
                before_calls = detect.call_count
                try:
                    result = directory.resolve(aid, revision)
                except d.ContinuationCheckDeferred as error:
                    deferred.append(error.reason_code)
                    # Only a busy machine is waited out: the scan's deadline or its lock. Nothing in this
                    # fixture changes, so any other reason is a fault at once.
                    self.assertIn(error.reason_code, ('deadline', 'lock_timeout'), 'Deferred for a reason no wait covers')
                    self.assertLessEqual(detect.call_count - before_calls, 1)
                else:
                    # All fixture siblings share one device. Check the real
                    # detector once per call, rather than once per sibling.
                    self.assertEqual(detect.call_count - before_calls, 1)
                    self.assertEqual(result['identity_revision'], revision)
                    successes += 1
                    if successes == 3:
                        break
        self.assertEqual(successes, 3, 'Warm sends never recovered: ' + repr(deferred))

    def test_unsupported_many_small_heads_make_bounded_progress(self):
        aid, path, revision = self.selected()
        siblings = [self.write_sibling(path, n, opening_bytes=40 * 1024) for n in range(1, 61)]
        directory = self.directory(); self.complete(directory, maximum=1000)
        self.assertEqual(directory.max_bytes, 2 * 1024 * 1024)
        self.assertGreater(sum(os.path.getsize(p) for p in siblings), directory.max_bytes)
        tokens = {(os.stat(p).st_dev, os.stat(p).st_ino) for p in siblings}
        read, per_call, deferred = d.os.read, [], []

        def counted(fd, amount):
            st = os.fstat(fd)
            data = read(fd, amount)
            if (st.st_dev, st.st_ino) in tokens:
                per_call[-1] += len(data)
            return data

        with patch.object(d.continuation_storage, 'supports_stamp_reuse', return_value=False), \
                patch.object(d.time, 'monotonic', return_value=0), patch.object(d.os, 'read', counted):
            for _ in range(20):
                per_call.append(0)
                try:
                    result = directory.resolve(aid, revision)
                except d.ContinuationCheckDeferred as error:
                    deferred.append(error.reason_code)
                else:
                    break
            else:
                self.fail('Stable ordinary heads never made progress: ' + repr(deferred))
        self.assertEqual(result['identity_revision'], revision)
        self.assertTrue(all(amount <= directory.max_bytes for amount in per_call))
        self.assertTrue(deferred, 'The fixture must exceed one call budget')

        # An individually completed verification may be reused off APFS, but
        # only for the very same full version. Rewrite a warm ordinary head into
        # a true continuation in place, retaining the inode and total byte size.
        sibling = siblings[0]
        native = os.path.basename(sibling)[:-6]
        before = os.stat(sibling)
        summary = (json.dumps({'type': 'user', 'sessionId': native, 'cwd': self.root,
                               'isCompactSummary': True,
                               'message': {'content': 'read the full transcript at: ' + path}}) + '\n').encode()
        boundary = {'type': 'system', 'subtype': 'compact_boundary', 'parentUuid': None,
                    'sessionId': native, 'uuid': fixtures.uid(), 'padding': ''}
        boundary['padding'] = 'x' * (before.st_size - len(summary) - len(json.dumps(boundary).encode()) - 1)
        rewritten = (json.dumps(boundary) + '\n').encode() + summary
        self.assertEqual(len(rewritten), before.st_size)
        with open(sibling, 'r+b') as source:
            source.write(rewritten)
        if os.name != 'nt':
            # POSIX change time still changes when mtime is restored. Windows's
            # ordinary stat ctime is creation time, so keep its changed mtime.
            os.utime(sibling, ns=(before.st_atime_ns, before.st_mtime_ns))
        after = os.stat(sibling)
        self.assertEqual((before.st_dev, before.st_ino, before.st_size),
                         (after.st_dev, after.st_ino, after.st_size))
        self.assertNotEqual(d.continued_chats.file_stamp(before), d.continued_chats.file_stamp(after))
        refusals = []
        with patch.object(d.continuation_storage, 'supports_stamp_reuse', return_value=False), \
                patch.object(d.time, 'monotonic', return_value=0), patch.object(d.os, 'read', counted):
            for _ in range(20):
                per_call.append(0)
                try:
                    directory.resolve(aid, revision)
                except d.DirectoryError as error:
                    refusals.append(getattr(error, 'reason_code', None))
                    if not isinstance(error, d.ContinuationCheckDeferred):
                        self.assertEqual(error.reason_code, 'continued')
                        break
                else:
                    self.fail('Changed completed proof admitted a continued-away target')
            else:
                self.fail('Changed stable head did not converge to continued refusal: ' + repr(refusals))
        self.assertTrue(all(amount <= directory.max_bytes for amount in per_call))
        self.assertEqual(refusals[-1], 'continued')

    def assert_metadata_prelude(self, kind, continued):
        aid, path, revision = self.selected()
        if kind == 'attachment':
            prelude = {'type': 'attachment', 'uuid': fixtures.uid(), 'attachment': {'kind': 'fictional'}}
        elif kind == 'foreign_title':
            prelude = {'type': 'custom-title', 'sessionId': fixtures.uid(), 'customTitle': 'Earlier fictional label'}
        else:
            prelude = {'type': 'progress', 'uuid': fixtures.uid(), 'parentUuid': None,
                       'data': {'type': 'hook_progress', 'hookEvent': 'SessionStart'}}
        self._prelude_number = getattr(self, '_prelude_number', 0) + 1
        self.write_sibling(path, self._prelude_number, prelude=[prelude], continued=continued)
        directory = self.directory(); self.covered(directory)
        with patch.object(d.time, 'monotonic', return_value=0):
            if continued:
                with self.assertRaises(d.DirectoryError) as caught:
                    directory.resolve(aid, revision)
                self.assertEqual(caught.exception.reason_code, 'continued')
            else:
                self.assertEqual(directory.resolve(aid, revision)['identity_revision'], revision)

    def test_attachment_prelude_preserves_ordinary_and_continued_decisions(self):
        for continued in (False, True):
            with self.subTest(continued=continued):
                self.assert_metadata_prelude('attachment', continued)

    def test_foreign_title_prelude_preserves_ordinary_and_continued_decisions(self):
        for continued in (False, True):
            with self.subTest(continued=continued):
                self.assert_metadata_prelude('foreign_title', continued)

    def test_hook_progress_prelude_preserves_ordinary_and_continued_decisions(self):
        for continued in (False, True):
            with self.subTest(continued=continued):
                self.assert_metadata_prelude('hook_progress', continued)

    def test_sibling_deleted_after_final_inventory_is_retryable(self):
        aid, path, revision = self.selected()
        sibling = self.write_sibling(path, 1)
        directory = self.directory(); self.covered(directory)
        iter_names, passes, removed = d.private_storage.NoLinkFolder.iter_names, [], []

        @contextmanager
        def inventory(folder):
            with iter_names(folder) as names:
                yield names
            if folder.path == os.path.dirname(path):
                passes.append(True)
                if len(passes) == 2:
                    os.unlink(sibling)
                    removed.append(True)

        with patch.object(d.private_storage.NoLinkFolder, 'iter_names', inventory), \
                patch.object(d.time, 'monotonic', return_value=0):
            with self.assertRaises(d.ContinuationCheckDeferred) as caught:
                directory.resolve(aid, revision)
        self.assertEqual(removed, [True])
        self.assertEqual(caught.exception.reason_code, 'inventory_changed')


if __name__ == '__main__':
    unittest.main()
