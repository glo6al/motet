#!/usr/bin/env python3
"""Fictional pinned-continuation gate contracts; no native transport or user data."""
from contextlib import contextmanager
import json
import os
from pathlib import Path
import sys
import unittest
from unittest.mock import Mock, patch

sys.path.insert(0, str(Path(__file__).resolve().parent))
import test_chat_directory as fixtures

d = fixtures.d


class PinnedContinuationTests(unittest.TestCase):
    setUp = fixtures.DirectoryTests.setUp
    tearDown = fixtures.DirectoryTests.tearDown
    append = fixtures.DirectoryTests.append
    claude_chat = fixtures.DirectoryTests.claude_chat
    directory = fixtures.DirectoryTests.directory
    complete = fixtures.DirectoryTests.complete
    selected = fixtures.PinnedClaudeTests.selected
    covered = fixtures.PinnedClaudeTests.covered

    def sibling(self, target_path, native, *, predecessor=None, large=False, other_folder=False):
        folder = os.path.dirname(target_path)
        if other_folder:
            folder = os.path.join(self.claude, 'other-project-key')
            os.makedirs(folder, exist_ok=True)
        path = os.path.join(folder, native + '.jsonl')
        if large:
            self.append(path, {'type': 'file-history-snapshot', 'data': 'x' * (3 * 1024 * 1024)})
        if predecessor:
            self.append(path, {'type': 'system', 'subtype': 'compact_boundary', 'sessionId': native,
                               'uuid': fixtures.uid(), 'parentUuid': None})
            self.append(path, {'type': 'user', 'isCompactSummary': True, 'sessionId': native,
                               'cwd': self.root, 'message': {'content': 'read the full transcript at: ' + predecessor}})
        else:
            self.append(path, {'type': 'user', 'sessionId': native, 'cwd': self.root,
                               'message': {'content': 'Fictional ordinary opening.'}})
        self.append(path, {'type': 'custom-title', 'sessionId': native, 'customTitle': 'Willow'})
        return path

    @staticmethod
    def token(path):
        info = os.stat(path)
        return info.st_dev, info.st_ino

    @contextmanager
    def fail_reads(self, path, *, after=0):
        token, read = self.token(path), d.os.read
        attempted = []

        def guarded(fd, amount):
            info = os.fstat(fd)
            if (info.st_dev, info.st_ino) == token:
                offset = os.lseek(fd, 0, os.SEEK_CUR)
                attempted.append(offset)
                if offset >= after:
                    raise OSError('Fictional unreadable bytes')
            return read(fd, amount)

        with patch.object(d.os, 'read', guarded):
            yield attempted

    def foreign_prefix(self, target_path, foreign, *, other_folder=False):
        native = '60000000-0000-4000-8000-000000000006'
        folder = os.path.dirname(target_path)
        if other_folder:
            folder = os.path.join(self.claude, 'other-project-key')
            os.makedirs(folder, exist_ok=True)
        path = os.path.join(folder, native + '.jsonl')
        for number in range(32):
            self.append(path, {'type': 'file-history-snapshot', 'messageId': fixtures.uid(),
                               'snapshot': {'fictional': number}, 'isSnapshotUpdate': False})
        boundary = {'compactMetadata': {'trigger': 'auto', 'preTokens': 1234},
                    'cwd': self.root, 'entrypoint': 'cli', 'gitBranch': 'fictional-branch',
                    'isSidechain': False, 'level': 'info', 'logicalParentUuid': fixtures.uid(),
                    'parentUuid': None, 'sessionId': foreign, 'subtype': 'compact_boundary',
                    'timestamp': '2026-12-04T12:00:00.000Z', 'type': 'system',
                    'userType': 'external', 'uuid': fixtures.uid(), 'version': '0.0.0-fictional'}
        self.append(path, boundary)
        with open(path, 'rb') as source:
            records = [json.loads(raw) for raw in source]
        self.assertEqual(len(records), 33)
        self.assertEqual(records[32]['sessionId'], foreign)
        self.assertNotEqual(native, foreign)
        return native, path

    def append_own_successor(self, native, sibling, target):
        self.append(sibling, {'type': 'system', 'subtype': 'compact_boundary', 'sessionId': native,
                              'parentUuid': None, 'uuid': fixtures.uid()})
        self.append(sibling, {'type': 'user', 'sessionId': native, 'cwd': self.root,
                              'isCompactSummary': True,
                              'message': {'content': 'read the full transcript at: ' + target}})

    def test_foreign_boundary_after_32_metadata_records_allows_unrelated_target(self):
        aid, path, revision = self.selected()
        self.foreign_prefix(path, '70000000-0000-4000-8000-000000000007')
        directory = self.directory(); self.covered(directory)
        self.assertFalse(directory._continued)
        with patch.object(d.time, 'monotonic', return_value=0):
            resolved = directory.resolve(aid, revision)
        self.assertEqual(resolved['agent_id'], aid)
        self.assertEqual(resolved['identity_revision'], revision)

    def test_foreign_boundary_naming_selected_target_is_explicit_refusal(self):
        aid, path, revision = self.selected()
        self.foreign_prefix(path, aid[2:])
        directory = self.directory(); self.covered(directory)
        with patch.object(d.time, 'monotonic', return_value=0):
            with self.assertRaises(d.DirectoryError) as caught:
                directory.resolve(aid, revision)
        self.assertNotIsInstance(caught.exception, d.ContinuationCheckDeferred)
        self.assertEqual(caught.exception.status, 409)
        self.assertTrue(getattr(caught.exception, 'reason_code', None), 'Refusal needs an explicit cause')

    def test_foreign_prefix_does_not_hide_later_own_file_successor_to_another_target(self):
        aid, path, revision = self.selected()
        foreign = '70000000-0000-4000-8000-000000000007'
        self.assertNotEqual(foreign, aid[2:])
        native, sibling = self.foreign_prefix(path, foreign)
        # The selected predecessor is unrelated to the copied foreign identity.
        # Own-file evidence later in the head must still refuse that selection.
        self.append_own_successor(native, sibling, path)
        directory = self.directory(); self.covered(directory)
        self.assertFalse(directory._continued)
        with patch.object(d.time, 'monotonic', return_value=0):
            with self.assertRaises(d.DirectoryError) as caught:
                directory.resolve(aid, revision)
        self.assertEqual(caught.exception.reason_code, 'continued')

    def test_malformed_record_after_foreign_prefix_is_not_exonerated(self):
        aid, path, revision = self.selected()
        _, sibling = self.foreign_prefix(path, '70000000-0000-4000-8000-000000000007')
        with open(sibling, 'ab') as source:
            source.write(b'{"type": malformed fictional record}\n')
        directory = self.directory(); self.covered(directory)
        with patch.object(d.time, 'monotonic', return_value=0):
            with self.assertRaises(d.DirectoryError) as caught:
                directory.resolve(aid, revision)
        self.assertEqual(caught.exception.reason_code, 'head_unknown')
        self.assertNotIsInstance(caught.exception, d.ContinuationCheckDeferred)

    def assert_invalid_foreign_prefix(self, foreign):
        aid, path, revision = self.selected()
        self.foreign_prefix(path, foreign)
        directory = self.directory(); self.covered(directory)
        with patch.object(d.time, 'monotonic', return_value=0):
            with self.assertRaises(d.DirectoryError) as caught:
                directory.resolve(aid, revision)
        self.assertEqual(caught.exception.reason_code, 'head_unknown')
        self.assertNotIsInstance(caught.exception, d.ContinuationCheckDeferred)

    def test_invalid_foreign_identity_cannot_scope_a_refusal(self):
        self.assert_invalid_foreign_prefix('not-a-native-session-id')

    def test_noncanonical_foreign_identity_cannot_scope_a_refusal(self):
        self.assert_invalid_foreign_prefix('7A000000-0000-4000-8000-000000000007')

    def test_other_folder_foreign_dependency_does_not_poison_target(self):
        aid, path, revision = self.selected()
        native, other = self.foreign_prefix(path, aid[2:], other_folder=True)
        directory = self.directory(); self.covered(directory)
        heads = d.continued_chats.Continuations(lambda name: d._open(self.claude, name))
        heads.advance(other, native, directory.max_bytes)
        self.assertIsNotNone(heads.state(other))
        directory._claude_pinned_passes[other] = {'heads': heads}
        with patch.object(d.time, 'monotonic', return_value=0):
            self.assertEqual(directory.resolve(aid, revision)['agent_id'], aid)
        self.assertIs(directory._claude_pinned_passes[other]['heads'], heads)

    def test_foreign_only_eof_growth_rechecks_a_later_own_successor(self):
        aid, path, revision = self.selected()
        native, sibling = self.foreign_prefix(path, '70000000-0000-4000-8000-000000000007')
        directory = self.directory(); self.covered(directory)
        with patch.object(d.time, 'monotonic', return_value=0):
            self.assertEqual(directory.resolve(aid, revision)['agent_id'], aid)
            self.append_own_successor(native, sibling, path)
            for _ in range(8):
                try:
                    directory.resolve(aid, revision)
                except d.DirectoryError as error:
                    if isinstance(error, d.ContinuationCheckDeferred):
                        continue
                    self.assertEqual(error.reason_code, 'continued')
                    break
                else:
                    self.fail('A grown foreign-only head hid its new own-file successor')
            else:
                self.fail('Stable grown head did not converge to continued refusal')

    def test_unreadable_deciding_head_is_explicit_unknown_not_discovery_pending(self):
        aid, path, revision = self.selected()
        sibling = self.sibling(path, '10000000-0000-4000-8000-000000000001')
        directory = self.directory(); self.covered(directory)
        with self.fail_reads(sibling) as attempted, patch.object(d.time, 'monotonic', return_value=0):
            with self.assertRaises(d.DirectoryError) as caught:
                directory.resolve(aid, revision)
        self.assertTrue(attempted)
        self.assertNotIsInstance(caught.exception, d.ContinuationCheckDeferred)
        self.assertEqual(caught.exception.reason_code, 'head_unknown')
        self.assertIn('[continuation: head_unknown]', str(caught.exception))
        self.assertNotIn('finding chats', str(caught.exception))
        self.assertIn("couldn't read a nearby chat's history", str(caught.exception))
        self.assertEqual(directory._claude_pinned_passes[sibling]['heads'].state(sibling)[0], 'unknown')

    def test_readable_again_head_recovers_without_a_stamp_change(self):
        aid, path, revision = self.selected()
        sibling = self.sibling(path, '10000000-0000-4000-8000-000000000005')
        directory = self.directory(); self.covered(directory)
        before = d.continued_chats.file_stamp(os.stat(sibling))
        with self.fail_reads(sibling), patch.object(d.time, 'monotonic', return_value=0):
            with self.assertRaises(d.DirectoryError) as caught:
                directory.resolve(aid, revision)
        self.assertEqual(caught.exception.reason_code, 'head_unknown')
        self.assertEqual(d.continued_chats.file_stamp(os.stat(sibling)), before)
        with patch.object(d.time, 'monotonic', return_value=0):
            self.assertEqual(directory.resolve(aid, revision)['agent_id'], aid)
        self.assertEqual(directory._claude_pinned_passes[sibling]['heads'].state(sibling)[0], 'none')

    def test_unreadable_verification_prefix_is_explicit_unknown(self):
        aid, path, revision = self.selected()
        sibling = self.sibling(path, '10000000-0000-4000-8000-000000000006')
        directory = self.directory(); self.covered(directory)
        token, read, calls = self.token(sibling), d.os.read, []

        def fail_verification(fd, amount):
            info = os.fstat(fd)
            if (info.st_dev, info.st_ino) == token:
                calls.append(os.lseek(fd, 0, os.SEEK_CUR))
                if len(calls) > 1:
                    raise OSError('Fictional unreadable verification prefix')
            return read(fd, amount)

        with patch.object(d.os, 'read', fail_verification), \
                patch.object(d.continuation_storage, 'supports_stamp_reuse', return_value=False), \
                patch.object(d.time, 'monotonic', return_value=0):
            with self.assertRaises(d.DirectoryError) as caught:
                directory.resolve(aid, revision)
        self.assertEqual(len(calls), 2)
        self.assertNotIsInstance(caught.exception, d.ContinuationCheckDeferred)
        self.assertEqual(caught.exception.reason_code, 'head_unknown')
        self.assertEqual(directory._claude_pinned_passes[sibling]['heads'].state(sibling)[0], 'unknown')

    def test_unreadable_tail_after_decisive_ordinary_head_does_not_block(self):
        aid, path, revision = self.selected()
        sibling = self.sibling(path, '10000000-0000-4000-8000-000000000002')
        self.append(sibling, {'type': 'assistant', 'sessionId': os.path.basename(sibling)[:-6],
                              'message': {'content': 'x' * (3 * d.continued_chats.READ_STEP)}})
        directory = self.directory(); self.covered(directory)
        with self.fail_reads(sibling, after=d.continued_chats.READ_STEP) as attempted, \
                patch.object(d.continuation_storage, 'supports_stamp_reuse', return_value=False), \
                patch.object(d.time, 'monotonic', return_value=0):
            resolved = directory.resolve(aid, revision)
        self.assertEqual(resolved['identity_revision'], revision)
        self.assertTrue(attempted)
        self.assertTrue(all(position < d.continued_chats.READ_STEP for position in attempted))
        self.assertEqual(directory._claude_pinned_passes[sibling]['heads'].state(sibling)[0], 'none')

    def test_unreadable_head_in_another_folder_does_not_poison_target(self):
        aid, path, revision = self.selected()
        other = self.sibling(path, '10000000-0000-4000-8000-000000000003', other_folder=True)
        directory = self.directory(); self.covered(directory)
        # A prior failed check in another folder may already have cached an
        # unknown head. It must not become a global gate-failure flag.
        previous = d.continued_chats.Continuations(lambda p: d._open(self.claude, p))
        previous.mark_unknown(other)
        directory._claude_pinned_passes[other] = {'heads': previous}
        with self.fail_reads(other) as attempted:
            resolved = directory.resolve(aid, revision)
        self.assertEqual(resolved['agent_id'], aid)
        self.assertEqual(attempted, [])
        self.assertIs(directory._claude_pinned_passes[other]['heads'], previous)

    def test_fresh_known_successor_refuses_even_when_another_head_is_unknown(self):
        aid, path, revision = self.selected()
        bad = self.sibling(path, '10000000-0000-4000-8000-000000000004')
        self.sibling(path, '90000000-0000-4000-8000-000000000009', predecessor=path)
        directory = self.directory(); self.covered(directory)
        self.assertFalse(directory._continued)
        with self.fail_reads(bad), patch.object(d.time, 'monotonic', return_value=0):
            with self.assertRaises(d.DirectoryError) as caught:
                directory.resolve(aid, revision)
        self.assertEqual(caught.exception.reason_code, 'continued')
        self.assertEqual(str(caught.exception), d.continued_chats.CONTINUED)
        self.assertEqual(directory._claude_pinned_passes[bad]['heads'].state(bad)[0], 'unknown')

    def test_supported_warm_large_heads_read_zero_head_bytes(self):
        aid, path, revision = self.selected()
        siblings = [self.sibling(path, '20000000-0000-4000-8000-000000000002', large=True),
                    self.sibling(path, '30000000-0000-4000-8000-000000000003', large=True)]
        directory = self.directory(); self.complete(directory, maximum=1000)
        self.assertEqual(directory.max_bytes, 2 * 1024 * 1024)
        self.assertEqual(directory.max_scan_seconds, .05)
        tokens, read, total = {self.token(p) for p in siblings}, d.os.read, [0]

        def counted(fd, amount):
            info = os.fstat(fd)
            raw = read(fd, amount)
            if (info.st_dev, info.st_ino) in tokens:
                total[0] += len(raw)
            return raw

        # This is the supported policy branch; native APFS enablement is tested
        # separately without mocking in test_continuation_storage.py.
        with patch.object(d.continuation_storage, 'supports_stamp_reuse', return_value=True), \
                patch.object(d.os, 'read', counted), patch.object(d.time, 'monotonic', return_value=0):
            self.assertEqual(directory.resolve(aid, revision)['agent_id'], aid)
            self.assertEqual(directory.resolve(aid, revision)['agent_id'], aid)
        self.assertEqual(total[0], 0)

    def test_unsupported_large_prefix_verification_stays_bounded_and_deferred(self):
        aid, path, revision = self.selected()
        sibling = self.sibling(path, '20000000-0000-4000-8000-000000000005', large=True)
        directory = self.directory(); self.complete(directory, maximum=1000)
        token, read, amounts = self.token(sibling), d.os.read, []

        def counted(fd, amount):
            info = os.fstat(fd)
            raw = read(fd, amount)
            if (info.st_dev, info.st_ino) == token:
                amounts[-1] += len(raw)
            return raw

        with patch.object(d.continuation_storage, 'supports_stamp_reuse', return_value=False), \
                patch.object(d.os, 'read', counted), patch.object(d.time, 'monotonic', return_value=0):
            for _ in range(3):
                amounts.append(0)
                with self.assertRaises(d.ContinuationCheckDeferred) as caught:
                    directory.resolve(aid, revision)
                self.assertEqual(caught.exception.reason_code, 'verify_pending')
        self.assertTrue(all(0 < amount <= directory.max_bytes for amount in amounts))

    def assert_new_successor_refusal(self, large):
        aid, path, revision = self.selected()
        directory = self.directory(); self.complete(directory, maximum=1000)
        self.assertFalse(directory._continued)
        self.sibling(path, fixtures.uid(), predecessor=path, large=large)
        outcomes = []
        with patch.object(d.continuation_storage, 'supports_stamp_reuse', return_value=True), \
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
                    self.fail('A newly continued-away target was admitted')
            else:
                self.fail('Stable successor did not converge to a refusal')
        if large:
            self.assertIn('head_pending', outcomes)
        self.assertEqual(outcomes[-1], 'continued')

    def test_new_small_successor_after_discovery_never_admits_old_target(self):
        self.assert_new_successor_refusal(False)

    def test_new_large_successor_after_discovery_never_admits_old_target(self):
        self.assert_new_successor_refusal(True)

    def test_same_inode_rewrite_after_verify_invalidates_the_decision(self):
        aid, path, revision = self.selected()
        sibling = self.sibling(path, '20000000-0000-4000-8000-000000000006')
        directory = self.directory(); self.covered(directory)
        verify, changed = d.continued_chats.Continuations.verify, []

        def rewrite(heads, filename, proof, budget, *args, **kwargs):
            outcome = verify(heads, filename, proof, budget, *args, **kwargs)
            if filename == sibling and outcome[1] is True and not changed:
                before = self.token(sibling)
                with open(sibling, 'r+b') as source:
                    raw = source.read()
                    replacement = raw.replace(b'Fictional ordinary opening.', b'Fictional revised opening..')
                    self.assertEqual(len(raw), len(replacement))
                    source.seek(0); source.write(replacement)
                self.assertEqual(self.token(sibling), before)
                changed.append(True)
            return outcome

        with patch.object(d.continued_chats.Continuations, 'verify', rewrite), \
                patch.object(d.continuation_storage, 'supports_stamp_reuse', return_value=False), \
                patch.object(d.time, 'monotonic', return_value=0):
            with self.assertRaises(d.ContinuationCheckDeferred) as caught:
                directory.resolve(aid, revision)
        self.assertEqual(changed, [True])
        self.assertEqual(caught.exception.reason_code, 'verify_changed')

    def test_target_replaced_after_sibling_verify_refuses_old_revision(self):
        aid, path, revision = self.selected()
        sibling = self.sibling(path, '20000000-0000-4000-8000-000000000007')
        directory = self.directory(); self.covered(directory)
        verify, changed = d.continued_chats.Continuations.verify, []

        def replace_target(heads, filename, proof, budget, *args, **kwargs):
            outcome = verify(heads, filename, proof, budget, *args, **kwargs)
            if filename == sibling and outcome[1] is True and not changed:
                replacement = path + '.replacement'
                with open(path, 'rb') as source, open(replacement, 'wb') as destination:
                    destination.write(source.read())
                os.replace(replacement, path)
                changed.append(True)
            return outcome

        with patch.object(d.continued_chats.Continuations, 'verify', replace_target), \
                patch.object(d.continuation_storage, 'supports_stamp_reuse', return_value=False), \
                patch.object(d.time, 'monotonic', return_value=0):
            with self.assertRaisesRegex(d.DirectoryError, 'identity changed'):
                directory.resolve(aid, revision)
        self.assertEqual(changed, [True])

    def test_cache_clear_is_safe_and_only_rebuilds_current_sibling_proof(self):
        aid, path, revision = self.selected()
        sibling = self.sibling(path, '20000000-0000-4000-8000-000000000008')
        directory = self.directory(max_entries=20); self.covered(directory)
        directory._claude_pinned_passes.update({'fictional-old-' + str(n): {} for n in range(20)})
        self.assertEqual(directory.resolve(aid, revision)['agent_id'], aid)
        self.assertEqual(set(directory._claude_pinned_passes), {sibling})

    def test_lock_and_deadline_refusals_keep_distinct_reason_codes(self):
        aid, path, revision = self.selected()
        directory = self.directory(); self.covered(directory)
        blocked = Mock(); blocked.acquire.return_value = False
        with patch.object(directory, '_claude_pinned_lock', blocked):
            with self.assertRaises(d.ContinuationCheckDeferred) as caught:
                directory.resolve(aid, revision)
        self.assertEqual(caught.exception.reason_code, 'lock_timeout')
        blocked.acquire.assert_called_once_with(timeout=directory.max_scan_seconds)
        blocked.release.assert_not_called()
        with patch.object(d.time, 'monotonic', side_effect=[0, 1]):
            with self.assertRaises(d.ContinuationCheckDeferred) as caught:
                directory._claude_folder_heads(path, aid[2:])
        self.assertEqual(caught.exception.reason_code, 'deadline')


if __name__ == '__main__':
    unittest.main()
