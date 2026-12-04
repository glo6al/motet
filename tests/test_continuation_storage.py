#!/usr/bin/env python3
"""Continuation stamp eligibility uses only fictional descriptors/files."""
import ctypes
import os
from pathlib import Path
import sys
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'src'))
import continuation_storage as storage


class StoragePolicyTests(unittest.TestCase):
    def setUp(self):
        # Earlier directory suites can prime the native function before these
        # tests replace the loader; every case needs its own loader cache.
        storage._darwin_function.cache_clear()

    def tearDown(self):
        storage._darwin_function.cache_clear()

    def test_only_local_apfs_on_darwin_is_enabled_by_default(self):
        with patch.object(storage.sys, 'platform', 'darwin'):
            for name, flags, expected in ((b'apfs', 0x1000, True),
                                          (b'apfs', 0, False),
                                          (b'hfs', 0x1000, False),
                                          (b'nfs', 0x1000, False),
                                          (b'', 0x1000, False),
                                          (b'apfs-extra', 0x1000, False)):
                with self.subTest(name=name, flags=flags):
                    with patch.object(storage, '_darwin_facts', return_value=(name, flags)) as facts:
                        self.assertIs(storage.supports_stamp_reuse(17), expected)
                        facts.assert_called_once_with(17)

    def test_other_platforms_do_not_call_native_detector(self):
        for platform in ('win32', 'linux', 'freebsd', 'unknown'):
            with self.subTest(platform=platform), patch.object(storage.sys, 'platform', platform), \
                    patch.object(storage, '_darwin_facts', side_effect=AssertionError('native call')):
                self.assertFalse(storage.supports_stamp_reuse(17))

    def test_unavailable_native_api_or_invalid_descriptor_is_unsupported(self):
        with patch.object(storage.sys, 'platform', 'darwin'):
            for error in (OSError('unavailable'), AttributeError('missing symbol'),
                          ctypes.ArgumentError('bad descriptor')):
                with self.subTest(error=type(error).__name__), \
                        patch.object(storage, '_darwin_facts', side_effect=error):
                    self.assertFalse(storage.supports_stamp_reuse(17))
            with patch.object(storage, '_darwin_facts', side_effect=AssertionError('native call')):
                for fd in (-1, None, True, '17'):
                    self.assertFalse(storage.supports_stamp_reuse(fd))

    def test_native_64_bit_layout_and_descriptor_are_used(self):
        calls = []

        def native(fd, output):
            calls.append(fd)
            info = ctypes.cast(output, ctypes.POINTER(storage._DarwinStatfs64)).contents
            info.type_name, info.flags = b'apfs', 0x1000
            return 0

        # The ABI is stable across the supported 64-bit Darwin platforms.
        self.assertEqual(ctypes.sizeof(storage._DarwinStatfs64), 2168)
        self.assertEqual(storage._DarwinStatfs64.flags.offset, 64)
        self.assertEqual(storage._DarwinStatfs64.type_name.offset, 72)
        fake = SimpleNamespace(fstatfs64=native)
        with patch.object(storage.sys, 'platform', 'darwin'), \
                patch.object(storage.ctypes, 'CDLL', return_value=fake) as load:
            self.assertTrue(storage.supports_stamp_reuse(29))
            self.assertTrue(storage.supports_stamp_reuse(31))
        self.assertEqual(calls, [29, 31])
        load.assert_called_once_with(None, use_errno=True)
        self.assertEqual(native.argtypes, [ctypes.c_int, ctypes.POINTER(storage._DarwinStatfs64)])
        self.assertEqual(native.restype, ctypes.c_int)

    def test_native_failure_does_not_enable_policy(self):
        def native(fd, output):
            # A failed native call may leave plausible but untrusted output.
            info = ctypes.cast(output, ctypes.POINTER(storage._DarwinStatfs64)).contents
            info.type_name, info.flags = b'apfs', 0x1000
            ctypes.set_errno(9)
            return -1
        fake = SimpleNamespace(fstatfs64=native)
        with patch.object(storage.sys, 'platform', 'darwin'), \
                patch.object(storage.ctypes, 'CDLL', return_value=fake):
            self.assertFalse(storage.supports_stamp_reuse(17))

    @unittest.skipUnless(sys.platform == 'darwin', 'native Darwin filesystem check')
    def test_real_local_apfs_fixture_is_enabled_and_rewrite_changes_stamp(self):
        # The explicit dir keeps this test's only file inside the test checkout.
        with tempfile.TemporaryDirectory(dir=Path(__file__).resolve().parents[1]) as folder:
            path = Path(folder) / 'fictional-head.jsonl'
            with path.open('w+b') as source:
                source.write(b'{"fictional":"one"}\n'); source.flush()
                name, flags = storage._darwin_facts(source.fileno())
                if name != b'apfs' or not flags & 0x1000:
                    self.skipTest('fixture filesystem is outside the local APFS policy')
                self.assertTrue(storage.supports_stamp_reuse(source.fileno()))
                before = os.fstat(source.fileno())
                source.seek(0); source.write(b'{"fictional":"two"}\n'); source.flush()
                after = os.fstat(source.fileno())
                self.assertEqual((before.st_dev, before.st_ino, before.st_size),
                                 (after.st_dev, after.st_ino, after.st_size))
                self.assertNotEqual((before.st_mtime_ns, before.st_ctime_ns),
                                    (after.st_mtime_ns, after.st_ctime_ns))


if __name__ == '__main__':
    unittest.main()
