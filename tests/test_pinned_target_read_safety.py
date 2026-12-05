#!/usr/bin/env python3
"""Selected-target checkpoints and work bounds; fictional histories, no transport."""
import copy
import json
import os
from pathlib import Path
import sys
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parent))
import test_chat_directory as fixtures

d = fixtures.d
CHUNK = 524288
MIB = 1024 * 1024
FOREIGN = '70000000-0000-4000-8000-000000000007'


class PinnedTargetReadSafetyTests(unittest.TestCase):
    setUp = fixtures.DirectoryTests.setUp
    tearDown = fixtures.DirectoryTests.tearDown
    append = fixtures.DirectoryTests.append
    claude_chat = fixtures.DirectoryTests.claude_chat
    directory = fixtures.DirectoryTests.directory
    covered = fixtures.PinnedClaudeTests.covered

    def write_history(self, path, native, total, *, first_native=None):
        lines = [dict(type='user', cwd=self.root, sessionId=first_native or native,
                      message={'content': 'Fictional opening.'}),
                 dict(type='custom-title', customTitle='Larch', sessionId=native)]
        prefix = b''.join((json.dumps(value) + '\n').encode() for value in lines)
        header = (json.dumps({'type': 'assistant', 'sessionId': native})[:-1] + ',"message":{"content":"').encode()
        ending = b'"}}\n'
        left = total - len(prefix) - len(header) - len(ending)
        self.assertGreater(left, 0)
        with open(path, 'wb') as out:
            out.write(prefix + header)
            block = b'x' * 65536
            while left:
                count = min(left, len(block)); out.write(block[:count]); left -= count
            out.write(ending)
        self.assertEqual(os.path.getsize(path), total)

    def read_broad(self, directory, aid, path):
        result = directory._read_chat('claude', path, aid[2:], directory.max_bytes)
        if path in directory._files:
            # refresh attaches these filename facts after its ordinary read.
            directory._files[path].update(provider='claude', ident=aid[2:])
        return result

    def checkpoint(self, total=3 * MIB):
        aid, path = self.claude_chat(name='Larch')
        self.write_history(path, aid[2:], total)
        directory = self.directory(); self.covered(directory)
        _, done = self.read_broad(directory, aid, path)
        broad = directory._files[path]
        self.assertFalse(done)
        self.assertEqual(broad['offset'], CHUNK)
        self.assertTrue(broad['native_id_verified'])
        self.assertTrue(broad['parser'].active)
        return aid, path, directory, broad

    @staticmethod
    def fingerprint(state):
        result = copy.deepcopy(state)
        if 'parser' in result:
            result['parser'] = result['parser'].__dict__
        return result

    def pending(self, directory, aid):
        with self.assertRaises(d.DirectoryError) as caught:
            directory.claude_metadata(aid, None)
        self.assertEqual(str(caught.exception), d.DISCOVERY_PENDING)

    def unavailable(self, directory, aid):
        with self.assertRaises(d.DirectoryError) as caught:
            directory.claude_metadata(aid, None)
        self.assertNotEqual(str(caught.exception), d.DISCOVERY_PENDING)
        self.assertIn('unverified', str(caught.exception))

    def test_done_partial_seed_retains_escaped_parser_and_deep_copies_all_mutable_state(self):
        aid, path = self.claude_chat(name='Larch')
        record = (json.dumps({'type': 'custom-title', 'sessionId': aid[2:],
                              'customTitle': 'Fictional "quoted" title'}) + '\n').encode()
        cut = record.index(b'\\"') + 1
        with open(path, 'ab') as out: out.write(record[:cut])
        directory = self.directory(); self.covered(directory)
        self.read_broad(directory, aid, path)
        broad = directory._files[path]
        self.assertTrue(broad['done'] and broad['partial'])
        self.assertTrue(broad['parser'].escape)
        broad['meta']['fixture'] = {'nested': []}
        self.assertIsNotNone(directory._entry('claude', path, aid[2:], broad, {}))
        before = self.fingerprint(broad)
        with open(path, 'ab') as out: out.write(record[cut:])
        original, seeded = directory._read_chat_locked, []

        def observe(*args, **kwargs):
            selected = directory._claude_selected.get(path)
            self.assertIsNotNone(selected, 'The done+partial broad parser must seed the cold selected reader')
            self.assertTrue(selected['done'] and selected['partial'])
            for key in ('parser', 'meta'):
                self.assertIsNot(selected[key], broad[key])
            self.assertIsNot(selected['parser'].buffer, broad['parser'].buffer)
            self.assertIsNot(selected['parser'].values, broad['parser'].values)
            # Publication caches are rebuilt by the selected path, never shared.
            self.assertNotIn('base_cache', selected)
            self.assertNotIn('project_cache', selected)
            self.assertEqual(selected['parser'].__dict__, broad['parser'].__dict__)
            seeded.append(selected)
            return original(*args, **kwargs)

        with patch.object(directory, '_read_chat_locked', observe), \
                patch.object(d.time, 'monotonic', return_value=d.time.monotonic()):
            proof = directory.claude_metadata(aid, None)
        self.assertEqual(proof['name'], 'Fictional "quoted" title')
        self.assertEqual(len(seeded), 1)
        selected = directory._claude_selected[path]
        selected['meta']['fixture']['nested'].append('selected')
        if 'base_cache' in selected:
            self.assertIsNot(selected['base_cache'], broad['base_cache'])
        selected['parser'].values['fixture'] = 'selected'
        selected['parser'].buffer.extend(b'x')
        self.assertEqual(self.fingerprint(broad), before)

    def test_unsafe_seed_flags_survive_missing_native_marker_and_changed_stamp(self):
        for flag in ('invalid', 'uncertain', 'skip'):
            for native_marker in (False, None):
                with self.subTest(flag=flag, native_marker=native_marker):
                    aid, path, directory, broad = self.checkpoint()
                    broad[flag] = True
                    if native_marker is None: broad.pop('native_id_verified', None)
                    else: broad['native_id_verified'] = native_marker
                    # Defeat the old same-stamp broad veto: refusal must come
                    # from retained selected evidence, not an incidental veto.
                    self.append(path, {'type': 'assistant', 'sessionId': aid[2:],
                                       'message': {'content': 'Fictional appended work.'}})
                    with patch.object(d.time, 'monotonic', return_value=d.time.monotonic()):
                        self.unavailable(directory, aid)
                    self.assertTrue(directory._claude_selected[path][flag])
                    self.assertTrue(broad[flag])

    def test_done_checkpoint_without_observed_native_identity_cannot_issue_proof(self):
        for marker in (False, None):
            with self.subTest(marker=marker):
                aid, path = self.claude_chat(name='Larch')
                with open(path, 'w') as out:
                    out.write(json.dumps({'type': 'user', 'cwd': self.root,
                                          'message': {'content': 'Fictional identity-free record.'}}) + '\n')
                directory = self.directory(); self.covered(directory)
                self.read_broad(directory, aid, path)
                broad = directory._files[path]
                if marker is False: broad['native_id_verified'] = False
                else: broad.pop('native_id_verified', None)
                self.assertTrue(broad['done'])
                with patch.object(d.time, 'monotonic', return_value=d.time.monotonic()):
                    self.unavailable(directory, aid)
                self.assertFalse(directory._claude_selected[path].get('native_id_verified'))

    def test_captured_foreign_identity_in_partial_record_becomes_terminal_on_completion(self):
        aid, path = self.claude_chat(name='Larch')
        raw = (json.dumps({'type': 'assistant', 'sessionId': FOREIGN,
                           'message': {'content': 'Fictional incomplete content.'}}) + '\n').encode()
        cut = raw.index(b'incomplete') + 3
        with open(path, 'ab') as out: out.write(raw[:cut])
        directory = self.directory(); self.covered(directory)
        self.read_broad(directory, aid, path)
        broad = directory._files[path]
        self.assertTrue(broad['done'] and broad['partial'])
        self.assertFalse(broad['invalid'])
        self.assertEqual(broad['parser'].values['sessionId'], FOREIGN)
        with open(path, 'ab') as out: out.write(raw[cut:])
        with patch.object(d.time, 'monotonic', return_value=d.time.monotonic()):
            self.unavailable(directory, aid)
        self.assertTrue(directory._claude_selected[path]['invalid'])
        self.assertFalse(broad['invalid'], 'Selected completion must not mutate the broad checkpoint')

    def test_existing_selected_progress_catches_up_from_newer_broad_checkpoint(self):
        # An early lookup (for example a plugin registering right after a
        # restart) must not leave the selected cache permanently behind.
        aid, path, directory, broad = self.checkpoint(total=8 * MIB)
        with patch.object(d.time, 'monotonic', return_value=d.time.monotonic()):
            self.pending(directory, aid)
        selected = directory._claude_selected[path]
        start = selected['offset']
        while broad['offset'] <= start:
            self.read_broad(directory, aid, path)
        ahead = broad['offset']
        self.assertGreater(ahead, start)
        read, offsets = d.os.read, []
        token = selected['token']
        def observed(fd, amount):
            info = os.fstat(fd)
            if (info.st_dev, info.st_ino) == token: offsets.append(os.lseek(fd, 0, os.SEEK_CUR))
            return read(fd, amount)
        with patch.object(d.os, 'read', observed), patch.object(d.time, 'monotonic', return_value=d.time.monotonic()):
            try:
                directory.claude_metadata(aid, None)
            except d.DirectoryError as error:
                self.assertEqual(str(error), d.DISCOVERY_PENDING)
        adopted = directory._claude_selected[path]
        self.assertIsNot(adopted, selected)
        self.assertEqual(offsets[0], ahead, 'The selected read continues from the newer broad checkpoint')
        for key in ('parser', 'meta'):
            self.assertIsNot(adopted.get(key), broad.get(key))

    def early_then_broad(self, total):
        aid, path = self.claude_chat(name='Larch')
        self.write_history(path, aid[2:], total)
        directory = self.directory(); self.covered(directory)
        with patch.object(d.time, 'monotonic', return_value=d.time.monotonic()):
            self.pending(directory, aid)        # early lookup, no broad progress yet
        selected = directory._claude_selected[path]
        self.assertLess(selected['offset'], total)
        for _ in range(4 * total // CHUNK + 4):
            _, done = self.read_broad(directory, aid, path)
            if done: break
        broad = directory._files[path]
        self.assertTrue(broad['done'])
        return aid, path, directory, selected, broad

    def test_early_lookup_then_completed_discovery_sends_in_one_lookup(self):
        aid, path, directory, selected, broad = self.early_then_broad(12 * MIB)
        self.assertGreater(12 * MIB - selected['offset'], directory.max_bytes)
        with patch.object(d.time, 'monotonic', return_value=d.time.monotonic()):
            proof = directory.claude_metadata(aid, None)
        self.assertEqual(proof['agent'], aid)

    def test_selected_problem_flags_survive_catch_up(self):
        for flag in ('invalid', 'uncertain', 'skip'):
            with self.subTest(flag=flag):
                aid, path, directory, selected, broad = self.early_then_broad(6 * MIB)
                selected[flag] = True
                self.assertFalse(broad.get(flag))
                with patch.object(d.time, 'monotonic', return_value=d.time.monotonic()):
                    self.unavailable(directory, aid)
                self.assertTrue(directory._claude_selected[path][flag])
                self.assertFalse(broad.get(flag), 'Catch-up must not change the broad checkpoint')

    def test_reset_seen_only_by_selected_is_never_undone_by_catch_up(self):
        # Review finding: selected sees an in-place shrink and restarts; broad,
        # which never saw the larger size, treats later growth as an append.
        aid, path = self.claude_chat(name='Larch')
        self.write_history(path, aid[2:], 8 * MIB)
        directory = self.directory(); self.covered(directory)
        self.read_broad(directory, aid, path)                     # broad: one chunk of the 8 MiB version
        broad = directory._files[path]
        broad['size'] = 6 * MIB                                   # broad last saw a smaller file
        with patch.object(d.time, 'monotonic', return_value=d.time.monotonic()):
            self.pending(directory, aid)                          # selected observes 8 MiB
        token = directory._claude_selected[path]['token']
        self.write_history(path, aid[2:], 7 * MIB, first_native=FOREIGN)   # in-place rewrite, smaller
        self.assertEqual((os.stat(path).st_dev, os.stat(path).st_ino), token)
        with patch.object(d.time, 'monotonic', return_value=d.time.monotonic()):
            try:
                directory.claude_metadata(aid, None)
            except d.DirectoryError:
                pass
        selected = directory._claude_selected[path]
        self.assertTrue(selected['reset'])
        for _ in range(64):
            _, done = self.read_broad(directory, aid, path)
            if done: break
        self.assertGreater(broad['offset'], selected['offset'])
        with patch.object(d.time, 'monotonic', return_value=d.time.monotonic()):
            with self.assertRaises(d.DirectoryError):
                directory.claude_metadata(aid, None)
        self.assertIs(directory._claude_selected[path], selected, 'A reset seen by selected must not be undone')

    def test_newer_broad_version_does_not_inherit_old_selected_problem(self):
        # Review finding: a problem from an older version must not stick to a
        # clean in-place rewrite that broad has already reread from the start.
        aid, path = self.claude_chat(name='Larch')
        self.write_history(path, aid[2:], 6 * MIB)
        directory = self.directory(); self.covered(directory)
        with patch.object(d.time, 'monotonic', return_value=d.time.monotonic()):
            self.pending(directory, aid)
        selected = directory._claude_selected[path]
        selected['invalid'] = True                                # problem seen in the old version
        self.append(path, {'type': 'assistant', 'sessionId': aid[2:], 'message': {'content': 'x' * (2 * MIB)}})
        self.read_broad(directory, aid, path)                     # broad first sees the larger file
        self.write_history(path, aid[2:], 7 * MIB)                # clean in-place rewrite, smaller than broad saw
        for _ in range(64):
            _, done = self.read_broad(directory, aid, path)
            if done: break
        broad = directory._files[path]
        self.assertTrue(broad['done'] and broad['reset'])
        self.assertGreater(broad['lineage_at'], selected['lineage_at'])
        with patch.object(d.time, 'monotonic', return_value=d.time.monotonic()):
            proof = directory.claude_metadata(aid, None)
        self.assertEqual(proof['agent'], aid)
        self.assertFalse(directory._claude_selected[path]['invalid'])

    def test_checkpoint_copy_leaves_publication_caches_behind(self):
        aid, path, directory, selected, broad = self.early_then_broad(6 * MIB)
        sentinel_project, sentinel_base = ('fixture', 'fixture'), (('fixture',), {})
        broad['project_cache'], broad['base_cache'] = sentinel_project, sentinel_base
        with patch.object(d.time, 'monotonic', return_value=d.time.monotonic()):
            directory.claude_metadata(aid, None)
        adopted = directory._claude_selected[path]
        self.assertIsNot(adopted, selected)
        self.assertIsNot(adopted.get('project_cache'), sentinel_project)
        self.assertIsNot(adopted.get('base_cache'), sentinel_base)
        self.assertFalse(adopted['reset'])

    def test_no_catch_up_from_other_version_older_observation_or_behind_checkpoint(self):
        for case in ('token', 'older', 'behind'):
            with self.subTest(case=case):
                aid, path, directory, selected, broad = self.early_then_broad(6 * MIB)
                if case == 'token':
                    broad['token'] = (broad['token'][0], broad['token'][1] + 1)
                elif case == 'older':
                    broad['checked_at'] = selected['checked_at'] - 1
                else:
                    broad['offset'] = selected['offset']
                with patch.object(d.time, 'monotonic', return_value=d.time.monotonic()):
                    self.pending(directory, aid)
                self.assertIs(directory._claude_selected[path], selected)

    def assert_selected_reset(self, change):
        aid, path, directory, broad = self.checkpoint(total=6 * MIB)
        with patch.object(d.time, 'monotonic', return_value=d.time.monotonic()): self.pending(directory, aid)
        selected = directory._claude_selected[path]
        old_offset, old_size = selected['offset'], selected['size']
        before = self.fingerprint(broad)
        if change == 'replacement':
            replacement = path + '.replacement'
            self.write_history(replacement, aid[2:], old_size, first_native=FOREIGN)
            os.replace(replacement, path)
        else:
            total = (old_offset + CHUNK if change == 'unread_suffix' else
                     max(CHUNK, old_offset - CHUNK) if change == 'below_offset' else old_size)
            self.write_history(path, aid[2:], total, first_native=FOREIGN)
            old = selected['mtime']
            os.utime(path, ns=(os.stat(path).st_atime_ns, old + 4_000_000_000))
        read, offsets = d.os.read, []
        def observed(fd, amount):
            offsets.append(os.lseek(fd, 0, os.SEEK_CUR))
            return read(fd, amount)
        with patch.object(d.os, 'read', observed), patch.object(d.time, 'monotonic', return_value=d.time.monotonic()):
            self.unavailable(directory, aid)
        self.assertEqual(offsets[0], 0, 'Detected replacement/rewrite/truncation must discard the old parser')
        self.assertIsNot(directory._claude_selected[path], selected)
        self.assertTrue(directory._claude_selected[path]['invalid'])
        self.assertEqual(self.fingerprint(broad), before)

    def test_seeded_selected_checkpoint_is_discarded_on_inode_replacement(self): self.assert_selected_reset('replacement')
    def test_seeded_selected_checkpoint_is_discarded_on_unread_suffix_truncation(self): self.assert_selected_reset('unread_suffix')
    def test_seeded_selected_checkpoint_is_discarded_on_truncation_below_offset(self): self.assert_selected_reset('below_offset')
    def test_seeded_selected_checkpoint_is_discarded_on_same_size_rewrite(self): self.assert_selected_reset('same_size')

    def test_broad_refresh_cannot_erase_same_size_or_unread_suffix_reset_evidence(self):
        for change in ('same_size', 'unread_suffix'):
            with self.subTest(change=change):
                aid, path, directory, broad = self.checkpoint(total=3 * MIB)
                total = broad['size'] if change == 'same_size' else broad['offset'] + CHUNK
                self.write_history(path, aid[2:], total, first_native=FOREIGN)
                os.utime(path, ns=(os.stat(path).st_atime_ns, broad['mtime'] + 4_000_000_000))
                self.read_broad(directory, aid, path)
                self.assertTrue(directory._files[path]['invalid'], 'Broad rescan must observe the rewritten identity')
                with patch.object(d.time, 'monotonic', return_value=d.time.monotonic()):
                    self.unavailable(directory, aid)
                self.assertTrue(directory._claude_selected[path]['invalid'])

    def test_only_selected_call_loops_and_two_mib_progress_survives_the_next_call(self):
        aid, path, directory, broad = self.checkpoint(total=4 * MIB + 128)
        self.assertEqual(directory.max_bytes, 2 * MIB)
        broad_start = broad['offset']
        self.read_broad(directory, aid, path)
        self.assertEqual(broad['offset'] - broad_start, CHUNK, 'Broad scheduling must remain one chunk')
        before = self.fingerprint(broad)
        start = broad['offset']
        read, calls, per_call = d.os.read, [], []
        def observed(fd, amount):
            offset = os.lseek(fd, 0, os.SEEK_CUR)
            raw = read(fd, amount); calls.append((offset, len(raw))); return raw
        with patch.object(d.os, 'read', observed), patch.object(d.time, 'monotonic', return_value=d.time.monotonic()):
            self.pending(directory, aid)
            per_call.append(list(calls)); calls.clear()
            checkpoint = directory._claude_selected[path]['offset']
            proof = directory.claude_metadata(aid, None)
            per_call.append(list(calls))
        self.assertEqual(checkpoint, start + 2 * MIB)
        self.assertEqual(sum(amount for offset, amount in per_call[0]), 2 * MIB)
        self.assertEqual(len(per_call[0]), 4)
        self.assertEqual(per_call[1][0][0], checkpoint)
        remaining = os.path.getsize(path) - checkpoint
        self.assertEqual(len(per_call[1]), (remaining + CHUNK - 1) // CHUNK,
                         'Snapshot EOF must not cause an extra zero-byte read')
        self.assertTrue(all(amount > 0 for offset, amount in per_call[1]))
        self.assertEqual(sum(amount for offset, amount in per_call[1]), remaining)
        self.assertLessEqual(sum(amount for offset, amount in per_call[1]), directory.max_bytes)
        self.assertEqual(proof['agent'], aid)
        self.assertEqual(self.fingerprint(broad), before)

    def test_expired_selected_deadline_still_reads_exactly_one_chunk(self):
        aid, path, directory, broad = self.checkpoint(total=4 * MIB)
        read, calls, ticks = d.os.read, [], [0]
        initial = d.time.monotonic()
        def clock():
            ticks[0] += 1
            return initial if ticks[0] == 1 else initial + 1
        def observed(fd, amount):
            raw = read(fd, amount); calls.append(len(raw)); return raw
        with patch.object(d.os, 'read', observed), patch.object(d.time, 'monotonic', side_effect=clock), \
                patch.object(directory, '_state', wraps=directory._state) as observed_state:
            self.pending(directory, aid)
        self.assertEqual(observed_state.call_count, 1, 'One metadata call uses one descriptor snapshot')
        self.assertEqual(calls, [CHUNK], 'An expired deadline allows one chunk, never zero or a restarted budget')
        self.assertEqual(directory._claude_selected[path]['offset'], broad['offset'] + CHUNK)

    def test_empty_read_after_truncation_stops_without_spinning_or_issuing_proof(self):
        aid, path, directory, broad = self.checkpoint(total=3 * MIB)
        start, read, calls = broad['offset'], d.os.read, []
        before = self.fingerprint(broad)
        def truncate(fd, amount):
            calls.append(os.lseek(fd, 0, os.SEEK_CUR))
            self.assertEqual(len(calls), 1, 'An empty read must end the selected loop')
            os.truncate(path, start)
            return read(fd, amount)
        with patch.object(d.os, 'read', truncate), patch.object(d.time, 'monotonic', return_value=d.time.monotonic()):
            self.pending(directory, aid)
        self.assertEqual(calls, [start])
        self.assertEqual(directory._claude_selected[path]['offset'], start)
        self.assertEqual(self.fingerprint(broad), before)


if __name__ == '__main__':
    unittest.main()
