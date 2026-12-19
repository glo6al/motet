"""Legacy imports still refer to the extracted implementation, including patches."""
import importlib
from pathlib import Path
import sys
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'src'))


class CompatibilityTests(unittest.TestCase):
    def test_old_paths_share_the_canonical_module_and_patch_targets(self):
        for name in ('peer_lifecycle', 'codex_transcript', 'continued_chats',
                     'continuation_storage', 'private_storage'):
            with self.subTest(module=name):
                old = importlib.import_module(name)
                package = importlib.import_module('duplum.' + name)
                self.assertIs(old, package)
                self.assertIs(importlib.import_module(name), package)
                with patch.object(old, '_compat_probe', 'fictional', create=True):
                    self.assertEqual(package._compat_probe, 'fictional')
                self.assertFalse(hasattr(package, '_compat_probe'))

    def test_transcript_private_storage_is_the_legacy_patch_target(self):
        import codex_transcript
        import private_storage
        self.assertIs(codex_transcript.private_storage, private_storage)
        with patch.object(private_storage, 'WIN', 'fictional'):
            self.assertEqual(codex_transcript.private_storage.WIN, 'fictional')


if __name__ == '__main__':
    unittest.main()
