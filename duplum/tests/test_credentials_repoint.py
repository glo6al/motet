"""Exercise repoint and undo against private fixture credentials."""
from contextlib import redirect_stderr, redirect_stdout
from io import StringIO
import json
import os
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import Mock, patch
from uuid import UUID

from duplum import private_storage
from duplum.__main__ import main
from duplum.credential_repoint_files import RepointFiles, Snapshot
from duplum.credentials_repoint import Repoint


OLD_PORT = 9401
NEW_PORT = 9402
NEXT_PORT = 9403
UNDO = 'duplum credentials repoint --undo'
DORMANT = 'This command is not turned on in this version. Agent messaging still runs inside Motet. Nothing was changed.'
PARTIAL = 'The change stopped part-way. Run the same command again to finish it, or put everything back with:'
ALREADY = 'Your apps already connect to Duplum. Nothing was changed.'


class CredentialsRepointTests(unittest.TestCase):
    def setUp(self):
        temporary = TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.scratch = Path(temporary.name).resolve()
        self.home = self.scratch / 'Fixture Home'
        self.state = self.home / 'duplum'
        self.targets = {}
        self.original = {}
        private_storage.make_private_folder(str(self.home))
        private_storage.make_private_folder(str(self.state))
        for number, app in enumerate(('Codex', 'Antigravity'), start=1):
            provider = self.home / f'fixture-{number}'
            folder = provider / 'bridge-credentials'
            private_storage.make_private_folder(str(provider))
            private_storage.make_private_folder(str(folder))
            ident = str(UUID(int=number))
            credential = {'port': OLD_PORT, 'secret': format(number, '064x'), 'credential_id': ident, 'version': 2}
            # Undo has to restore these exact bytes, including order, whitespace and line endings.
            raw = ('  ' + json.dumps(credential, indent=3) + '\r\n\r\n').encode('ascii')
            path = folder / f'{ident}.json'
            with os.fdopen(private_storage.create_private_file(str(path)), 'wb') as file:
                file.write(raw)
            self.targets[app] = path
            self.original[path] = raw
        self.ready = Mock(return_value=True)

    def command(self, *, targets=None, fixture=True):
        return Repoint(self.home, self.state, self.targets if targets is None else targets,
                       self.ready, fixture=fixture)

    def assert_ports(self, expected):
        for app, port in expected.items():
            path = self.targets[app]
            unchanged = dict(json.loads(self.original[path]), port=port)
            self.assertEqual(json.loads(path.read_bytes()), unchanged)
            if os.name != 'nt':
                self.assertEqual(path.stat().st_mode & 0o777, 0o600)

    def assert_original(self):
        for path, original in self.original.items():
            self.assertEqual(path.read_bytes(), original)

    def test_dormant_commands_refuse_before_reading_a_home_or_probe(self):
        for args in (['credentials', 'repoint', '--port', str(NEW_PORT)], ['credentials', 'repoint', '--undo']):
            with self.subTest(args=args), redirect_stderr(StringIO()) as stderr, redirect_stdout(StringIO()) as stdout:
                with patch('pathlib.Path.home', side_effect=AssertionError('real home lookup')), patch.object(
                        RepointFiles, 'credential', side_effect=AssertionError('credential read')):
                    self.assertEqual(main(args), 1)
                self.assertEqual(stderr.getvalue(), DORMANT + '\n')
                self.assertEqual(stdout.getvalue(), '')
        self.assertEqual(self.command(fixture=False).run(NEW_PORT), (1, (DORMANT,)))
        self.ready.assert_not_called()
        self.assert_original()
        self.assertEqual(list(self.state.iterdir()), [])

    def test_explicit_cli_repoint_changes_only_port_and_undo_restores_exact_bytes(self):
        with redirect_stdout(StringIO()) as output:
            self.assertEqual(main(['credentials', 'repoint', '--port', str(NEW_PORT)],
                                  repoint=self.command()), 0)
        self.assertEqual(output.getvalue().splitlines(), [
            'Your apps now connect to Duplum. Restart Codex and Antigravity once.'])
        self.assert_ports(dict.fromkeys(self.targets, NEW_PORT))
        journal = self.state / 'credential-repoint.json'
        self.assertTrue(journal.is_file())
        if os.name != 'nt':
            self.assertEqual(journal.stat().st_mode & 0o777, 0o600)
        before = {path: (path.read_bytes(), path.stat().st_mtime_ns)
                  for path in (*self.targets.values(), journal)}
        self.assertEqual(self.command().run(NEW_PORT), (0, (ALREADY,)))
        for path, snapshot in before.items():
            self.assertEqual((path.read_bytes(), path.stat().st_mtime_ns), snapshot)
        self.ready.reset_mock()
        with redirect_stdout(StringIO()) as output:
            self.assertEqual(main(['credentials', 'repoint', '--undo'], repoint=self.command()), 0)
        self.assertEqual(output.getvalue().splitlines(), [
            'Your apps connect through Motet again. Restart Codex and Antigravity once.'])
        self.ready.assert_not_called()
        self.assert_original()

    def test_fresh_configuration_without_ready_destination_does_not_write(self):
        self.ready.return_value = False
        code, lines = self.command().run(NEW_PORT)
        self.assertNotEqual(code, 0)
        self.assertFalse(any('Your apps now connect' in line for line in lines))
        self.ready.assert_called_with(NEW_PORT)
        self.assert_original()
        self.assertEqual(list(self.state.iterdir()), [])

    def test_partial_replace_discloses_both_states_and_resumes_without_losing_backup(self):
        original = RepointFiles.replace_credential
        writes = []

        def fail_second(files, path, snapshot, raw):
            writes.append(path)
            if len(writes) == 2:
                raise OSError('fixture could not publish second credential')
            return original(files, path, snapshot, raw)

        with patch.object(RepointFiles, 'replace_credential', fail_second):
            code, lines = self.command().run(NEW_PORT)
        self.assertNotEqual(code, 0)
        self.assertEqual(lines[:2], (PARTIAL, UNDO))
        for app, path in self.targets.items():
            with self.subTest(app=app):
                applied = path == writes[0]
                self.assertEqual(json.loads(path.read_bytes())['port'], NEW_PORT if applied else OLD_PORT)
                connection = 'Duplum' if applied else 'Previous connection'
                self.assertIn(f'{app}\t{connection}', lines[2:])
        self.assertNotIn('fixture could not publish', '\n'.join(lines))
        self.assertTrue((self.state / 'credential-repoint.json').is_file())
        self.assertEqual(self.command().run(NEW_PORT)[0], 0)
        self.assert_ports(dict.fromkeys(self.targets, NEW_PORT))
        self.assertEqual(self.command().run(undo=True)[0], 0)
        self.assert_original()

    def test_restart_after_atomic_publish_can_undo_from_the_durable_journal(self):
        original = RepointFiles.replace_credential
        published = []

        class Interrupted(BaseException):
            pass

        def interrupt_after_publish(files, path, snapshot, raw):
            original(files, path, snapshot, raw)
            published.append(path)
            raise Interrupted()

        with patch.object(RepointFiles, 'replace_credential', interrupt_after_publish):
            with self.assertRaises(Interrupted):
                self.command().run(NEW_PORT)
        self.assertEqual(len(published), 1)
        self.assertEqual(json.loads(published[0].read_bytes())['port'], NEW_PORT)
        self.assertTrue((self.state / 'credential-repoint.json').is_file())
        self.assertEqual(self.command().run(undo=True)[0], 0)
        self.assert_original()

    def test_edit_between_snapshot_and_publish_does_not_get_replaced(self):
        original = RepointFiles.replace_credential
        sync = private_storage.sync_file
        writes = []
        edits = {}

        def edit_second(files, path, snapshot, raw):
            writes.append(path)
            if len(writes) != 2:
                return original(files, path, snapshot, raw)

            def sync_with_edit(fd):
                sync(fd)
                edit = dict(json.loads(self.original[path]), port=NEXT_PORT)
                edits[path] = json.dumps(edit).encode('ascii') + b'\n'
                path.write_bytes(edits[path])

            with patch.object(private_storage, 'sync_file', sync_with_edit):
                return original(files, path, snapshot, raw)

        with patch.object(RepointFiles, 'replace_credential', edit_second):
            code, lines = self.command().run(NEW_PORT)
        self.assertNotEqual(code, 0)
        self.assertEqual(len(edits), 1)
        for app, path in self.targets.items():
            if path in edits:
                self.assertIn(f"{app}'s connection changed while this ran, so it was left alone. The others were changed.", lines)
                self.assertEqual(path.read_bytes(), edits[path])
            else:
                self.assertEqual(json.loads(path.read_bytes())['port'], NEW_PORT)
            self.assertFalse(list(path.parent.glob('.repoint-*')))

    def test_replacing_the_same_bytes_externally_still_invalidates_the_snapshot(self):
        target = self.targets['Codex']
        alternate = target.with_suffix('.fixture')
        with os.fdopen(private_storage.create_private_file(str(alternate)), 'wb') as file:
            file.write(self.original[target])
        original = RepointFiles.replace_credential

        def replace_from_editor(files, path, snapshot, raw):
            if path == target:
                os.replace(alternate, target)
            return original(files, path, snapshot, raw)

        with patch.object(RepointFiles, 'replace_credential', replace_from_editor):
            code, lines = self.command().run(NEW_PORT)
        self.assertNotEqual(code, 0, lines)
        self.assertEqual(target.read_bytes(), self.original[target])

    def test_undo_preserves_even_a_formatting_only_user_edit(self):
        self.assertEqual(self.command().run(NEW_PORT)[0], 0)
        edited = self.targets['Codex']
        replacement = edited.read_bytes() + b'\n  '
        edited.write_bytes(replacement)
        code, lines = self.command().run(undo=True)
        self.assertNotEqual(code, 0)
        self.assertIn("Codex's connection was edited after the change, so it was not put back. The others were.", lines)
        self.assertEqual(edited.read_bytes(), replacement)
        separate = self.targets['Antigravity']
        self.assertEqual(separate.read_bytes(), self.original[separate])
        self.assertFalse(any('connect through Motet again' in line for line in lines))

    def test_partial_undo_can_resume_without_repointing_a_restored_file(self):
        self.assertEqual(self.command().run(NEW_PORT)[0], 0)
        original = RepointFiles.replace_credential
        written = []

        def fail_second(files, path, snapshot, raw):
            if written:
                raise OSError('fixture could not restore the second credential')
            original(files, path, snapshot, raw)
            written.append(path)

        with patch.object(RepointFiles, 'replace_credential', fail_second):
            code, lines = self.command().run(undo=True)
        self.assertNotEqual(code, 0)
        self.assertEqual(len(written), 1)
        self.assertEqual(written[0].read_bytes(), self.original[written[0]])
        self.assertFalse(any('connect through Motet again' in line for line in lines))
        prior = written[0].stat().st_mtime_ns
        with patch.object(RepointFiles, 'replace_credential', autospec=True, side_effect=original) as retry:
            self.assertEqual(self.command().run(undo=True)[0], 0)
        self.assertEqual([call.args[1] for call in retry.call_args_list], list(self.original.keys() - set(written)))
        self.assertEqual(written[0].stat().st_mtime_ns, prior)
        self.assert_original()

    def test_undo_picks_the_latest_repoint_and_does_not_call_it_motet(self):
        self.assertEqual(self.command().run(NEW_PORT)[0], 0)
        previous = {path: path.read_bytes() for path in self.targets.values()}
        self.assertEqual(self.command().run(NEXT_PORT)[0], 0)
        self.assert_ports(dict.fromkeys(self.targets, NEXT_PORT))
        code, lines = self.command().run(undo=True)
        self.assertEqual(code, 0)
        self.assertFalse(any('connect through Motet again' in line for line in lines))
        for path, raw in previous.items():
            self.assertEqual(path.read_bytes(), raw)

    def test_completed_same_port_is_not_a_no_op_when_an_omitted_app_changed(self):
        codex, sibling = self.targets['Codex'], self.targets['Antigravity']
        sibling.write_bytes(json.dumps(dict(json.loads(self.original[sibling]), port=NEW_PORT)).encode('ascii'))
        code, lines = self.command().run(NEW_PORT)
        self.assertEqual(code, 0)
        self.assertEqual(lines, ('Your apps now connect to Duplum. Restart Codex once.',))
        codex_after = codex.read_bytes()
        sibling.write_bytes(self.original[sibling])
        code, lines = self.command().run(NEW_PORT)
        self.assertEqual(code, 0)
        self.assertEqual(lines, ('Your apps now connect to Duplum. Restart Antigravity once.',))
        self.assert_ports(dict.fromkeys(self.targets, NEW_PORT))
        self.assertEqual(self.command().run(undo=True)[0], 0)
        self.assertEqual(codex.read_bytes(), codex_after)
        self.assertEqual(sibling.read_bytes(), self.original[sibling])

    def test_undo_rejects_changed_journal_bytes_even_if_repointed_value_is_identical(self):
        self.assertEqual(self.command().run(NEW_PORT)[0], 0)
        journal = self.state / 'credential-repoint.json'
        saved = journal.read_bytes()
        for field, changed in (('before', lambda before: before + '\n'),
                               ('after_digest', lambda digest: '0' * len(digest))):
            with self.subTest(field=field):
                data = json.loads(saved)
                data['entries'][0][field] = changed(data['entries'][0][field])
                journal.write_bytes(json.dumps(data).encode('ascii'))
                self.assertNotEqual(self.command().run(undo=True)[0], 0)
                self.assert_ports(dict.fromkeys(self.targets, NEW_PORT))
        journal.write_bytes(saved)
        self.assertEqual(self.command().run(undo=True)[0], 0)
        self.assert_original()

    def test_native_connection_steps_use_approved_wording_without_blanket_success(self):
        supported = self.targets['Codex']
        code, lines = self.command(targets={'Codex': supported, 'Claude Code': None, 'Antigravity': None}).run(NEW_PORT)
        self.assertNotEqual(code, 0)
        claude = 'Claude Code needs one more step: run the set-up command once in a Claude chat, then restart Claude Code.'
        antigravity = 'Antigravity needs its messaging helper installed again.'
        self.assertIn(claude, lines)
        self.assertIn(antigravity, lines)
        self.assertIn('/watch-setup', lines[lines.index(claude) + 1])
        self.assertTrue(lines[lines.index(antigravity) + 1])
        self.assertFalse(any('Your apps now connect' in line for line in lines))
        self.assert_ports({'Codex': NEW_PORT, 'Antigravity': OLD_PORT})

    def test_invalid_format_does_not_repoint_even_a_valid_sibling(self):
        path = self.targets['Codex']
        model = json.loads(self.original[path])
        malformed = [
            dict(model, port=True),
            dict(model, port=65536),
            dict(model, version=2.0),
            dict(model, credential_id=str(UUID(int=100))),
            dict(model, secret='abc'),
            dict(model, extra=True),
        ]
        raw_values = [json.dumps(item).encode('ascii') for item in malformed]
        raw_values.append(json.dumps(model).encode('ascii')[:-1] + b', "port": 9401}')
        for raw in raw_values:
            with self.subTest(raw=raw):
                path.write_bytes(raw)
                self.assertNotEqual(self.command().run(NEW_PORT)[0], 0)
                self.assertEqual(path.read_bytes(), raw)
                sibling = self.targets['Antigravity']
                self.assertEqual(sibling.read_bytes(), self.original[sibling])
                self.assertFalse((self.state / 'credential-repoint.json').exists())

    def test_explicit_paths_cannot_alias_or_escape_the_fixture_home(self):
        path = self.targets['Codex']
        self.assertNotEqual(self.command(targets={'Codex': path, 'Antigravity': path}).run(NEW_PORT)[0], 0)
        read = RepointFiles.credential
        identity = read(RepointFiles(self.home, self.state), path).identity

        def alias(files, target):
            current = read(files, target)
            return Snapshot(current.raw, identity[:2] + current.identity[2:])

        with patch.object(RepointFiles, 'credential', alias):
            self.assertNotEqual(self.command().run(NEW_PORT)[0], 0)
        self.assert_original()
        self.assertFalse((self.state / 'credential-repoint.json').exists())
        outside_state = self.scratch / 'outside-home'
        outside_folder = outside_state / 'bridge-credentials'
        private_storage.make_private_folder(str(outside_state))
        private_storage.make_private_folder(str(outside_folder))
        outside = outside_folder / path.name
        with os.fdopen(private_storage.create_private_file(str(outside)), 'wb') as file:
            file.write(self.original[path])
        self.assertNotEqual(self.command(targets={'Codex': outside}).run(NEW_PORT)[0], 0)
        self.assertEqual(outside.read_bytes(), self.original[path])
        self.assert_original()
        self.assertFalse((self.state / 'credential-repoint.json').exists())

    def test_undo_refuses_a_journal_for_a_different_explicit_file_set(self):
        self.assertEqual(self.command().run(NEW_PORT)[0], 0)
        target = self.targets['Codex']
        alternate_state = self.home / 'updated-fixture'
        alternate_folder = alternate_state / 'bridge-credentials'
        private_storage.make_private_folder(str(alternate_state))
        private_storage.make_private_folder(str(alternate_folder))
        alternate = alternate_folder / target.name
        current = target.read_bytes()
        with os.fdopen(private_storage.create_private_file(str(alternate)), 'wb') as file:
            file.write(current)
        targets = dict(self.targets, Codex=alternate)
        self.assertNotEqual(self.command(targets=targets).run(undo=True)[0], 0)
        self.assertEqual(alternate.read_bytes(), current)
        self.assert_ports(dict.fromkeys(self.targets, NEW_PORT))
        self.assertEqual(self.command().run(undo=True)[0], 0)
        self.assert_original()

    def test_concurrent_repoint_cannot_modify_files_while_lock_is_held(self):
        files = RepointFiles(self.home, self.state)
        with files.locked():
            code, lines = self.command().run(NEW_PORT)
            self.assertNotEqual(code, 0, lines)
        self.assert_original()
        self.assertFalse((self.state / 'credential-repoint.json').exists())
        self.assertEqual(self.command().run(NEW_PORT)[0], 0)

    @unittest.skipIf(os.name == 'nt', 'POSIX mode bits')
    def test_repoint_refuses_public_credentials_and_linked_credentials(self):
        path = self.targets['Codex']
        for mode in (0o644, 0o400):
            with self.subTest(mode=oct(mode)):
                path.chmod(mode)
                self.assertNotEqual(self.command().run(NEW_PORT)[0], 0)
                self.assert_original()
        path.chmod(0o600)
        hardlink = path.with_suffix('.copy')
        os.link(path, hardlink)
        self.assertNotEqual(self.command().run(NEW_PORT)[0], 0)
        self.assertEqual(hardlink.read_bytes(), self.original[path])
        hardlink.unlink()
        alias = path.with_suffix('.fixture')
        path.rename(alias)
        path.symlink_to(alias)
        self.assertNotEqual(self.command().run(NEW_PORT)[0], 0)
        self.assertTrue(path.is_symlink())
        self.assertEqual(alias.read_bytes(), self.original[path])
        self.assertFalse((self.state / 'credential-repoint.json').exists())
