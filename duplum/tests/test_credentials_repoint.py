"""Exercise repoint and undo against private fixture credentials."""
from contextlib import redirect_stderr, redirect_stdout
from io import StringIO
import json
import os
from pathlib import Path
import subprocess
import sys
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import Mock, patch
from uuid import UUID

from duplum import private_storage
from duplum.__main__ import main
from duplum.credential_repoint_files import FileChanged, RepointFiles, Snapshot
from duplum.credentials_repoint import Repoint
from duplum.cli.watch_peer import read_credential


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

    def command(self, *, targets=None, fixture=True, **options):
        options.setdefault('motet_ports', (OLD_PORT,))
        return Repoint(self.home, self.state, self.targets if targets is None else targets,
                       self.ready, fixture=fixture, **options)

    def add_connection(self, app, number):
        previous = self.targets.get(app)
        provider = previous.parent.parent if previous is not None else self.home / f'fixture-{number}'
        folder = provider / 'bridge-credentials'
        if previous is None:
            private_storage.make_private_folder(str(provider))
            private_storage.make_private_folder(str(folder))
        ident = str(UUID(int=number))
        credential = {'port': OLD_PORT, 'secret': format(number, '064x'), 'credential_id': ident, 'version': 2}
        raw = ('  ' + json.dumps(credential, indent=3) + '\r\n\r\n').encode('ascii')
        path = folder / f'{ident}.json'
        with os.fdopen(private_storage.create_private_file(str(path)), 'wb') as file:
            file.write(raw)
        self.targets[app] = path
        self.original[path] = raw
        return path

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
        with patch.dict(os.environ, {'DUPLUM_FIXTURE': '1', 'DUPLUM_ENABLE_REPOINT': '1',
                                    'DUPLUM_STATE_DIR': str(self.state)}):
            for args in (['credentials', 'repoint', '--port', str(NEW_PORT)], ['credentials', 'repoint', '--undo']):
                with self.subTest(args=args), redirect_stderr(StringIO()) as stderr, redirect_stdout(StringIO()) as stdout:
                    with patch('pathlib.Path.home', side_effect=AssertionError('real home lookup')), patch.object(
                            RepointFiles, 'credential', side_effect=AssertionError('credential read')):
                        self.assertEqual(main(args), 1)
                    self.assertEqual(stderr.getvalue(), DORMANT + '\n')
                    self.assertEqual(stdout.getvalue(), '')
            self.assertEqual(self.command(fixture=False).run(NEW_PORT), (1, (DORMANT,)))
            with redirect_stdout(StringIO()) as output, self.assertRaises(SystemExit):
                main(['--help'])
            self.assertNotIn('credentials', output.getvalue())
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
        self.assertEqual((code, lines), (1, ('Duplum is not ready, so nothing was changed.',)))
        self.ready.assert_called_with(NEW_PORT)
        self.assert_original()
        self.assertEqual(list(self.state.iterdir()), [])
        self.ready.side_effect = RuntimeError('fixture readiness detail')
        self.assertEqual(self.command().run(NEW_PORT), (1, ('Duplum is not ready, so nothing was changed.',)))
        self.assertEqual(list(self.state.iterdir()), [])

    def test_partial_replace_discloses_both_states_and_resumes_without_losing_backup(self):
        self.add_connection('Claude Code', 3)
        original = RepointFiles.replace_credential
        writes = []
        fixture_key = json.loads(self.original[self.targets['Codex']])['secret']

        def fail_second(files, path, snapshot, raw):
            writes.append(path)
            if len(writes) == 2:
                raise OSError(f'fixture could not publish {fixture_key}')
            return original(files, path, snapshot, raw)

        with patch.object(RepointFiles, 'replace_credential', fail_second):
            code, lines = self.command().run(NEW_PORT)
        self.assertEqual(writes, [self.targets['Claude Code'], self.targets['Codex']])
        self.assertEqual((code, lines), (1, (PARTIAL, UNDO, 'Claude Code connects to Duplum.',
                                            'Codex and Antigravity are as they were before the change.')))
        for app, path in self.targets.items():
            with self.subTest(app=app):
                applied = path == writes[0]
                self.assertEqual(json.loads(path.read_bytes())['port'], NEW_PORT if applied else OLD_PORT)
        self.assertNotIn(fixture_key, '\n'.join(lines))
        self.assertTrue((self.state / 'credential-repoint.json').is_file())
        self.assertEqual(self.command().run(NEW_PORT), (0, (
            'Your apps now connect to Duplum. Restart Claude Code, Codex and Antigravity once.',)))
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

    def test_next_locked_command_sweeps_private_temporaries_after_hard_stop(self):
        script = '''
import json, os, sys
sys.path.insert(0, sys.argv[1])
from duplum import private_storage
from duplum.credentials_repoint import Repoint
real_sync = private_storage.sync_file
remaining = int(sys.argv[5])
def stop_after_sync(fd):
    global remaining
    real_sync(fd)
    remaining -= 1
    if remaining == 0:
        os._exit(73)
private_storage.sync_file = stop_after_sync
Repoint(sys.argv[2], sys.argv[3], json.loads(sys.argv[4]), lambda port: True, fixture=True).run(9402)
'''
        source = Path(private_storage.__file__).resolve().parents[1]
        targets = json.dumps({app: str(path) for app, path in self.targets.items()})
        credential_dir = self.targets['Codex'].parent
        foreign = credential_dir / '.repoint-foreign'
        with os.fdopen(private_storage.create_private_file(str(foreign)), 'wb') as file:
            file.write(b'foreign fixture')
        protected = {foreign}
        if os.name != 'nt':
            public = credential_dir / ('.repoint-' + 'a' * 24)
            public.write_bytes(b'public fixture')
            public.chmod(0o644)
            link = credential_dir / ('.repoint-' + 'b' * 24)
            linked = credential_dir / 'hard-link-fixture'
            with os.fdopen(private_storage.create_private_file(str(linked)), 'wb') as file:
                file.write(b'linked fixture')
            os.link(linked, link)
            alias = credential_dir / ('.repoint-' + 'c' * 24)
            alias.symlink_to(foreign)
            protected.update((public, link, alias))
        for count, folder in ((1, self.state), (2, credential_dir)):
            with self.subTest(folder=folder.name):
                proc = subprocess.run([sys.executable, '-I', '-B', '-c', script, str(source), str(self.home),
                                       str(self.state), targets, str(count)], capture_output=True, timeout=25)
                self.assertEqual(proc.returncode, 73, proc.stderr)
                leftovers = set(folder.glob('.repoint-*')) - protected
                self.assertEqual(len(leftovers), 1)
                leftover, = leftovers
                with os.fdopen(private_storage.open_no_links(str(leftover), private=True, single_link=True), 'rb') as file:
                    self.assertTrue(file.read())
                    if os.name != 'nt':
                        self.assertEqual(os.fstat(file.fileno()).st_mode & 0o777, 0o600)
                real_open, real_child = private_storage.open_folder, private_storage.NoLinkFolder.folder
                listed = []

                def check_open(path, **options):
                    if Path(path) == self.state and options.get('writable'):
                        listed.append(options.get('listing'))
                    return real_open(path, **options)

                def check_child(directory, name, **options):
                    if name == 'bridge-credentials' and options.get('writable'):
                        listed.append(options.get('listing'))
                    return real_child(directory, name, **options)

                with patch.object(private_storage, 'open_folder', side_effect=check_open), patch.object(
                        private_storage.NoLinkFolder, 'folder', check_child):
                    self.assertEqual(self.command().run(NEW_PORT)[0], 0)
                self.assertGreaterEqual(listed.count(True), 3)
                self.assertFalse(leftover.exists())
                self.assertEqual(foreign.read_bytes(), b'foreign fixture')
                self.assertTrue(all(path.exists() for path in protected))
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
                self.assertEqual(lines[-1], 'Restart Codex once.')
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
        self.assertEqual(lines, ("Codex's connection was changed afterwards, so it was not put back. The others were.",
                                 'Restart Antigravity once.'))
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
            self.assertEqual(self.command().run(undo=True), (0, (
                'Your apps connect through Motet again. Restart Codex and Antigravity once.',)))
        self.assertEqual([call.args[1] for call in retry.call_args_list], list(self.original.keys() - set(written)))
        self.assertEqual(written[0].stat().st_mtime_ns, prior)
        self.assert_original()

    def test_undo_after_multiple_ports_returns_every_app_to_earliest_bytes(self):
        self.assertEqual(self.command().run(NEW_PORT)[0], 0)
        self.assertEqual(self.command().run(NEXT_PORT)[0], 0)
        self.assert_ports(dict.fromkeys(self.targets, NEXT_PORT))
        code, lines = self.command().run(undo=True)
        self.assertEqual(code, 0)
        self.assertEqual(lines, ('Your apps connect through Motet again. Restart Codex and Antigravity once.',))
        self.assert_original()

    def test_repoint_three_then_setup_one_then_repoint_and_undo_all(self):
        self.add_connection('Claude Code', 3)
        initial = {app: self.original[path] for app, path in self.targets.items()}
        self.assertEqual(self.command().run(NEW_PORT)[0], 0)
        retired = self.targets['Codex']
        retired_bytes = retired.read_bytes()
        replacement = self.add_connection('Codex', 4)
        self.assertEqual(self.command().run(NEW_PORT),
                         (0, ('Your apps now connect to Duplum. Restart Codex once.',)))
        self.assert_ports(dict.fromkeys(self.targets, NEW_PORT))
        self.assertEqual(self.command().run(undo=True), (0, (
            'Your apps connect through Motet again. Restart Claude Code, Codex and Antigravity once.',)))
        for app, path in self.targets.items():
            self.assertEqual(path.read_bytes(), initial[app])
        self.assertEqual(read_credential(str(replacement)), json.loads(initial['Codex']))
        self.assertEqual(retired.read_bytes(), retired_bytes)
        self.assertEqual(self.command().run(undo=True), (0, ('There is no earlier change to put back. Nothing was changed.',)))
        newer = self.add_connection('Codex', 5)
        self.assertEqual(self.command().run(NEXT_PORT)[0], 0)
        self.assertEqual(self.command().run(undo=True)[0], 0)
        self.assertEqual(newer.read_bytes(), self.original[newer])

    def test_undo_leaves_new_file_unless_a_following_repoint_owned_it(self):
        self.assertEqual(self.command().run(NEW_PORT)[0], 0)
        replacement = self.add_connection('Codex', 4)
        self.assertEqual(self.command().run(undo=True), (1, (
            "Codex's connection was changed afterwards, so it was not put back. The others were.",
            'Restart Antigravity once.',)))
        self.assertEqual(replacement.read_bytes(), self.original[replacement])
        self.assertEqual(self.targets['Antigravity'].read_bytes(), self.original[self.targets['Antigravity']])
        self.assertEqual(self.command().run(NEXT_PORT)[0], 0)
        self.assertEqual(self.command().run(undo=True)[0], 0)
        self.assertEqual(replacement.read_bytes(), self.original[replacement])

    def test_repoint_after_a_key_edit_can_finish_and_undo_to_the_earliest_bytes(self):
        self.assertEqual(self.command().run(NEW_PORT)[0], 0)
        path = self.targets['Codex']
        edit = dict(json.loads(path.read_bytes()), secret='ab' * 32, port=OLD_PORT)
        path.write_bytes(json.dumps(edit).encode('ascii'))
        self.assertEqual(self.command().run(NEW_PORT),
                         (0, ('Your apps now connect to Duplum. Restart Codex once.',)))
        self.assertEqual(read_credential(str(path)), dict(edit, port=NEW_PORT))
        self.assertEqual(self.command().run(undo=True)[0], 0)
        self.assert_original()

    def test_single_edited_app_and_an_unverified_earlier_origin(self):
        only = {'Codex': self.targets['Codex']}
        command = self.command(targets=only, motet_ports=())
        self.assertEqual(command.run(NEW_PORT)[0], 0)
        self.assertEqual(command.run(undo=True), (0, (
            'Your apps connect as they did before the change. Restart Codex once.',)))
        self.assertEqual(command.run(NEW_PORT)[0], 0)
        path = only['Codex']
        edited = path.read_bytes() + b'\n'
        path.write_bytes(edited)
        self.assertEqual(command.run(undo=True), (1, (
            "Codex's connection was changed afterwards, so it was not put back.",)))
        self.assertEqual(path.read_bytes(), edited)
        self.assertEqual(command.run(undo=True), (0, ('There is no earlier change to put back. Nothing was changed.',)))

    def test_journal_save_failure_and_legacy_connection_have_approved_refusals(self):
        with patch.object(RepointFiles, 'save_journal', side_effect=OSError('fixture record write')):
            self.assertEqual(self.command().run(NEW_PORT), (1, ('Duplum could not save a way back, so nothing was changed.',)))
        self.assert_original()

        path = self.targets['Codex']
        legacy_folder = path.parent.parent / 'peer-credentials'
        private_storage.make_private_folder(str(legacy_folder))
        legacy = legacy_folder / path.name
        value = dict(version=1, endpoint_id=path.stem, port=OLD_PORT, project=str(self.home), secret='ab' * 32)
        with os.fdopen(private_storage.create_private_file(str(legacy)), 'w') as file:
            json.dump(value, file)
        raw = legacy.read_bytes()
        self.assertEqual(read_credential(str(legacy)), value)
        self.assertEqual(self.command(targets=dict(self.targets, Codex=legacy)).run(NEW_PORT), (1, (
            "Codex's saved connection could not be read, so nothing was changed.",)))
        self.assertEqual(legacy.read_bytes(), raw)
        self.assert_original()

    def test_single_concurrent_edit_never_promises_that_other_apps_changed(self):
        path = self.targets['Codex']
        with patch.object(RepointFiles, 'replace_credential', side_effect=FileChanged()):
            self.assertEqual(self.command(targets={'Codex': path}).run(NEW_PORT), (1, (
                "Codex's connection changed while this ran, so it was left alone.",)))
        self.assertEqual(path.read_bytes(), self.original[path])

    def test_saved_journal_cannot_be_reread_so_no_app_is_written(self):
        journal = RepointFiles.journal
        reads = []

        def fail_second(files):
            reads.append(True)
            if len(reads) == 2:
                raise OSError('fixture cannot reopen record')
            return journal(files)

        with patch.object(RepointFiles, 'journal', fail_second):
            self.assertEqual(self.command().run(NEW_PORT), (1, (
                "Duplum's record of the last change could not be read, so nothing was changed.",)))
        self.assert_original()
        self.assertEqual(self.command().run(NEW_PORT)[0], 0)

    def test_completed_same_port_is_not_a_no_op_when_an_omitted_app_changed(self):
        codex, sibling = self.targets['Codex'], self.targets['Antigravity']
        sibling.write_bytes(json.dumps(dict(json.loads(self.original[sibling]), port=NEW_PORT)).encode('ascii'))
        code, lines = self.command().run(NEW_PORT)
        self.assertEqual(code, 0)
        self.assertEqual(lines, ('Your apps now connect to Duplum. Restart Codex once.',))
        sibling.write_bytes(self.original[sibling])
        code, lines = self.command().run(NEW_PORT)
        self.assertEqual(code, 0)
        self.assertEqual(lines, ('Your apps now connect to Duplum. Restart Antigravity once.',))
        self.assert_ports(dict.fromkeys(self.targets, NEW_PORT))
        self.assertEqual(self.command().run(undo=True)[0], 0)
        self.assertEqual(codex.read_bytes(), self.original[codex])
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
                self.assertEqual(self.command().run(undo=True), (1, (
                    "Duplum's record of the last change could not be read, so nothing was changed.",)))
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
        self.assertEqual(lines, ('Codex connects to Duplum.', 'Restart Codex once.', claude, antigravity,
                                 f'python3 scripts/install_antigravity_messages.py install --port {NEW_PORT}'))
        self.assert_ports({'Codex': NEW_PORT, 'Antigravity': OLD_PORT})

    def test_invalid_format_does_not_repoint_even_a_valid_sibling(self):
        path = self.targets['Codex']
        model = json.loads(self.original[path])
        malformed = [
            dict(model, port=True),
            dict(model, port=65536),
            dict(model, version=2.0),
            dict(model, credential_id='not-a-uuid'),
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
            self.assertEqual((code, lines), (1, ("Another change to your apps' connections is still running, so nothing was changed.",)))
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
