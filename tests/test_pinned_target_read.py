#!/usr/bin/env python3
"""Large active target regression; fictional files and resolution only."""
import json
import os
from pathlib import Path
import sys
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parent))
import test_chat_directory as fixtures

d = fixtures.d


class PinnedTargetReadTests(unittest.TestCase):
    setUp = fixtures.DirectoryTests.setUp
    tearDown = fixtures.DirectoryTests.tearDown
    append = fixtures.DirectoryTests.append
    claude_chat = fixtures.DirectoryTests.claude_chat
    directory = fixtures.DirectoryTests.directory
    complete = fixtures.DirectoryTests.complete
    selected = fixtures.PinnedClaudeTests.selected

    def test_cold_selected_large_active_target_reuses_broad_catchup_progress(self):
        aid, path, revision = self.selected()
        # Stream a valid, content-heavy record without retaining a transcript
        # sized string in the test process. Nothing is copied from a real chat.
        header = json.dumps({'type': 'assistant', 'sessionId': aid[2:]})[:-1]
        with open(path, 'ab') as out:
            out.write((header + ', "message":{"content":"').encode())
            block = b'x' * (1024 * 1024)
            for _ in range(65):
                out.write(block)
            out.write(b'"}}\n')
        self.assertGreater(os.path.getsize(path), 64 * 1024 * 1024)
        directory = self.directory()
        self.complete(directory, maximum=1000)
        broad = directory._files[path]
        self.assertTrue(broad['done'])
        self.assertTrue(broad['native_id_verified'])
        self.assertFalse(broad['invalid'] or broad['uncertain'])
        self.assertNotIn(path, directory._claude_selected)

        # Make broad discovery lag one normal 512 KiB read behind an active
        # writer, without a thread, sleep or scheduler-dependent race. The
        # parser is genuinely inside a record, not a fabricated cache dict.
        self.append(path, {'type': 'assistant', 'sessionId': aid[2:],
                           'message': {'content': 'y' * (1024 * 1024)}})
        _, done = directory._read_chat('claude', path, aid[2:], directory.max_bytes)
        self.assertFalse(done)
        self.assertTrue(broad['parser'].active)
        self.assertFalse(broad['invalid'] or broad['uncertain'])
        broad_offset = broad['offset']
        self.append(path, {'type': 'assistant', 'sessionId': aid[2:],
                           'message': {'content': 'The fictional writer is still working.'}})
        remaining = os.path.getsize(path) - broad_offset
        self.assertGreater(remaining, 524288)
        self.assertLess(remaining, directory.max_bytes)
        self.assertNotIn(path, directory._claude_selected)
        self.assertEqual(directory.max_bytes, 2 * 1024 * 1024)
        self.assertEqual(directory.max_scan_seconds, .05)

        token = broad['token']
        read = d.os.read
        target_reads = []

        def counted(fd, amount):
            st = os.fstat(fd)
            offset = os.lseek(fd, 0, os.SEEK_CUR)
            raw = read(fd, amount)
            if (st.st_dev, st.st_ino) == token:
                target_reads.append((offset, len(raw)))
            return raw

        # The frozen clock below must read later than the broad read, as it does
        # on any fine clock. Windows' monotonic clock ticked only every 15.6 ms
        # before Python 3.13, and a broad read in the same tick is not older, so
        # the selected read could not overrule it.
        give_up = d.time.monotonic() + 1
        while d.time.monotonic() <= broad['checked_at']:
            self.assertLess(d.time.monotonic(), give_up, 'The clock did not move past the broad read within 1 s.')
            d.time.sleep(.001)
        # Isolate checkpoint reuse from CI scheduling. Deadline exhaustion is a
        # separate safety case; the production byte/time limits stay unchanged.
        with patch.object(d.time, 'monotonic', return_value=d.time.monotonic()), \
                patch.object(d.os, 'read', counted), \
                patch.object(directory, 'refresh', side_effect=AssertionError('Broad refresh during pinned lookup')):
            try:
                target = directory.resolve(aid, revision)
            except d.DirectoryError as error:
                self.fail('A known large target with a small unread delta must resolve on its first '
                          'pinned lookup; refusal=' + str(error) + '; reads=' + repr(target_reads))
        self.assertEqual(target['identity_revision'], revision)
        self.assertEqual(target['identity']['path'], path)
        self.assertTrue(target_reads)
        self.assertGreaterEqual(target_reads[0][0], broad_offset,
                                'The verified broad prefix must not restart from byte zero')
        self.assertLessEqual(sum(size for _, size in target_reads), remaining)
        self.assertEqual(broad['offset'], broad_offset, 'Selected parsing must not mutate broad progress')
        self.assertIsNot(directory._claude_selected[path]['parser'], broad['parser'])


if __name__ == '__main__':
    unittest.main()
