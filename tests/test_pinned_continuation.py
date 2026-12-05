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

    def foreign_prefix(self, target_path, foreign, *, other_folder=False, before_deciding=()):
        native = '60000000-0000-4000-8000-000000000006'
        folder = os.path.dirname(target_path)
        if other_folder:
            folder = os.path.join(self.claude, 'other-project-key')
            os.makedirs(folder, exist_ok=True)
        path = os.path.join(folder, native + '.jsonl')
        for number in range(32):
            self.append(path, {'type': 'file-history-snapshot', 'messageId': fixtures.uid(),
                               'snapshot': {'fictional': number}, 'isSnapshotUpdate': False})
        for record in before_deciding:
            if isinstance(record, bytes):
                with open(path, 'ab') as source:
                    source.write(record)
            else:
                self.append(path, record)
        boundary = {'compactMetadata': {'trigger': 'auto', 'preTokens': 1234},
                    'cwd': self.root, 'entrypoint': 'cli', 'gitBranch': 'fictional-branch',
                    'isSidechain': False, 'level': 'info', 'logicalParentUuid': fixtures.uid(),
                    'parentUuid': None, 'sessionId': foreign, 'subtype': 'compact_boundary',
                    'timestamp': '2026-12-04T12:00:00.000Z', 'type': 'system',
                    'userType': 'external', 'uuid': fixtures.uid(), 'version': '0.0.0-fictional'}
        self.append(path, boundary)
        with open(path, 'rb') as source:
            raw = source.read()
        self.assertEqual(len(raw.splitlines()), 33 + len(before_deciding))
        self.assertEqual(json.loads(raw.splitlines()[-1])['sessionId'], foreign)
        self.assertNotEqual(native, foreign)
        return native, path, len(raw)

    def append_copied_history_and_own_record(self, native, sibling, foreign):
        copied_records = 320
        self.assertGreater(copied_records, d.continued_chats.HEAD_RECORDS)
        for number in range(copied_records):
            self.append(sibling, {'type': 'user' if number % 2 else 'assistant', 'sessionId': foreign,
                                  'uuid': fixtures.uid(), 'message': {'content': 'Fictional copy.' + 'x' * 16384}})
        self.assertGreater(os.path.getsize(sibling), d.continued_chats.HEAD_BYTES)
        self.append(sibling, {'type': 'user', 'sessionId': native, 'cwd': self.root,
                              'uuid': fixtures.uid(), 'message': {'content': 'Fictional own work after the copy.'}})

    @contextmanager
    def forbid_copied_tail(self, sibling):
        token, read, observations = self.token(sibling), d.os.read, []

        def guarded(fd, amount):
            info = os.fstat(fd)
            if (info.st_dev, info.st_ino) == token:
                offset = os.lseek(fd, 0, os.SEEK_CUR)
                if offset >= d.continued_chats.READ_STEP:
                    raise OSError('Fictional copied tail must not be read')
                raw = read(fd, amount)
                observations.append((offset, len(raw)))
                return raw
            return read(fd, amount)

        with patch.object(d.os, 'read', guarded):
            yield observations

    def test_large_copied_foreign_history_allows_unrelated_target_without_reading_tail(self):
        aid, path, revision = self.selected()
        foreign = '70000000-0000-4000-8000-000000000007'
        native, sibling, decisive = self.foreign_prefix(path, foreign)
        self.append_copied_history_and_own_record(native, sibling, foreign)
        directory = self.directory(); self.covered(directory)
        self.assertFalse(directory._continued)
        with self.forbid_copied_tail(sibling) as reads, \
                patch.object(d.continuation_storage, 'supports_stamp_reuse', return_value=False), \
                patch.object(d.time, 'monotonic', return_value=0):
            resolved = directory.resolve(aid, revision)
        self.assertEqual(resolved['agent_id'], aid)
        self.assertEqual(resolved['identity_revision'], revision)
        self.assertTrue(reads)
        self.assertTrue(all(offset == 0 for offset, amount in reads), 'Only initial/prefix verification reads are needed')
        self.assertLessEqual(sum(amount for offset, amount in reads), d.continued_chats.READ_STEP + decisive)
        snapshot = directory._claude_pinned_passes[sibling]['heads'].snapshot(sibling)
        self.assertEqual(snapshot.offset, decisive, 'The proof must end at the deciding 33rd record')
        self.assertEqual(snapshot.dependencies, (foreign,))
        self.assertFalse(snapshot.eof, 'A conversation decision does not depend on the copied tail ending')

    def test_large_copied_foreign_history_refuses_its_named_target_without_reading_tail(self):
        aid, path, revision = self.selected()
        native, sibling, decisive = self.foreign_prefix(path, aid[2:])
        self.append_copied_history_and_own_record(native, sibling, aid[2:])
        directory = self.directory(); self.covered(directory)
        with self.forbid_copied_tail(sibling) as reads, \
                patch.object(d.continuation_storage, 'supports_stamp_reuse', return_value=False), \
                patch.object(d.time, 'monotonic', return_value=0):
            with self.assertRaises(d.DirectoryError) as caught:
                directory.resolve(aid, revision)
        self.assertNotIsInstance(caught.exception, d.ContinuationCheckDeferred)
        self.assertEqual(caught.exception.status, 409)
        self.assertTrue(getattr(caught.exception, 'reason_code', None))
        self.assertTrue(all(offset == 0 for offset, amount in reads))
        snapshot = directory._claude_pinned_passes[sibling]['heads'].snapshot(sibling)
        self.assertEqual(snapshot.offset, decisive)
        self.assertEqual(snapshot.dependencies, (aid[2:],))

    def test_post_deciding_foreign_tail_is_not_reclassified(self):
        aid, path, revision = self.selected()
        native, sibling, decisive = self.foreign_prefix(path, '70000000-0000-4000-8000-000000000007')
        # Once the first real conversation decides the head, later malformed or
        # compacted history is tail data, just as after an ordinary own message.
        with open(sibling, 'ab') as source:
            source.write(b'{"type": malformed fictional tail}\n')
        self.append(sibling, {'type': 'system', 'subtype': 'compact_boundary', 'sessionId': native,
                              'parentUuid': None, 'uuid': fixtures.uid()})
        self.append(sibling, {'type': 'user', 'sessionId': native, 'isCompactSummary': True,
                              'message': {'content': 'read the full transcript at: ' + path}})
        directory = self.directory(); self.covered(directory)
        with patch.object(d.time, 'monotonic', return_value=0):
            self.assertEqual(directory.resolve(aid, revision)['identity_revision'], revision)
        self.assertEqual(directory._claude_pinned_passes[sibling]['heads'].snapshot(sibling).offset, decisive)

    def test_malformed_first_deciding_record_cannot_be_excused_by_later_foreign_record(self):
        aid, path, revision = self.selected()
        self.foreign_prefix(path, '70000000-0000-4000-8000-000000000007',
                            before_deciding=(b'{"type": malformed fictional record}\n',))
        directory = self.directory(); self.covered(directory)
        with patch.object(d.time, 'monotonic', return_value=0):
            with self.assertRaises(d.DirectoryError) as caught:
                directory.resolve(aid, revision)
        self.assertEqual(caught.exception.reason_code, 'head_unknown')
        self.assertNotIsInstance(caught.exception, d.ContinuationCheckDeferred)

    def test_missing_identity_first_deciding_record_cannot_be_excused_by_later_foreign_record(self):
        aid, path, revision = self.selected()
        missing = {'type': 'system', 'subtype': 'compact_boundary', 'parentUuid': None, 'uuid': fixtures.uid()}
        self.foreign_prefix(path, '70000000-0000-4000-8000-000000000007', before_deciding=(missing,))
        directory = self.directory(); self.covered(directory)
        with patch.object(d.time, 'monotonic', return_value=0):
            with self.assertRaises(d.DirectoryError) as caught:
                directory.resolve(aid, revision)
        self.assertEqual(caught.exception.reason_code, 'head_unknown')
        self.assertNotIsInstance(caught.exception, d.ContinuationCheckDeferred)

    def assert_invalid_foreign_prefix(self, foreign):
        aid, path, revision = self.selected()
        _, sibling, _ = self.foreign_prefix(path, foreign)
        self.append(sibling, {'type': 'system', 'subtype': 'compact_boundary', 'parentUuid': None,
                              'sessionId': '70000000-0000-4000-8000-000000000007', 'uuid': fixtures.uid()})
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
        native, other, decisive = self.foreign_prefix(path, aid[2:], other_folder=True)
        directory = self.directory(); self.covered(directory)
        heads = d.continued_chats.Continuations(lambda name: d._open(self.claude, name))
        heads.advance(other, native, directory.max_bytes)
        self.assertIsNotNone(heads.state(other))
        directory._claude_pinned_passes[other] = {'heads': heads}
        with patch.object(d.time, 'monotonic', return_value=0):
            self.assertEqual(directory.resolve(aid, revision)['agent_id'], aid)
        self.assertIs(directory._claude_pinned_passes[other]['heads'], heads)

    def test_foreign_decision_survives_appended_copied_history(self):
        aid, path, revision = self.selected()
        foreign = '70000000-0000-4000-8000-000000000007'
        native, sibling, decisive = self.foreign_prefix(path, foreign)
        directory = self.directory(); self.covered(directory)
        with patch.object(d.time, 'monotonic', return_value=0), \
                patch.object(d.continuation_storage, 'supports_stamp_reuse', return_value=False):
            self.assertEqual(directory.resolve(aid, revision)['agent_id'], aid)
            self.append_copied_history_and_own_record(native, sibling, foreign)
            with self.forbid_copied_tail(sibling) as reads:
                self.assertEqual(directory.resolve(aid, revision)['agent_id'], aid)
        self.assertTrue(reads)
        self.assertTrue(all(offset == 0 for offset, amount in reads))
        self.assertEqual(directory._claude_pinned_passes[sibling]['heads'].snapshot(sibling).offset, decisive)

    def test_rewritten_first_foreign_identity_invalidates_cached_scope(self):
        aid, path, revision = self.selected()
        foreign = '70000000-0000-4000-8000-000000000007'
        _, sibling, decisive = self.foreign_prefix(path, foreign)
        directory = self.directory(); self.covered(directory)
        with patch.object(d.time, 'monotonic', return_value=0), \
                patch.object(d.continuation_storage, 'supports_stamp_reuse', return_value=False):
            self.assertEqual(directory.resolve(aid, revision)['agent_id'], aid)
            before = os.stat(sibling)
            with open(sibling, 'r+b') as source:
                raw = source.read()
                changed = raw.replace(foreign.encode(), aid[2:].encode())
                self.assertNotEqual(changed, raw)
                self.assertEqual(len(changed), len(raw))
                source.seek(0); source.write(changed)
            # Windows path-stat ctime may be creation time; force a distinct
            # mtime instead of relying on the write landing in a later tick.
            os.utime(sibling, ns=(before.st_atime_ns, before.st_mtime_ns + 4_000_000_000))
            after = os.stat(sibling)
            self.assertEqual((before.st_dev, before.st_ino, before.st_size),
                             (after.st_dev, after.st_ino, after.st_size))
            self.assertNotEqual(d.continued_chats.file_stamp(before), d.continued_chats.file_stamp(after))
            for _ in range(8):
                try:
                    directory.resolve(aid, revision)
                except d.DirectoryError as error:
                    if isinstance(error, d.ContinuationCheckDeferred):
                        continue
                    self.assertEqual(error.reason_code, 'head_unknown')
                    break
                else:
                    self.fail('A rewritten first foreign identity reused its old exclusion scope')
            else:
                self.fail('Stable rewritten scope did not converge to explicit refusal')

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
