"""Unchanged legacy command paths reach Duplum's setup implementation."""
import importlib
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / 'scripts'))
sys.path.insert(0, str(ROOT / 'src'))
NAMES = ('watch_peer', 'watch_peer_credential', 'watch_bridge_clear', 'watch_bridge_preflight',
         'watch_bridge_recover', 'install_antigravity_bridge', 'setup_antigravity_inbox')


class CommandCompatibilityTests(unittest.TestCase):
    def test_all_old_modules_share_globals_and_forward_patches(self):
        for name in NAMES:
            old = importlib.import_module(name)
            canonical = importlib.import_module('duplum.cli.' + name)
            with self.subTest(name=name):
                self.assertIs(old, canonical)
                self.assertIs(old.main.__globals__, canonical.__dict__)
                with patch.object(old, '_compat_probe', 'fictional', create=True):
                    self.assertEqual(canonical._compat_probe, 'fictional')
                self.assertFalse(hasattr(canonical, '_compat_probe'))

    def test_old_string_and_object_patches_reach_real_config_and_clear_callers(self):
        import watch_peer
        import watch_bridge_clear
        release = ROOT / 'fictional release'
        credential = str(ROOT / 'fictional private.json')
        with patch('watch_peer.read_credential', return_value={'version': 2}) as read, \
                patch.object(watch_peer, 'ROOT', release):
            value = watch_peer.config(credential, str(ROOT / 'fictional node'))
            self.assertEqual(value['mcpServers']['watch-peer']['args'][:3],
                             [str(release / 'integrations/claude/peer.mjs'), '--credential', credential])
            read.assert_called_once()
        with patch.object(watch_bridge_clear, 'bridge_available', return_value=False), \
                patch('watch_bridge_clear.read_owner_key', side_effect=AssertionError('Key must not be read')) as read:
            from contextlib import redirect_stderr
            import io
            with redirect_stderr(io.StringIO()):
                self.assertEqual(watch_bridge_clear.main(['--port', '12345', '--request-id',
                    '11111111-1111-4111-8111-111111111111']), 1)
            read.assert_not_called()

    def test_help_through_old_and_moved_files_with_isolated_python(self):
        for name in NAMES:
            for isolated in ([], ['-I']):
                for folder in (ROOT / 'scripts', ROOT / 'duplum/src/duplum/cli'):
                    with self.subTest(name=name, isolated=isolated, folder=folder.name):
                        result = subprocess.run([sys.executable, *isolated, str(folder / (name + '.py')), '--help'],
                            capture_output=True, text=True, encoding='utf-8', timeout=15)
                        if name == 'watch_peer_credential':
                            self.assertEqual((result.returncode, result.stdout), (1, ''))
                            self.assertEqual(result.stderr, 'Motet bridge credential refused: it must be a private shared-service credential file owned by you.\n')
                        else:
                            self.assertEqual((result.returncode, result.stderr), (0, ''))
                            self.assertIn('usage:', result.stdout)

    def test_simultaneous_first_imports_keep_all_seven_patch_routes(self):
        probe = ROOT / 'tests/fixtures/duplum_import_race.py'
        for name in NAMES:
            with self.subTest(name=name):
                result = subprocess.run([sys.executable, '-I', str(probe), str(ROOT / 'scripts'), name,
                    'main', 'duplum.cli.' + name], capture_output=True, text=True, encoding='utf-8', timeout=30)
                self.assertEqual(result.returncode, 0, result.stdout + result.stderr)

    def test_moved_discovery_alias_keeps_real_legacy_pinned_patch_route(self):
        import claude_channel
        from duplum import channel_checks
        for name in ('discover', 'is_uuid', 'channel_available', 'CHANNEL_UNAVAILABLE'):
            self.assertIs(getattr(claude_channel, name), getattr(channel_checks, name))
        descriptor = dict(version=1, session_id='fictional-session', instance_id='fictional-instance', port=12345, token='a' * 64)
        expected = claude_channel.identity(descriptor)
        with patch('claude_channel.discover', return_value=descriptor) as discover:
            self.assertEqual(claude_channel.pinned('/fictional/channel', expected), descriptor)
            discover.assert_called_once_with('/fictional/channel', 'fictional-session')
        with tempfile.TemporaryDirectory() as folder:
            identity = '11111111-1111-4111-8111-111111111111'
            (Path(folder) / identity).mkdir()
            with patch.object(claude_channel, 'channel_available', return_value=True), \
                    patch('claude_channel.discover', return_value=descriptor) as discover:
                self.assertTrue(claude_channel.any_configured(folder))
                discover.assert_called_once_with(folder, identity)

    def test_release_and_template_anchors_are_distinct(self):
        from duplum.cli import watch_peer, install_antigravity_bridge
        self.assertEqual(watch_peer.ROOT, ROOT)
        self.assertEqual(install_antigravity_bridge.ROOT, ROOT)
        self.assertEqual(install_antigravity_bridge.TEMPLATE, ROOT / 'duplum/integrations/antigravity-bridge')


if __name__ == '__main__':
    unittest.main()
