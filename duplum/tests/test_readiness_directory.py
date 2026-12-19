"""The directory and refusal wording run without a Motet source path."""
from pathlib import Path
import tempfile
import unittest
from duplum import chat_directory, readiness


class ReadinessDirectoryTests(unittest.TestCase):
    def test_refusal_is_only_for_an_actual_cause_and_keeps_the_lease_retry(self):
        self.assertEqual(readiness.readiness_refusal('', 'Sample chat'), '')
        self.assertEqual(readiness.readiness_refusal(None), '')
        self.assertEqual(readiness.readiness_refusal('lease_absent', 'Sample chat'),
                         "Sample chat isn't connected to Motet, so nothing was sent and you can retry the same selection later.")
        self.assertEqual(readiness.readiness_refusal('unknown'),
                         "Motet couldn't verify the selected chat's connection, so nothing was sent.")

    def test_directory_initialization_has_no_host_dependency(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            codex = root / 'codex'; claude = root / 'claude'
            codex.mkdir(); claude.mkdir()
            item = chat_directory.ChatDirectory(str(codex), str(claude), live_snapshot=lambda: {})
            self.assertIsInstance(item, chat_directory.ChatDirectory)
            self.assertEqual(item._entries, {})
