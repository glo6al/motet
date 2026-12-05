#!/usr/bin/env python3
"""A continued Claude chat is one chat. Fictional transcripts only."""
import copy
import hashlib
import json
import os
from pathlib import Path
import sys
import tempfile
import threading
import time
import unittest
import uuid
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'src'))
import chat_directory
import continued_chats as cc
import server
from officer_messaging import MessagingError, MessagingStore

OLD = '11111111-aaaa-4aaa-8aaa-111111111111'
NEW = '22222222-bbbb-4bbb-8bbb-222222222222'
NEWER = '33333333-cccc-4ccc-8ccc-333333333333'
OTHER = '44444444-dddd-4ddd-8ddd-444444444444'


def line(record):
    return (json.dumps(record) + '\n').encode()


def state_records(ident, title='Fennel'):
    return [{'type': 'custom-title', 'customTitle': title, 'sessionId': ident},
            {'type': 'agent-name', 'agentName': title, 'sessionId': ident},
            {'type': 'queue-operation', 'operation': 'enqueue', 'sessionId': ident},
            {'type': 'file-history-snapshot', 'messageId': str(uuid.uuid4()), 'snapshot': {}, 'isSnapshotUpdate': False}]


def boundary(ident):
    return {'type': 'system', 'subtype': 'compact_boundary', 'uuid': str(uuid.uuid4()), 'parentUuid': None,
            'logicalParentUuid': str(uuid.uuid4()), 'sessionId': ident, 'isSidechain': False}


def summary(ident, folder, predecessor, text=None):
    reference = cc.REFERENCE + os.path.join(folder, predecessor + '.jsonl')
    body = text if text is not None else ('This fictional session continues an earlier one.\n\nIf you need details, '
                                          + reference + '\nContinue the fictional work.')
    return {'type': 'user', 'uuid': str(uuid.uuid4()), 'parentUuid': str(uuid.uuid4()), 'isCompactSummary': True,
            'sessionId': ident, 'isSidechain': False, 'cwd': '/fictional/project',
            'message': {'role': 'user', 'content': body}}


def attachment(ident):
    return {'type': 'attachment', 'uuid': str(uuid.uuid4()), 'sessionId': ident, 'cwd': '/fictional/project',
            'attachment': {'fictional': True}}


def continuation(ident, folder, predecessor, title='Fennel', attachments=3):
    return [*state_records(ident, title), boundary(ident), *[attachment(ident) for _ in range(attachments)],
            summary(ident, folder, predecessor),
            {'type': 'user', 'uuid': str(uuid.uuid4()), 'sessionId': ident, 'cwd': '/fictional/project',
             'message': {'role': 'user', 'content': 'Fictional next step.'}}]


def ordinary(ident, title='Fennel'):
    return [{'type': 'user', 'uuid': str(uuid.uuid4()), 'sessionId': ident, 'cwd': '/fictional/project',
             'message': {'role': 'user', 'content': 'Fictional start.'}},
            {'type': 'custom-title', 'customTitle': title, 'sessionId': ident}]


def opener(path):
    fd = os.open(path, os.O_RDONLY)
    return fd, os.fstat(fd)


def descriptor_stamp(path):
    # The product stamps open descriptors. On Windows a path stat can briefly
    # disagree with a descriptor fstat right after a write, so tests compare
    # like with like.
    fd, info = opener(path)
    try:
        return cc.file_stamp(info)
    finally:
        os.close(fd)


class HeadTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.folder = os.path.join(os.path.realpath(temp.name), 'project-key')
        os.mkdir(self.folder)
        self.heads = cc.Continuations(opener)

    def write(self, ident, records, mode='wb'):
        path = os.path.join(self.folder, ident + '.jsonl')
        with open(path, mode) as f:
            for record in records:
                f.write(record if isinstance(record, bytes) else line(record))
        return path

    def test_a_continuation_names_its_predecessor_and_links_while_it_exists(self):
        self.write(OLD, ordinary(OLD))
        path = self.write(NEW, continuation(NEW, self.folder, OLD))
        left = self.heads.advance(path, NEW, 1 << 20)
        self.assertLess(left, 1 << 20)
        result, predecessor, uid = self.heads.state(path)
        self.assertEqual((result, predecessor), ('linked', OLD))
        self.assertIsNotNone(uid)
        self.assertEqual(self.heads.links(), {NEW: OLD})

    def test_an_ordinary_chat_is_ruled_out_at_its_first_conversation_record(self):
        path = self.write(NEW, ordinary(NEW) + [{'type': 'assistant', 'message': {'content': 'x' * 3_000_000}}])
        left = self.heads.advance(path, NEW, 1 << 22)
        self.assertEqual(self.heads.state(path)[0], 'none')
        self.assertGreater(left, (1 << 22) - cc.READ_STEP - 1, 'one small step, not the whole head allowance')

    def test_a_compaction_inside_the_same_file_is_not_a_continuation(self):
        records = ordinary(NEW) + [boundary(NEW), summary(NEW, self.folder, OLD)]
        self.write(OLD, ordinary(OLD))
        path = self.write(NEW, records)
        self.heads.advance(path, NEW, 1 << 20)
        self.assertEqual(self.heads.state(path)[0], 'none')

    def test_a_head_written_in_pieces_waits_for_complete_records(self):
        self.write(OLD, ordinary(OLD))
        records = continuation(NEW, self.folder, OLD)
        raw = b''.join(line(r) for r in records)
        cut = raw.index(b'isCompactSummary') + 5                 # inside the summary record
        path = self.write(NEW, [raw[:cut]])
        self.heads.advance(path, NEW, 1 << 20)
        self.assertEqual(self.heads.state(path)[0], 'pending')
        self.assertEqual(self.heads.links(), {})
        self.write(NEW, [raw[cut:]], mode='ab')
        self.heads.advance(path, NEW, 1 << 20)
        self.assertEqual(self.heads.state(path)[:2], ('linked', OLD))

    def test_a_head_larger_than_one_budget_spans_calls(self):
        self.write(OLD, ordinary(OLD))
        records = continuation(NEW, self.folder, OLD)
        records[3]['snapshot'] = {'fictional': 'x' * 300_000}     # one large carried-over snapshot record
        path = self.write(NEW, records)
        calls = 0
        while self.heads.state(path) is None or self.heads.state(path)[0] == 'pending':
            calls += 1
            self.assertLess(self.heads.advance(path, NEW, 100_000), 100_000, 'each call reads within its budget')
            self.assertLess(calls, 20)
        self.assertGreater(calls, 2)
        self.assertEqual(self.heads.state(path)[:2], ('linked', OLD))

    def test_restoring_the_predecessor_links_without_the_successor_changing(self):
        path = self.write(NEW, continuation(NEW, self.folder, OLD))
        self.heads.advance(path, NEW, 1 << 20)
        self.assertEqual(self.heads.state(path)[:2], ('linked', OLD))
        self.assertEqual(self.heads.links(), {}, 'no predecessor file: no link')
        self.write(OLD, ordinary(OLD))
        self.assertEqual(self.heads.links(), {NEW: OLD})

    def test_references_that_are_not_one_clear_predecessor_in_this_folder_rule_it_out(self):
        self.write(OLD, ordinary(OLD))
        other_folder = self.folder + '-other'
        twice = 'x ' + cc.REFERENCE + os.path.join(self.folder, OLD + '.jsonl') + ' ' + cc.REFERENCE + os.path.join(self.folder, OLD + '.jsonl')
        cases = {
            'elsewhere': summary(NEW, other_folder, OLD),
            'itself': summary(NEW, self.folder, NEW),
            'twice': summary(NEW, self.folder, OLD, text=twice),
            'not the app reference': summary(NEW, self.folder, OLD, text='See ' + os.path.join(self.folder, OLD + '.jsonl')),
        }
        for name, record in cases.items():
            with self.subTest(name=name):
                heads = cc.Continuations(opener)
                path = self.write(NEW, [*state_records(NEW), boundary(NEW), record])
                heads.advance(path, NEW, 1 << 20)
                self.assertEqual(heads.state(path)[0], 'none')

    def test_a_predecessor_path_with_spaces_is_read_whole(self):
        spaced = os.path.join(os.path.dirname(self.folder), 'fictional user', 'project key')
        os.makedirs(spaced)
        self.folder = spaced
        self.write(OLD, ordinary(OLD))
        path = self.write(NEW, continuation(NEW, self.folder, OLD))
        self.heads.advance(path, NEW, 1 << 20)
        self.assertEqual(self.heads.state(path)[:2], ('linked', OLD))

    def test_the_scan_deadline_stops_a_head_read(self):
        self.write(OLD, ordinary(OLD))
        path = self.write(NEW, continuation(NEW, self.folder, OLD))
        self.assertEqual(self.heads.advance(path, NEW, 1 << 20, lambda: False), 1 << 20, 'nothing read past the deadline')
        self.assertEqual(self.heads.state(path)[0], 'pending')
        self.heads.advance(path, NEW, 1 << 20)
        self.assertEqual(self.heads.state(path)[:2], ('linked', OLD))

    def test_head_allowance_is_unknown_and_side_chains_are_not_continuations(self):
        many = [{'type': 'queue-operation', 'operation': 'enqueue', 'sessionId': NEW}] * (cc.HEAD_RECORDS + 1)
        path = self.write(NEW, many + continuation(NEW, self.folder, OLD))
        self.heads.advance(path, NEW, 1 << 22)
        self.assertEqual(self.heads.state(path)[0], 'unknown')
        self.assertEqual(self.heads.snapshot(path).reason, 'head_limit')
        records = continuation(NEW, self.folder, OLD)
        records[4]['isSidechain'] = True
        heads = cc.Continuations(opener)
        path = self.write(NEW, records)
        heads.advance(path, NEW, 1 << 20)
        self.assertEqual(heads.state(path)[0], 'none')

    def test_clean_snapshot_covers_every_head_pass_and_seed_is_immutable(self):
        path = self.write(NEW, [{'type': 'file-history-snapshot', 'data': 'x' * 900}, *ordinary(NEW)])
        self.heads.advance(path, NEW, 128)
        self.assertIsNone(self.heads.snapshot(path))
        self.heads.advance(path, NEW, 4096)
        snapshot = self.heads.snapshot(path)
        self.assertEqual(snapshot.clean_stamp, descriptor_stamp(path))
        self.assertIsInstance(snapshot.digest, bytes)
        with self.assertRaises(AttributeError):
            snapshot.result = 'linked'
        private = cc.Continuations(opener)
        self.assertTrue(private.seed(path, snapshot))
        self.assertEqual(private.proof(path), self.heads.proof(path))
        private.retain(set())
        self.assertEqual(self.heads.snapshot(path), snapshot)

    def test_direct_proof_and_stamp_views_stay_immutable_across_state_changes(self):
        missing = os.path.join(self.folder, OTHER + '.jsonl')
        self.assertIsNone(self.heads.proof(missing))
        self.assertIsNone(self.heads.clean_stamp(missing))
        records = [{'type': 'file-history-snapshot', 'data': 'x' * 900}, *ordinary(NEW)]
        path = self.write(NEW, records)
        self.heads.advance(path, NEW, 64)
        self.assertIsNone(self.heads.proof(path))
        self.assertIsNone(self.heads.clean_stamp(path))
        self.heads.advance(path, NEW, 4096)
        snapshot = self.heads.snapshot(path)
        info = os.stat(path)
        prefix = b''.join(line(record) for record in records[:-1])
        expected = ((info.st_dev, info.st_ino), len(prefix), hashlib.sha256(prefix).digest(), False)
        stamp = descriptor_stamp(path)
        with patch.object(self.heads, 'snapshot', side_effect=AssertionError('Full snapshot allocation')):
            proof = self.heads.proof(path)
            self.assertEqual(proof, expected)
            self.assertEqual(self.heads.clean_stamp(path), stamp)
            self.assertIsInstance(proof[2], bytes)
            with self.assertRaises(TypeError):
                proof[1] = 0
            self.heads.mark_unknown(path)
            self.assertIsNone(self.heads.proof(path))
            self.assertIsNone(self.heads.clean_stamp(path))
            self.write(NEW, ordinary(NEW))
            self.heads.advance(path, NEW, 4096)
            self.assertNotEqual(self.heads.proof(path), proof)
            self.assertEqual(proof, expected, 'a previously returned digest must not change with parser state')
        private = cc.Continuations(opener)
        with patch.object(private, 'snapshot', side_effect=AssertionError('Full snapshot allocation')):
            self.assertTrue(private.seed(path, snapshot))
            self.assertEqual(private.proof(path), expected)
            self.assertEqual(private.clean_stamp(path), stamp)
            self.assertTrue(private.seed(path, snapshot._replace(clean_stamp=None)))
            self.assertEqual(private.proof(path), expected)
            self.assertIsNone(private.clean_stamp(path))
            private.mark_unknown(path)
            self.assertIsNone(private.proof(path))
            self.assertIsNone(private.clean_stamp(path))
        self.assertEqual(proof, expected)

    def test_direct_accessors_preserve_decided_unknown_stamp_without_snapshot_copy(self):
        path = self.write(NEW, [b'{invalid JSON}\n'])
        self.heads.advance(path, NEW, 4096)
        snapshot = self.heads.snapshot(path)
        self.assertEqual(snapshot.result, 'unknown')
        stamp = descriptor_stamp(path)
        self.assertEqual(snapshot.clean_stamp, stamp)
        with patch.object(self.heads, 'snapshot', side_effect=AssertionError('Full snapshot allocation')):
            self.assertIsNone(self.heads.proof(path))
            self.assertEqual(self.heads.clean_stamp(path), stamp)
            self.heads.seed(path, snapshot._replace(clean_stamp=None))
            self.assertIsNone(self.heads.proof(path))
            self.assertIsNone(self.heads.clean_stamp(path))

    def test_rewritten_earlier_bytes_make_provenance_dirty_and_verification_fails(self):
        path = self.write(NEW, [{'type': 'file-history-snapshot', 'data': 'x' * 900}, *ordinary(NEW)])
        self.heads.advance(path, NEW, 128)
        before = os.stat(path)
        with open(path, 'r+b') as source:
            raw = source.read()
            source.seek(0)
            source.write(raw.replace(b'x', b'y'))
        os.utime(path, ns=(before.st_atime_ns, before.st_mtime_ns + 1000000))
        self.heads.advance(path, NEW, 4096)
        self.assertIsNone(self.heads.clean_stamp(path), 'last-read stamp must not bless earlier old bytes')
        proof = self.heads.proof(path)
        self.assertIsNotNone(proof)
        self.assertFalse(self.heads.verify(path, proof, 4096)[1])
        self.assertIsNone(self.heads.verified_stamp(path, proof))

    def test_inflight_copy_cannot_change_published_work_or_resurrect_retained_path(self):
        path = self.write(NEW, [{'type': 'file-history-snapshot', 'data': 'x' * (cc.READ_STEP * 3)}, *ordinary(NEW)])
        self.heads.advance(path, NEW, 128)
        published = self.heads._heads[path]
        before = published.carry
        read = os.read
        calls = []

        def observe(fd, amount):
            calls.append(True)
            if len(calls) == 2:
                self.assertEqual(published.carry, before, 'advance mutated a published head before commit')
                self.heads.retain(set())
            return read(fd, amount)

        with patch.object(cc.os, 'read', observe):
            self.heads.advance(path, NEW, cc.READ_STEP * 2)
        self.assertEqual(len(calls), 2)
        self.assertIsNone(self.heads.state(path), 'stale I/O resurrected an invalidated generation')

    def test_initial_read_invalidated_before_publication_cannot_resurrect_path(self):
        path = self.write(NEW, ordinary(NEW))
        invalidate = [True]

        def more():
            if invalidate:
                invalidate.pop()
                self.heads.retain(set())
            return True

        self.heads.advance(path, NEW, 4096, more)
        self.assertIsNone(self.heads.state(path))

    def test_malformed_and_oversized_heads_are_unknown_not_negative_proof(self):
        for raw, reason in [(b'{bad json}\n', 'malformed'), (b'[]\n', 'malformed'),
                            (line({'type': 'user', 'sessionId': 'not-a-session'}), 'identity'),
                            (line({'type': 'file-history-snapshot', 'data': 'x' * cc.HEAD_BYTES}), 'head_limit')]:
            with self.subTest(reason=reason, size=len(raw)):
                heads = cc.Continuations(opener)
                path = self.write(NEW, [raw])
                heads.advance(path, NEW, len(raw))
                self.assertEqual(heads.state(path)[0], 'unknown')
                self.assertEqual(heads.snapshot(path).reason, reason)
                self.assertIsNone(heads.proof(path))

    def test_uuid_record_with_unsupported_shape_after_boundary_is_unknown(self):
        path = self.write(NEW, [boundary(NEW),
                                {'type': 'unrecognized', 'uuid': str(uuid.uuid4()), 'sessionId': NEW}])
        self.heads.advance(path, NEW, 4096)
        self.assertEqual(self.heads.state(path)[0], 'unknown')
        self.assertEqual(self.heads.snapshot(path).reason, 'unsupported')
        self.assertIsNone(self.heads.proof(path))

    def test_verification_cannot_publish_after_retention_invalidates_its_generation(self):
        path = self.write(NEW, ordinary(NEW))
        for operation in ('read', 'close'):
            with self.subTest(invalidate_at=operation):
                heads = cc.Continuations(opener)
                heads.advance(path, NEW, 4096)
                proof = heads.proof(path)
                native = getattr(os, operation)

                def invalidate(*args):
                    result = native(*args)
                    heads.retain(set())
                    return result

                with patch.object(cc.os, operation, invalidate):
                    valid = heads.verify(path, proof, 4096)[1]
                # Closing after a completed check does not falsify its digest,
                # but it still must not resurrect an invalidated cache entry.
                self.assertEqual(valid, operation == 'close')
                self.assertIsNone(heads.state(path))
                self.assertIsNone(heads.verified_stamp(path, proof))
                self.assertNotIn(path, heads._checks)

    def test_unreadable_head_is_explicit_unknown_without_poisoning_other_head(self):
        path = self.write(NEW, ordinary(NEW))
        other = self.write(OTHER, ordinary(OTHER))

        def selective_opener(filename):
            if filename == path:
                raise OSError('fictional unreadable head')
            return opener(filename)

        heads = cc.Continuations(selective_opener)
        heads.advance(path, NEW, 4096)
        heads.advance(other, OTHER, 4096)
        self.assertEqual(heads.state(path)[0], 'unknown')
        self.assertEqual(heads.snapshot(path).reason, 'unreadable')
        self.assertIsNone(heads.proof(path))
        self.assertEqual(heads.state(other)[0], 'none')

    def test_failed_gate_open_discards_old_authority_without_reopening(self):
        path = self.write(NEW, ordinary(NEW))
        self.heads.advance(path, NEW, 4096)
        proof = self.heads.proof(path)
        self.assertTrue(self.heads.verify(path, proof, 4096)[1])
        self.assertIsNotNone(self.heads.verified_stamp(path, proof))
        with patch.object(self.heads, '_open', side_effect=AssertionError('No second open')):
            self.heads.mark_unknown(path)
        self.assertEqual(self.heads.state(path)[0], 'unknown')
        self.assertIsNone(self.heads.proof(path))
        self.assertIsNone(self.heads.verified_stamp(path, proof))
        self.assertEqual(self.heads.snapshot(path).reason, 'unreadable')

    def test_verification_io_failure_is_explicit_unknown(self):
        path = self.write(NEW, ordinary(NEW))
        self.heads.advance(path, NEW, 4096)
        proof = self.heads.proof(path)
        with patch.object(cc.os, 'read', side_effect=OSError('Fictional failed head read')):
            self.assertFalse(self.heads.verify(path, proof, 4096)[1])
        self.assertEqual(self.heads.state(path)[0], 'unknown')
        self.assertEqual(self.heads.snapshot(path).reason, 'unreadable')
        self.assertIsNone(self.heads.proof(path))

    def test_verification_cannot_mint_stamp_after_its_final_read_changes_file(self):
        path = self.write(NEW, ordinary(NEW))
        self.heads.advance(path, NEW, 4096)
        proof = self.heads.proof(path)
        read = os.read
        changed = []

        def append_after_read(fd, amount):
            raw = read(fd, amount)
            if not changed:
                self.write(NEW, [{'type': 'assistant', 'message': {'content': 'Fictional tail'}}], mode='ab')
                changed.append(True)
            return raw

        with patch.object(cc.os, 'read', append_after_read):
            self.assertFalse(self.heads.verify(path, proof, 4096)[1])
        self.assertIsNone(self.heads.verified_stamp(path, proof))

    def test_partial_verification_requires_supported_stamp_policy(self):
        path = self.write(NEW, [{'type': 'file-history-snapshot', 'data': 'x' * 900}, *ordinary(NEW)])
        self.heads.advance(path, NEW, 4096)
        proof = self.heads.proof(path)
        for _ in range(4):
            self.assertIsNone(self.heads.verify(path, proof, 512, allow_partial=False)[1])
        for _ in range(4):
            left, valid = self.heads.verify(path, proof, 512)
            if valid is True:
                break
        self.assertTrue(valid)
        fd, _ = opener(path)
        try:
            self.assertEqual(self.heads.verified_stamp(path, proof), cc.file_stamp(os.fstat(fd)))
        finally:
            os.close(fd)

    def test_preconversation_metadata_with_uuid_or_foreign_session_waits_for_real_message(self):
        examples = [attachment(NEW),
                    {'type': 'progress', 'uuid': str(uuid.uuid4()), 'parentUuid': None,
                     'data': {'type': 'hook_progress', 'hookEvent': 'SessionStart'}},
                    {'type': 'queue-operation', 'uuid': str(uuid.uuid4()), 'sessionId': OTHER},
                    {'type': 'ai-title', 'uuid': str(uuid.uuid4()), 'sessionId': OTHER},
                    {'type': 'custom-title', 'customTitle': 'Fictional Spruce', 'sessionId': OTHER},
                    {'type': 'session-owner', 'uuid': str(uuid.uuid4()), 'sessionId': OTHER},
                    {'type': 'derived-from', 'v': 1, 'sessionId': NEW,
                     'sessions': [{'type': 'claude_code_session', 'id': OLD, 'via': 'launch'}]}]
        for record in examples:
            with self.subTest(record_type=record['type']):
                prefix = line(record)
                path = self.write(NEW, [prefix, *ordinary(NEW)])
                heads = cc.Continuations(opener)
                heads.advance(path, NEW, len(prefix))
                self.assertEqual(heads.state(path)[0], 'pending', 'metadata must not decide none or unknown')
                heads.advance(path, NEW, 4096)
                self.assertEqual(heads.state(path)[0], 'none')

    def test_metadata_including_derived_from_does_not_hide_later_compaction_boundary(self):
        examples = [attachment(NEW),
                    {'type': 'custom-title', 'customTitle': 'Fictional Spruce', 'sessionId': OTHER},
                    {'type': 'derived-from', 'v': 1, 'sessionId': NEW,
                     'sessions': [{'type': 'claude_code_session', 'id': OLD, 'via': 'launch'}]}]
        for record in examples:
            with self.subTest(record_type=record['type']):
                path = self.write(NEW, [record, boundary(NEW), summary(NEW, self.folder, OLD)])
                heads = cc.Continuations(opener)
                heads.advance(path, NEW, 4096)
                self.assertEqual(heads.state(path)[:2], ('linked', OLD))

    def test_metadata_between_boundary_and_summary_keeps_continuation_visible(self):
        examples = [{'type': 'custom-title', 'customTitle': 'Fictional Spruce', 'sessionId': OTHER},
                    {'type': 'app-state', 'sessionId': OTHER}]
        examples.extend({'type': kind, 'uuid': str(uuid.uuid4()), 'sessionId': OTHER}
                        for kind in ('custom-title', 'ai-title', 'session-owner', 'queue-operation',
                                     'progress', 'agent-name', 'file-history-snapshot'))
        for record in examples:
            with self.subTest(record_type=record['type'], with_uuid='uuid' in record):
                path = self.write(NEW, [boundary(NEW), record, summary(NEW, self.folder, OLD)])
                heads = cc.Continuations(opener)
                heads.advance(path, NEW, 4096)
                self.assertEqual(heads.state(path)[:2], ('linked', OLD))

    def test_first_own_and_foreign_ordinary_records_stop_at_the_same_decisive_prefix(self):
        tail = [boundary(NEW), summary(NEW, self.folder, OLD),
                {'type': 'file-history-snapshot', 'data': 'x' * (cc.HEAD_BYTES + 1)}, b'{bad JSON}\n']
        for kind in ('user', 'assistant', 'system'):
            for sidechain in (False, True):
                for native in (NEW, OTHER):
                    with self.subTest(kind=kind, sidechain=sidechain, native=native):
                        first = {'type': kind, 'sessionId': native, 'isSidechain': sidechain,
                                 'message': {'content': 'Fictional first conversation record.'}}
                        path = self.write(NEW, [first, *tail])
                        heads = cc.Continuations(opener)
                        read, sizes = os.read, []

                        def counted(fd, amount):
                            raw = read(fd, amount)
                            sizes.append(len(raw))
                            return raw

                        budget = cc.HEAD_BYTES * 2
                        with patch.object(cc.os, 'read', counted):
                            left = heads.advance(path, NEW, budget)
                        proof = heads.proof(path)
                        dependencies = () if native == NEW else (OTHER,)
                        self.assertEqual(heads.decision(path, proof), ('none', None, None, dependencies))
                        self.assertEqual(proof[1:3], (len(line(first)), hashlib.sha256(line(first)).digest()))
                        self.assertFalse(proof[3], 'first-conversation decisions do not depend on EOF')
                        self.assertLessEqual(sum(sizes), cc.READ_STEP, 'the later large tail must not be scanned')
                        self.assertEqual(budget - left, sum(sizes))

    def test_only_the_first_foreign_id_is_immutable_and_survives_snapshot_seed(self):
        path = self.write(NEW, [{'type': 'user', 'sessionId': OTHER},
                                {'type': 'assistant', 'sessionId': OLD}, *ordinary(NEW)])
        self.heads.advance(path, NEW, 4096)
        proof = self.heads.proof(path)
        expected = ('none', None, None, (OTHER,))
        snapshot = self.heads.snapshot(path)
        self.assertEqual(len(proof), 4, 'byte-proof API stays compatible')
        self.assertEqual(len(self.heads.state(path)), 3, 'state API stays compatible')
        self.assertEqual(snapshot.dependencies, expected[3])
        with patch.object(self.heads, 'snapshot', side_effect=AssertionError('No snapshot allocation')):
            decision = self.heads.decision(path, proof)
        self.assertEqual(decision, expected)
        with self.assertRaises(TypeError):
            decision[3][0] = NEW
        private = cc.Continuations(opener)
        self.assertTrue(private.seed(path, snapshot))
        self.assertEqual(private.decision(path, private.proof(path)), expected)
        private.mark_unknown(path)
        self.assertIsNone(private.decision(path, proof))
        self.assertEqual(decision, expected)

    def test_first_foreign_boundary_is_distinct_from_genuine_own_boundary(self):
        metadata = [{'type': 'queue-operation', 'operation': 'enqueue'}] * 32
        for native in (NEW, OTHER):
            with self.subTest(boundary_session=native):
                marker = boundary(native)
                path = self.write(NEW, [*metadata, marker, summary(NEW, self.folder, OLD)])
                heads = cc.Continuations(opener)
                heads.advance(path, NEW, 4096)
                proof = heads.proof(path)
                decision = heads.decision(path, proof)
                if native == NEW:
                    self.assertEqual(decision[:2], ('linked', OLD))
                    self.assertEqual(decision[3], ())
                else:
                    self.assertEqual(decision, ('none', None, None, (OTHER,)))
                    prefix = b''.join(line(record) for record in [*metadata, marker])
                    self.assertEqual(proof[1:3], (len(prefix), hashlib.sha256(prefix).digest()))
                    self.assertFalse(proof[3])

    def test_preconversation_attachment_identity_stays_nondecisive_before_foreign_message(self):
        for metadata in ({'type': 'attachment'}, {'type': 'attachment', 'sessionId': OLD},
                         {'type': 'attachment', 'sessionId': 'not-a-session'}):
            with self.subTest(metadata=metadata):
                first = {'type': 'user', 'sessionId': OTHER}
                path = self.write(NEW, [metadata, first, boundary(NEW), summary(NEW, self.folder, OLD)])
                heads = cc.Continuations(opener)
                heads.advance(path, NEW, 4096)
                self.assertEqual(heads.decision(path, heads.proof(path)), ('none', None, None, (OTHER,)))

    def test_missing_or_invalid_first_conversation_ids_are_global_unknown(self):
        cases = [{'type': kind} for kind in ('user', 'assistant', 'system')]
        cases.extend({'type': kind, 'sessionId': native}
                     for kind in ('user', 'assistant', 'system')
                     for native in (None, '', 'not-a-session', OTHER.upper(), OTHER + '\n', 7))
        cases.extend({'type': kind, 'sessionId': native, 'isSidechain': True}
                     for kind in ('user', 'assistant', 'system')
                     for native in (None, 'not-a-session'))
        for record in cases:
            with self.subTest(record=record):
                path = self.write(NEW, [record, {'type': 'user', 'sessionId': OTHER}, *ordinary(NEW)])
                heads = cc.Continuations(opener)
                heads.advance(path, NEW, 4096)
                self.assertEqual(heads.state(path)[0], 'unknown')
                self.assertEqual(heads.snapshot(path).reason, 'identity')
                self.assertIsNone(heads.proof(path))
                self.assertIsNone(heads.decision(path, None))

    def test_foreign_conversation_after_genuine_own_boundary_is_global_unknown(self):
        path = self.write(NEW, [boundary(NEW),
                                {'type': 'user', 'sessionId': OLD, 'isCompactSummary': True},
                                summary(NEW, self.folder, OLD)])
        self.heads.advance(path, NEW, 4096)
        self.assertEqual(self.heads.state(path)[0], 'unknown')
        self.assertEqual(self.heads.snapshot(path).reason, 'identity')
        self.assertIsNone(self.heads.decision(path, None))

    def test_append_does_not_reopen_decisive_first_foreign_conversation(self):
        first = {'type': 'user', 'sessionId': OTHER}
        path = self.write(NEW, [first])
        self.heads.advance(path, NEW, 4096)
        proof = self.heads.proof(path)
        decision = self.heads.decision(path, proof)
        self.assertFalse(proof[3])
        self.write(NEW, [boundary(NEW), summary(NEW, self.folder, OLD), b'{bad JSON}\n'], mode='ab')
        self.heads.advance(path, NEW, 4096)
        self.assertEqual(self.heads.proof(path), proof)
        self.assertEqual(self.heads.decision(path, proof), decision)
        self.assertTrue(self.heads.verify(path, proof, 4096)[1])
        fd, _ = opener(path)
        try:
            self.assertEqual(self.heads.verified_stamp(path, proof), cc.file_stamp(os.fstat(fd)))
        finally:
            os.close(fd)

    def test_partial_malformed_or_overlimit_heads_before_first_decision_never_expose_scope(self):
        metadata = {'type': 'queue-operation', 'operation': 'enqueue'}
        cases = [([metadata, b'{"type":"user","sessionId":"' + OTHER.encode()], 'pending'),
                 ([metadata, b'{bad JSON}\n'], 'unknown'),
                 ([metadata] * cc.HEAD_RECORDS + [{'type': 'user', 'sessionId': OTHER}], 'unknown'),
                 ([{'type': 'file-history-snapshot', 'data': 'x' * cc.HEAD_BYTES},
                   {'type': 'user', 'sessionId': OTHER}], 'unknown')]
        for records, expected in cases:
            with self.subTest(result=expected, records=len(records)):
                path = self.write(NEW, records)
                heads = cc.Continuations(opener)
                heads.advance(path, NEW, cc.HEAD_BYTES + 4096)
                self.assertEqual(heads.state(path)[0], expected)
                self.assertIsNone(heads.proof(path))
                self.assertIsNone(heads.decision(path, None))

    def test_same_byte_proof_cannot_reuse_verified_authority_for_changed_dependencies(self):
        path = self.write(NEW, [{'type': 'user', 'sessionId': OTHER}, *ordinary(NEW)])
        self.heads.advance(path, NEW, 4096)
        proof = self.heads.proof(path)
        snapshot = self.heads.snapshot(path)
        decision = self.heads.decision(path, proof)
        self.assertTrue(self.heads.verify(path, proof, 4096)[1])
        cached = self.heads._verified[path]
        self.assertEqual(cached[0], (proof, decision))
        self.assertIsNotNone(self.heads.verified_stamp(path, proof))
        for changed in (snapshot._replace(dependencies=(OLD,)),
                        snapshot._replace(result='linked', predecessor=OLD, boundary=OTHER),
                        snapshot._replace(boundary=OTHER)):
            with self.subTest(decision=(changed.result, changed.predecessor, changed.boundary, changed.dependencies)):
                self.assertTrue(self.heads.seed(path, changed))
                self.assertEqual(self.heads.proof(path), proof)
                self.assertNotEqual(self.heads.decision(path, proof), decision)
                self.assertIsNone(self.heads.verified_stamp(path, proof), 'seed must drop earlier semantic authority')
                # Fault injection: even a stale entry surviving an invalidation
                # cannot authorize different same-byte classification metadata.
                self.heads._verified[path] = cached
                self.assertIsNone(self.heads.verified_stamp(path, proof))

    def test_partial_verify_cannot_resume_under_a_different_dependency_decision(self):
        path = self.write(NEW, [{'type': 'file-history-snapshot', 'data': 'x' * 900},
                                {'type': 'user', 'sessionId': OTHER}, *ordinary(NEW)])
        self.heads.advance(path, NEW, 4096)
        snapshot = self.heads.snapshot(path)
        proof = self.heads.proof(path)
        self.assertIsNone(self.heads.verify(path, proof, 128)[1])
        cached = self.heads._checks[path]
        self.assertEqual(cached[0], (proof, self.heads.decision(path, proof)))
        self.assertTrue(self.heads.seed(path, snapshot._replace(dependencies=(OLD,))))
        self.assertNotIn(path, self.heads._checks)
        self.heads._checks[path] = cached  # deliberately inject stale same-byte progress
        self.assertIsNone(self.heads.verify(path, proof, proof[1] - 128)[1],
                          'a changed decision must start its verification from byte zero')

    def test_dependency_decision_rejects_wrong_proofs_and_mutable_or_invalid_seed_scope(self):
        path = self.write(NEW, [{'type': 'user', 'sessionId': OTHER}, *ordinary(NEW)])
        self.heads.advance(path, NEW, 4096)
        snapshot = self.heads.snapshot(path)
        proof = self.heads.proof(path)
        self.assertIsNone(self.heads.decision(path, (proof[0], proof[1], b'wrong digest', proof[3])))
        self.assertIsNone(self.heads.decision(path, None))
        for dependencies in ([OTHER], ('invalid-session',), (OTHER, OTHER), tuple(reversed(sorted((OLD, OTHER))))):
            with self.subTest(dependencies=dependencies):
                self.assertFalse(self.heads.seed(path, snapshot._replace(dependencies=dependencies)))
        self.assertEqual(self.heads.decision(path, proof)[3], (OTHER,))

    def test_chains_competing_successors_and_unselectable_newest(self):
        everything = lambda aid: True
        self.assertEqual(cc.resolve_chains({NEW: OLD, NEWER: NEW}, everything),
                         {'c:' + OLD: 'c:' + NEWER, 'c:' + NEW: 'c:' + NEWER})
        self.assertEqual(cc.resolve_chains({NEW: OLD, OTHER: OLD}, everything), {}, 'two successors: unresolved')
        self.assertEqual(cc.resolve_chains({NEW: OLD}, lambda aid: aid != 'c:' + NEW), {}, 'not selectable yet')
        self.assertEqual(cc.resolve_chains({NEW: OLD, OLD: NEW}, everything), {}, 'a cycle')
        # A -> B is published; B -> C is parsed before C has its title: A stays hidden behind B.
        self.assertEqual(cc.resolve_chains({NEW: OLD, NEWER: NEW}, lambda aid: aid != 'c:' + NEWER),
                         {'c:' + OLD: 'c:' + NEW})


class DirectoryTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        root = os.path.realpath(temp.name)
        self.claude = os.path.join(root, 'claude')
        self.folder = os.path.join(self.claude, 'project-key')
        os.makedirs(self.folder)
        self.codex = os.path.join(root, 'codex')
        os.makedirs(os.path.join(self.codex, 'sessions'))
        self.project = os.path.join(root, 'project')
        os.mkdir(self.project)

    def write(self, ident, records, mode='wb'):
        path = os.path.join(self.folder, ident + '.jsonl')
        with open(path, mode) as f:
            for record in records:
                f.write(record if isinstance(record, bytes) else line(record))
        return path

    def chat(self, ident, records):
        for record in records:
            if record.get('cwd') == '/fictional/project':
                record['cwd'] = self.project
        return self.write(ident, records)

    def directory(self):
        d = chat_directory.ChatDirectory(self.codex, self.claude, policy={'history_days': 'all'},
                                         codex_sessions=os.path.join(self.codex, 'sessions'))
        for _ in range(50):
            if d.refresh(force=True)['complete']:
                break
        return d

    def listed(self, d):
        d.refresh(force=True)
        return sorted(row['agent_id'] for row in d.list_agents()['agents'])

    def test_the_directory_lists_one_chat_and_refuses_the_earlier_transcript(self):
        self.chat(OLD, ordinary(OLD))
        self.chat(NEW, continuation(NEW, self.folder, OLD))
        d = self.directory()
        self.assertEqual(self.listed(d), ['c:' + NEW])
        self.assertEqual(d.continued('c:' + OLD), 'c:' + NEW)
        self.assertEqual(d.continuations_published(), {'c:' + OLD: 'c:' + NEW})
        with self.assertRaises(chat_directory.DirectoryError) as caught:
            d.resolve('c:' + OLD, 'f' * 64)
        self.assertEqual(str(caught.exception.args[-1] if caught.exception.args else caught.exception), cc.CONTINUED)

    def test_nothing_is_hidden_until_the_successor_has_its_title(self):
        self.chat(OLD, ordinary(OLD))
        records = continuation(NEW, self.folder, OLD)
        records = [r for r in records if r['type'] not in ('custom-title', 'agent-name')]
        self.chat(NEW, records)
        d = self.directory()
        self.assertEqual(self.listed(d), ['c:' + OLD], 'the untitled successor is not a chat yet; the old one stays')
        self.assertEqual(d.continuations_published(), {})
        self.write(NEW, [{'type': 'custom-title', 'customTitle': 'Fennel', 'sessionId': NEW}], mode='ab')
        self.assertEqual(self.listed(d), ['c:' + NEW])

    def test_a_restored_predecessor_is_recognised_without_the_successor_changing(self):
        self.chat(NEW, continuation(NEW, self.folder, OLD))
        d = self.directory()
        self.assertEqual(self.listed(d), ['c:' + NEW])
        self.assertEqual(d.continuations_published(), {})
        self.chat(OLD, ordinary(OLD))
        for _ in range(5):
            d.refresh(force=True)
        self.assertEqual(self.listed(d), ['c:' + NEW])
        self.assertEqual(d.continuations_published(), {'c:' + OLD: 'c:' + NEW})

    def test_metadata_prefix_does_not_hide_new_successor_from_pinned_gate(self):
        self.chat(OLD, ordinary(OLD))
        examples = [attachment(NEW),
                    {'type': 'custom-title', 'customTitle': 'Fictional Spruce', 'sessionId': OTHER},
                    {'type': 'derived-from', 'v': 1, 'sessionId': NEW,
                     'sessions': [{'type': 'claude_code_session', 'id': OLD, 'via': 'launch'}]}]
        for record in examples:
            with self.subTest(record_type=record['type']):
                directory = self.directory()
                selected = next(row for row in directory.list_agents()['agents'] if row['agent_id'] == 'c:' + OLD)
                path = self.chat(NEW, [record, *continuation(NEW, self.folder, OLD)])
                self.assertEqual(directory.continuations_published(), {})
                with self.assertRaisesRegex(chat_directory.DirectoryError, 'continued'):
                    directory.resolve('c:' + OLD, selected['identity_revision'], False)
                os.unlink(path)

    def test_competing_successors_leave_every_file_listed(self):
        self.chat(OLD, ordinary(OLD))
        self.chat(NEW, continuation(NEW, self.folder, OLD))
        self.chat(NEWER, continuation(NEWER, self.folder, OLD))
        d = self.directory()
        self.assertEqual(self.listed(d), sorted(['c:' + OLD, 'c:' + NEW, 'c:' + NEWER]))


