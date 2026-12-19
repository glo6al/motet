"""Legacy imports still refer to the extracted implementation, including patches."""
import importlib
import inspect
import json
import os
import shutil
import subprocess
import tempfile
from pathlib import Path
import sys
import unittest
from types import SimpleNamespace
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'src'))


class CompatibilityTests(unittest.TestCase):
    def test_old_paths_share_the_canonical_module_and_patch_targets(self):
        for name in ('peer_lifecycle', 'codex_transcript', 'continued_chats',
                     'continuation_storage', 'private_storage', 'peer_progress', 'antigravity', 'chat_directory', 'peer_bridge', 'peer_inbox'):
            with self.subTest(module=name):
                old = importlib.import_module(name)
                package = importlib.import_module('duplum.' + name)
                self.assertIs(old, package)
                self.assertIs(importlib.import_module(name), package)
                with patch.object(old, '_compat_probe', 'fictional', create=True):
                    self.assertEqual(package._compat_probe, 'fictional')
                self.assertFalse(hasattr(package, '_compat_probe'))

    def test_moved_functions_read_globals_from_the_canonical_module(self):
        for name in ('peer_bridge', 'peer_inbox'):
            old = importlib.import_module(name)
            canonical = importlib.import_module('duplum.' + name)
            self.assertIs(old, canonical)
            functions = []
            for value in vars(canonical).values():
                if inspect.isfunction(value):
                    functions.append(value)
                elif inspect.isclass(value) and value.__module__ == canonical.__name__:
                    functions.extend(member for _, member in inspect.getmembers(value)
                                     if inspect.isfunction(member))
            owned = [inspect.unwrap(value) for value in functions
                     if value.__module__ == canonical.__name__]
            self.assertTrue(owned, name)
            for function in owned:
                with self.subTest(module=name, function=function.__qualname__):
                    self.assertIs(function.__globals__, canonical.__dict__)

    def test_channel_primitives_reexport_the_same_objects(self):
        import claude_channel
        import peer_bridge
        import peer_inbox
        from duplum import channel_checks
        for name in ('ChannelError', 'PEER_IDENTITY_REASON', 'START_HINT', '_private'):
            self.assertIs(getattr(claude_channel, name), getattr(channel_checks, name))
        self.assertIs(peer_bridge.channel_checks, channel_checks)
        self.assertIs(peer_inbox.channel_checks, channel_checks)

    @unittest.skipUnless(os.name == 'posix', 'POSIX private directory')
    def test_canonical_channel_patch_reaches_storage_without_host_patch_route(self):
        import peer_bridge
        from duplum import channel_checks
        with tempfile.TemporaryDirectory() as directory, \
             patch('claude_channel._private', side_effect=AssertionError('old host patch route used')) as old, \
             patch.object(channel_checks, '_private') as check:
            self.assertEqual(peer_bridge.private_directory(os.path.realpath(directory)), os.path.realpath(directory))
            check.assert_called_once()
            self.assertTrue(check.call_args.args[1])
            old.assert_not_called()

    def test_canonical_readiness_patch_reaches_bridge_preflight_without_host_patch_route(self):
        import claude_mod
        import peer_bridge
        from duplum import readiness
        bridge = peer_bridge.SharedBridge.__new__(peer_bridge.SharedBridge)
        bridge.store = SimpleNamespace(available=True, codex_available=True, worker_failed=False)
        bridge.directory = None
        target = {'provider': 'claude', 'name': 'Atlas'}
        with patch.object(claude_mod, 'readiness_refusal', side_effect=AssertionError('old host patch route used')) as old, \
             patch.object(readiness, 'readiness_refusal', return_value='fictional refusal') as canonical:
            with self.assertRaises(peer_bridge.PeerError) as raised:
                bridge._preflight(target)
            self.assertEqual(str(raised.exception), 'fictional refusal')
            canonical.assert_called_once_with('unverified', 'Atlas')
            old.assert_not_called()

    def test_old_bridge_patch_paths_reach_envelope_globals(self):
        import peer_bridge
        from duplum import peer_bridge as canonical
        for replace in (lambda: patch('peer_bridge.quoted', return_value='fictional'),
                        lambda: patch.object(peer_bridge, 'quoted', return_value='fictional')):
            with replace() as quote:
                result = canonical.envelope('fictional', 'Atlas', 'hello', 'codex')
                self.assertIn('Peer text (JSON string): fictional', result)
                self.assertEqual(quote.call_count, 2)

    def test_old_inbox_patch_paths_reach_validation_globals(self):
        import peer_inbox
        import peer_bridge
        from duplum import peer_inbox as canonical
        args = dict(inbox_id='11111111-1111-4111-8111-111111111111', inbox_revision='f' * 64,
                    request_id='22222222-3333-4444-8555-666666666666', text='hello')
        for replace in (lambda: patch('peer_inbox.hex_string', return_value=False),
                        lambda: patch.object(peer_inbox, 'hex_string', return_value=False)):
            with replace() as check:
                with self.assertRaises(peer_bridge.PeerError) as raised:
                    canonical.validate('send_inbox_message', args)
                self.assertEqual(str(raised.exception), 'Invalid inbox identity.')
                check.assert_called_once_with('f' * 64)

    def test_readiness_pair_reexports_identical_functions(self):
        import claude_mod
        from duplum import readiness
        self.assertIs(claude_mod.readiness_reason, readiness.readiness_reason)
        self.assertIs(claude_mod.readiness_refusal, readiness.readiness_refusal)

    def test_transcript_private_storage_is_the_legacy_patch_target(self):
        import codex_transcript
        import private_storage
        self.assertIs(codex_transcript.private_storage, private_storage)
        with patch.object(private_storage, 'WIN', 'fictional'):
            self.assertEqual(codex_transcript.private_storage.WIN, 'fictional')

    def test_from_import_and_string_patch_target_reach_canonical_code(self):
        from codex_transcript import filename_id
        from private_storage import open_folder
        from duplum import codex_transcript, private_storage
        self.assertIs(filename_id, codex_transcript.filename_id)
        self.assertIs(open_folder, private_storage.open_folder)
        with patch('private_storage.WIN', 'fictional'):
            self.assertEqual(codex_transcript.private_storage.WIN, 'fictional')

    def test_credential_helper_in_isolated_mode_keeps_private_file_checks(self):
        import private_storage
        root = Path(__file__).resolve().parents[1]
        with tempfile.TemporaryDirectory() as directory:
            state = Path(os.path.realpath(directory)) / 'state'
            credentials = state / 'credentials'
            private_storage.make_private_folder(str(state))
            private_storage.make_private_folder(str(credentials))
            path = credentials / 'fictional.json'
            expected = dict(version=2, credential_id='11111111-1111-4111-8111-111111111111',
                            secret='f' * 64, port=12345)
            fd = private_storage.create_private_file(str(path))
            try:
                os.write(fd, json.dumps(expected).encode('utf-8'))
            finally:
                os.close(fd)
            command = [sys.executable, '-I', '-S', '-E', str(root / 'scripts/watch_peer_credential.py'), str(path)]
            result = subprocess.run(command, cwd=directory, capture_output=True, text=True, timeout=15)
            self.assertEqual((result.returncode, result.stderr), (0, ''))
            self.assertEqual(json.loads(result.stdout), expected)
            if os.name == 'posix':
                path.chmod(0o644)
                refused = subprocess.run(command, cwd=directory, capture_output=True, text=True, timeout=15)
                self.assertEqual((refused.returncode, refused.stdout), (1, ''))
                self.assertIn('credential refused', refused.stderr)
                self.assertNotIn(str(path), refused.stderr)

    def test_simultaneous_first_imports_forward_access_and_patches(self):
        root = Path(__file__).resolve().parents[1]
        probe = Path(__file__).with_name('fixtures') / 'duplum_import_race.py'
        for name, attribute in [('private_storage', 'open_folder'),
                                ('peer_lifecycle', 'schema'),
                                ('codex_transcript', 'filename_id'),
                                ('continued_chats', '_classify'),
                                ('continuation_storage', 'supports_stamp_reuse'),
                                ('peer_progress', 'record'), ('antigravity', 'metadata'),
                                ('chat_directory', 'ChatDirectory'),
                                ('peer_bridge', 'PeerBridge'), ('peer_inbox', 'PeerInbox')]:
            with self.subTest(module=name):
                result = subprocess.run([sys.executable, '-I', str(probe), str(root / 'src'), name, attribute],
                                        capture_output=True, text=True, timeout=30)
                self.assertEqual(result.returncode, 0, result.stdout + result.stderr)

    def test_missing_package_real_start_has_one_plain_line_and_version_still_works(self):
        root = Path(__file__).resolve().parents[1]
        with tempfile.TemporaryDirectory() as directory:
            target = Path(directory)
            for name in ('src/server.py', 'src/_duplum_path.py', 'src/web/index.html'):
                destination = target / name
                destination.parent.mkdir(parents=True, exist_ok=True)
                shutil.copy2(root / name, destination)
            command = [sys.executable, str(target / 'src/server.py')]
            start = subprocess.run(command, cwd=target, capture_output=True, text=True, timeout=10)
            self.assertNotEqual(start.returncode, 0)
            self.assertEqual(start.stdout, '')
            self.assertEqual(start.stderr, 'Duplum folder is missing from this copy of Motet.\n')
            version = subprocess.run(command + ['--version'], cwd=target, capture_output=True, text=True, timeout=10)
            self.assertEqual((version.returncode, version.stderr), (0, ''))
            self.assertTrue(version.stdout.startswith('Motet '))


if __name__ == '__main__':
    unittest.main()
