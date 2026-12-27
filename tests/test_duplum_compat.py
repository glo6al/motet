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

CANONICAL = {'antigravity_messages': 'duplum.antigravity_delivery',
             'antigravity_messages_install': 'duplum.antigravity_messages_install',
             'claude_mod': 'duplum.claude_delivery'}


class CompatibilityTests(unittest.TestCase):
    def test_windows_helper_exports_and_old_drive_patch_reach_delivery(self):
        import claude_mod
        import new_chat_folder_chooser_windows as old
        from duplum import windows_paths
        for name in ('windows_path', 'drive_type', 'remote_drive'):
            self.assertIs(getattr(old, name), getattr(windows_paths, name))
        with patch.object(old, 'drive_type', return_value=4) as drive:
            self.assertIs(windows_paths.drive_type, drive)
            self.assertIs(old.__dict__['drive_type'], drive)
            self.assertTrue(claude_mod._network('Z:\\Fictional'))
            drive.assert_called_once_with('Z:\\Fictional')

    def test_codex_primitives_keep_legacy_import_identity(self):
        old = importlib.import_module('officer_messaging')
        canonical = importlib.import_module('duplum.codex_delivery')
        self.assertTrue(all(getattr(old, name) is getattr(canonical, name)
                            for name in ('MessagingError', 'TTL', 'INVALID_TURN', 'valid_uuid')))

    def test_old_paths_share_the_canonical_module_and_patch_targets(self):
        for name in ('peer_lifecycle', 'codex_transcript', 'continued_chats',
                     'continuation_storage', 'private_storage', 'peer_progress', 'antigravity', 'chat_directory', 'peer_bridge', 'peer_inbox', 'peer_recovery', 'peer_reply_delivery',
                     'antigravity_messages', 'antigravity_messages_install', 'claude_mod'):
            with self.subTest(module=name):
                old = importlib.import_module(name)
                package = importlib.import_module(CANONICAL.get(name, 'duplum.' + name))
                self.assertIs(old, package)
                self.assertIs(importlib.import_module(name), package)
                if name == 'antigravity_messages_install':
                    self.assertIs(old.InstallError, package.InstallError)
                if name == 'claude_mod':
                    from duplum import claude_receipts
                    for error in ('ModError', 'ReceiptError', 'EmptyReplyError'):
                        self.assertIs(getattr(old, error), getattr(claude_receipts, error))
                with patch.object(old, '_compat_probe', 'fictional', create=True):
                    self.assertEqual(package._compat_probe, 'fictional')
                self.assertFalse(hasattr(package, '_compat_probe'))

    def test_moved_functions_read_globals_from_the_canonical_module(self):
        for name in ('peer_bridge', 'peer_inbox', 'peer_recovery', 'peer_reply_delivery',
                     'antigravity_messages', 'antigravity_messages_install', 'claude_mod'):
            old = importlib.import_module(name)
            canonical = importlib.import_module(CANONICAL.get(name, 'duplum.' + name))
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
        bridge.codex = None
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

    def test_reply_delivery_keeps_its_bridge_export_as_the_same_module(self):
        import peer_bridge
        import peer_reply_delivery
        from duplum import peer_bridge as canonical_bridge, peer_reply_delivery as canonical_delivery
        self.assertIs(peer_reply_delivery.p, peer_bridge)
        self.assertIs(canonical_delivery.p, canonical_bridge)
        self.assertIs(peer_reply_delivery.p, canonical_delivery.p)

    def test_old_reply_delivery_retirement_patches_reach_real_setup(self):
        import peer_reply_delivery
        import peer_bridge
        manager = peer_reply_delivery.ReplyDelivery.__new__(peer_reply_delivery.ReplyDelivery)
        for replace in (lambda: patch('peer_reply_delivery.RETIRED', 'Fictional retirement.'),
                        lambda: patch.object(peer_reply_delivery, 'RETIRED', 'Fictional retirement.')):
            with replace(), self.assertRaises(peer_bridge.PeerError) as raised:
                manager.setup({}, 12345)
            self.assertEqual((raised.exception.status, str(raised.exception)), (410, 'Fictional retirement.'))

    def test_receipt_group_reexports_identical_objects(self):
        import claude_mod
        from duplum import claude_receipts
        for name in ('ModError', 'ReceiptError', 'EmptyReplyError', 'turn_id', 'reply_text'):
            with self.subTest(name=name):
                self.assertIs(getattr(claude_mod, name), getattr(claude_receipts, name))

    def test_canonical_receipt_errors_reach_real_recovery(self):
        import peer_recovery
        from duplum import claude_receipts as receipts
        request = '11111111-2222-4333-8444-555555555555'
        for name, answer in [('ReceiptError', 'Missing marker'), ('EmptyReplyError', 'WATCH_REPLY ' + request)]:
            seen = []
            original = getattr(receipts, name)
            class Observed(original):
                def __init__(self, status, message):
                    seen.append((status, message))
                    super().__init__(status, message)
            with self.subTest(error=name), patch.object(receipts, name, Observed):
                self.assertFalse(peer_recovery.claude_answer(answer, request))
                self.assertEqual(len(seen), 1)
                self.assertEqual(seen[0][0], 409)

    def test_old_receipt_raise_patch_routes_remain_cut(self):
        import claude_mod
        from duplum import claude_receipts as receipts
        request = '11111111-2222-4333-8444-555555555555'
        class Replacement(Exception):
            pass
        for name, answer in [('ReceiptError', 'Missing marker'), ('EmptyReplyError', 'WATCH_REPLY ' + request)]:
            original = getattr(receipts, name)
            with self.subTest(error=name), patch.object(claude_mod, name, Replacement):
                with self.assertRaises(original):
                    claude_mod.reply_text(answer, request)

    def test_old_receipt_error_replacement_does_not_change_canonical_recovery_catch(self):
        import claude_mod
        import peer_recovery
        request = '11111111-2222-4333-8444-555555555555'
        self.assertFalse(peer_recovery.claude_answer('Missing marker', request))
        class Replacement(Exception):
            pass
        with patch.object(claude_mod, 'ReceiptError', Replacement):
            self.assertFalse(peer_recovery.claude_answer('Missing marker', request))

    def test_old_recovery_patch_targets_reach_real_recover(self):
        import peer_recovery
        for replace in (lambda name, **kw: patch('peer_recovery.' + name, **kw),
                        lambda name, **kw: patch.object(peer_recovery, name, **kw)):
            with replace('recovery_available', return_value=False) as available, \
                 patch.object(peer_recovery, 'private_directory', side_effect=AssertionError('unexpected state access')) as private, \
                 patch.object(peer_recovery.sqlite3, 'connect', side_effect=AssertionError('unexpected database open')) as connect:
                with self.assertRaises(peer_recovery.RecoveryError) as raised:
                    peer_recovery.recover('fictional-state')
                self.assertEqual(str(raised.exception), peer_recovery.UNAVAILABLE)
                available.assert_called_once_with()
                private.assert_not_called()
                connect.assert_not_called()
            with replace('private_directory', side_effect=peer_recovery.RecoveryError('fictional boundary')) as private, \
                 patch.object(peer_recovery, 'recovery_available', return_value=True), \
                 patch.object(peer_recovery.sqlite3, 'connect', side_effect=AssertionError('unexpected database open')) as connect:
                with self.assertRaises(peer_recovery.RecoveryError) as raised:
                    peer_recovery.recover('fictional-state')
                self.assertEqual(str(raised.exception), 'fictional boundary')
                private.assert_called_once_with(os.path.abspath('fictional-state'))
                connect.assert_not_called()

    def test_recovery_reply_text_patch_uses_canonical_function_not_host_alias(self):
        import claude_mod
        import peer_recovery
        from duplum import claude_receipts
        request = '11111111-2222-4333-8444-555555555555'
        with patch.object(claude_mod, 'reply_text', return_value='Fictional answer.') as old:
            self.assertFalse(peer_recovery.claude_answer('Missing marker', request))
            old.assert_not_called()
        with patch.object(claude_receipts, 'reply_text', return_value='Fictional answer.') as canonical:
            self.assertTrue(peer_recovery.claude_answer('Missing marker', request))
            canonical.assert_called_once_with('Missing marker', request)

    def test_recovery_v3_turn_patch_uses_canonical_function_not_host_alias(self):
        import claude_mod
        import peer_recovery
        import test_peer_recovery as fixtures
        from duplum import claude_receipts
        if not peer_recovery.recovery_available():
            self.skipTest('POSIX recovery proof fixture')
        fixture = fixtures.RecoveryTests('runTest')
        fixture.setUp()
        self.addCleanup(fixture.doCleanups)
        self.addCleanup(fixture.tearDown)
        row = fixture.ledger('claude')
        row['turn'] = 'fictional-opaque-turn'
        store, receipt = fixture.lifecycle_receipt(row)
        receipt['turn_id'] = row['turn']
        fixture.store_path.write_text(json.dumps(store), encoding='utf-8')
        self.assertEqual(fixture.run_recovery(row)['requests'][0]['status'], 'eligible')
        with patch.object(claude_mod, 'turn_id', return_value=False) as old:
            self.assertEqual(fixture.run_recovery(row)['requests'][0]['status'], 'eligible')
            old.assert_not_called()
        with patch.object(claude_receipts, 'turn_id', return_value=False) as canonical:
            self.assertEqual(fixture.run_recovery(row)['requests'][0]['status'], 'excluded')
            canonical.assert_called_with(row['turn'])

    def bound_claude_receipt_fixture(self):
        import test_claude_mod as fixtures
        fixture = fixtures.ClaudeModTests('runTest')
        fixture.setUp()
        self.addCleanup(fixture.doCleanups)
        self.addCleanup(fixture.tearDown)
        fixture.enroll()
        fixture.request()
        status, poll = fixture.poll()
        self.assertEqual(status, 200, poll)
        claim = poll['claim']
        turn = fixtures.uid()
        self.assertEqual(fixture.event(claim, 'started', turn_id=turn)[0], 200)
        with fixture.store.lock:
            entry = fixture.store.mods.active_entry(fixture.aid)
        data = dict(generation=fixture.generation, native_id=fixture.sid, request_id=claim['request_id'],
                    attempt_id=claim['attempt_id'], kind='answered', turn_id=turn)
        return fixture, entry, data

    def test_canonical_receipt_errors_reach_real_adapter_event(self):
        import peer_bridge
        from duplum import claude_receipts as receipts
        fixture, entry, data = self.bound_claude_receipt_fixture()
        seen = []
        original = receipts.ReceiptError
        class ObservedReceipt(original):
            def __init__(self, status, message):
                seen.append('receipt')
                super().__init__(status, message)
        with patch.object(receipts, 'ReceiptError', ObservedReceipt):
            with self.assertRaises(ObservedReceipt), peer_bridge.transaction(fixture.store.db, fixture.store.lock):
                fixture.store.mods.event(entry, dict(data, answer='Missing marker'))
        self.assertEqual(seen, ['receipt'])
        original_empty = receipts.EmptyReplyError
        class ObservedEmpty(original_empty):
            def __init__(self, status, message):
                seen.append('empty')
                super().__init__(status, message)
        with patch.object(receipts, 'EmptyReplyError', ObservedEmpty), peer_bridge.transaction(fixture.store.db, fixture.store.lock):
            result = fixture.store.mods.event(entry, dict(data, answer='WATCH_REPLY ' + data['request_id']))
        self.assertEqual(seen, ['receipt', 'empty'])
        self.assertEqual(result['state'], 'unknown')

    def test_old_receipt_error_replacement_splits_adapter_raise_and_catch(self):
        import claude_mod
        import peer_bridge
        from duplum import claude_receipts as receipts
        fixture, entry, data = self.bound_claude_receipt_fixture()
        answer = dict(data, answer='WATCH_REPLY ' + data['request_id'])
        class Replacement(Exception):
            pass
        with patch.object(claude_mod, 'ReceiptError', Replacement):
            with self.assertRaises(receipts.EmptyReplyError), peer_bridge.transaction(fixture.store.db, fixture.store.lock):
                fixture.store.mods.event(entry, answer)
        with peer_bridge.transaction(fixture.store.db, fixture.store.lock):
            result = fixture.store.mods.event(entry, answer)
        self.assertEqual(result['state'], 'unknown')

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
                                ('peer_bridge', 'PeerBridge'), ('peer_inbox', 'PeerInbox'),
                                ('peer_recovery', 'recover'), ('peer_reply_delivery', 'ReplyDelivery'),
                                ('antigravity_messages', 'writer'), ('antigravity_messages_install', 'InstallError'),
                                ('claude_mod', 'ClaudeMod')]:
            with self.subTest(module=name):
                result = subprocess.run([sys.executable, '-I', str(probe), str(root / 'src'), name, attribute,
                                         CANONICAL.get(name, 'duplum.' + name)],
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