class FixtureDirectory:
    def __init__(self, targets, continued):
        self.targets, self._continued = targets, continued
        self.lock = threading.RLock()

    def list_agents(self, **kwargs):
        return {'agents': [copy.deepcopy(t) for t in self.targets.values()], 'next_cursor': None,
                'directory': {'complete': True, 'reasons': [], 'refreshed_at': time.time()}}

    def continuations_published(self):
        return dict(self._continued)

    def continued(self, aid):
        return self._continued.get(aid)

    def resolve(self, aid, revision, require_reachable=True):
        if aid in self._continued:
            raise chat_directory.DirectoryError(409, cc.CONTINUED)
        return copy.deepcopy(self.targets[aid])


class ServerTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.tmp = Path(os.path.realpath(temp.name))
        self.sessions = self.tmp / 'sessions'
        self.sessions.mkdir()
        mac = patch.object(sys, 'platform', 'darwin')
        mac.start()
        self.addCleanup(mac.stop)
        self.store = MessagingStore(str(self.tmp / 'state'), str(self.sessions))
        self.store.available = True
        self.addCleanup(self.store.close)
        patches = patch.multiple(server, AGENTS={}, LINKS={}, LINKS_PATH=str(self.tmp / 'links.json'),
                                 SEEN_SAVED={}, KNOWN_NAMES={}, LOG=[], HISTORY=None, MESSAGING=self.store)
        patches.start()
        self.addCleanup(patches.stop)
        self.directory = FixtureDirectory({}, {})
        self.store.shared.directory = self.directory

    def codex(self, name='Fennel'):
        ident = str(uuid.uuid4())
        (self.sessions / ('rollout-' + ident + '.jsonl')).write_text(
            json.dumps({'type': 'session_meta', 'payload': {'id': ident}}) + '\n')
        server.AGENTS['x:' + ident] = {'runtime': 'Codex', 'name': name}
        return 'x:' + ident

    def target(self, aid, name='Fennel', capability='reachable', provider='claude'):
        self.directory.targets[aid] = dict(
            agent_id=aid, native_id=aid[2:], name=name, provider=provider, project=str(self.tmp),
            project_label='Orchard', project_id='a' * 64, last_seen=1800000000, identity_revision='b' * 64,
            capability=capability, reason='' if capability == 'reachable' else 'No compatible live Claude channel is connected.')

    def test_the_earlier_transcripts_exact_id_gets_the_plain_sentence(self):
        self.directory._continued = {'c:' + OLD: 'c:' + NEW}
        server.AGENTS['c:' + OLD] = {'runtime': 'Claude', 'name': 'Fennel', 'cwd': str(self.tmp)}
        self.assertEqual(server.officer_message_target('c:' + OLD, cue=True), (None, None, cc.CONTINUED))

    def test_a_stage_row_of_an_earlier_transcript_is_not_a_choice(self):
        server.AGENTS['c:' + OLD] = {'runtime': 'Claude', 'name': 'Fennel', 'cwd': str(self.tmp)}
        server.AGENTS['c:' + NEW] = {'runtime': 'Claude', 'name': 'Fennel', 'cwd': str(self.tmp)}
        aid, _, text = server.officer_message_target('Fennel', cue=True)
        self.assertIsNone(aid, 'without the link, two chats share the name')
        self.directory._continued = {'c:' + OLD: 'c:' + NEW}
        self.assertEqual(server.officer_message_target('Fennel', cue=True), ('c:' + NEW, None, None))
        server.apply_continuations(server.continuation_snapshot())
        self.assertEqual(server.officer_find('Fennel'), 'c:' + NEW)

    def test_an_unavailable_continued_chat_beside_a_ready_same_name_chat_sends_nothing(self):
        self.target('c:' + NEW, capability='unavailable')
        self.target('x:' + OTHER, provider='codex')
        self.directory._continued = {'c:' + OLD: 'c:' + NEW}
        aid, _, text = server.officer_message_target('Fennel', cue=True)
        self.assertIsNone(aid)
        self.assertEqual(text, "The selected chat can't receive messages and another chat has the same name, so nothing was sent.")
        self.directory._continued = {}
        self.assertEqual(server.officer_message_target('Fennel', cue=True)[0], 'x:' + OTHER, 'an ordinary unavailable chat')

    def test_a_rollover_published_during_the_lookup_sends_nothing(self):
        # The listing publishes the link after the lookup began: it never mixes two snapshots.
        self.target('c:' + NEW, capability='unavailable')
        self.target('x:' + OTHER, provider='codex')
        directory = self.directory
        original = directory.list_agents
        def publishing(**kwargs):
            directory._continued = {'c:' + OLD: 'c:' + NEW}
            return original(**kwargs)
        with patch.object(directory, 'list_agents', side_effect=publishing):
            aid, _, text = server.officer_message_target('Fennel', cue=True)
        self.assertIsNone(aid)
        self.assertEqual(text, 'Motet is still finding chats, so nothing was sent.')

    def test_a_rollover_published_between_directory_pages_sends_nothing(self):
        # Page two's cursor goes stale when the link is published; the stage-only fallback must not run on the old snapshot.
        self.target('c:' + NEW, capability='unavailable')
        server.AGENTS['x:' + OTHER] = {'runtime': 'Codex', 'name': 'Fennel'}
        (self.sessions / ('rollout-' + OTHER + '.jsonl')).write_text(
            json.dumps({'type': 'session_meta', 'payload': {'id': OTHER}}) + '\n')
        directory = self.directory
        def paged(query=None, cursor=None, **kwargs):
            if cursor is None:
                return {'agents': [], 'next_cursor': 'page-two',
                        'directory': {'complete': True, 'reasons': [], 'refreshed_at': time.time()}}
            directory._continued = {'c:' + OLD: 'c:' + NEW}
            raise chat_directory.DirectoryError(409, 'Directory page changed; restart discovery.')
        with patch.object(directory, 'list_agents', side_effect=paged):
            aid, _, text = server.officer_message_target('Fennel', cue=True)
        self.assertIsNone(aid)
        self.assertEqual(text, 'Motet is still finding chats, so nothing was sent.')

    def test_a_fresh_submission_is_refused_after_the_receipt_lookup(self):
        aid = self.codex()
        agents = dict(server.AGENTS)
        request = str(uuid.uuid4())
        first = self.store.submit(aid, 'Fictional status?', request, agents, author='owner')
        self.directory._continued = {aid: 'x:' + OTHER}
        self.assertEqual(self.store.submit(aid, 'Fictional status?', request, agents, author='owner')['request_id'],
                         first['request_id'], 'an existing request still answers with its receipt')
        with self.assertRaises(MessagingError) as caught:
            self.store.submit(aid, 'Another fictional question?', str(uuid.uuid4()), agents, author='owner')
        self.assertEqual(str(caught.exception), cc.CONTINUED)

    def test_a_rollover_hides_only_the_row_and_loses_no_logged_records(self):
        path = self.tmp / (OLD + '.jsonl')
        stamp = '2026-12-02T10:00:00.000Z'
        path.write_bytes(line({'type': 'user', 'uuid': str(uuid.uuid4()), 'sessionId': OLD, 'cwd': str(self.tmp),
                               'timestamp': stamp, 'message': {'role': 'user', 'content': 'Fictional start.'}}))
        tail = server.ClaudeTail(str(path))
        tail.poll()
        self.directory._continued = {'c:' + OLD: 'c:' + NEW}
        server.apply_continuations(server.continuation_snapshot())
        self.assertEqual(server.AGENTS['c:' + OLD]['continued_by'], 'c:' + NEW)
        hidden_at = max(e['seq'] for e in server.LOG if e['agent'] == 'c:' + OLD and e['kind'] == 'agent'
                        and e.get('continued_by') == 'c:' + NEW)
        with open(path, 'ab') as f:
            f.write(line({'type': 'assistant', 'uuid': str(uuid.uuid4()), 'sessionId': OLD, 'timestamp': stamp,
                          'message': {'role': 'assistant', 'content': [{'type': 'text', 'text': 'Fictional final words.'}]}}))
        tail.poll()
        later = [e for e in server.LOG if e['agent'] == 'c:' + OLD and e['seq'] > hidden_at and e['kind'] != 'agent']
        self.assertTrue(later, 'the final write after the rollover is still captured')
        self.assertIn('c:' + OLD, server.AGENTS, 'the row is hidden, the agent is still followed')


if __name__ == '__main__':
    unittest.main()
