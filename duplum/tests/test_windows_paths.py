"""Delivery's Windows path rules run without importing the folder chooser."""
import unittest
from unittest.mock import patch

from duplum import windows_paths as paths


class WindowsPathTests(unittest.TestCase):
    def test_local_and_share_names_keep_their_distinct_path_rules(self):
        for value in ('C:\\', 'C:\\Projects\\Fictional', '\\\\server\\share\\Fictional'):
            self.assertTrue(paths.windows_path(value), value)
        self.assertFalse(paths.windows_path('\\\\server\\share\\Fictional', share=False))
        for value in ('C:relative', 'C:\\Projects\\..\\Other', '\\\\?\\C:\\Projects', 'C:\\file:stream', '/relative'):
            self.assertFalse(paths.windows_path(value), value)

    def test_remote_drive_uses_only_the_supplied_drive_probe(self):
        seen = []
        def probe(value):
            seen.append(value)
            return 4
        value = 'Z:\\Fictional'
        self.assertTrue(paths.remote_drive(value, probe))
        self.assertEqual(seen, [value])
        self.assertFalse(paths.remote_drive(value, lambda _: 0))
        with patch.object(paths.os, 'name', 'posix'):
            self.assertEqual(paths.drive_type(value), 0)


if __name__ == '__main__':
    unittest.main()
